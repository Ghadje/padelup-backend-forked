"""Google Places API (New) : clubs de padel autour d'un lieu et fiche détaillée (photos, note, horaires), pour l'app.

Service payant (Google Maps Platform). La clé GOOGLE_PLACES_API_KEY reste sur le serveur, jamais dans l'app. Chaque
appel facturé est compté par jour (modèle ApiUsage) et refusé au-delà de GOOGLE_PLACES_DAILY_LIMIT (2000 par défaut),
pour que la facture ne puisse pas déraper.

Conditions de Google Maps Platform : rien n'est gardé (ni nom, ni adresse, ni note, ni photo) ; seul l'identifiant
du lieu peut l'être. L'app affiche ces données avec la mention « Google Maps » et le nom des auteurs des photos.

Coût par appel (champs demandés, voir SEARCH_FIELDS et DETAILS_FIELDS) :
  - search : Text Search Pro (nom, adresse, position) ;
  - match : Text Search « IDs only » (identifiant seulement, gratuit chez Google, non compté) ;
  - details : Place Details Enterprise (note, horaires, téléphone, site, photos) ;
  - photo : Place Photos (une photo).
"""
import json
import math
import os
import re
import urllib.error
import urllib.parse
import urllib.request

API = 'https://places.googleapis.com/v1'
TIMEOUT = 10

PLACE_ID_RE = re.compile(r'[A-Za-z0-9_-]{10,300}')
PHOTO_RE = re.compile(r'places/[A-Za-z0-9_-]{10,300}/photos/[A-Za-z0-9_-]{10,1200}')

SEARCH_FIELDS = ','.join('places.' + f for f in (
    'id', 'displayName', 'formattedAddress', 'shortFormattedAddress', 'addressComponents', 'location',
    'googleMapsUri', 'businessStatus', 'types', 'primaryType')) + ',nextPageToken'
DETAILS_FIELDS = ','.join((
    'id', 'displayName', 'formattedAddress', 'shortFormattedAddress', 'addressComponents', 'location',
    'googleMapsUri', 'businessStatus', 'types', 'primaryType', 'websiteUri', 'nationalPhoneNumber',
    'internationalPhoneNumber', 'rating', 'userRatingCount', 'regularOpeningHours.weekdayDescriptions',
    'currentOpeningHours.openNow', 'photos'))

# Ce que « padel » fait aussi remonter et qui n'est pas un lieu de jeu.
NOT_A_CLUB = {'sporting_goods_store', 'store', 'clothing_store', 'shoe_store', 'department_store', 'shopping_mall',
              'home_goods_store', 'electronics_store', 'travel_agency', 'lodging', 'hotel'}
# Lieux d'un autre sport que Google relie au padel (avis, site) : écartés quand leur nom ne parle pas de padel.
OTHER_SPORT_RE = re.compile(r'pickleball|squash|badminton|golf|bowling|trampoline|karting|piscine|natation|'
                            r'\bski\b|equitation|équitation|centre [ée]questre|escape game', re.I)
PADEL_NAME_RE = re.compile(r'p[aá]d+e?l|paddle', re.I)
SPORT_TYPES = {'sports_club', 'sports_complex', 'sports_activity_location', 'athletic_field', 'tennis_court',
               'fitness_center', 'gym', 'stadium', 'arena', 'sports_coaching', 'playground', 'recreation_center'}


class NotConfigured(Exception):
    pass


class QuotaExceeded(Exception):
    pass


class GoogleError(Exception):
    pass


def api_key():
    return (os.environ.get('GOOGLE_PLACES_API_KEY') or '').strip()


def daily_limit():
    try:
        return max(0, int(os.environ.get('GOOGLE_PLACES_DAILY_LIMIT', '2000')))
    except ValueError:
        return 2000


def spend(n=1):
    """Compte n appels facturés pour aujourd'hui ; QuotaExceeded au-delà du plafond (0 = sans plafond)."""
    from django.db import transaction
    from django.db.models import F
    from django.utils import timezone
    from .models import ApiUsage
    day = timezone.localdate()
    with transaction.atomic():
        row, _ = ApiUsage.objects.select_for_update().get_or_create(service='google_places', day=day)
        limit = daily_limit()
        if limit and row.count + n > limit:
            raise QuotaExceeded()
        ApiUsage.objects.filter(pk=row.pk).update(count=F('count') + n)


def _request(method, path, fields=None, body=None, params=None):
    key = api_key()
    if not key:
        raise NotConfigured()
    url = f'{API}/{path}'
    if params:
        url += '?' + urllib.parse.urlencode(params)
    headers = {'X-Goog-Api-Key': key, 'Accept': 'application/json'}
    if fields:
        headers['X-Goog-FieldMask'] = fields
    data = None
    if body is not None:
        data = json.dumps(body).encode('utf-8')
        headers['Content-Type'] = 'application/json'
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return json.loads(r.read().decode('utf-8') or '{}')
    except urllib.error.HTTPError as e:
        # Le message de Google ne part jamais tel quel vers l'app (il peut citer le projet ou la clé).
        raise GoogleError(f'Google Places : erreur {e.code}') from None
    except (urllib.error.URLError, TimeoutError, ValueError) as e:
        raise GoogleError('Google Places injoignable') from e


