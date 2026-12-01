"""Alerts: periodic checks that e-mail the admins when something needs attention.

Every CHECK_INTERVAL the checks below run in the background (started by
retention.maybe_run_periodic_tasks). A problem opens an Alert and e-mails the
admins; while it lasts, a reminder goes out once a day; when the check passes
again the alert is resolved and the admins are told.

Recipients: ALERT_EMAILS (comma-separated) or, by default, every active admin
account with an e-mail address. Messages go through the normal e-mail sending,
so an e-mail outage can't be reported this way (UptimeRobot covers downtime).
"""
import logging
import os
from dataclasses import dataclass
from datetime import timedelta

from django.contrib.auth.models import User
from django.db.models import Count, Q
from django.utils import timezone
from django.utils.html import escape

from .background import run_in_background
from .retention import CLEANUP_TASK, claim

logger = logging.getLogger(__name__)

ALERTS_TASK = 'alert_checks'
CHECK_INTERVAL = timedelta(minutes=10)
REMIND_EVERY = timedelta(hours=24)

MEMORY_PERCENT = 85
DISK_PERCENT = 80
DOMAIN_DAYS = 30
CERTIFICATE_DAYS = 14
EMAIL_QUOTA_PERCENT = 80
EMAIL_FAILURES_24H = 5  # and at least EMAIL_FAILURE_SHARE of the attempts
EMAIL_FAILURE_SHARE = 0.2
ERROR_SPIKE_MIN = 10  # errors today, and at least ERROR_SPIKE_FACTOR x the daily average
ERROR_SPIKE_FACTOR = 3
FAILED_LOGINS_HOUR = 30
FAILED_LOGINS_IP_HOUR = 15
BILL_PERCENT = 80


@dataclass
class Finding:
    key: str  # one open alert per key, e.g. "memory:web"
    severity: str  # "warning" or "critical"
    title: str
    message: str


class CheckUnavailable(Exception):
    """The data behind a check couldn't be read: leave its alerts as they are."""


def _domain():
    from .dashboard_analytics import MONITORED_DOMAIN
    return MONITORED_DOMAIN


def _provider(name):
    """Provider data from the dashboard's cache; None when not connected."""
    from .monitoring import provider_status

    data = provider_status(name, _domain())
    if not data.get('configured'):
        return None
    if data.get('error'):
        raise CheckUnavailable(f'{name}: {data["error"]}')
    return data


def _percent(used, total):
    return used / total * 100 if used is not None and total else None


# --- Checks ---------------------------------------------------------------------

def check_railway():
    data = _provider('railway')
    if data is None:
        return []
    found = []
    for service in data.get('services', []):
        name = service.get('name') or 'service'
        memory = service.get('memory_gb') or {}
        used = _percent(memory.get('current'), memory.get('limit'))
        if used is not None and used >= MEMORY_PERCENT:
            found.append(Finding(
                f'memory:{name}', 'critical' if used >= 95 else 'warning',
                f'Memory at {used:.0f}% on {name}',
                f'{name} uses {memory["current"]:.2f} GB of its {memory["limit"]:.0f} GB limit '
                f'(alert above {MEMORY_PERCENT}%). It may restart if it runs out.',
            ))
        status = (service.get('deployment_status') or '').upper()
        if status in ('FAILED', 'CRASHED'):
            found.append(Finding(
                f'deploy:{name}', 'critical', f'{name}: deployment {status.lower()}',
                f'The latest deployment of {name} on Railway is {status.lower()}. Open its logs on Railway.',
            ))
    for volume in data.get('volumes', []):
        name = volume.get('name') or 'volume'
        used = _percent(volume.get('used_mb'), volume.get('size_mb'))
        if used is not None and used >= DISK_PERCENT:
            found.append(Finding(
                f'disk:{name}', 'critical' if used >= 95 else 'warning',
                f'Disk at {used:.0f}% on volume {name}',
                f'{volume["used_mb"]:.0f} MB of {volume["size_mb"]:.0f} MB used (alert above {DISK_PERCENT}%).',
            ))
    bill = data.get('billing') or {}
    used = _percent(bill.get('projected_usd'), bill.get('hard_limit_usd'))
    if used is not None and used >= BILL_PERCENT:
        found.append(Finding(
            'railway_bill', 'critical' if bill.get('over_limit') or used >= 100 else 'warning',
            f'Railway bill heading to ${bill["projected_usd"]:.2f}',
            f'${bill["current_usd"]:.2f} so far this period, against a hard limit of ${bill["hard_limit_usd"]:.2f}. '
            'At the hard limit Railway stops the services.',
        ))
    return found


