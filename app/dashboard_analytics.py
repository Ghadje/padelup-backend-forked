"""Dashboard home: business analytics and system health.

GET /api/admin/dashboard/analytics/  admins (everything) and managers (their clubs)
GET /api/admin/dashboard/system/     admins only
GET /api/admin/dashboard/activity/   admins only: active users, app versions,
                                     failed sign-ins, staff accounts, e-mails

Results are cached a few minutes; add ?refresh=1 to recompute.
"""
import logging
import os
import platform
import shutil
import socket
import ssl
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone as dt_timezone

import django
import requests
from django.apps import apps
from django.conf import settings
from django.contrib.auth.models import User
from django.core.cache import cache
from django.db import connection
from django.db.models import Count, Max, Min, Q, Sum
from django.db.models.functions import ExtractHour, ExtractIsoWeekDay, TruncDate, TruncMonth, TruncWeek
from django.utils import timezone
from rest_framework import status
from rest_framework.authentication import SessionAuthentication, TokenAuthentication
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import (
    AppVersion, Booking, DailyActiveUser, DeviceToken, EmailLog, FailedLogin, MaintenanceRun, Match, Profile,
    UserActivity,
)
from .retention import CLEANUP_INTERVAL, CLEANUP_TASK, RULES

logger = logging.getLogger(__name__)

WEEKS = 12  # trend charts cover the last 12 weeks
REVENUE_MONTHS = 6
ANALYTICS_CACHE_SECONDS = 5 * 60
STORAGE_CACHE_SECONDS = 10 * 60
EXTERNAL_CACHE_SECONDS = 30 * 60

MONITORED_HOSTS = [h.strip() for h in os.environ.get(
    'MONITORED_HOSTS', 'www.padel-up.io,api.padel-up.io').split(',') if h.strip()]
MONITORED_DOMAIN = os.environ.get('MONITORED_DOMAIN', 'padel-up.io')
# IANA's RDAP directory doesn't list .io; this is the .io registry's server.
DOMAIN_RDAP_URL = os.environ.get(
    'DOMAIN_RDAP_URL', 'https://rdap.identitydigital.services/rdap/domain/{domain}')

PROCESS_STARTED_AT = timezone.now()


def dashboard_role(user):
    """'admin', 'manager' or None (no access)."""
    from .views import is_admin_user  # views imports half the app; import lazily

    if is_admin_user(user):
        return 'admin'
    profile = getattr(user, 'profile', None)
    if profile is not None and profile.role == 'manager':
        return 'manager'
    return None


def _cached(key, seconds, compute, refresh):
    if not refresh:
        hit = cache.get(key)
        if hit is not None:
            return hit
    value = compute()
    cache.set(key, value, seconds)
    return value


# --- Business analytics -------------------------------------------------------

