"""Data retention: delete logs and short-lived records once nobody needs them.

Every table that only grows (logs, one-time codes, notifications...) gets a
rule here, so the database never fills up with history. New log tables
(failed logins, sent emails, ...) must add a rule, normally with
LOG_RETENTION_DAYS.

The cleanup runs by itself about once a day (see maybe_run_periodic_tasks,
called by MaintenanceMiddleware, which also starts backups and alert checks),
and can be run by hand:

    python manage.py cleanup_old_data [--dry-run]
"""
import logging
import threading
import time
from dataclasses import dataclass
from datetime import timedelta

from django.apps import apps
from django.conf import settings
from django.db.models import Q
from django.utils import timezone

from .background import run_in_background

logger = logging.getLogger(__name__)

# ~5 months: how long logs and history are kept.
LOG_RETENTION_DAYS = 150

CLEANUP_TASK = 'data_cleanup'
CLEANUP_INTERVAL = timedelta(hours=24)
BATCH_SIZE = 1000


@dataclass(frozen=True)
class RetentionRule:
    key: str
    model: str  # "app_label.ModelName"
    date_field: str  # rows older than `days` on this field are deleted
    days: int
    label: str


RULES = [
    RetentionRule('notifications', 'app.Notification', 'created_at', 90,
                  'In-app notifications'),
    RetentionRule('email_verification_codes', 'app.EmailVerificationCode', 'created_at', 7,
                  'Email verification codes (valid 24 h)'),
    RetentionRule('password_reset_codes', 'app.PasswordResetCode', 'created_at', 7,
                  'Password reset codes (valid 15 min)'),
    RetentionRule('password_change_attempts', 'app.PasswordChangeAttempt', 'created_at', LOG_RETENTION_DAYS,
                  'Password change attempts'),
    # The app re-registers its push token on every launch, so a token untouched
    # for 5 months belongs to a device that no longer opens the app.
    RetentionRule('stale_device_tokens', 'app.DeviceToken', 'updated_at', LOG_RETENTION_DAYS,
                  'Push tokens of devices inactive for 5 months'),
    RetentionRule('expired_sessions', 'sessions.Session', 'expire_date', 0,
                  'Expired login sessions'),
    # Activity and security logs (activity.py).
    RetentionRule('failed_logins', 'app.FailedLogin', 'created_at', LOG_RETENTION_DAYS,
                  'Failed sign-ins and wrong codes'),
    RetentionRule('email_log', 'app.EmailLog', 'created_at', LOG_RETENTION_DAYS,
                  'Sent e-mails log'),
    RetentionRule('daily_active_users', 'app.DailyActiveUser', 'day', LOG_RETENTION_DAYS,
                  'Daily active users'),
    # Open alerts have no resolved_at, so they are never deleted.
    RetentionRule('resolved_alerts', 'app.Alert', 'resolved_at', LOG_RETENTION_DAYS,
                  'Resolved alerts'),
]


def purge(rule, now=None, dry_run=False):
    """Delete (or, with dry_run, count) the rows a rule makes obsolete."""
    now = now or timezone.now()
    model = apps.get_model(rule.model)
    expired = model.objects.filter(**{f'{rule.date_field}__lt': now - timedelta(days=rule.days)})
    if dry_run:
        return expired.count()

    # Small batches keep each DELETE (and its locks) short.
    deleted = 0
    while True:
        ids = list(expired.values_list('pk', flat=True)[:BATCH_SIZE])
        if not ids:
            return deleted
        model.objects.filter(pk__in=ids).delete()
        deleted += len(ids)


def run_cleanup(dry_run=False):
    """Apply every rule. Returns {rule key: rows deleted (or to delete)}."""
    from .models import MaintenanceRun

    started = timezone.now()
    if not dry_run:
        MaintenanceRun.objects.update_or_create(name=CLEANUP_TASK, defaults={'started_at': started})

    results, errors = {}, []
    for rule in RULES:
        try:
            results[rule.key] = purge(rule, now=started, dry_run=dry_run)
        except Exception as exc:  # one broken rule must not block the others
            logger.exception('Retention rule %s failed', rule.key)
            errors.append(f'{rule.key}: {exc}')

    if not dry_run:
        MaintenanceRun.objects.filter(name=CLEANUP_TASK).update(
            finished_at=timezone.now(), result=results, error='\n'.join(errors),
        )
        logger.info('Data cleanup done: %s', results)
    return results


# --- Periodic tasks: cleanup, backups, alert checks -------------------------------
#
# There is no scheduler process: MaintenanceMiddleware starts each task in the
# background when it is due. Every process asks the database at most once per
# task interval, and an atomic claim on MaintenanceRun makes sure only one
# process/worker runs a task, even with several gunicorn workers.

_next_check = {}  # task name -> time.monotonic() deadline, per process
_check_lock = threading.Lock()


def claim(task, every=None, retry_after=None, since=None):
    """Atomically mark `task` as started if it hasn't started for `every`
    (or, with `since`, not since that moment, e.g. 02:00 today).

    With retry_after, a run that didn't finish successfully (finished_at older
    than started_at, or never set) is retried after that delay instead.
    Returns True for the one caller that should run it."""
    from django.db.models import F
    from .models import MaintenanceRun

    now = timezone.now()
    MaintenanceRun.objects.get_or_create(name=task)
    due = Q(started_at__isnull=True) | Q(started_at__lt=since if since is not None else now - every)
    if retry_after is not None:
        unfinished = Q(finished_at__isnull=True) | Q(finished_at__lt=F('started_at'))
        due |= unfinished & Q(started_at__lt=now - retry_after)
    return MaintenanceRun.objects.filter(name=task).filter(due).update(started_at=now) == 1


def _claim_daily_run():
    return claim(CLEANUP_TASK, CLEANUP_INTERVAL)


def _due_here(task, seconds):
    """Per-process throttle: True at most once every `seconds` for a task."""
    now = time.monotonic()
    with _check_lock:
        if now < _next_check.get(task, 0):
            return False
        _next_check[task] = now + seconds
        return True


def maybe_run_periodic_tasks():
    """Start whatever is due in the background. Cheap enough for every request."""
    if not getattr(settings, 'DATA_CLEANUP_AUTO', True):
        return
    from . import alerts, backups  # they import this module

    for task, check_every, start in (
        (CLEANUP_TASK, 3600, lambda: _claim_daily_run() and run_in_background(run_cleanup)),
        # Every 10 min, so the nightly backup starts soon after 02:00.
        (backups.BACKUP_TASK, 600, backups.start_if_due),
        (alerts.ALERTS_TASK, alerts.CHECK_INTERVAL.total_seconds(), alerts.start_if_due),
    ):
        if not _due_here(task, check_every):
            continue
        try:
            start()
        except Exception:
            logger.exception('Could not schedule %s', task)


maybe_run_cleanup = maybe_run_periodic_tasks  # former name


class MaintenanceMiddleware:
    """Starts the periodic tasks when due; adds no work to normal requests."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        maybe_run_periodic_tasks()
        return self.get_response(request)
