"""Actions sur une réservation : annulation, modification par le club, remboursement.

Utilisées par les vues joueur (annulation depuis l'app) et par l'espace club du dashboard. Chaque action
prévient l'autre partie : le joueur (notification push + e-mail) quand c'est le club qui agit, le
gestionnaire du club (notification dans le dashboard) quand c'est le joueur.
"""
import logging
from decimal import Decimal, InvalidOperation

from django.db import IntegrityError, transaction
from django.utils import timezone

from . import slots as slot_rules
from .background import run_in_background
from .email_service import french_date, send_booking_update_email
from .fcm_service import create_notification
from .models import Booking, BookingRefund, Court

logger = logging.getLogger(__name__)


class BookingActionError(Exception):
    """Refus à montrer tel quel. needs_confirmation : le club peut forcer (créneau hors horaires)."""

    def __init__(self, message, needs_confirmation=False, status_code=400):
        super().__init__(message)
        self.message = message
        self.needs_confirmation = needs_confirmation
        self.status_code = status_code


def _slot_text(booking):
    return f"le {booking.date.strftime('%d/%m/%Y')} à {booking.start_time.strftime('%H:%M')}"


def _player_name(user):
    profile = getattr(user, 'profile', None)
    return (profile.full_name if profile and profile.full_name else '') or user.username


def check_cancellable(booking):
    if booking.status == 'cancelled':
        raise BookingActionError('Cette réservation est déjà annulée.')
    if booking.status != 'confirmed':
        raise BookingActionError('Cette réservation est terminée : elle ne peut plus être annulée.')


def cancel_booking(booking, by_user, reason='', notify=True):
    """Annule une réservation confirmée et prévient l'autre partie (sauf notify=False)."""
    check_cancellable(booking)
    booking.status = 'cancelled'
    booking.cancelled_at = timezone.now()
    booking.cancelled_by = by_user
    booking.cancellation_reason = (reason or '').strip()[:300]
    booking.save(update_fields=['status', 'cancelled_at', 'cancelled_by', 'cancellation_reason', 'updated_at'])
    if notify:
        notify_cancelled(booking, by_user)
    return booking


def notify_cancelled(booking, by_user, refund_amount=None):
    """Annulation par le club : prévient le joueur (avec le remboursement s'il y en a un).
    Annulation par le joueur : prévient le gestionnaire du club dans le dashboard."""
    club = booking.court.club
    try:
        if by_user != booking.user:
            message = f"Le club {club.name} a annulé votre réservation {_slot_text(booking)}."
            if booking.cancellation_reason:
                message += f" Motif : {booking.cancellation_reason}"
            if refund_amount:
                message += f" Vous avez été remboursé de {refund_amount} {booking.currency}."
            create_notification(
                user=booking.user, notification_type='booking_cancelled', message=message, club=club,
                target='mobile', title='Réservation annulée', data={'booking_id': str(booking.id)},
            )
            run_in_background(send_booking_update_email, booking.user, booking, 'cancelled',
                              reason=booking.cancellation_reason, amount=refund_amount)
        elif club.manager:
            create_notification(
                user=club.manager, notification_type='booking_cancelled',
                message=f"Réservation annulée : {booking.court.name} {_slot_text(booking)} par {_player_name(booking.user)}.",
                club=club, target='dashboard', title='Réservation annulée',
            )
    except Exception:
        logger.exception('Booking cancellation notifications failed')


def _parse_amount(value):
    try:
        amount = Decimal(str(value).replace(',', '.')).quantize(Decimal('0.01'))
    except (InvalidOperation, ValueError, TypeError):
        raise BookingActionError('Le montant est illisible.')
    if amount <= 0:
        raise BookingActionError('Le montant doit être supérieur à zéro.')
    return amount


def check_refund(booking, amount, method):
    """Contrôle un remboursement sans l'enregistrer ; renvoie le montant lu."""
    amount = _parse_amount(amount)
    if method not in dict(BookingRefund.METHOD_CHOICES):
        raise BookingActionError('Moyen de remboursement inconnu.')
    total = booking.total_amount or Decimal('0')
    already = booking.refunded_amount or Decimal('0')
    if total > 0 and already + amount > total:
        left = total - already
        if left <= 0:
            raise BookingActionError('Cette réservation est déjà entièrement remboursée.')
        raise BookingActionError(f'Le remboursement dépasse le prix de la réservation : {left} {booking.currency} au plus.')
    return amount


def record_refund(booking, by_user, amount, method='cash', reason='', notify=True):
    """Enregistre un remboursement fait par le club et met à jour le statut de paiement."""
    with transaction.atomic():
        booking = Booking.objects.select_for_update().select_related('court__club', 'user').get(pk=booking.pk)
        amount = check_refund(booking, amount, method)
        total = booking.total_amount or Decimal('0')
        already = booking.refunded_amount or Decimal('0')
        refund = BookingRefund.objects.create(
            booking=booking, amount=amount, method=method, reason=(reason or '').strip()[:300], created_by=by_user,
        )
        booking.refunded_amount = already + amount
        booking.payment_status = 'refunded' if total > 0 and booking.refunded_amount >= total else 'partially_refunded'
        booking.save(update_fields=['refunded_amount', 'payment_status', 'updated_at'])

    if notify:
        club = booking.court.club
        try:
            create_notification(
                user=booking.user, notification_type='booking_refunded',
                message=f"Le club {club.name} vous a remboursé {amount} {booking.currency} pour votre réservation {_slot_text(booking)}.",
                club=club, target='mobile', title='Remboursement', data={'booking_id': str(booking.id)},
            )
            run_in_background(send_booking_update_email, booking.user, booking, 'refunded',
                              reason=refund.reason, amount=amount)
        except Exception:
            logger.exception('Booking refund notifications failed')
    return booking, refund


