"""Nightly database backup to a Railway storage bucket (S3-compatible).

One backup per day, started at the first request after 02:00 (server time,
Africa/Tunis): there is no scheduler, so with no visitors at night it runs at
the first visit in the morning. A failed attempt is retried an hour later.

Each backup is a gzipped Django `dumpdata` of the whole database, except
what migrations rebuild (content types, permissions), login sessions and the
Django admin's own log. Before upload it must decompress, parse and contain
the users; after upload its size is checked. Only then are backups beyond the
BACKUP_KEEP newest deleted, so a failed backup never removes a good one.

Setup: create a bucket in the Railway project, then add its credentials to the
backend service (bucket > Credentials). Recognised variable names: Railway's
own (BUCKET, ACCESS_KEY_ID, SECRET_ACCESS_KEY, ENDPOINT, REGION), those of its
presets (AWS_*, S3_*), or BACKUP_* to override any of them.

Restoring is always done by hand, never automatically: it puts the whole
database back to the moment of the backup, erasing everything since. Into an
empty database (keeps every id, so links between rows hold):
    python manage.py migrate
    python manage.py loaddata padelup-2026-12-01-0200.json.gz
"""
import gzip
import json
import logging
import os
import tempfile
from datetime import timedelta

from django.core.cache import cache
from django.core.management import call_command
from django.utils import timezone

from .background import run_in_background
from .retention import claim

logger = logging.getLogger(__name__)

BACKUP_TASK = 'db_backup'
NIGHT_HOUR = 2  # each backup day starts at 02:00, local time (settings.TIME_ZONE)
RETRY_AFTER = timedelta(hours=1)  # after a failed attempt
STALE_AFTER = timedelta(hours=26)  # alerts.py warns when the last good backup is older
RUNNING_FOR = timedelta(minutes=15)  # a backup takes seconds; unfinished after this, it died
DEFAULT_KEEP = 7
PREFIX = 'backups/'
FILE_PREFIX = 'padelup-'
EXCLUDED = ['contenttypes', 'auth.permission', 'sessions', 'admin.logentry']
LIST_CACHE_KEY = 'backups:list'

# Setting -> accepted variable names, first found wins: our overrides, Railway's
# own names, then the names its Credentials-tab presets insert (AWS SDK, Bun, Laravel...).
_VARIABLES = {
    'bucket': ('BACKUP_BUCKET', 'BUCKET', 'AWS_S3_BUCKET_NAME', 'AWS_BUCKET_NAME', 'AWS_BUCKET',
               'S3_BUCKET', 'S3_BUCKET_NAME', 'BUCKET_NAME'),
    'access_key': ('BACKUP_ACCESS_KEY_ID', 'ACCESS_KEY_ID', 'AWS_ACCESS_KEY_ID', 'S3_ACCESS_KEY_ID'),
    'secret_key': ('BACKUP_SECRET_ACCESS_KEY', 'SECRET_ACCESS_KEY', 'AWS_SECRET_ACCESS_KEY', 'S3_SECRET_ACCESS_KEY'),
    'endpoint': ('BACKUP_ENDPOINT', 'ENDPOINT', 'AWS_ENDPOINT_URL_S3', 'AWS_ENDPOINT_URL', 'AWS_S3_ENDPOINT',
                 'AWS_ENDPOINT', 'S3_ENDPOINT'),
    'region': ('BACKUP_REGION', 'REGION', 'AWS_DEFAULT_REGION', 'AWS_REGION', 'S3_REGION'),
}
_REQUIRED = ('bucket', 'access_key', 'secret_key', 'endpoint')


class BackupError(Exception):
    pass


def keep_count():
    try:
        return max(1, int(os.environ.get('BACKUP_KEEP', '').strip() or DEFAULT_KEEP))
    except ValueError:
        return DEFAULT_KEEP


class _BucketConfig:
    """The bucket settings, read like a dict. Deliberately not a dict: error
    reports (Sentry includes local variables) show its repr, which hides the keys."""

    _SECRETS = ('access_key', 'secret_key')

    def __init__(self, values):
        self._values = values

    def __getitem__(self, setting):
        return self._values[setting]

    def __repr__(self):
        shown = {k: ('[hidden]' if k in self._SECRETS and v else v) for k, v in self._values.items()}
        return f'<bucket config {shown}>'


