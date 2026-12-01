"""Activity and security logs for the dashboard: who uses PadelUp (and with
which app version), failed sign-ins and sent e-mails.

Each of these tables has a retention rule in retention.py, so they never
grow beyond about 5 months of history.

The mobile app sends X-App-Version and X-App-Platform with every request from
version 1.0.7. Older versions send neither and show up as "version unknown".
"""
import ipaddress
import logging
import threading
import time

from django.db import IntegrityError, transaction
from django.utils import timezone

logger = logging.getLogger(__name__)

# Per process, a user's last-seen time is written at most this often.
SEEN_WRITE_INTERVAL = 5 * 60  # seconds
APP_PLATFORMS = {'ios', 'android'}

_recent = {}  # user id -> (monotonic time of last write, local date, client info)
_recent_lock = threading.Lock()
_RECENT_MAX = 20000


def client_ip(request):
    """The visitor's IP address, or None.

    Railway's edge sets X-Real-IP to the connecting address and replaces any
    copy the client sent, so it can't be forged from outside.
    """
    meta = request.META
    for value in (meta.get('HTTP_X_REAL_IP'), meta.get('REMOTE_ADDR')):
        try:
            return str(ipaddress.ip_address((value or '').strip()))
        except ValueError:
            continue
    return None


def client_info(request):
    """(source, app platform, app version) for a request.

    source is 'ios' or 'android' for an app that says so, 'web' for a browser
    (browsers send Origin on calls to another domain, the app doesn't) and
    'app' for an app too old to send its version.
    """
    meta = request.META
    platform = (meta.get('HTTP_X_APP_PLATFORM') or '').strip().lower()
    if platform in APP_PLATFORMS:
        return platform, platform, (meta.get('HTTP_X_APP_VERSION') or '').strip()[:20]
    if meta.get('HTTP_ORIGIN'):
        return 'web', '', ''
    return 'app', '', ''


def record_activity(user_id, source, platform='', version=''):
    """Note that a user is active. Cheap to call on every request: writes at
    most once per SEEN_WRITE_INTERVAL per user and process, unless the day or
    the app version changes. Returns True when it wrote."""
    from .models import DailyActiveUser, UserActivity

    now = timezone.now()
    today = timezone.localdate(now)
    client = (source, platform, version)
    with _recent_lock:
        previous = _recent.get(user_id)
        if (previous and previous[1] == today and previous[2] == client
                and time.monotonic() - previous[0] < SEEN_WRITE_INTERVAL):
            return False
        if len(_recent) >= _RECENT_MAX:
            _recent.clear()
        _recent[user_id] = (time.monotonic(), today, client)

    fields = {'last_seen_at': now}
    if source == 'web':
        fields['web_seen_at'] = now
    else:
        fields['app_seen_at'] = now
        # A request without version headers (a script, an image download...)
        # must not erase the version the app reported.
        if platform:
            fields.update(app_platform=platform, app_version=version)

    if not UserActivity.objects.filter(user_id=user_id).update(**fields):
        try:
            with transaction.atomic():
                UserActivity.objects.create(user_id=user_id, **fields)
        except IntegrityError:  # another worker created it first
            UserActivity.objects.filter(user_id=user_id).update(**fields)

    DailyActiveUser.objects.bulk_create(
        [DailyActiveUser(day=today, user_id=user_id, source=source)], ignore_conflicts=True,
    )
    return True


def record_failed_login(request, method, reason, user=None):
    """Log a failed sign-in or code attempt. Never raises."""
    from .models import FailedLogin

    try:
        FailedLogin.objects.create(
            method=method, reason=reason, user=user if getattr(user, 'pk', None) else None,
            ip_address=client_ip(request),
        )
    except Exception:
        logger.exception('Could not record a failed login')


def record_email(kind, success, user=None, error=''):
    """Log an e-mail send attempt. Never raises."""
    from .models import EmailLog

    try:
        EmailLog.objects.create(
            kind=kind[:40], success=success, user=user if getattr(user, 'pk', None) else None,
            error=str(error)[:300],
        )
    except Exception:
        logger.exception('Could not record a sent e-mail')


class ActivityMiddleware:
    """Records when signed-in users use the app or the dashboard.

    Runs after the view: Django REST framework authenticates the token inside
    the view and then sets request.user on the underlying request.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        user = getattr(request, 'user', None)
        if user is not None and user.is_authenticated:
            try:
                record_activity(user.pk, *client_info(request))
            except Exception:
                logger.exception('Could not record user activity')
        return response