def modify_booking(booking, by_user, data, can_use_court, force=False):
    """Déplace une réservation (terrain, date, heure, durée) et/ou change son prix.

    can_use_court(court) dit si l'auteur gère ce terrain. Hors horaires ou sur un créneau fermé, le
    changement n'est fait que si force est vrai (le club confirme). Les chevauchements sont toujours refusés."""
    from datetime import date as date_cls, time as time_cls

    if booking.status != 'confirmed':
        raise BookingActionError('Seule une réservation confirmée peut être modifiée.')

    court = booking.court
    if data.get('court') not in (None, '', booking.court_id):
        try:
            court = Court.objects.select_related('club').get(pk=int(data['court']))
        except (Court.DoesNotExist, TypeError, ValueError):
            raise BookingActionError('Ce terrain est introuvable.')
        if not can_use_court(court):
            raise BookingActionError("Vous ne pouvez déplacer une réservation que vers les terrains de vos clubs.", status_code=403)

    try:
        day = date_cls.fromisoformat(str(data['date'])) if data.get('date') else booking.date
        start_t = time_cls.fromisoformat(str(data['start_time'])[:5]) if data.get('start_time') else booking.start_time
    except ValueError:
        raise BookingActionError('La date ou l\'heure est illisible.')
    start = slot_rules.to_minutes(start_t)

    if data.get('duration'):
        try:
            end = start + int(data['duration'])
        except (TypeError, ValueError):
            raise BookingActionError('La durée est illisible.')
    elif data.get('end_time'):
        try:
            end = slot_rules.to_minutes(time_cls.fromisoformat(str(data['end_time'])[:5]), is_end=True)
        except ValueError:
            raise BookingActionError('L\'heure de fin est illisible.')
    else:
        end = start + booking.duration
    if end <= start or end > slot_rules.MIDNIGHT:
        raise BookingActionError('Le créneau doit finir après son début, et au plus tard à minuit.')
    if not (slot_rules.MIN_DURATION <= end - start <= slot_rules.MAX_DURATION):
        raise BookingActionError('La durée de la réservation doit être comprise entre 30 minutes et 4 heures.')

    now = timezone.localtime()
    if day < now.date() or (day == now.date() and start <= now.hour * 60 + now.minute):
        raise BookingActionError('Ce créneau est déjà passé. Veuillez en choisir un autre.')

    new_total = None
    if data.get('total_amount') not in (None, ''):
        try:
            new_total = Decimal(str(data['total_amount']).replace(',', '.')).quantize(Decimal('0.01'))
        except (InvalidOperation, ValueError):
            raise BookingActionError('Le prix est illisible.')
        if new_total < 0:
            raise BookingActionError('Le prix doit être positif.')
        if new_total < (booking.refunded_amount or 0):
            raise BookingActionError('Le prix ne peut pas être inférieur au montant déjà remboursé.')

    moved = (court.id, day, start, end) != (
        booking.court_id, booking.date, slot_rules.to_minutes(booking.start_time),
        slot_rules.to_minutes(booking.end_time, is_end=True),
    )
    if not moved and new_total is None:
        raise BookingActionError("Rien n'a changé.")

    if moved and not force:
        problem = slot_rules.check_bookable(court, day, start, end, now=now)
        if problem:
            raise BookingActionError(problem, needs_confirmation=True, status_code=409)

    previous = f"{french_date(booking.date)}, {booking.start_time.strftime('%H:%M')} - {booking.end_time.strftime('%H:%M')} ({booking.court.name})"
    old_duration = booking.duration
    try:
        with transaction.atomic():
            # Verrouille les terrains concernés pour que deux réservations ne prennent pas le même créneau.
            list(Court.objects.select_for_update().filter(pk__in={court.id, booking.court_id}).order_by('pk'))
            if moved and slot_rules.find_conflict(court, day, start, end, exclude_booking_id=booking.id):
                raise BookingActionError('Ce créneau est déjà réservé. Veuillez en choisir un autre.')
            booking.court = court
            booking.date = day
            booking.start_time = slot_rules.to_time(start)
            booking.end_time = slot_rules.to_time(end)
            booking.duration = end - start
            if new_total is not None:
                booking.total_amount = new_total
            elif booking.duration != old_duration:
                booking.calculate_total()
            booking.save()
    except IntegrityError:
        raise BookingActionError('Ce créneau est déjà réservé. Veuillez en choisir un autre.')

    if moved and by_user != booking.user:
        club = court.club
        try:
            create_notification(
                user=booking.user, notification_type='booking_updated',
                message=f"Le club {club.name} a déplacé votre réservation : {booking.court.name} {_slot_text(booking)}.",
                club=club, target='mobile', title='Réservation modifiée', data={'booking_id': str(booking.id)},
            )
            run_in_background(send_booking_update_email, booking.user, booking, 'rescheduled', previous=previous)
        except Exception:
            logger.exception('Booking change notifications failed')
    return booking
