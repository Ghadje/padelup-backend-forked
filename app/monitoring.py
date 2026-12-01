"""Dashboard monitoring: Railway, OVH, UptimeRobot and Sentry (phase 2).

Each provider is optional: without its keys it reports `configured: False`
and the env variables to add. Keys live in Railway's environment variables and
never leave the backend.

    RAILWAY_PROJECT_TOKEN   Railway project token (project settings > Tokens): limited to one
                            environment, safest, but can't read the bill; or
    RAILWAY_API_TOKEN       Railway workspace token (account settings > Tokens): adds the bill,
                            but has full access to the workspace (Railway has no read-only tokens)
                            RAILWAY_PROJECT_ID / RAILWAY_ENVIRONMENT_ID are set by Railway
    OVH_APPLICATION_KEY     OVH API keys, read-only on /domain/*
    OVH_APPLICATION_SECRET
    OVH_CONSUMER_KEY
    OVH_ENDPOINT            ovh-eu (default), ovh-ca or ovh-us
    UPTIMEROBOT_API_KEY     UptimeRobot read-only API key
    SENTRY_AUTH_TOKEN       Sentry token with event:read, org:read, project:read;
                            org and project are read from SENTRY_DSN
                            (override with SENTRY_ORG / SENTRY_PROJECT_ID / SENTRY_API_URL)
"""
import hashlib
import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone as dt_timezone
from urllib.parse import urlparse

import requests
from django.core.cache import cache
from django.utils import timezone

logger = logging.getLogger(__name__)

TIMEOUT = 10
USER_AGENT = 'PadelUp-Dashboard/1.0'


def _env(name, default=''):
    return os.environ.get(name, default).strip()


def _not_configured(*names):
    missing = [n for n in names if not _env(n)]
    return {'configured': False, 'missing': missing, 'error': None} if missing else None


def _cached(key, seconds, compute, refresh):
    if not refresh:
        hit = cache.get(key)
        if hit is not None:
            return hit
    try:
        value = compute()
    except requests.RequestException as exc:
        logger.warning('Monitoring call %s failed: %s', key, exc)
        value = {'configured': True, 'error': f'Request failed: {exc.__class__.__name__}'}
    except Exception as exc:  # a provider must never break the dashboard
        logger.exception('Monitoring call %s failed', key)
        value = {'configured': True, 'error': str(exc)[:300]}
    # Keep errors briefly so a broken provider isn't hammered on every load.
    cache.set(key, value, 60 if value.get('error') else seconds)
    return value


def _ts(seconds):
    return datetime.fromtimestamp(seconds, tz=dt_timezone.utc)


# --- Railway ------------------------------------------------------------------------

RAILWAY_API_URL = _env('RAILWAY_API_URL') or 'https://backboard.railway.com/graphql/v2'

_RAILWAY_OVERVIEW = """
query Overview($projectId: String!, $environmentId: String!) {
  project(id: $projectId) { name }
  environment(id: $environmentId) {
    name
    serviceInstances { edges { node { serviceId serviceName latestDeployment { status createdAt } } } }
    volumeInstances { edges { node { serviceId mountPath currentSizeMB sizeMB state volume { name } } } }
  }
}
"""

_RAILWAY_BILLING = """
query Billing($projectId: String!) {
  project(id: $projectId) {
    workspace {
      name
      customer {
        currentUsage
        billingPeriod { start end }
        usageLimit { softLimit hardLimit isOverLimit }
      }
    }
  }
}
"""

_RAILWAY_METRICS = """
query Metrics($projectId: String!, $environmentId: String!, $startDate: DateTime!, $sampleRate: Int!) {
  metrics(
    projectId: $projectId, environmentId: $environmentId, startDate: $startDate,
    sampleRateSeconds: $sampleRate, groupBy: [SERVICE_ID],
    measurements: [CPU_USAGE, CPU_LIMIT, MEMORY_USAGE_GB, MEMORY_LIMIT_GB]
  ) {
    measurement
    tags { serviceId }
    values { ts value }
  }
}
"""


def _railway_auth_header():
    if _env('RAILWAY_PROJECT_TOKEN'):
        return {'Project-Access-Token': _env('RAILWAY_PROJECT_TOKEN')}
    return {'Authorization': f'Bearer {_env("RAILWAY_API_TOKEN")}'}