def _config():
    """(settings, missing variable names). Missing names use Railway's spelling."""
    found = {
        setting: next((os.environ[n].strip() for n in names if os.environ.get(n, '').strip()), '')
        for setting, names in _VARIABLES.items()
    }
    found['region'] = found['region'] or 'auto'
    if found['endpoint'] and '://' not in found['endpoint']:
        found['endpoint'] = f"https://{found['endpoint']}"
    return _BucketConfig(found), [_VARIABLES[s][1] for s in _REQUIRED if not found[s]]


def _addressing_style():
    """New Railway buckets use virtual-hosted URLs; older ones may need "path"
    (the bucket's Credentials tab says which; the Laravel preset sets it too)."""
    style = os.environ.get('BACKUP_ADDRESSING_STYLE', '').strip().lower()
    if style in ('path', 'virtual'):
        return style
    return 'path' if os.environ.get('AWS_USE_PATH_STYLE_ENDPOINT', '').strip().lower() == 'true' else 'virtual'


def _client(config):
    import boto3
    from botocore.config import Config

    return boto3.client(
        's3',
        endpoint_url=config['endpoint'],
        region_name=config['region'],
        aws_access_key_id=config['access_key'],
        aws_secret_access_key=config['secret_key'],
        config=Config(
            s3={'addressing_style': _addressing_style()},
            connect_timeout=10, read_timeout=120, retries={'max_attempts': 3},
        ),
    )


def _dump(path):
    """Write the database to `path` (gzipped JSON, by its .gz extension)."""
    call_command(
        'dumpdata', exclude=EXCLUDED, use_natural_foreign_keys=True,
        output=path, verbosity=0,
    )


def _verify(path):
    """The file must decompress and parse, and hold the users. Returns rows per model."""
    from django.contrib.auth.models import User

    with gzip.open(path, 'rt', encoding='utf-8') as fh:
        rows = json.load(fh)
    if not isinstance(rows, list) or not rows:
        raise BackupError('The backup is empty.')
    counts = {}
    for row in rows:
        counts[row['model']] = counts.get(row['model'], 0) + 1
    # Not an exact count: someone may sign up while the backup runs.
    if User.objects.exists() and not counts.get('auth.user'):
        raise BackupError('The backup contains no users.')
    return counts


def _list(client, bucket):
    """Our backups in the bucket, newest first (names sort by date)."""
    found = []
    for page in client.get_paginator('list_objects_v2').paginate(Bucket=bucket, Prefix=PREFIX + FILE_PREFIX):
        found += [o for o in page.get('Contents', []) if o['Key'].endswith('.json.gz')]
    return sorted(found, key=lambda o: o['Key'], reverse=True)


def _prune(client, bucket, keep, new_key):
    """Delete all but the `keep` newest backups. Never touches the new one."""
    backups = _list(client, bucket)
    if not any(o['Key'] == new_key for o in backups):
        raise BackupError('The new backup is not listed in the bucket, so nothing was deleted.')
    old = [o['Key'] for o in backups[keep:] if o['Key'] != new_key]
    for key in old:
        client.delete_object(Bucket=bucket, Key=key)
    return old


def run_backup():
    """Make, check and upload one backup, then delete the old ones. Records the
    outcome on MaintenanceRun("db_backup"). Returns the result, or None on failure."""
    from .models import MaintenanceRun

    config, missing = _config()
    run = MaintenanceRun.objects.filter(name=BACKUP_TASK)
    if missing:
        run.update(error=f"Missing variables: {', '.join(missing)}")
        return None
    run.update(error='')

    started = timezone.now()
    name = f'{FILE_PREFIX}{timezone.localtime(started):%Y-%m-%d-%H%M}.json.gz'
    key = PREFIX + name
    try:
        client = _client(config)
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, name)
            _dump(path)
            counts = _verify(path)
            size = os.path.getsize(path)
            client.upload_file(path, config['bucket'], key, ExtraArgs={'ContentType': 'application/gzip'})
        uploaded = client.head_object(Bucket=config['bucket'], Key=key)['ContentLength']
        if uploaded != size:
            raise BackupError(f'The uploaded backup is {uploaded} bytes instead of {size}.')
        deleted = _prune(client, config['bucket'], keep_count(), key)
    except Exception as exc:
        logger.exception('Database backup failed')
        run.update(error=f'{type(exc).__name__}: {exc}'[:1000])
        cache.delete(LIST_CACHE_KEY)
        return None

    result = {
        'key': key,
        'name': name,
        'size_bytes': size,
        'rows': sum(counts.values()),
        'rows_by_model': counts,
        'seconds': round((timezone.now() - started).total_seconds(), 1),
        'deleted': deleted,
    }
    run.update(finished_at=timezone.now(), result=result, error='')
    cache.delete(LIST_CACHE_KEY)
    logger.info('Database backup %s done (%s bytes, %s old ones deleted)', key, size, len(deleted))
    return result


