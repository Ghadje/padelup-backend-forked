"""Clubs de padel repérés sur OpenStreetMap (données ODbL) : ajout dans PadelUp, par exemple pour y créer un match.

Les clubs saisis à la main ne sont jamais modifiés : seuls ceux qui viennent d'OSM (source = « osm ») sont mis à jour.
"""
from decimal import Decimal

from .models import Club


def save_osm_club(c, update=True, source='osm'):
    email = (c.get('email') or '').strip()
    defaults = {
        'name': (c.get('name') or 'Terrains de padel')[:200],
        'latitude': Decimal(str(round(float(c['lat']), 6))),
        'longitude': Decimal(str(round(float(c['lon']), 6))),
        'city': (c.get('city') or '')[:100],
        'postal_code': (c.get('postcode') or '')[:10],
        'address': (c.get('street') or '')[:500],
        'website': (c.get('website') or None),
        'phone': (c.get('phone') or '')[:20],
        'email': email if '@' in email else '',
        'amenities': ['Terrains couverts'] if c.get('indoor') else [],
        'source': source,
        # Pas de prix inventé : les valeurs par défaut (25-60 €) ne valent que pour les clubs saisis à la main.
        'price_min': Decimal('0'),
        'price_max': Decimal('0'),
    }
    club = Club.objects.filter(osm_id=c['id']).first()
    if club is None:
        return Club.objects.create(osm_id=c['id'], opening_hours={}, **defaults), True
    if update and club.source == source:
        for k, v in defaults.items():
            setattr(club, k, v)
        club.save()
    return club, False