def _railway(query, variables):
    response = requests.post(
        RAILWAY_API_URL,
        json={'query': query, 'variables': variables},
        headers={**_railway_auth_header(), 'User-Agent': USER_AGENT},
        timeout=TIMEOUT,
    )
    response.raise_for_status()
    payload = response.json()
    if payload.get('errors'):
        raise RuntimeError('; '.join(e.get('message', 'Railway error') for e in payload['errors'])[:300])
    return payload['data']


def _railway_billing(project_id):
    """(billing, error) for the workspace that owns the project."""
    try:
        customer = _railway(_RAILWAY_BILLING, {'projectId': project_id})['project']['workspace']['customer']
    except Exception as exc:
        return None, f'Billing not available with this token ({str(exc)[:120]})'
    period = customer['billingPeriod']
    period_start = datetime.fromisoformat(period['start'].replace('Z', '+00:00'))
    period_end = datetime.fromisoformat(period['end'].replace('Z', '+00:00'))
    elapsed = max((timezone.now() - period_start).total_seconds(), 3600)
    total = max((period_end - period_start).total_seconds(), elapsed)
    limit = customer.get('usageLimit') or {}
    return {
        'current_usd': customer['currentUsage'],
        'projected_usd': customer['currentUsage'] * total / elapsed,
        'period_start': period_start,
        'period_end': period_end,
        'soft_limit_usd': limit.get('softLimit'),
        'hard_limit_usd': limit.get('hardLimit'),
        'over_limit': limit.get('isOverLimit', False),
    }, None


def railway_status():
    token = 'RAILWAY_PROJECT_TOKEN' if _env('RAILWAY_PROJECT_TOKEN') else 'RAILWAY_API_TOKEN'
    missing = _not_configured(token, 'RAILWAY_PROJECT_ID', 'RAILWAY_ENVIRONMENT_ID')
    if missing:
        return missing

    project_id = _env('RAILWAY_PROJECT_ID')
    environment_id = _env('RAILWAY_ENVIRONMENT_ID')
    this_service = _env('RAILWAY_SERVICE_ID')
    overview = _railway(_RAILWAY_OVERVIEW, {'projectId': project_id, 'environmentId': environment_id})

    start = timezone.now() - timedelta(hours=24)
    metrics = _railway(_RAILWAY_METRICS, {
        'projectId': project_id, 'environmentId': environment_id,
        'startDate': start.isoformat(), 'sampleRate': 1800,
    })['metrics']
    series = {}
    for result in metrics:
        service_id = (result.get('tags') or {}).get('serviceId')
        points = sorted(({'ts': _ts(v['ts']), 'value': v['value']} for v in result['values']), key=lambda p: p['ts'])
        series.setdefault(service_id, {})[result['measurement']] = points

    def last(points):
        return points[-1]['value'] if points else None

    services = []
    for edge in overview['environment']['serviceInstances']['edges']:
        node = edge['node']
        data = series.get(node['serviceId'], {})
        deployment = node.get('latestDeployment') or {}
        services.append({
            'id': node['serviceId'],
            'name': node['serviceName'],
            'is_backend': node['serviceId'] == this_service,
            'deployment_status': deployment.get('status'),
            'deployed_at': deployment.get('createdAt'),
            'cpu': {'current': last(data.get('CPU_USAGE', [])), 'limit': last(data.get('CPU_LIMIT', [])),
                    'series': data.get('CPU_USAGE', [])},
            'memory_gb': {'current': last(data.get('MEMORY_USAGE_GB', [])), 'limit': last(data.get('MEMORY_LIMIT_GB', [])),
                          'series': data.get('MEMORY_USAGE_GB', [])},
        })
    services.sort(key=lambda s: (not s['is_backend'], s['name'].lower()))

    names = {s['id']: s['name'] for s in services}
    volumes = [
        {
            'name': e['node']['volume']['name'],
            'service': names.get(e['node']['serviceId']),
            'mount_path': e['node']['mountPath'],
            'used_mb': e['node']['currentSizeMB'],
            'size_mb': e['node']['sizeMB'],
            'state': e['node'].get('state'),
        }
        for e in overview['environment']['volumeInstances']['edges']
    ]

    if token == 'RAILWAY_PROJECT_TOKEN':
        billing, billing_error = None, "A project token can't read the bill; use a workspace token (RAILWAY_API_TOKEN) to see it."
    else:
        billing, billing_error = _railway_billing(project_id)

    return {
        'configured': True,
        'error': None,
        'project': overview['project']['name'],
        'environment': overview['environment']['name'],
        'services': services,
        'volumes': volumes,
        'billing': billing,
        'billing_error': billing_error,
    }