def _external():
    from .dashboard_analytics import EXTERNAL_CACHE_SECONDS, _cached, _external_checks
    return _cached('dashboard:system:external', EXTERNAL_CACHE_SECONDS, _external_checks, False)


def check_domain():
    domain = _external().get('domain') or {}
    days = domain.get('days_left')
    if days is None:
        if domain.get('error'):
            raise CheckUnavailable(domain['error'])
        return []
    if days > DOMAIN_DAYS:
        return []
    renewal = ''
    try:
        ovh = _provider('ovh')
        if ovh and ovh.get('auto_renew') is not None:
            renewal = ' Automatic renewal at OVH is ' + ('on.' if ovh['auto_renew'] else 'OFF: renew it by hand.')
    except CheckUnavailable:
        pass
    name = domain.get('domain') or _domain()
    return [Finding(
        'domain', 'critical' if days <= 7 else 'warning', f'{name} expires in {days} days',
        f'The domain expires on {domain.get("expires_at") or "?"}.{renewal} If it expires, the website, '
        'the API and the app stop working.',
    )]


def check_certificates():
    found, failed = [], []
    for cert in _external().get('certificates', []):
        days, host = cert.get('days_left'), cert.get('host')
        if days is None:
            failed.append(host)
        elif days <= CERTIFICATE_DAYS:
            found.append(Finding(
                f'certificate:{host}', 'critical' if days <= 3 else 'warning',
                f'SSL certificate for {host} expires in {days} days',
                'Certificates normally renew by themselves about 30 days before expiry, so renewal is failing. '
                'Check the domain settings on Railway / Vercel.',
            ))
    if failed:
        raise CheckUnavailable(f'certificates unreadable: {", ".join(failed)}')
    return found


def check_email():
    from .dashboard_analytics import EMAIL_DEFAULT_LIMITS, _email_limit, _email_provider
    from .models import EmailLog

    now = timezone.now()
    provider = _email_provider()
    default_daily, default_monthly = EMAIL_DEFAULT_LIMITS.get(provider, (None, None))
    found = []
    for key, label, window, limit in (
        ('email_quota:daily', 'daily', timedelta(hours=24), _email_limit('EMAIL_DAILY_LIMIT', default_daily)),
        ('email_quota:monthly', 'monthly', timedelta(days=30), _email_limit('EMAIL_MONTHLY_LIMIT', default_monthly)),
    ):
        if not limit:
            continue
        sent = EmailLog.objects.filter(created_at__gte=now - window, success=True).count()
        used = sent / limit * 100
        if used >= EMAIL_QUOTA_PERCENT:
            found.append(Finding(
                key, 'critical' if used >= 100 else 'warning', f'Emails at {used:.0f}% of the {label} limit',
                f'{sent} of {limit} emails sent with {provider or "the provider"}. Past the limit, emails '
                '(sign-up codes, password resets) stop going out.',
            ))
    recent = EmailLog.objects.filter(created_at__gte=now - timedelta(hours=24))
    failed = recent.filter(success=False).count()
    attempts = recent.count()
    if failed >= EMAIL_FAILURES_24H and failed >= EMAIL_FAILURE_SHARE * attempts:
        last = recent.filter(success=False).order_by('-created_at').first()
        found.append(Finding(
            'email_failures', 'warning', f'{failed} emails failed in 24 hours',
            f'{failed} of {attempts} attempts failed. Last error: {last.error or "unknown"}',
        ))
    return found


def check_errors():
    data = _provider('sentry')
    if data is None:
        return []
    days = [d.get('count') or 0 for d in data.get('errors_per_day') or []]
    if len(days) < 2:
        return []
    today, previous = days[-1], days[:-1]
    average = sum(previous) / len(previous)
    if today < max(ERROR_SPIKE_MIN, ERROR_SPIKE_FACTOR * average):
        return []
    return [Finding(
        'error_spike', 'warning', f'{today} backend errors today',
        f'About {average:.0f} a day over the previous {len(previous)} days. See the top issues in Sentry.',
    )]


