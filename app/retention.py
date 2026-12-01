"""Data retention: delete logs and short-lived records once nobody needs them.

Every table that only grows (logs, one-time codes, notifications...) gets a
rule here, so the database never fills up with history. New log tables
(failed logins, sent emails, ...) must add a rule, normally with
LOG_RETENTION_DAYS.

The cleanup runs by itself about once a day (see maybe_run_cleanup, called by
MaintenanceMiddleware), and can be run by hand:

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


# --- Automatic daily run ------------------------------------------------------

_next_check = 0.0  # time.monotonic() deadline, per process
_check_lock = threading.Lock()


def _claim_daily_run():
    """Atomically mark the cleanup as started if it has not run for a day.
    Only one process/worker wins, even with several gunicorn workers."""
    from .models import MaintenanceRun

    now = timezone.now()
    MaintenanceRun.objects.get_or_create(name=CLEANUP_TASK)
    claimed = (
        MaintenanceRun.objects
        .filter(name=CLEANUP_TASK)
        .filter(Q(started_at__isnull=True) | Q(started_at__lt=now - CLEANUP_INTERVAL))
        .update(started_at=now)
    )
    return claimed == 1


def maybe_run_cleanup():
    """Start the cleanup in the background when it is due. Cheap enough to call
    on every request: each process asks the database at most once an hour."""
    global _next_check
    if not getattr(settings, 'DATA_CLEANUP_AUTO', True) or time.monotonic() < _next_check:
        return
    with _check_lock:
        if time.monotonic() < _next_check:
            return
        _next_check = time.monotonic() + 3600

    try:
        if _claim_daily_run():
            run_in_background(run_cleanup)
    except Exception:
        logger.exception('Could not schedule the data cleanup')


class MaintenanceMiddleware:
    """Triggers the daily data cleanup; adds no work to normal requests."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        maybe_run_cleanup()
        return self.get_response(request)