def _week_starts(now):
    local = timezone.localtime(now)
    monday = (local - timedelta(days=local.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    return [monday - timedelta(weeks=i) for i in range(WEEKS - 1, -1, -1)]


def _week_key(value):
    return timezone.localtime(value).date().isoformat() if isinstance(value, datetime) else value.isoformat()


def _weekly_counts(queryset, field, weeks, split=None):
    """[{week, total, <split value>: n...}] for every week, zeros included."""
    group = ['week'] + ([split] if split else [])
    rows = (
        queryset.filter(**{f'{field}__gte': weeks[0]})
        .annotate(week=TruncWeek(field))
        .values(*group)
        .annotate(n=Count('id'))
        .order_by()
    )
    series = {_week_key(w): {'week': _week_key(w), 'total': 0} for w in weeks}
    for row in rows:
        point = series.get(_week_key(row['week']))
        if point is None:
            continue
        point['total'] += row['n']
        if split:
            point[row[split]] = point.get(row[split], 0) + row['n']
    return list(series.values())


def _counts_by(queryset, field):
    return {key: n for key, n in queryset.values_list(field).annotate(n=Count('id')).order_by()}


def _display_name(first, last, username):
    name = f'{first or ""} {last or ""}'.strip()
    return name or username


def compute_business_analytics(user, role):
    now = timezone.now()
    weeks = _week_starts(now)
    window_start = weeks[0]

    matches = Match.objects.all()
    bookings = Booking.objects.all()
    if role == 'manager':
        matches = matches.filter(club__manager=user)
        bookings = bookings.filter(court__club__manager=user)

    # Matches
    recent = matches.filter(created_at__gte=window_start)
    recent_total = recent.count()
    recent_cancelled = recent.filter(status='cancelled').count()
    filled = recent.exclude(status='cancelled').annotate(
        confirmed=Count('participants', filter=Q(participants__status='confirmed'))
    ).values_list('confirmed', 'max_players')
    seats = sum(max_players for _, max_players in filled)
    taken = sum(min(confirmed, max_players) for confirmed, max_players in filled)

    heatmap = (
        matches.exclude(status='cancelled')
        .annotate(day=ExtractIsoWeekDay('date_time'), hour=ExtractHour('date_time'))
        .values('day', 'hour')
        .annotate(n=Count('id'))
        .order_by()
    )

    top_clubs = (
        matches.values('club_id', 'club__name')
        .annotate(matches=Count('id'))
        .order_by('-matches')[:5]
    )
    top_organizers = (
        matches.values('organizer_id', 'organizer__username', 'organizer__first_name', 'organizer__last_name')
        .annotate(matches=Count('id'))
        .order_by('-matches')[:5]
    )

    # Bookings
    local_today = timezone.localdate()
    first_month = local_today.replace(day=1)
    for _ in range(REVENUE_MONTHS - 1):
        first_month = (first_month - timedelta(days=1)).replace(day=1)
    month_keys = []
    cursor = first_month
    while cursor <= local_today:
        month_keys.append(cursor.strftime('%Y-%m'))
        cursor = (cursor.replace(day=28) + timedelta(days=4)).replace(day=1)
    revenue_rows = (
        bookings.exclude(status='cancelled')
        .filter(date__gte=first_month)
        .annotate(month=TruncMonth('date'))
        .values('month', 'currency')
        .annotate(total=Sum('total_amount'), n=Count('id'))
        .order_by()
    )
    currencies = sorted({row['currency'] for row in revenue_rows}) or ['EUR']
    revenue = {key: {'month': key, 'bookings': 0, **{c: 0.0 for c in currencies}} for key in month_keys}
    for row in revenue_rows:
        point = revenue.get(row['month'].strftime('%Y-%m'))
        if point is not None:
            point[row['currency']] += float(row['total'] or 0)
            point['bookings'] += row['n']

    bookings_by_club = (
        bookings.values('court__club_id', 'court__club__name')
        .annotate(bookings=Count('id'))
        .order_by('-bookings')[:5]
    )

    data = {
        'role': role,
        'generated_at': now,
        'window': {'weeks': WEEKS, 'start': window_start},
        'matches': {
            'total': matches.count(),
            'by_status': _counts_by(matches, 'status'),
            'by_type': _counts_by(matches, 'match_type'),
            'public': matches.filter(is_public=True).count(),
            'private': matches.filter(is_public=False).count(),
            'created_per_week': _weekly_counts(matches, 'created_at', weeks, split='status'),
            'recent_total': recent_total,
            'cancellation_rate': (recent_cancelled / recent_total) if recent_total else None,
            'fill_rate': (taken / seats) if seats else None,
            'heatmap': [{'day': r['day'], 'hour': r['hour'], 'count': r['n']} for r in heatmap],
            'top_clubs': [
                {'id': r['club_id'], 'name': r['club__name'], 'matches': r['matches']} for r in top_clubs
            ],
            'top_organizers': [
                {
                    'id': r['organizer_id'],
                    'username': r['organizer__username'],
                    'name': _display_name(r['organizer__first_name'], r['organizer__last_name'], r['organizer__username']),
                    'matches': r['matches'],
                }
                for r in top_organizers
            ],
        },
        'bookings': {
            'total': bookings.count(),
            'by_status': _counts_by(bookings, 'status'),
            'currencies': currencies,
            'revenue_per_month': list(revenue.values()),
            'by_club': [
                {'id': r['court__club_id'], 'name': r['court__club__name'], 'bookings': r['bookings']}
                for r in bookings_by_club
            ],
        },
        'users': None,
        'platforms': None,
    }

    if role == 'admin':
        users = User.objects.all()
        total_users = users.count()
        data['users'] = {
            'total': total_users,
            'new_last_30_days': users.filter(date_joined__gte=now - timedelta(days=30)).count(),
            'verified': Profile.objects.filter(is_verified=True).count(),
            'by_role': _counts_by(Profile.objects.all(), 'role'),
            'signups_per_week': _weekly_counts(users, 'date_joined', weeks),
        }
        active_since = now - timedelta(days=30)
        platform_rows = (
            DeviceToken.objects.values('device_type')
            .annotate(
                users=Count('user', distinct=True),
                active_30d=Count('user', distinct=True, filter=Q(updated_at__gte=active_since)),
            )
            .order_by()
        )
        data['platforms'] = {
            'users_with_app': DeviceToken.objects.values('user').distinct().count(),
            'active_30d': DeviceToken.objects.filter(updated_at__gte=active_since).values('user').distinct().count(),
            'by_platform': [
                {'platform': r['device_type'], 'users': r['users'], 'active_30d': r['active_30d']}
                for r in platform_rows
            ],
        }

    return data


# --- System health ------------------------------------------------------------

def _database_info():
    info = {'engine': connection.vendor, 'size_bytes': None, 'tables': []}
    try:
        with connection.cursor() as cursor:
            if connection.vendor == 'postgresql':
                cursor.execute('SELECT pg_database_size(current_database())')
                info['size_bytes'] = cursor.fetchone()[0]
                cursor.execute(
                    'SELECT relname, pg_total_relation_size(relid), n_live_tup '
                    'FROM pg_stat_user_tables ORDER BY pg_total_relation_size(relid) DESC LIMIT 8'
                )
                info['tables'] = [
                    {'name': name, 'size_bytes': size, 'rows': rows} for name, size, rows in cursor.fetchall()
                ]
            elif connection.vendor == 'sqlite':
                path = str(settings.DATABASES['default']['NAME'])
                if os.path.exists(path):
                    info['size_bytes'] = os.path.getsize(path)
    except Exception as exc:
        logger.exception('Could not read the database size')
        info['error'] = str(exc)
    return info


def _media_info():
    root = str(settings.MEDIA_ROOT)
    total = files = 0
    folders = {}
    if os.path.isdir(root):
        for dirpath, _, filenames in os.walk(root):
            top = os.path.relpath(dirpath, root).split(os.sep)[0]
            top = '(root)' if top == '.' else top
            for filename in filenames:
                try:
                    size = os.path.getsize(os.path.join(dirpath, filename))
                except OSError:
                    continue
                total += size
                files += 1
                folders[top] = folders.get(top, 0) + size

    disk = None
    try:
        usage = shutil.disk_usage(root if os.path.isdir(root) else settings.BASE_DIR)
        disk = {'total_bytes': usage.total, 'used_bytes': usage.used, 'free_bytes': usage.free}
    except OSError:
        pass

    # Railway sets these; without a volume the container disk is wiped on every deploy.
    on_railway = any(os.environ.get(k) for k in ('RAILWAY_ENVIRONMENT', 'RAILWAY_ENVIRONMENT_NAME', 'RAILWAY_PROJECT_ID'))
    volume = os.environ.get('RAILWAY_VOLUME_MOUNT_PATH')
    if volume:
        persistent = os.path.realpath(root).startswith(os.path.realpath(volume))
    else:
        persistent = False if on_railway else None

    return {
        'size_bytes': total,
        'files': files,
        'folders': [{'name': k, 'size_bytes': v} for k, v in sorted(folders.items(), key=lambda kv: -kv[1])],
        'disk': disk,
        'on_railway': on_railway,
        'volume_mount_path': volume,
        'persistent': persistent,
    }


def _certificate(host):
    try:
        context = ssl.create_default_context()
        with socket.create_connection((host, 443), timeout=5) as sock:
            with context.wrap_socket(sock, server_hostname=host) as tls:
                cert = tls.getpeercert()
        expires = datetime.fromtimestamp(ssl.cert_time_to_seconds(cert['notAfter']), tz=dt_timezone.utc)
        issuer = dict(item[0] for item in cert.get('issuer', ())).get('organizationName')
        return {
            'host': host,
            'expires_at': expires,
            'days_left': (expires - timezone.now()).days,
            'issuer': issuer,
            'error': None,
        }
    except Exception as exc:
        return {'host': host, 'expires_at': None, 'days_left': None, 'issuer': None, 'error': str(exc)}


def _domain():
    result = {'domain': MONITORED_DOMAIN, 'expires_at': None, 'days_left': None, 'registrar': None, 'error': None}
    try:
        response = requests.get(
            DOMAIN_RDAP_URL.format(domain=MONITORED_DOMAIN),
            headers={'Accept': 'application/rdap+json'},
            timeout=8,
        )
        response.raise_for_status()
        payload = response.json()
        events = {e.get('eventAction'): e.get('eventDate') for e in payload.get('events', [])}
        if events.get('expiration'):
            expires = datetime.fromisoformat(events['expiration'].replace('Z', '+00:00'))
            result['expires_at'] = expires
            result['days_left'] = (expires - timezone.now()).days
        for entity in payload.get('entities', []):
            if 'registrar' in entity.get('roles', []):
                for field in (entity.get('vcardArray') or [None, []])[1]:
                    if field and field[0] == 'fn':
                        result['registrar'] = field[3]
    except Exception as exc:
        result['error'] = str(exc)
    return result


def _external_checks():
    with ThreadPoolExecutor(max_workers=len(MONITORED_HOSTS) + 1) as pool:
        certificates = list(pool.map(_certificate, MONITORED_HOSTS))
        domain = pool.submit(_domain).result()
    return {'certificates': certificates, 'domain': domain}


def _maintenance_info():
    run = MaintenanceRun.objects.filter(name=CLEANUP_TASK).first()
    last_result = (run.result if run else None) or {}
    rules = []
    for rule in RULES:
        try:
            rows = apps.get_model(rule.model).objects.count()
        except Exception:
            rows = None
        rules.append({
            'key': rule.key,
            'label': rule.label,
            'days': rule.days,
            'rows': rows,
            'deleted_last_run': last_result.get(rule.key),
        })
    last_started = run.started_at if run else None
    return {
        'last_started_at': last_started,
        'last_finished_at': run.finished_at if run else None,
        'last_error': (run.error or None) if run else None,
        'next_run_after': (last_started + CLEANUP_INTERVAL) if last_started else None,
        'rules': rules,
    }


def compute_system_health(refresh=False):
    external = _cached('dashboard:system:external', EXTERNAL_CACHE_SECONDS, _external_checks, refresh)
    return {
        'generated_at': timezone.now(),
        'database': _cached('dashboard:system:database', STORAGE_CACHE_SECONDS, _database_info, refresh),
        'media': _cached('dashboard:system:media', STORAGE_CACHE_SECONDS, _media_info, refresh),
        'certificates': external['certificates'],
        'domain': external['domain'],
        'maintenance': _maintenance_info(),
        'server': {
            'environment': os.environ.get('RAILWAY_ENVIRONMENT_NAME') or ('debug' if settings.DEBUG else 'production'),
            'python': platform.python_version(),
            'django': django.get_version(),
            'time_zone': settings.TIME_ZONE,
            'server_time': timezone.now(),
            'process_started_at': PROCESS_STARTED_AT,
        },
    }


# --- Users, security and e-mails (logs written by activity.py) -------------------

ACTIVITY_DAYS = 30  # daily charts cover the last 30 days
ACTIVITY_CACHE_SECONDS = 2 * 60
STAFF_IDLE_DAYS = 90  # admin accounts unused this long should be disabled
EMAIL_PROVIDERS = [  # substring of EMAIL_HOST -> name shown on the dashboard
    ('resend', 'Resend'), ('ovh', 'OVHcloud'), ('gmail', 'Gmail'), ('google', 'Gmail'),
    ('brevo', 'Brevo'), ('sendinblue', 'Brevo'), ('sendgrid', 'SendGrid'), ('mailgun', 'Mailgun'),
]
# Default quotas when EMAIL_DAILY_LIMIT / EMAIL_MONTHLY_LIMIT aren't set.
# Only Resend's free plan has fixed ones (100 a day, 3,000 a month); OVHcloud
# caps per hour instead, which these charts can't show.
EMAIL_DEFAULT_LIMITS = {'Resend': (100, 3000)}


def _email_provider():
    host = (settings.EMAIL_HOST or '').lower()
    return next((name for needle, name in EMAIL_PROVIDERS if needle in host), host or None)


def _email_limit(variable, default):
    """EMAIL_DAILY_LIMIT / EMAIL_MONTHLY_LIMIT, else the provider's default; 0 or unset hides it."""
    try:
        value = int(os.environ.get(variable, '').strip() or default or 0)
    except ValueError:
        value = default or 0
    return value or None


def _version_key(version):
    parts = [int(p) if p.isdigit() else 0 for p in version.split('+')[0].strip().split('.')[:3]]
    return tuple(parts + [0] * (3 - len(parts)))


def _local_midnight(day):
    return timezone.make_aware(datetime.combine(day, datetime.min.time()))


def _per_day(rows, days, split):
    """[{day, total, <split value>: n...}] for every day, zeros included."""
    series = {d: {'day': d.isoformat(), 'total': 0} for d in days}
    for row in rows:
        point = series.get(row['day'])
        if point is None:
            continue
        key = split(row)
        point[key] = point.get(key, 0) + row['n']
        point['total'] += row['n']
    return list(series.values())


def _active_users(now, today, days):
    rows = (
        DailyActiveUser.objects.filter(day__gte=days[0])
        .values('day', 'source').annotate(n=Count('id')).order_by()
    )
    return {
        'tracking_since': DailyActiveUser.objects.aggregate(first=Min('day'))['first'],
        'today': DailyActiveUser.objects.filter(day=today).count(),
        'last_7_days': UserActivity.objects.filter(last_seen_at__gte=now - timedelta(days=7)).count(),
        'last_30_days': UserActivity.objects.filter(last_seen_at__gte=now - timedelta(days=30)).count(),
        'per_day': _per_day(rows, days, lambda r: r['source']),
    }


def _app_versions(now):
    configs = {c.platform: c for c in AppVersion.objects.filter(is_active=True)}
    rows = (
        UserActivity.objects.filter(app_seen_at__gte=now - timedelta(days=30))
        .values('app_platform', 'app_version').annotate(users=Count('user')).order_by()
    )
    versions = []
    for row in rows:
        version = row['app_version'] or None
        config = (configs.get(row['app_platform']) or configs.get('all')) if version else None
        versions.append({
            'platform': row['app_platform'] or None,
            'version': version,
            'users': row['users'],
            'below_minimum': bool(config and _version_key(version) < _version_key(config.min_version)),
            'is_latest': bool(config and _version_key(version) >= _version_key(config.latest_version)),
        })
    # Most used first; "version unknown" (apps before 1.0.7) last.
    versions.sort(key=lambda v: (v['version'] is None, -v['users']))
    return {
        'users_30d': sum(v['users'] for v in versions),
        'versions': versions,
        'requirements': [
            {'platform': c.platform, 'min_version': c.min_version, 'latest_version': c.latest_version,
             'force_update': c.force_update}
            for c in configs.values()
        ],
    }


def _security(now, days):
    failed = FailedLogin.objects.all()
    week_ago = now - timedelta(days=7)
    recent = failed.filter(created_at__gte=week_ago)
    per_day = (
        failed.filter(created_at__gte=_local_midnight(days[0]))
        .annotate(day=TruncDate('created_at')).values('day', 'method').annotate(n=Count('id')).order_by()
    )
    top_ips = (
        recent.filter(ip_address__isnull=False).values('ip_address')
        .annotate(attempts=Count('id'), accounts=Count('user', distinct=True), last_at=Max('created_at'))
        .order_by('-attempts')[:5]
    )
    targeted = (
        recent.filter(user__isnull=False).values('user_id', 'user__username')
        .annotate(attempts=Count('id'), ips=Count('ip_address', distinct=True), last_at=Max('created_at'))
        .order_by('-attempts')[:5]
    )

    staff_users = list(
        User.objects.filter(Q(is_superuser=True) | Q(is_staff=True) | Q(profile__role__in=['admin', 'manager']))
        .select_related('profile').order_by('username')
    )
    seen = dict(UserActivity.objects.filter(user__in=staff_users).values_list('user_id', 'last_seen_at'))
    staff = []
    for u in staff_users:
        profile_role = getattr(getattr(u, 'profile', None), 'role', None)
        role = 'superuser' if u.is_superuser else 'admin' if (u.is_staff or profile_role == 'admin') else 'manager'
        last_seen = max(filter(None, [seen.get(u.id), u.last_login]), default=None)
        staff.append({
            'id': u.id,
            'username': u.username,
            'name': _display_name(u.first_name, u.last_name, u.username),
            'role': role,
            'is_active': u.is_active,
            'last_seen_at': last_seen,
        })

    inactive = User.objects.filter(is_active=False)
    # Never confirmed: inactive, and never signed in or got a token.
    never_confirmed = inactive.filter(last_login__isnull=True, auth_token__isnull=True, activity__isnull=True)
    return {
        'tracking_since': failed.aggregate(first=Min('created_at'))['first'],
        'failed_24h': failed.filter(created_at__gte=now - timedelta(hours=24)).count(),
        'failed_7d': recent.count(),
        'per_day': _per_day(per_day, days, lambda r: r['method']),
        'by_reason_7d': _counts_by(recent, 'reason'),
        'top_ips': [
            {'ip': r['ip_address'], 'attempts': r['attempts'], 'accounts': r['accounts'], 'last_at': r['last_at']}
            for r in top_ips
        ],
        'targeted_accounts': [
            {'id': r['user_id'], 'username': r['user__username'], 'attempts': r['attempts'], 'ips': r['ips'],
             'last_at': r['last_at']}
            for r in targeted
        ],
        'staff': staff,
        'staff_idle_days': STAFF_IDLE_DAYS,
        'accounts': {
            'inactive': inactive.count(),
            'never_confirmed': never_confirmed.count(),
        },
    }


def _emails(now, days):
    provider = _email_provider()
    default_daily, default_monthly = EMAIL_DEFAULT_LIMITS.get(provider, (None, None))
    logs = EmailLog.objects.all()
    outcome = {'sent': Count('id', filter=Q(success=True)), 'failed': Count('id', filter=Q(success=False))}
    since = logs.filter(created_at__gte=_local_midnight(days[0]))
    per_day = since.annotate(day=TruncDate('created_at')).values('day', 'success').annotate(n=Count('id')).order_by()
    return {
        'tracking_since': logs.aggregate(first=Min('created_at'))['first'],
        # Rolling windows, like the provider's quotas.
        'last_24h': logs.filter(created_at__gte=now - timedelta(hours=24)).aggregate(**outcome),
        'last_30_days': logs.filter(created_at__gte=now - timedelta(days=30)).aggregate(**outcome),
        'provider': provider,
        'daily_limit': _email_limit('EMAIL_DAILY_LIMIT', default_daily),
        'monthly_limit': _email_limit('EMAIL_MONTHLY_LIMIT', default_monthly),
        'per_day': _per_day(per_day, days, lambda r: 'sent' if r['success'] else 'failed'),
        'by_kind': list(since.values('kind').annotate(**outcome).order_by('-sent', 'kind')),
        'recent_failures': [
            {'at': e.created_at, 'kind': e.kind, 'username': e.user.username if e.user else None, 'error': e.error}
            for e in logs.filter(success=False).select_related('user').order_by('-created_at')[:5]
        ],
    }


def compute_activity_report():
    now = timezone.now()
    today = timezone.localdate(now)
    days = [today - timedelta(days=i) for i in range(ACTIVITY_DAYS - 1, -1, -1)]
    return {
        'generated_at': now,
        'days': ACTIVITY_DAYS,
        'active_users': _active_users(now, today, days),
        'app_versions': _app_versions(now),
        'security': _security(now, days),
        'emails': _emails(now, days),
    }


# --- Views ----------------------------------------------------------------------

class DashboardAnalyticsView(APIView):
    authentication_classes = [TokenAuthentication, SessionAuthentication]
    permission_classes = [IsAuthenticated]

    def get(self, request):
        role = dashboard_role(request.user)
        if role is None:
            return Response({'error': 'Accès réservé aux administrateurs et gestionnaires.'},
                            status=status.HTTP_403_FORBIDDEN)
        key = f'dashboard:analytics:{role}:{request.user.id if role == "manager" else "all"}'
        data = _cached(key, ANALYTICS_CACHE_SECONDS,
                       lambda: compute_business_analytics(request.user, role),
                       refresh=request.query_params.get('refresh') == '1')
        return Response(data)


class DashboardSystemView(APIView):
    authentication_classes = [TokenAuthentication, SessionAuthentication]
    permission_classes = [IsAuthenticated]

    def get(self, request):
        if dashboard_role(request.user) != 'admin':
            return Response({'error': 'Accès réservé aux administrateurs.'}, status=status.HTTP_403_FORBIDDEN)
        return Response(compute_system_health(refresh=request.query_params.get('refresh') == '1'))


class DashboardMonitoringView(APIView):
    """Railway, OVH, UptimeRobot and Sentry, each only when its keys are set (see monitoring.py)."""
    authentication_classes = [TokenAuthentication, SessionAuthentication]
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from .monitoring import monitoring_overview

        if dashboard_role(request.user) != 'admin':
            return Response({'error': 'Accès réservé aux administrateurs.'}, status=status.HTTP_403_FORBIDDEN)
        return Response(monitoring_overview(MONITORED_DOMAIN, refresh=request.query_params.get('refresh') == '1'))


class DashboardActivityView(APIView):
    """Active users, app versions, failed sign-ins, staff accounts and e-mails."""
    authentication_classes = [TokenAuthentication, SessionAuthentication]
    permission_classes = [IsAuthenticated]

    def get(self, request):
        if dashboard_role(request.user) != 'admin':
            return Response({'error': 'Accès réservé aux administrateurs.'}, status=status.HTTP_403_FORBIDDEN)
        return Response(_cached('dashboard:activity', ACTIVITY_CACHE_SECONDS, compute_activity_report,
                                refresh=request.query_params.get('refresh') == '1'))


def _admins_only(request):
    if dashboard_role(request.user) != 'admin':
        return Response({'error': 'Accès réservé aux administrateurs.'}, status=status.HTTP_403_FORBIDDEN)
    return None


class DashboardAlertsView(APIView):
    """GET: open and recent alerts, recipients and rules. POST: run the checks now."""
    authentication_classes = [TokenAuthentication, SessionAuthentication]
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from .alerts import alert_status
        return _admins_only(request) or Response(alert_status())

    def post(self, request):
        from .alerts import alert_status, run_alert_check
        denied = _admins_only(request)
        if denied:
            return denied
        result = run_alert_check()
        return Response({**alert_status(), 'check_result': result})


class DashboardBackupsView(APIView):
    """GET: backup status and the backups in the bucket. POST: start a backup now."""
    authentication_classes = [TokenAuthentication, SessionAuthentication]
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from .backups import backup_status
        return _admins_only(request) or Response(
            backup_status(refresh=request.query_params.get('refresh') == '1'))

    def post(self, request):
        from .backups import start_now
        denied = _admins_only(request)
        if denied:
            return denied
        if start_now():
            return Response({'started': True}, status=status.HTTP_202_ACCEPTED)
        return Response({'started': False, 'error': 'Backups are not set up, or one started less than 5 minutes ago.'},
                        status=status.HTTP_409_CONFLICT)


class DashboardBackupDownloadView(APIView):
    """GET ?key=backups/...: a link valid 5 minutes to download that backup."""
    authentication_classes = [TokenAuthentication, SessionAuthentication]
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from .backups import download_url
        denied = _admins_only(request)
        if denied:
            return denied
        url = download_url(request.query_params.get('key', ''))
        if not url:
            return Response({'error': 'Sauvegarde introuvable.'}, status=status.HTTP_404_NOT_FOUND)
        return Response({'url': url})