def check_failed_logins():
    from .models import FailedLogin

    hour = FailedLogin.objects.filter(created_at__gte=timezone.now() - timedelta(hours=1))
    total = hour.count()
    top = (hour.exclude(ip_address=None).values('ip_address').annotate(n=Count('id'))
           .order_by('-n').first())
    if total < FAILED_LOGINS_HOUR and not (top and top['n'] >= FAILED_LOGINS_IP_HOUR):
        return []
    source = f' {top["n"]} of them from {top["ip_address"]}.' if top else ''
    return [Finding(
        'failed_logins', 'warning', f'{total} failed sign-ins in the last hour',
        f'Someone may be guessing passwords.{source} See "Where failed sign-ins come from" on the dashboard.',
    )]


def check_backups():
    from .backups import BACKUP_TASK, STALE_AFTER, _config, maybe_running
    from .models import MaintenanceRun

    missing = _config()[1]
    if missing:
        return [Finding(
            'backup', 'warning', 'Database backups are not set up',
            f'Add a Railway storage bucket and its variables to the backend. Missing: {", ".join(missing)}.',
        )]
    run = MaintenanceRun.objects.filter(name=BACKUP_TASK).first()
    now = timezone.now()
    last = run.finished_at if run else None
    error = f' Last error: {run.error}' if run and run.error else ''
    first_failed = last is None and run and run.started_at and now - run.started_at > timedelta(hours=2)
    stale = last is not None and now - last > STALE_AFTER
    if not (first_failed or stale):
        return []
    # With nobody visiting at night, the backup starts with the first morning
    # visit, together with this check: wait for it instead of crying wolf.
    if maybe_running(run, now):
        raise CheckUnavailable('a backup is running')
    if first_failed:
        return [Finding('backup', 'critical', 'The first database backup failed', f'No backup yet.{error}')]
    hours = int((now - last).total_seconds() // 3600)
    return [Finding(
        'backup', 'critical', f'No database backup for {hours} hours',
        f'The last good backup is from {timezone.localtime(last):%d %b %Y %H:%M}.{error}',
    )]


def check_database_size():
    limit_mb = os.environ.get('DATABASE_SIZE_LIMIT_MB', '').strip()
    if not limit_mb.isdigit() or not int(limit_mb):
        return []
    from .dashboard_analytics import STORAGE_CACHE_SECONDS, _cached, _database_info

    size = _cached('dashboard:system:database', STORAGE_CACHE_SECONDS, _database_info, False).get('size_bytes')
    if size is None:
        raise CheckUnavailable('database size unknown')
    used = _percent(size / 1024 / 1024, int(limit_mb))
    if used < DISK_PERCENT:
        return []
    return [Finding(
        'database_size', 'critical' if used >= 95 else 'warning', f'Database at {used:.0f}% of its storage',
        f'{size / 1024 / 1024:.0f} MB of {limit_mb} MB (DATABASE_SIZE_LIMIT_MB).',
    )]


def check_cleanup():
    from .models import MaintenanceRun

    run = MaintenanceRun.objects.filter(name=CLEANUP_TASK).first()
    if run and run.error:
        return [Finding('cleanup', 'warning', 'The daily data cleanup had errors', run.error[:500])]
    return []


# Each check owns the alert keys starting with its prefixes: when it can't run,
# those alerts stay open instead of being reported as resolved.
CHECKS = [
    (check_railway, ('memory:', 'deploy:', 'disk:', 'railway_bill')),
    (check_domain, ('domain',)),
    (check_certificates, ('certificate:',)),
    (check_email, ('email_quota:', 'email_failures')),
    (check_errors, ('error_spike',)),
    (check_failed_logins, ('failed_logins',)),
    (check_backups, ('backup',)),
    (check_database_size, ('database_size',)),
    (check_cleanup, ('cleanup',)),
]


def run_checks():
    """(findings, prefixes of checks that couldn't run, names of those checks)."""
    findings, unavailable, skipped = [], [], []
    for check, prefixes in CHECKS:
        try:
            findings += check()
        except CheckUnavailable as exc:
            logger.info('Alert check %s skipped: %s', check.__name__, exc)
            unavailable += prefixes
            skipped.append(check.__name__)
        except Exception:
            logger.exception('Alert check %s failed', check.__name__)
            unavailable += prefixes
            skipped.append(check.__name__)
    return findings, unavailable, skipped


# --- Notifying ---------------------------------------------------------------------

def recipients():
    configured = [e.strip() for e in os.environ.get('ALERT_EMAILS', '').split(',') if e.strip()]
    if configured:
        return configured
    admins = (
        User.objects.filter(is_active=True)
        .filter(Q(is_superuser=True) | Q(is_staff=True) | Q(profile__role='admin'))
        .exclude(email='')
    )
    return sorted({u.email for u in admins})


def _section(heading, alerts):
    if not alerts:
        return ''
    label = {'critical': ('CRITICAL', '#c62828'), 'warning': ('WARNING', '#b26a00')}
    items = ''.join(
        f'<li style="margin-bottom:10px"><b style="color:{label[a.severity][1]}">{label[a.severity][0]}</b> '
        f'<b>{escape(a.title)}</b><br><span style="color:#555">{escape(a.message)}</span></li>'
        for a in alerts
    )
    return f'<h3 style="margin:18px 0 8px">{heading}</h3><ul style="padding-left:18px">{items}</ul>'


def _subject(new, reminders, resolved):
    if len(new) == 1 and not reminders:
        return f'[PadelUp] {new[0].title}'
    if new:
        return f'[PadelUp] {len(new)} new alerts'
    if reminders:
        return f'[PadelUp] Still open: {reminders[0].title}' if len(reminders) == 1 else f'[PadelUp] {len(reminders)} alerts still open'
    return f'[PadelUp] Resolved: {resolved[0].title}' if len(resolved) == 1 else f'[PadelUp] {len(resolved)} alerts resolved'


def _notify(new, reminders, resolved):
    """One e-mail to each recipient. True if at least one went out."""
    from .email_service import _send_email

    to = recipients()
    if not to:
        logger.warning('Alerts not sent: no recipient (set ALERT_EMAILS or give an admin an e-mail)')
        return False
    dashboard = os.environ.get('DASHBOARD_URL', 'https://www.padel-up.io/dashboard')
    resolved_items = ''.join(f'<li>{escape(a.title)}</li>' for a in resolved)
    html = (
        '<div style="font-family:Arial,sans-serif;font-size:14px;color:#111">'
        + _section('New', new)
        + _section('Still open (daily reminder)', reminders)
        + (f'<h3 style="margin:18px 0 8px">Resolved</h3><ul style="padding-left:18px">{resolved_items}</ul>' if resolved else '')
        + f'<p style="margin-top:20px"><a href="{escape(dashboard)}">Open the dashboard</a></p>'
        + '<p style="color:#888;font-size:12px">Sent by the PadelUp backend to its admin accounts. '
          'Change the recipients with ALERT_EMAILS on Railway.</p></div>'
    )
    subject = _subject(new, reminders, resolved)
    sent = sum(1 for address in to if _send_email(address, subject, html, kind='admin_alert'))
    return sent > 0


def run_alert_check(send=True):
    """Run every check, update the open alerts and e-mail the changes."""
    from .models import Alert, MaintenanceRun

    now = timezone.now()
    findings, unavailable, skipped = run_checks()
    found = {f.key: f for f in findings}
    open_alerts = {a.key: a for a in Alert.objects.filter(resolved_at__isnull=True)}

    new, reminders, resolved = [], [], []
    for key, finding in found.items():
        alert = open_alerts.get(key)
        if alert is None:
            new.append(Alert.objects.create(
                key=key, severity=finding.severity, title=finding.title, message=finding.message, last_seen_at=now,
            ))
            continue
        escalated = finding.severity == 'critical' and alert.severity != 'critical'
        alert.severity, alert.title, alert.message, alert.last_seen_at = (
            finding.severity, finding.title, finding.message, now)
        alert.save(update_fields=['severity', 'title', 'message', 'last_seen_at'])
        if escalated or alert.notified_at is None:
            new.append(alert)  # e-mail failed last time, or it got worse
        elif now - alert.notified_at >= REMIND_EVERY:
            reminders.append(alert)
    for key, alert in open_alerts.items():
        if key in found or key.startswith(tuple(unavailable)):
            continue
        alert.resolved_at = now
        alert.save(update_fields=['resolved_at'])
        if alert.notified_at:  # only tell people about alerts they heard of
            resolved.append(alert)

    emailed = False
    if send and (new or reminders or resolved):
        emailed = _notify(new, reminders, resolved)
        if emailed:
            Alert.objects.filter(pk__in=[a.pk for a in new + reminders]).update(notified_at=now)

    result = {'open': len(found), 'new': len(new), 'reminded': len(reminders),
              'resolved': len(resolved), 'skipped_checks': skipped, 'emailed': emailed}
    MaintenanceRun.objects.update_or_create(name=ALERTS_TASK, defaults={'finished_at': timezone.now(), 'result': result})
    return result


def start_if_due():
    if claim(ALERTS_TASK, CHECK_INTERVAL - timedelta(seconds=30)):
        run_in_background(run_alert_check)
        return True
    return False


# --- Dashboard ------------------------------------------------------------------------

def _serialize(alert):
    return {
        'id': alert.id, 'key': alert.key, 'severity': alert.severity, 'title': alert.title,
        'message': alert.message, 'started_at': alert.started_at, 'last_seen_at': alert.last_seen_at,
        'notified_at': alert.notified_at, 'resolved_at': alert.resolved_at,
    }


def alert_rules():
    """What triggers an alert, and whether each check has the data it needs."""
    from .dashboard_analytics import EMAIL_DEFAULT_LIMITS, _email_limit, _email_provider

    env = lambda name: os.environ.get(name, '').strip()  # noqa: E731
    railway = bool(env('RAILWAY_PROJECT_TOKEN') or env('RAILWAY_API_TOKEN'))
    defaults = EMAIL_DEFAULT_LIMITS.get(_email_provider(), (None, None))
    quota = bool(_email_limit('EMAIL_DAILY_LIMIT', defaults[0]) or _email_limit('EMAIL_MONTHLY_LIMIT', defaults[1]))
    db_limit = env('DATABASE_SIZE_LIMIT_MB')
    return [
        {'label': 'Memory', 'rule': f'A Railway service above {MEMORY_PERCENT}% of its memory limit',
         'active': railway, 'needs': None if railway else 'Railway token'},
        {'label': 'Disk', 'rule': f'A Railway volume above {DISK_PERCENT}% full'
                                  + (f', or the database above {DISK_PERCENT}% of {db_limit} MB' if db_limit else ''),
         'active': railway or bool(db_limit), 'needs': None if railway else 'Railway token'},
        {'label': 'Deployments', 'rule': 'A Railway deployment failed or crashed',
         'active': railway, 'needs': None if railway else 'Railway token'},
        {'label': 'Railway bill', 'rule': f'Projected bill above {BILL_PERCENT}% of the hard limit',
         'active': bool(env('RAILWAY_API_TOKEN')), 'needs': None if env('RAILWAY_API_TOKEN') else 'workspace token'},
        {'label': 'Domain', 'rule': f'Expires within {DOMAIN_DAYS} days', 'active': True, 'needs': None},
        {'label': 'SSL certificates', 'rule': f'Expire within {CERTIFICATE_DAYS} days', 'active': True, 'needs': None},
        {'label': 'Email quota', 'rule': f'Above {EMAIL_QUOTA_PERCENT}% of the daily or monthly limit',
         'active': quota, 'needs': None if quota else 'a limit (your provider has none)'},
        {'label': 'Email failures', 'rule': f'{EMAIL_FAILURES_24H}+ failed in 24 h', 'active': True, 'needs': None},
        {'label': 'Error spike', 'rule': f'Errors today at least {ERROR_SPIKE_FACTOR}x the daily average (min {ERROR_SPIKE_MIN})',
         'active': bool(env('SENTRY_AUTH_TOKEN')), 'needs': None if env('SENTRY_AUTH_TOKEN') else 'Sentry token'},
        {'label': 'Failed sign-ins', 'rule': f'{FAILED_LOGINS_HOUR}+ in an hour, or {FAILED_LOGINS_IP_HOUR}+ from one IP',
         'active': True, 'needs': None},
        {'label': 'Backups', 'rule': 'No good backup for 26 hours, or backups not set up',
         'active': True, 'needs': None},
    ]


def alert_status():
    from .models import Alert, MaintenanceRun

    run = MaintenanceRun.objects.filter(name=ALERTS_TASK).first()
    open_alerts = sorted(Alert.objects.filter(resolved_at__isnull=True),
                         key=lambda a: (a.severity != 'critical', a.started_at))
    return {
        'open': [_serialize(a) for a in open_alerts],
        'recent': [_serialize(a) for a in Alert.objects.filter(resolved_at__isnull=False).order_by('-resolved_at')[:5]],
        'recipients': recipients(),
        'recipients_from': 'ALERT_EMAILS' if os.environ.get('ALERT_EMAILS', '').strip() else 'admins',
        'last_check_at': run.finished_at if run else None,
        'last_result': (run.result or None) if run else None,
        'check_every_minutes': int(CHECK_INTERVAL.total_seconds() // 60),
        'rules': alert_rules(),
    }
