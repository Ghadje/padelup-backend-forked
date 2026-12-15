"""Fiche d'un club partenaire : informations obligatoires, facultatives, et pourcentage rempli.

Un club relié à un compte club n'accepte de réservations, de terrains et de planning qu'une fois ses
informations obligatoires remplies. Les clubs sans compte (OpenStreetMap, anciens clubs du dashboard)
ne sont pas concernés : rien ne change pour eux.
"""
from rest_framework import status
from rest_framework.response import Response

from . import slots as slot_rules

# (clé, libellé) dans l'ordre du formulaire du dashboard.
REQUIRED = [
    ('name', 'Nom du club'),
    ('address', 'Adresse'),
    ('postal_code', 'Code postal'),
    ('city', 'Ville'),
    ('location', 'Position sur la carte'),
    ('phone', 'Téléphone'),
    ('email', 'E-mail de contact'),
    ('opening_hours', "Horaires d'ouverture"),
]
OPTIONAL = [
    ('photo', 'Photo du club'),
    ('website', 'Site web'),
    ('amenities', 'Équipements'),
]


def _filled(club, key):
    if key == 'location':
        try:
            return abs(float(club.latitude)) > 0.0001 or abs(float(club.longitude)) > 0.0001
        except (TypeError, ValueError):
            return False
    if key == 'opening_hours':
        for value in (club.opening_hours or {}).values():
            try:
                if slot_rules.parse_ranges(value):
                    return True
            except ValueError:
                continue
        return False
    if key == 'photo':
        return bool(club.images) or bool(club.primary_photo)
    if key == 'amenities':
        return bool(club.amenities)
    return bool(str(getattr(club, key, '') or '').strip())


def completion(club):
    """{percent, complete, required: [{key, label, done}], optional: [...], missing: [libellés obligatoires]}."""
    required = [{'key': k, 'label': label, 'done': _filled(club, k)} for k, label in REQUIRED]
    optional = [{'key': k, 'label': label, 'done': _filled(club, k)} for k, label in OPTIONAL]
    done = sum(item['done'] for item in required + optional)
    return {
        'percent': round(100 * done / (len(required) + len(optional))),
        'complete': all(item['done'] for item in required),
        'required': required,
        'optional': optional,
        'missing': [item['label'] for item in required if not item['done']],
    }


def is_complete(club):
    return all(_filled(club, key) for key, _ in REQUIRED)


def accepts_activity(club):
    """Le club peut-il prendre des réservations, des terrains et un planning ?"""
    return (club.manager_id is None and not club.is_draft) or is_complete(club)


def incomplete_response(club):
    """Refus à renvoyer tant que la fiche n'est pas complète, ou None si elle l'est."""
    if accepts_activity(club):
        return None
    missing = completion(club)['missing']
    message = "Complétez d'abord la fiche de votre club. Il manque : " + ', '.join(missing) + '.'
    return Response(
        {'error': message, 'detail': message, 'code': 'club_profile_incomplete', 'missing': missing},
        status=status.HTTP_400_BAD_REQUEST,
    )


def publish_if_complete(club):
    """Une fiche en cours de création devient visible des joueurs dès qu'elle est complète."""
    if club.is_draft and is_complete(club):
        club.is_draft = False
        club.save(update_fields=['is_draft', 'updated_at'])