def day_start(now=None):
    """The latest 02:00 (local time) at or before `now`, when the backup day began."""
    local = timezone.localtime(now or timezone.now())
    start = local.replace(hour=NIGHT_HOUR, minute=0, second=0, microsecond=0)
    return start - timedelta(days=1) if start > local else start


def maybe_running(run, now=None):
    """True while a backup started in the last RUNNING_FOR hasn't finished."""
    now = now or timezone.now()
    return bool(run and run.started_at and now - run.started_at < RUNNING_FOR
                and (run.finished_at is None or run.finished_at < run.started_at))


def start_if_due():
    """Once per backup day (from 02:00), retried hourly after a failure. Called
    by the periodic tasks; the first backup after setup starts right away."""
    if _config()[1]:
        return False
    if claim(BACKUP_TASK, since=day_start(), retry_after=RETRY_AFTER):
        run_in_background(run_backup)
        return True
    return False


def start_now():
    """'Back up now' from the dashboard. False if one started in the last 5 minutes."""
    if _config()[1]:
        return False
    if claim(BACKUP_TASK, timedelta(minutes=5)):
        run_in_background(run_backup)
        return True
    return False


def download_url(key):
    """A link valid 5 minutes to download one backup, or None for a foreign key."""
    config, missing = _config()
    if missing or not key.startswith(PREFIX + FILE_PREFIX) or '..' in key:
        return None
    return _client(config).generate_presigned_url(
        'get_object',
        Params={'Bucket': config['bucket'], 'Key': key,
                'ResponseContentDisposition': f'attachment; filename="{key[len(PREFIX):]}"'},
        ExpiresIn=300,
    )


def backup_status(refresh=False):
    """Everything the dashboard's Backups card shows."""
    from .models import MaintenanceRun

    config, missing = _config()
    run = MaintenanceRun.objects.filter(name=BACKUP_TASK).first()
    now = timezone.now()
    started = run.started_at if run else None
    finished = run.finished_at if run else None
    error = (run.error or None) if run else None
    unfinished = started is not None and (finished is None or finished < started)
    if started is None:
        next_after = None  # the first one starts at the next request
    elif error:
        next_after = started + RETRY_AFTER
    else:  # 02:00 tonight, or 02:00 today if today's hasn't run yet
        today = day_start(now)
        next_after = today if started < today else today + timedelta(days=1)

    status = {
        'configured': not missing,
        'missing': missing,
        'keep': keep_count(),
        'last_success_at': finished,
        'last_attempt_at': started,
        'last_error': error,
        'running': bool(unfinished and not error and now - started < RUNNING_FOR),
        'last': (run.result or None) if run else None,
        'stale_after_hours': int(STALE_AFTER.total_seconds() // 3600),
        'next_after': next_after,
        'night_hour': NIGHT_HOUR,
        'backups': [],
        'list_error': None,
    }
    if missing:
        return status

    listing = None if refresh else cache.get(LIST_CACHE_KEY)
    if listing is None:
        try:
            listing = {'backups': [
                {'key': o['Key'], 'name': o['Key'][len(PREFIX):], 'size_bytes': o['Size'],
                 'created_at': o['LastModified']}
                for o in _list(_client(config), config['bucket'])
            ], 'error': None}
        except Exception as exc:
            logger.warning('Could not list backups: %s', exc)
            listing = {'backups': [], 'error': f'{type(exc).__name__}: {exc}'[:300]}
        cache.set(LIST_CACHE_KEY, listing, 60 if listing['error'] else 5 * 60)
    status['backups'] = listing['backups']
    status['list_error'] = listing['error']
    return status
