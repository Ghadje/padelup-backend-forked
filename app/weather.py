"""Météo de jeu : prévisions heure par heure de MET Norway (institut météorologique norvégien), servies par ce serveur.

Conditions d'utilisation de MET Norway (https://api.met.no/doc/TermsOfService), à relire et accepter par un responsable
de PadelUp avant la mise en production :
  - gratuit, y compris pour une app payante ou avec publicité ;
  - les apps mobiles ne doivent pas appeler l'API directement : elles passent par ce serveur, qui garde les prévisions ;
  - un User-Agent qui identifie l'app, avec un contact (variable d'environnement MET_USER_AGENT) ;
  - au plus 4 décimales pour la position ; garder chaque prévision au moins 30 min (pays nordiques) ou 3 h (ailleurs) :
    ici 3 h partout, avec If-Modified-Since au rafraîchissement ; sur un refus (403, 429), aucune nouvelle demande
    avant la fin du délai ;
  - licence des données : CC BY 4.0, avec la mention « MET Norway » (l'app l'affiche sous le bloc météo).
"""
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone as dt_timezone
from email.utils import parsedate_to_datetime

URL = 'https://api.met.no/weatherapi/locationforecast/2.0/complete'
DEFAULT_USER_AGENT = 'PadelUp/1.0 (+https://padel-up.io)'
MIN_CACHE = timedelta(hours=3)
RETRY_AFTER_ERROR = timedelta(minutes=30)
MAX_HOURS = 48
SOURCE = {'name': 'MET Norway', 'license': 'CC BY 4.0', 'url': 'https://api.met.no/'}


class WeatherUnavailable(Exception):
    pass


def user_agent():
    return (os.environ.get('MET_USER_AGENT') or '').strip() or DEFAULT_USER_AGENT


def grid(lat, lon):
    """Position arrondie au centième (environ 1 km) : les clubs voisins partagent la même prévision."""
    return round(float(lat), 2), round(float(lon), 2)


def _rain_chance(details):
    """Probabilité de pluie sur l'heure : donnée par MET Norway quand elle existe, sinon estimée d'après la quantité."""
    p = details.get('probability_of_precipitation')
    if isinstance(p, (int, float)):
        return max(0, min(100, round(p)))
    amount = details.get('precipitation_amount_max', details.get('precipitation_amount'))
    if not isinstance(amount, (int, float)) or amount <= 0:
        return 0
    if amount >= 2:
        return 90
    if amount >= 0.5:
        return 70
    if amount >= 0.1:
        return 50
    return 30


def normalize(payload):
    """Réponse Locationforecast → liste d'heures (UTC). Seule la partie heure par heure (next_1_hours) est gardée."""
    out = []
    series = ((payload or {}).get('properties') or {}).get('timeseries') or []
    for ts in series:
        data = ts.get('data') or {}
        n1 = data.get('next_1_hours')
        if not n1:
            break  # au-delà, les pas sont de 6 h : inutile pour choisir une heure de jeu
        instant = (data.get('instant') or {}).get('details') or {}
        details = n1.get('details') or {}
        temp, wind = instant.get('air_temperature'), instant.get('wind_speed')
        if not isinstance(temp, (int, float)) or not isinstance(wind, (int, float)) or not ts.get('time'):
            continue
        out.append({
            'time': ts['time'],
            'temperature': round(float(temp), 1),
            'wind': round(float(wind) * 3.6, 1),  # m/s → km/h
            'rain_chance': _rain_chance(details),
            'precipitation': details.get('precipitation_amount') or 0,
            'symbol': ((n1.get('summary') or {}).get('symbol_code') or ''),
        })
        if len(out) >= MAX_HOURS:
            break
    return out


def _expires(headers, now):
    try:
        exp = parsedate_to_datetime(headers.get('Expires')) if headers.get('Expires') else None
    except (TypeError, ValueError):
        exp = None
    if exp is not None and exp.tzinfo is None:
        exp = exp.replace(tzinfo=dt_timezone.utc)
    return max(exp or now, now + MIN_CACHE)


def _fetch(lat, lon, last_modified=''):
    query = urllib.parse.urlencode({'lat': f'{lat:.2f}', 'lon': f'{lon:.2f}'})
    headers = {'User-Agent': user_agent(), 'Accept': 'application/json'}
    if last_modified:
        headers['If-Modified-Since'] = last_modified
    req = urllib.request.Request(f'{URL}?{query}', headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read().decode('utf-8')), r.headers
    except urllib.error.HTTPError as e:
        return e.code, None, e.headers


def upcoming(hours, now):
    since = now - timedelta(hours=1)
    keep = []
    for h in hours:
        try:
            t = datetime.fromisoformat(h['time'].replace('Z', '+00:00'))
        except (KeyError, ValueError, AttributeError):
            continue
        if t > since:
            keep.append(h)
    return keep[:24]


def forecast(lat, lon, now=None, fetch=None):
    """Prochaines heures pour cette position, depuis la base si la prévision est encore valable."""
    from .models import WeatherForecast  # import tardif : le module reste utilisable sans Django (tests)
    now = now or datetime.now(dt_timezone.utc)
    lat, lon = grid(lat, lon)
    key = f'{lat:.2f},{lon:.2f}'
    row = WeatherForecast.objects.filter(key=key).first()
    if row is None or row.expires_at <= now:
        try:
            code, payload, headers = (fetch or _fetch)(lat, lon, row.last_modified if row else '')
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            code, payload, headers = 0, None, {}
        headers = headers or {}
        if code == 200 and payload is not None:
            hours = normalize(payload)
            row, _ = WeatherForecast.objects.update_or_create(key=key, defaults={
                'hours': hours, 'fetched_at': now, 'expires_at': _expires(headers, now),
                'last_modified': headers.get('Last-Modified') or ''})
        elif code == 304 and row is not None:
            row.expires_at = _expires(headers, now)
            row.save(update_fields=['expires_at'])
        else:
            # Refus ou panne : pas de nouvelle demande avant un moment (3 h sur un refus), et l'ancienne prévision sert.
            wait = MIN_CACHE if code in (403, 429) else RETRY_AFTER_ERROR
            if row is None:
                row = WeatherForecast.objects.create(key=key, hours=[], fetched_at=now, expires_at=now + wait)
            else:
                row.expires_at = now + wait
                row.save(update_fields=['expires_at'])
    hours = upcoming(row.hours or [], now)
    if not hours:
        raise WeatherUnavailable()
    return hours