def rectangle(lat, lng, radius_km):
    d_lat = radius_km / 111.0
    d_lng = radius_km / (111.0 * max(0.2, math.cos(math.radians(lat))))
    return {'rectangle': {
        'low': {'latitude': max(-90.0, lat - d_lat), 'longitude': max(-180.0, lng - d_lng)},
        'high': {'latitude': min(90.0, lat + d_lat), 'longitude': min(180.0, lng + d_lng)},
    }}


def _component(p, kind, short=False):
    for c in p.get('addressComponents') or []:
        if kind in (c.get('types') or []):
            return (c.get('shortText') if short else c.get('longText')) or ''
    return ''


def booking_hint(website):
    """Le site du club pointe-t-il vers sa page de réservation Playtomic ou Anybuddy ?"""
    w = (website or '').lower()
    if 'playtomic.' in w:
        return {'provider': 'playtomic', 'url': website}
    if 'anybuddyapp.com' in w:
        return {'provider': 'anybuddy', 'url': website}
    return None


def place(p):
    loc = p.get('location') or {}
    return {
        'id': p.get('id') or '',
        'name': (p.get('displayName') or {}).get('text') or '',
        'address': p.get('formattedAddress') or '',
        'short_address': p.get('shortFormattedAddress') or '',
        'city': _component(p, 'locality') or _component(p, 'postal_town'),
        'postcode': _component(p, 'postal_code'),
        'country': _component(p, 'country', short=True),
        'lat': loc.get('latitude'),
        'lng': loc.get('longitude'),
        'maps_url': p.get('googleMapsUri') or '',
        'status': p.get('businessStatus') or '',
        'types': p.get('types') or [],
    }


def details_of(p):
    d = place(p)
    website = p.get('websiteUri') or ''
    d.update({
        'website': website,
        'phone': p.get('nationalPhoneNumber') or p.get('internationalPhoneNumber') or '',
        'rating': p.get('rating'),
        'rating_count': p.get('userRatingCount') or 0,
        'open_now': (p.get('currentOpeningHours') or {}).get('openNow'),
        'hours': (p.get('regularOpeningHours') or {}).get('weekdayDescriptions') or [],
        'photos': [
            {'name': ph['name'], 'width': ph.get('widthPx') or 0, 'height': ph.get('heightPx') or 0,
             'attributions': [{'name': a.get('displayName') or '', 'uri': a.get('uri') or ''}
                              for a in ph.get('authorAttributions') or []]}
            for ph in (p.get('photos') or [])[:6] if PHOTO_RE.fullmatch(ph.get('name') or '')
        ],
        'booking': booking_hint(website),
    })
    return d


def is_club(p):
    """Un lieu de jeu de padel probable : pas un magasin, pas fermé définitivement, « padel » dans le nom ou un lieu
    sportif (un club de tennis avec des pistes de padel, par exemple)."""
    if (p.get('businessStatus') or '') == 'CLOSED_PERMANENTLY':
        return False
    types = set(p.get('types') or [])
    if (p.get('primaryType') or '') in NOT_A_CLUB:
        return False
    name = (p.get('displayName') or {}).get('text') or ''
    if PADEL_NAME_RE.search(name):
        return True
    return bool(types & SPORT_TYPES) and not OTHER_SPORT_RE.search(name)


def search(lat, lng, radius_km=15, query='', pages=1):
    """Clubs de padel dans le carré de radius_km autour du point (20 par page, 2 pages au plus)."""
    radius_km = max(1.0, min(float(radius_km), 30.0))
    text = 'padel' if not query else f'padel {query}'[:120]
    body = {'textQuery': text, 'languageCode': 'fr', 'pageSize': 20,
            'locationRestriction': rectangle(lat, lng, radius_km)}
    out, seen = [], set()
    for _ in range(max(1, min(int(pages), 2))):
        spend()
        r = _request('POST', 'places:searchText', SEARCH_FIELDS, body)
        for p in r.get('places') or []:
            if p.get('id') and p['id'] not in seen and is_club(p):
                seen.add(p['id'])
                out.append(place(p))
        token = r.get('nextPageToken')
        if not token:
            break
        body = {**body, 'pageToken': token}
    return out


def match(name, lat, lng, radius_m=400):
    """L'identifiant Google du club à moins de radius_m de ce point (recherche « IDs only », gratuite), ou None."""
    text = (name or '').strip()
    if not text or text.lower() in ('terrains de padel', 'padel'):
        text = 'padel'
    body = {'textQuery': text[:120], 'languageCode': 'fr', 'pageSize': 5,
            'locationRestriction': rectangle(lat, lng, radius_m / 1000.0)}
    r = _request('POST', 'places:searchText', 'places.id', body)
    ids = [p.get('id') for p in r.get('places') or [] if PLACE_ID_RE.fullmatch(p.get('id') or '')]
    return ids[0] if ids else None


def details(place_id):
    if not PLACE_ID_RE.fullmatch(place_id or ''):
        return None
    spend()
    return details_of(_request('GET', f'places/{place_id}', DETAILS_FIELDS, params={'languageCode': 'fr'}))


def photo_uri(name, width=800):
    """Adresse temporaire de la photo chez Google (sans la clé), pour une redirection."""
    if not PHOTO_RE.fullmatch(name or ''):
        return None
    spend()
    r = _request('GET', f'{name}/media', params={'maxWidthPx': max(100, min(int(width), 1600)), 'skipHttpRedirect': 'true'})
    uri = r.get('photoUri') or ''
    return uri if uri.startswith('https://') else None
