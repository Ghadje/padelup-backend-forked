"""Créneaux des terrains : planning hebdomadaire + exceptions posées par le club.

Un terrain suit ses propres horaires (Court.schedule) ou, à défaut, ceux du club (Club.opening_hours),
au format {"monday": "08:00-23:00"} ; plusieurs plages se séparent par des virgules
("09:00-12:00, 14:00-22:00") et une valeur vide ou « fermé » ferme la journée. Un club sans aucun
horaire (clubs OpenStreetMap, anciens clubs) garde les heures que l'app proposait jusqu'ici, de 8 h à 23 h.

Les heures sont manipulées en minutes depuis minuit ; une fin à 00:00 ou 24:00 vaut 1440 (minuit).
"""
import datetime
import re
from decimal import Decimal

from django.utils import timezone

DAYS = ['monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday']
DEFAULT_HOURS = '08:00-23:00'
MIDNIGHT = 1440
MIN_DURATION = 30
MAX_DURATION = 240

_RANGE = re.compile(r'^\s*(\d{1,2})[:h](\d{2})\s*[-–à]\s*(\d{1,2})[:h](\d{2})\s*$')
_CLOSED_WORDS = {'', 'closed', 'fermé', 'ferme', 'fermée', 'none', '-'}


def to_minutes(t, is_end=False):
    """datetime.time → minutes ; une fin à 00:00 vaut minuit (1440)."""
    m = t.hour * 60 + t.minute
    if is_end and m == 0:
        return MIDNIGHT
    return m


