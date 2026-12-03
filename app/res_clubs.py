"""Pistes de padel du Recensement des équipements sportifs (data ES, ministère des Sports), Licence Ouverte 2.0.

Module autonome (sans Django), comme opendata.py : utilisé par le serveur (ajout d'un club pour un match) et par
l'outil qui construit le fichier des clubs embarqué dans l'app (padelup/tools/zone_clubs.py).

Chaque fiche décrit une piste ; les pistes d'une même installation (inst_numero) forment un club. Le recensement
couvre surtout les équipements déclarés par les communes et les associations : il complète OpenStreetMap (environ
400 installations en France, dont les deux tiers absentes d'OSM), il ne le remplace pas.

Réutilisation libre, y compris commerciale, en citant la source : « Recensement des équipements sportifs, ministère
des Sports » (mention affichée dans l'app sur la fiche de ces clubs).
"""
import json
import math
import re
import urllib.parse
import urllib.request

API = 'https://equipements.sports.gouv.fr/api/explore/v2.1/catalog/datasets/data-es'
SOURCE = 'Recensement des équipements sportifs (ministère des Sports), Licence Ouverte 2.0'
PADEL_TYPE = 'Piste de padel'
USER_AGENT = 'PadelUp/2.0 (+https://github.com/padelup-ops/plie)'
FIELDS = ['inst_numero', 'inst_nom', 'equip_nom', 'inst_adresse', 'inst_cp', 'new_name', 'equip_coordonnees',
          'equip_nature', 'inst_hs_bool', 'equip_url']
PREFIX = 'res/'
ID_RE = re.compile(r'res/(I[0-9A-Z]{6,20})')
COVERED = {'Intérieur', 'Extérieur couvert'}
OPEN_AIR = {'Découvert', 'Découvrable'}
MERGE_RADIUS_M = 300

_SMALL_WORDS = {'de', 'du', 'des', 'la', 'le', 'les', 'et', 'en', 'au', 'aux', 'sur', 'sous', 'a', 'à'}


def ident(inst_numero):
    return PREFIX + inst_numero


def parse_id(value):
    """« res/I595080012 » → « I595080012 », sinon None."""
    m = ID_RE.fullmatch(value or '')
    return m.group(1) if m else None


def fetch(where, timeout=60):
    """Fiches du recensement (export JSON complet, sans pagination)."""
    query = urllib.parse.urlencode({'where': where, 'select': ','.join(FIELDS)})
    req = urllib.request.Request(f'{API}/exports/json?{query}', headers={'User-Agent': USER_AGENT, 'Accept': 'application/json'})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.loads(r.read().decode('utf-8'))
    return data if isinstance(data, list) else []


def fetch_all(timeout=120):
    return fetch(f'equip_type_name="{PADEL_TYPE}"', timeout=timeout)


def fetch_installation(inst_numero, timeout=12):
    if not re.fullmatch(r'I[0-9A-Z]{6,20}', inst_numero or ''):
        return []
    return fetch(f'equip_type_name="{PADEL_TYPE}" and inst_numero="{inst_numero}"', timeout=timeout)


def nice_name(name):
    """« COMPLEXE SPORTIF DU PARADIS » → « Complexe Sportif du Paradis » ; un nom déjà en casse mixte est gardé."""
    name = ' '.join((name or '').split())
    if not name or not name.isupper():
        return name
    words = name.lower().split(' ')
    out = []
    for i, w in enumerate(words):
        if i > 0 and w in _SMALL_WORDS:
            out.append(w)
        elif w[:2] in ("d'", "l'") and len(w) > 2:
            out.append(w[:2] + w[2:].capitalize())
        else:
            out.append('-'.join(p.capitalize() for p in w.split('-')))
    return ' '.join(out)


def _clean_url(value):
    value = (value or '').strip().split(';')[0].strip()
    if value and not value.startswith(('http://', 'https://')):
        value = 'https://' + value
    return value[:300]


def group(records):
    """Fiches → clubs (mêmes clés que opendata.group_clubs). Les installations hors service ou sans position sont
    ignorées. Le nombre de pistes est le nombre de fiches (le champ « nombre de pistes » est souvent faux)."""
    by_inst = {}
    for r in records:
        inst = r.get('inst_numero')
        coords = r.get('equip_coordonnees') or {}
        lat, lon = coords.get('lat'), coords.get('lon')
        if not inst or lat is None or lon is None or r.get('inst_hs_bool') == 'Oui':
            continue
        by_inst.setdefault(inst, []).append((r, float(lat), float(lon)))
    clubs = []
    for inst, items in by_inst.items():
        first = items[0][0]
        nature = [r.get('equip_nature') for r, _, _ in items]
        clubs.append({
            'id': ident(inst),
            'name': nice_name(first.get('inst_nom') or '')[:200],
            'lat': round(sum(lat for _, lat, _ in items) / len(items), 6),
            'lon': round(sum(lon for _, _, lon in items) / len(items), 6),
            'courts': len(items),
            'indoor': sum(1 for n in nature if n in COVERED),
            'outdoor': sum(1 for n in nature if n in OPEN_AIR),
            'city': (first.get('new_name') or '').strip()[:100],
            'postcode': (first.get('inst_cp') or '').strip()[:20],
            'street': ' '.join((first.get('inst_adresse') or '').split())[:200],
            'country': 'FR',
            'website': next((_clean_url(r.get('equip_url')) for r, _, _ in items if r.get('equip_url')), ''),
            'phone': '', 'email': '', 'opening_hours': '',
        })
    clubs.sort(key=lambda c: (c['lat'], c['lon']))
    return clubs


def distance_m(a, b):
    lat1, lon1, lat2, lon2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 2 * 6371000 * math.asin(math.sqrt(h))


def merge(clubs, extra, radius_m=MERGE_RADIUS_M, drop_prefixes=(PREFIX,), add=True):
    """Ajoute aux clubs ceux d'une source ouverte (recensement, Sirene) qui n'y sont pas (aucun club à moins de
    radius_m). Un club déjà connu tout près garde ses données et prend seulement ce qui lui manque (nom, adresse, site,
    nombre de pistes). Les clubs de cette source déjà présents (fichier construit plus tôt, préfixes drop_prefixes)
    sont d'abord retirés. add=False : la source sert seulement à compléter. Renvoie (clubs, ajoutés, complétés)."""
    base = [c for c in clubs if not str(c.get('id', '')).startswith(tuple(drop_prefixes))]
    grid = {}

    def cell(lat, lon):
        return int(math.floor(lat * 200)), int(math.floor(lon * 200))

    def index(c):
        grid.setdefault(cell(c['lat'], c['lon']), []).append(c)

    for c in base:
        index(c)

    def nearest(pt):
        cx, cy = cell(*pt)
        best, best_d = None, radius_m
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for c in grid.get((cx + dx, cy + dy), []):
                    d = distance_m(pt, (c['lat'], c['lon']))
                    if d <= best_d:
                        best, best_d = c, d
        return best

    added, completed = [], 0
    for r in extra:
        host = nearest((r['lat'], r['lon']))
        if host is None:
            if add:
                added.append(r)
                index(r)  # deux fiches d'un même lieu ne font qu'un club
            continue
        changed = False
        for key in ('name', 'city', 'postcode', 'street', 'website'):
            if not host.get(key) and r.get(key):
                host[key] = r[key]
                changed = True
        if not host.get('courts') and r.get('courts'):
            host['courts'] = r['courts']
            changed = True
        completed += changed
    return base + added, len(added), completed
