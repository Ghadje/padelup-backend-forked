"""« Comment réserver ici ? » : comment on réserve un club, d'après les joueurs PadelUp.

Pour les clubs qu'aucune plateforme connue de l'app ne relie (ni Playtomic, ni Anybuddy), un joueur indique comment
il réserve : le lien du club sur Playtomic ou Anybuddy (la réservation auto devient alors possible pour tous), le site
de réservation du club (Doinsport, Ten'Up, Gestion Sports…), le téléphone, ou « réservé aux adhérents ». Il peut aussi
indiquer quand les réservations ouvrent (J-7 à 00:00, par exemple), ce qui sert à la réservation assistée.

Une contribution par joueur et par club (la dernière remplace la précédente). L'app affiche la réponse la plus
confirmée. Ce sont des données des joueurs PadelUp : rien n'est copié depuis une plateforme.

Club visé (« ref ») : l'identifiant du club dans l'app, comme la carte le connaît : « way/123 » (OpenStreetMap),
« google/<id> » (Google Maps), « res/I… » (recensement), « sirene/<siret> », « club/<id> » (club PadelUp).
"""
import re
import urllib.parse

from django.db import transaction
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle
from rest_framework.views import APIView

REF_RE = re.compile(r'(?:node|way|relation)/\d{1,20}|google/[A-Za-z0-9_-]{10,300}|res/[A-Za-z0-9_-]{1,40}'
                    r'|sirene/\d{14}|club/\d{1,12}')
PLAYTOMIC_RE = re.compile(r'playtomic\.(?:io|com)/(?:clubs/)?([a-z0-9][a-z0-9-]{1,120})/'
                          r'([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})', re.I)
ANYBUDDY_RE = re.compile(r'anybuddyapp\.com/(?:[a-z]{2}/)?club/([a-z0-9][a-z0-9-]{1,120})', re.I)

# Logiciels de réservation reconnus à l'adresse du site (pour l'affichage, et pour savoir lesquels brancher).
SYSTEMS = (
    ('Doinsport', r'doinsport'),
    ("Ten'Up", r'tenup\.fft\.fr|tenup\.fr'),
    ('Gestion Sports', r'gestion-sports\.(?:com|fr)'),
    ('Matchpoint', r'matchpoint'),
    ('Balle Jaune', r'ballejaune\.com'),
    ('Kalendes', r'kalendes'),
    ('Resamania', r'resamania'),
    ('Deciplus', r'deciplus'),
    ('OpenResa', r'openresa'),
    ('UrbanSoccer', r'urbansoccer'),
    ('Le Five', r'lefive\.fr'),
)

METHODS = ('playtomic', 'anybuddy', 'site', 'phone', 'members')


class Invalid(ValueError):
    pass


def system_of(url):
    host = urllib.parse.urlsplit(url).netloc.lower()
    for name, rx in SYSTEMS:
        if re.search(rx, host):
            return name
    return ''


def _https(url):
    url = (url or '').strip()
    if url and not re.match(r'https?://', url, re.I):
        url = 'https://' + url
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname or ''
    if (parts.scheme.lower() not in ('http', 'https') or len(url) > 500
            or not re.fullmatch(r'(?:[a-z0-9-]+\.)+[a-z]{2,}', host) or parts.username or parts.password):
        raise Invalid('Adresse du site invalide.')
    return url


def clean(data):
    """Contribution vérifiée : {method, url, phone, system, release_days, release_minutes}. Invalid sinon.

    Un lien Playtomic ou Anybuddy donné comme « site » est reconnu (la réservation auto s'en sert)."""
    method = str(data.get('method') or '').strip()
    if method not in METHODS:
        raise Invalid('Choisissez comment on réserve ce club.')
    url, phone = str(data.get('url') or '').strip(), str(data.get('phone') or '').strip()
    out = {'method': method, 'url': '', 'phone': '', 'system': ''}
    if method in ('playtomic', 'anybuddy', 'site'):
        if not url:
            raise Invalid('Collez le lien de réservation du club.')
        url = _https(url)
        if PLAYTOMIC_RE.search(url):
            method = 'playtomic'
        elif ANYBUDDY_RE.search(url):
            method = 'anybuddy'
        elif method == 'playtomic' and 'playtomic.' in url.lower():
            raise Invalid('Lien Playtomic incomplet : dans l\'app Playtomic, ouvrez le club, touchez « Partager » et '
                          'collez le lien.')
        elif method in ('playtomic', 'anybuddy'):
            raise Invalid(f'Ce n\'est pas un lien {"Playtomic" if method == "playtomic" else "Anybuddy"}.')
        out.update(method=method, url=url, system=system_of(url) if method == 'site' else '')
    elif method == 'phone':
        digits = re.sub(r'\D', '', phone)
        if not 6 <= len(digits) <= 20 or not re.fullmatch(r'[0-9 +().-]{6,40}', phone):
            raise Invalid('Numéro de téléphone invalide.')
        out['phone'] = phone
    days, minutes = data.get('release_days'), data.get('release_minutes')
    if days in (None, '') and minutes in (None, ''):
        out.update(release_days=None, release_minutes=None)
    else:
        try:
            days, minutes = int(days), int(minutes)
        except (TypeError, ValueError):
            raise Invalid('Ouverture des réservations invalide.') from None
        if not (0 <= days <= 60 and 0 <= minutes < 24 * 60):
            raise Invalid('Ouverture des réservations invalide.')
        out.update(release_days=days, release_minutes=minutes)
    return out