def to_time(minutes):
    """Minutes → datetime.time ; minuit (1440) redevient 00:00."""
    minutes %= MIDNIGHT
    return datetime.time(minutes // 60, minutes % 60)


def fmt(minutes):
    return '24:00' if minutes == MIDNIGHT else f'{minutes // 60:02d}:{minutes % 60:02d}'


def parse_ranges(value):
    """"08:00-12:00, 14:00-00:00" → [(480, 720), (840, 1440)]. Lève ValueError si illisible."""
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        parts = [str(v) for v in value]
    else:
        text = str(value).strip()
        if text.lower() in _CLOSED_WORDS:
            return []
        parts = text.split(',')
    ranges = []
    for part in parts:
        if part.strip().lower() in _CLOSED_WORDS:
            continue
        m = _RANGE.match(part)
        if not m:
            raise ValueError(part)
        h1, m1, h2, m2 = (int(x) for x in m.groups())
        start, end = h1 * 60 + m1, h2 * 60 + m2
        if end == 0 or end == MIDNIGHT:
            end = MIDNIGHT
        if h1 > 23 or m1 > 59 or h2 > 24 or m2 > 59 or start >= end or end > MIDNIGHT:
            raise ValueError(part)
        ranges.append((start, end))
    return sorted(ranges)


def validate_hours(hours):
    """Contrôle un dictionnaire d'horaires ; renvoie le message d'erreur à montrer, ou None."""
    if not isinstance(hours, dict):
        return 'Les horaires sont illisibles.'
    for day, value in hours.items():
        if day not in DAYS:
            return f'Jour inconnu dans les horaires : {day}.'
        try:
            parse_ranges(value)
        except ValueError:
            return f'Horaires du {DAY_LABELS[day]} illisibles : « {value} ». Exemple : 08:00-23:00.'
    return None


DAY_LABELS = {
    'monday': 'lundi', 'tuesday': 'mardi', 'wednesday': 'mercredi', 'thursday': 'jeudi',
    'friday': 'vendredi', 'saturday': 'samedi', 'sunday': 'dimanche',
}


def opening_ranges(court, day):
    """Plages d'ouverture du terrain ce jour-là, en minutes."""
    key = DAYS[day.weekday()]
    hours = court.schedule if court.schedule else (court.club.opening_hours or {})
    if not hours:
        value = DEFAULT_HOURS
    else:
        value = hours.get(key, '')
    try:
        return parse_ranges(value)
    except ValueError:
        # Horaires mal saisis avant la validation : on retombe sur les heures par défaut plutôt que
        # de rendre le terrain introuvable.
        return parse_ranges(DEFAULT_HOURS)


def _overlaps(a_start, a_end, b_start, b_end):
    return a_start < b_end and b_start < a_end


def _exception_range(exc):
    if exc.start_time is None and exc.end_time is None:
        return 0, MIDNIGHT
    start = to_minutes(exc.start_time) if exc.start_time else 0
    end = to_minutes(exc.end_time, is_end=True) if exc.end_time else MIDNIGHT
    return start, end


def slot_price(court, day, start_minutes, duration):
    rate = Decimal(str(court.hourly_rate(day, to_time(start_minutes))))
    return (rate * Decimal(duration) / Decimal(60)).quantize(Decimal('0.01'))


def day_context(club, day):
    """Charge en deux requêtes les exceptions et réservations confirmées du club pour ce jour."""
    from .models import Booking, ScheduleException
    exceptions = list(ScheduleException.objects.filter(club=club, date=day))
    bookings = list(
        Booking.objects.filter(court__club=club, date=day, status='confirmed').select_related('user__profile')
    )
    return exceptions, bookings


def court_slots(court, day, exceptions, bookings, now=None):
    """Créneaux d'un terrain pour un jour : liste de dicts triés par heure de début.

    status : « free » (réservable), « booked », « closed » (fermé par le club) ou « past ».
    Chaque créneau porte la réservation qui l'occupe (« booking ») pour le dashboard ; la vue publique
    la retire."""
    now = now or timezone.localtime()
    duration = court.slot_duration or 60

    closures = [
        _exception_range(e) for e in exceptions
        if e.kind == 'closed' and (e.court_id is None or e.court_id == court.id)
    ]
    extras = [e for e in exceptions if e.kind == 'extra' and e.court_id == court.id and e.start_time and e.end_time]
    court_bookings = [b for b in bookings if b.court_id == court.id]

    slots = []
    for start, end in opening_ranges(court, day):
        t = start
        while t + duration <= end:
            slots.append({'start': t, 'end': t + duration, 'price': slot_price(court, day, t, duration), 'extra': False})
            t += duration
    for e in extras:
        s, en = to_minutes(e.start_time), to_minutes(e.end_time, is_end=True)
        price = e.price if e.price is not None else slot_price(court, day, s, en - s)
        slots.append({'start': s, 'end': en, 'price': price, 'extra': True, 'exception_id': e.id})

    if day < now.date():
        past_limit = MIDNIGHT + 1
    elif day == now.date():
        past_limit = now.hour * 60 + now.minute
    else:
        past_limit = -1

    out = []
    for slot in sorted(slots, key=lambda x: (x['start'], x['end'])):
        s, e = slot['start'], slot['end']
        booking = next(
            (b for b in court_bookings
             if _overlaps(s, e, to_minutes(b.start_time), to_minutes(b.end_time, is_end=True))),
            None,
        )
        if booking is not None:
            status = 'booked'
        elif s <= past_limit:
            status = 'past'
        elif not slot['extra'] and any(_overlaps(s, e, cs, ce) for cs, ce in closures):
            status = 'closed'
        elif not court.is_available:
            status = 'closed'
        else:
            status = 'free'
        out.append({
            'start': fmt(s),
            'end': fmt(e),
            'duration': e - s,
            'price': str(slot['price']),
            'status': status,
            'extra': slot['extra'],
            'exception_id': slot.get('exception_id'),
            'booking': booking,
        })
    return out


def find_conflict(court, day, start, end, exclude_booking_id=None):
    """Réservation confirmée qui chevauche [start, end) sur ce terrain, ou None. À appeler dans une
    transaction après avoir verrouillé le terrain (select_for_update), pour éviter deux réservations
    simultanées du même créneau."""
    from .models import Booking
    qs = Booking.objects.filter(court=court, date=day, status='confirmed')
    if exclude_booking_id:
        qs = qs.exclude(id=exclude_booking_id)
    for b in qs:
        if _overlaps(start, end, to_minutes(b.start_time), to_minutes(b.end_time, is_end=True)):
            return b
    return None


def check_bookable(court, day, start, end, now=None):
    """Raison pour laquelle un joueur ne peut pas réserver [start, end) ce jour-là, ou None.

    Le créneau doit tenir dans les horaires du terrain (ou correspondre à un créneau en plus), ne pas
    toucher une fermeture et ne pas être passé. Les chevauchements avec d'autres réservations sont
    vérifiés à part (find_conflict), sous verrou."""
    from .models import ScheduleException
    now = now or timezone.localtime()
    if not court.is_available:
        return "Ce terrain n'est pas réservable pour le moment."
    duration = end - start
    if duration < MIN_DURATION or duration > MAX_DURATION:
        return 'La durée de la réservation doit être comprise entre 30 minutes et 4 heures.'
    if day < now.date() or (day == now.date() and start <= now.hour * 60 + now.minute):
        return 'Ce créneau est déjà passé. Veuillez en choisir un autre.'

    exceptions = list(ScheduleException.objects.filter(club_id=court.club_id, date=day))
    is_extra = any(
        e.kind == 'extra' and e.court_id == court.id and e.start_time and e.end_time
        and to_minutes(e.start_time) == start and to_minutes(e.end_time, is_end=True) == end
        for e in exceptions
    )
    if is_extra:
        return None
    if not any(s <= start and end <= e for s, e in opening_ranges(court, day)):
        return "Ce créneau est en dehors des horaires d'ouverture du terrain."
    for e in exceptions:
        if e.kind == 'closed' and (e.court_id is None or e.court_id == court.id):
            cs, ce = _exception_range(e)
            if _overlaps(start, end, cs, ce):
                return 'Le club a fermé ce créneau. Veuillez en choisir un autre.'
    return None


def extra_slot_price(court, day, start, end):
    """Prix fixé par le club pour un créneau en plus qui correspond exactement à [start, end), ou None."""
    from .models import ScheduleException
    for e in ScheduleException.objects.filter(court=court, date=day, kind='extra').exclude(price=None):
        if e.start_time and e.end_time and to_minutes(e.start_time) == start and to_minutes(e.end_time, is_end=True) == end:
            return e.price
    return None