# --- OVH ------------------------------------------------------------------------------

OVH_ENDPOINTS = {
    'ovh-eu': 'https://eu.api.ovh.com/1.0',
    'ovh-ca': 'https://ca.api.ovh.com/1.0',
    'ovh-us': 'https://api.us.ovhcloud.com/1.0',
}


def _ovh_get(path):
    """Signed GET on the OVH API (classic application keys)."""
    base = OVH_ENDPOINTS.get(_env('OVH_ENDPOINT') or 'ovh-eu', OVH_ENDPOINTS['ovh-eu'])
    url = base + path
    # Sign with OVH's clock so a drifting server clock can't invalidate requests.
    timestamp = requests.get(base + '/auth/time', timeout=TIMEOUT).text.strip()
    secret, consumer = _env('OVH_APPLICATION_SECRET'), _env('OVH_CONSUMER_KEY')
    signature = '$1$' + hashlib.sha1('+'.join([secret, consumer, 'GET', url, '', timestamp]).encode()).hexdigest()
    response = requests.get(url, timeout=TIMEOUT, headers={
        'X-Ovh-Application': _env('OVH_APPLICATION_KEY'),
        'X-Ovh-Consumer': consumer,
        'X-Ovh-Timestamp': timestamp,
        'X-Ovh-Signature': signature,
        'User-Agent': USER_AGENT,
    })
    if response.status_code >= 400:
        try:
            message = response.json().get('message')
        except ValueError:
            message = response.text[:200]
        raise RuntimeError(f'OVH {response.status_code}: {message}')
    return response.json()


def ovh_domain(domain):
    missing = _not_configured('OVH_APPLICATION_KEY', 'OVH_APPLICATION_SECRET', 'OVH_CONSUMER_KEY')
    if missing:
        return missing

    info = _ovh_get(f'/domain/{domain}/serviceInfos')
    renew = info.get('renew') or {}
    details = _ovh_get(f'/domain/{domain}')
    dnssec = None
    try:
        dnssec = _ovh_get(f'/domain/zone/{domain}/dnssec').get('status')
    except Exception:
        pass  # DNS zone not hosted at OVH, or key without zone access

    expiration = info.get('expiration')
    days_left = (datetime.fromisoformat(expiration).date() - timezone.localdate()).days if expiration else None
    return {
        'configured': True,
        'error': None,
        'domain': domain,
        'expires_on': expiration,
        'days_left': days_left,
        'auto_renew': bool(renew.get('automatic')),
        'delete_at_expiration': bool(renew.get('deleteAtExpiration')),
        'status': info.get('status'),
        'transfer_lock': details.get('transferLockStatus'),
        'dnssec': dnssec,
    }


# --- UptimeRobot -------------------------------------------------------------------------

UPTIME_STATUS = {0: 'paused', 1: 'not_checked', 2: 'up', 8: 'seems_down', 9: 'down'}


def uptime_monitors():
    missing = _not_configured('UPTIMEROBOT_API_KEY')
    if missing:
        return missing

    response = requests.post(
        'https://api.uptimerobot.com/v2/getMonitors',
        data={
            'api_key': _env('UPTIMEROBOT_API_KEY'), 'format': 'json',
            'custom_uptime_ratios': '1-7-30', 'response_times': 1, 'response_times_limit': 48,
            'logs': 1, 'logs_limit': 10,
        },
        headers={'User-Agent': USER_AGENT, 'Cache-Control': 'no-cache'},
        timeout=TIMEOUT,
    )
    response.raise_for_status()
    payload = response.json()
    if payload.get('stat') != 'ok':
        raise RuntimeError((payload.get('error') or {}).get('message', 'UptimeRobot error'))

    monitors = []
    for m in payload.get('monitors', []):
        ratios = [float(r) for r in str(m.get('custom_uptime_ratio') or '').split('-') if r]
        last_down = next((log for log in m.get('logs', []) if log.get('type') == 1), None)
        monitors.append({
            'id': m['id'],
            'name': m.get('friendly_name'),
            'url': m.get('url'),
            'status': UPTIME_STATUS.get(m.get('status'), 'unknown'),
            'uptime': {k: (ratios[i] if i < len(ratios) else None) for i, k in enumerate(('24h', '7d', '30d'))},
            'avg_response_ms': float(m['average_response_time']) if m.get('average_response_time') else None,
            'response_times': sorted(
                ({'ts': _ts(r['datetime']), 'value': r['value']} for r in m.get('response_times', [])),
                key=lambda p: p['ts'],
            ),
            'last_down': {'at': _ts(last_down['datetime']), 'duration_s': last_down.get('duration')} if last_down else None,
        })
    return {'configured': True, 'error': None, 'monitors': monitors}


