"""Centres de padel du répertoire Sirene (INSEE, Licence Ouverte 2.0), par l'API publique Recherche d'entreprises
(recherche-entreprises.api.gouv.fr, sans clé, 7 requêtes par seconde au plus).

Module autonome (sans Django), comme opendata.py et res_clubs.py.

Sirene décrit des entreprises, pas des terrains : l'adresse d'un siège est souvent celle d'un bureau, d'un comptable,
voire d'un logement. On ne garde donc comme club que ce qui ressemble à un lieu de jeu :
  - une société (pas d'entrepreneur individuel, pas d'association : leur adresse est souvent celle d'une personne) ;
  - en activité, avec une activité sportive (93.11Z gestion d'installations, 93.12Z, 93.13Z, 93.19Z) ;
  - un établissement secondaire (ouvert sur le lieu de jeu), ou un siège situé en zone d'activité ou commerciale ;
  - jamais une adresse d'appartement, de lotissement, de boîte postale ou de domiciliation.
Les autres établissements « padel » servent seulement à compléter (nom, adresse) un club déjà connu à moins de 300 m.

Mention de la source affichée dans l'app : « Répertoire Sirene (INSEE) ».
"""
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request

try:
    from . import res_clubs
except ImportError:  # outil hors Django (padelup/tools)
    import res_clubs

API = 'https://recherche-entreprises.api.gouv.fr/search'
SOURCE = 'Répertoire Sirene (INSEE), Licence Ouverte 2.0'
USER_AGENT = res_clubs.USER_AGENT
SPORT_NAF = ('93.11Z', '93.12Z', '93.13Z', '93.19Z')
PREFIX = 'sirene/'
ID_RE = re.compile(r'sirene/(\d{14})')

_BUSINESS_AREA = re.compile(r"\b(ZA|ZI|ZAC|ZAE|ZONE|PARC D.ACTIVITES?|PARC D.AFFAIRES|CENTRE COMMERCIAL|C\.? ?CIAL|COMPLEXE|"
                            r"STADE|BASE DE LOISIRS|PARC DES SPORTS|ESPACE SPORTIF|HALLE|PADEL)\b")
_PRIVATE = re.compile(r"\b(APT|APPT|APPARTEMENT|LOTISSEMENT|LOT|RESIDENCE|RES|BAT|BATIMENT|ETAGE|ESC|BP|CS|CHEZ|"
                      r"DOMICILIATION|DOMICILIE)\b")


def ident(siret):
    return PREFIX + siret


def parse_id(value):
    m = ID_RE.fullmatch(value or '')
    return m.group(1) if m else None


def _get(params, timeout=30, retries=5):
    url = API + '?' + urllib.parse.urlencode(params)
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={'User-Agent': USER_AGENT, 'Accept': 'application/json'})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode('utf-8'))
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < retries:  # limite de débit : on attend, sans insister
                time.sleep(2 + 2 * attempt)
                continue
            raise
    return {}


def rows(company):
    """Établissements d'une entreprise qui correspondent à la recherche, à plat."""
    out = []
    for e in company.get('matching_etablissements') or []:
        out.append({
            'siret': e.get('siret') or '',
            'company': company.get('nom_raison_sociale') or company.get('nom_complet') or '',
            'full_name': company.get('nom_complet') or '',
            'signs': e.get('liste_enseignes') or [],
            'address': e.get('adresse') or '',
            'postcode': e.get('code_postal') or '',
            'city': e.get('libelle_commune') or '',
            'lat': e.get('latitude'), 'lon': e.get('longitude'),
            'open': e.get('etat_administratif') == 'A',
            'naf': e.get('activite_principale') or '',
            'legal': str(company.get('nature_juridique') or ''),
            'head_office': bool(e.get('est_siege')),
        })
    return out


def fetch_all(pause=0.25, max_pages=60):
    """Tous les établissements « padel » en activité, des quatre activités sportives (environ 40 requêtes)."""
    found = {}
    for naf in SPORT_NAF:
        page = 1
        while page <= max_pages:
            r = _get({'q': 'padel', 'activite_principale': naf, 'etat_administratif': 'A', 'per_page': 25, 'page': page})
            for c in r.get('results') or []:
                for row in rows(c):
                    found[row['siret']] = row
            if page >= (r.get('total_pages') or 1):
                break
            page += 1
            time.sleep(pause)
    return list(found.values())


def fetch_establishment(siret, timeout=12):
    if not re.fullmatch(r'\d{14}', siret or ''):
        return None
    r = _get({'q': siret, 'per_page': 5}, timeout=timeout, retries=1)
    for c in r.get('results') or []:
        for row in rows(c):
            if row['siret'] == siret:
                return row
    return None


def _name(row):
    """Le nom affiché : l'enseigne « padel » de l'établissement, sinon le nom commercial « padel » de l'entreprise
    (« COPAINS COMPANY (ALL IN PADEL) » → « All In Padel »), sinon sa raison sociale."""
    company = re.sub(r'\s*\(.*$', '', row['company']).strip()
    extra = [p.strip() for p in re.split(r'[();]', row['full_name'])[1:] if p.strip()]
    candidates = [*row['signs'], company, *extra]
    best = next((c for c in candidates if 'PADEL' in c.upper()), '') or next((c for c in row['signs'] if c.strip()), '') or company
    return res_clubs.nice_name(best or row['full_name'])[:200]


def _located(row):
    try:
        return float(row['lat']), float(row['lon'])
    except (TypeError, ValueError):
        return None


def is_padel(row):
    return 'PADEL' in ' '.join([row['company'], row['full_name'], *row['signs']]).upper()


def is_venue(row):
    """Un lieu de jeu probable (voir le commentaire du module)."""
    if not (row['open'] and row['naf'] in SPORT_NAF and row['legal'].startswith('5') and is_padel(row) and _located(row)):
        return False
    address = row['address'].upper()
    if _PRIVATE.search(address):
        return False
    return not row['head_office'] or bool(_BUSINESS_AREA.search(address))


def can_complete(row):
    """Assez sûr pour donner un nom à un club déjà connu tout près (siège compris, pas d'entrepreneur individuel)."""
    return row['open'] and row['naf'] in SPORT_NAF and row['legal'] != '1000' and is_padel(row) and bool(_located(row))


def to_club(row):
    lat, lon = _located(row)
    street = row['address']
    tail = f" {row['postcode']} {row['city']}".upper()
    if street.upper().endswith(tail.upper()):
        street = street[: -len(tail)]
    return {
        'id': ident(row['siret']), 'name': _name(row), 'lat': round(lat, 6), 'lon': round(lon, 6),
        'courts': 0, 'indoor': 0, 'outdoor': 0,
        'city': res_clubs.nice_name(row['city'])[:100], 'postcode': row['postcode'][:20],
        'street': res_clubs.nice_name(street.strip())[:200], 'country': 'FR',
        'website': '', 'phone': '', 'email': '', 'opening_hours': '',
    }


def split(all_rows):
    """(clubs à ajouter, clubs qui peuvent seulement en compléter d'autres)."""
    venues = [to_club(r) for r in all_rows if is_venue(r)]
    completers = [to_club(r) for r in all_rows if can_complete(r) and not is_venue(r)]
    return venues, completers