def _key(e):
    if e.method in ('playtomic', 'anybuddy'):
        m = (PLAYTOMIC_RE if e.method == 'playtomic' else ANYBUDDY_RE).search(e.url)
        return e.method, (m.group(m.lastindex) if m else e.url).lower()
    if e.method == 'site':
        p = urllib.parse.urlsplit(e.url)
        return e.method, (p.netloc.lower().removeprefix('www.') + p.path.rstrip('/').lower())
    if e.method == 'phone':
        return e.method, re.sub(r'\D', '', e.phone)[-9:]
    return e.method, ''


def summary(entries, user=None):
    """Réponses regroupées (même lien, même numéro…), la plus confirmée d'abord ; l'ouverture des réservations est
    celle de la contribution la plus récente qui en donne une."""
    groups = {}
    for e in sorted(entries, key=lambda x: x.updated_at, reverse=True):
        g = groups.setdefault(_key(e), {'entries': []})
        g['entries'].append(e)
    out = []
    for g in groups.values():
        latest = g['entries'][0]
        release = next((x for x in g['entries'] if x.release_days is not None), None)
        out.append({
            'method': latest.method,
            'url': latest.url,
            'phone': latest.phone,
            'system': latest.system,
            'release_days': release.release_days if release else None,
            'release_minutes': release.release_minutes if release else None,
            'votes': len(g['entries']),
            'mine': bool(user and any(x.user_id == user.id for x in g['entries'])),
            'updated_at': latest.updated_at.isoformat(),
        })
    out.sort(key=lambda a: (a['votes'], a['updated_at']), reverse=True)
    return out


def _ref(value):
    ref = str(value or '').strip()
    return ref if REF_RE.fullmatch(ref) else None


class BookingInfoThrottle(UserRateThrottle):
    scope = 'booking_info'
    rate = '60/hour'

    def allow_request(self, request, view):
        # Seules les contributions sont limitées ; la lecture suit les limites générales.
        if request.method in ('GET', 'HEAD', 'OPTIONS'):
            return True
        return super().allow_request(request, view)


class ClubBookingInfoView(APIView):
    """GET ?ref= : réponses des joueurs. POST {ref, method, url|phone, release_days, release_minutes} : ma réponse.
    DELETE ?ref= : retire ma réponse."""
    permission_classes = [IsAuthenticated]
    throttle_classes = [BookingInfoThrottle]

    def _answers(self, ref, user):
        from .models import ClubBookingInfo
        return {'ref': ref, 'answers': summary(list(ClubBookingInfo.objects.filter(club_ref=ref)[:500]), user)}

    def get(self, request):
        ref = _ref(request.query_params.get('ref'))
        if not ref:
            return Response({'error': 'Club inconnu.'}, status=status.HTTP_400_BAD_REQUEST)
        return Response(self._answers(ref, request.user))

    def post(self, request):
        from .models import ClubBookingInfo
        ref = _ref(request.data.get('ref'))
        if not ref:
            return Response({'error': 'Club inconnu.'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            data = clean(request.data)
        except Invalid as exc:
            return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        with transaction.atomic():
            ClubBookingInfo.objects.update_or_create(club_ref=ref, user=request.user, defaults=data)
        return Response(self._answers(ref, request.user), status=status.HTTP_201_CREATED)

    def delete(self, request):
        from .models import ClubBookingInfo
        ref = _ref(request.query_params.get('ref'))
        if not ref:
            return Response({'error': 'Club inconnu.'}, status=status.HTTP_400_BAD_REQUEST)
        ClubBookingInfo.objects.filter(club_ref=ref, user=request.user).delete()
        return Response(self._answers(ref, request.user))


class ClubBookingInfoBulkView(APIView):
    """GET ?refs=a,b,c (200 au plus) : la réponse la plus confirmée de chaque club qui en a une (onglets Playtomic et
    Anybuddy de la carte, liens de réservation)."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from .models import ClubBookingInfo
        refs = [r for r in (_ref(x) for x in str(request.query_params.get('refs') or '').split(',')[:200]) if r]
        by_ref = {}
        for e in ClubBookingInfo.objects.filter(club_ref__in=refs)[:5000]:
            by_ref.setdefault(e.club_ref, []).append(e)
        clubs = {}
        for ref, entries in by_ref.items():
            best = summary(entries)[0]
            clubs[ref] = {k: best[k] for k in ('method', 'url', 'phone', 'system', 'release_days', 'release_minutes', 'votes')}
        return Response({'clubs': clubs})