# --- Sentry ------------------------------------------------------------------------------

def _sentry_target():
    """(api base, org, project id) from SENTRY_DSN, with env overrides."""
    dsn = urlparse(_env('SENTRY_DSN'))
    host = dsn.hostname or ''
    org_match = re.match(r'o(\d+)\.', host)
    base = _env('SENTRY_API_URL') or ('https://de.sentry.io' if '.de.sentry.io' in host else 'https://sentry.io')
    org = _env('SENTRY_ORG') or (org_match.group(1) if org_match else '')
    project = _env('SENTRY_PROJECT_ID') or dsn.path.strip('/')
    return base.rstrip('/'), org, project


def _sentry_get(base, path, params):
    response = requests.get(
        f'{base}/api/0/{path}', params=params, timeout=TIMEOUT,
        headers={'Authorization': f'Bearer {_env("SENTRY_AUTH_TOKEN")}', 'User-Agent': USER_AGENT},
    )
    if response.status_code >= 400:
        raise RuntimeError(f'Sentry {response.status_code}: {response.text[:200]}')
    return response


def sentry_errors():
    missing = _not_configured('SENTRY_AUTH_TOKEN', 'SENTRY_DSN')
    if missing:
        return missing
    base, org, project = _sentry_target()
    if not org or not project:
        return {'configured': False, 'missing': ['SENTRY_ORG', 'SENTRY_PROJECT_ID'], 'error': None}

    issues_path = f'organizations/{org}/issues/'
    top = _sentry_get(base, issues_path, {
        'project': project, 'query': 'is:unresolved', 'sort': 'freq', 'limit': 5, 'statsPeriod': '24h',
    })
    new = _sentry_get(base, issues_path, {
        'project': project, 'query': 'is:unresolved firstSeen:-24h', 'limit': 1, 'statsPeriod': '24h',
    })

    def hits(response):
        value = response.headers.get('X-Hits')
        return int(value) if value and value.isdigit() else None

    stats = _sentry_get(base, f'organizations/{org}/stats_v2/', {
        'field': 'sum(quantity)', 'category': 'error', 'outcome': 'accepted',
        'interval': '1d', 'statsPeriod': '14d', 'project': project,
    }).json()
    group = (stats.get('groups') or [{}])[0]
    counts = (group.get('series') or {}).get('sum(quantity)', [])
    per_day = [{'day': ts[:10], 'count': n} for ts, n in zip(stats.get('intervals', []), counts)]

    return {
        'configured': True,
        'error': None,
        'unresolved': hits(top),
        'new_24h': hits(new),
        'errors_per_day': per_day,
        'top_issues': [
            {
                'id': i.get('id'),
                'short_id': i.get('shortId'),
                'title': i.get('title'),
                'culprit': i.get('culprit'),
                'level': i.get('level'),
                'count': int(i.get('count') or 0),
                'users': i.get('userCount') or 0,
                'last_seen': i.get('lastSeen'),
                'link': i.get('permalink'),
            }
            for i in top.json()
        ],
    }


# --- All together ---------------------------------------------------------------------------

def _jobs(domain):
    """name -> (cache key, seconds to cache, function) for each provider."""
    return {
        'railway': ('dashboard:monitoring:railway', 5 * 60, railway_status),
        'ovh': ('dashboard:monitoring:ovh', 6 * 3600, lambda: ovh_domain(domain)),
        'uptime': ('dashboard:monitoring:uptime', 5 * 60, uptime_monitors),
        'sentry': ('dashboard:monitoring:sentry', 5 * 60, sentry_errors),
    }


def provider_status(name, domain, refresh=False):
    """One provider's data, from the same cache as the dashboard (used by alerts.py)."""
    key, ttl, fn = _jobs(domain)[name]
    return _cached(key, ttl, fn, refresh)


def monitoring_overview(domain, refresh=False):
    jobs = _jobs(domain)
    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        futures = {name: pool.submit(_cached, key, ttl, fn, refresh) for name, (key, ttl, fn) in jobs.items()}
        results = {name: future.result() for name, future in futures.items()}
    return {'generated_at': timezone.now(), **results}
