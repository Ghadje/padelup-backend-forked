"""Espace club du dashboard : créneaux, exceptions au planning, actions sur les réservations, comptes club.

Un « compte club » est un utilisateur de rôle « manager » relié à un ou plusieurs clubs (Club.manager).
Il ne voit et ne modifie que ses clubs, leurs terrains et leurs réservations. Seuls les admins créent
ces comptes ; le club reçoit un lien pour choisir son mot de passe.
"""
import logging
from datetime import date as date_cls, timedelta

from django.conf import settings
from django.contrib.auth.models import User
from django.contrib.auth.password_validation import validate_password
from django.contrib.auth.tokens import default_token_generator
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.encoding import force_bytes, force_str
from django.utils.http import urlsafe_base64_decode, urlsafe_base64_encode
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle
from rest_framework.views import APIView

from . import slots as slot_rules
from .background import run_in_background
from .club_profile import accepts_activity, completion, incomplete_response, is_complete
from .booking_actions import (
    BookingActionError, cancel_booking, check_cancellable, check_refund, modify_booking, notify_cancelled,
    record_refund,
)
from .email_service import send_club_account_invitation, send_dashboard_password_reset
from .models import Booking, Club, Court, ScheduleException
from .serializers import BookingDetailSerializer, ScheduleExceptionSerializer
from .views import IsAdminUserRole, check_club_manager_permission, is_admin_user, is_manager_or_admin

logger = logging.getLogger(__name__)

MAX_CLOSURE_DAYS = 62


def _error(message, code=status.HTTP_400_BAD_REQUEST, **extra):
    return Response({'error': message, 'detail': message, **extra}, status=code)


def _action_error(exc):
    return _error(exc.message, exc.status_code, needs_confirmation=exc.needs_confirmation)


def _parse_day(value, default=None):
    if not value:
        return default
    try:
        return date_cls.fromisoformat(str(value))
    except ValueError:
        return None


# ============================================================================
# CRÉNEAUX
# ============================================================================

class ClubSlotsView(APIView):
    """GET /api/clubs/<club_id>/slots/?date=AAAA-MM-JJ[&court=<id>]

    Créneaux de chaque terrain du club ce jour-là. Public (l'app l'affiche aux joueurs) ; le gestionnaire
    du club et les admins voient en plus qui a réservé."""
    permission_classes = [AllowAny]

    def get(self, request, club_id):
        club = get_object_or_404(Club, pk=club_id)
        can_manage = check_club_manager_permission(request.user, club)
        if club.is_draft and not can_manage:
            return _error('Ce club est introuvable.', status.HTTP_404_NOT_FOUND)
        day = _parse_day(request.query_params.get('date'), default=timezone.localdate())
        if day is None:
            return _error('La date est illisible (format attendu : AAAA-MM-JJ).')

        accepting = accepts_activity(club)
        courts = club.courts.all().order_by('name', 'id')
        court_id = request.query_params.get('court')
        if court_id:
            courts = courts.filter(pk=court_id)
        if not accepting and not can_manage:
            # Fiche du club incomplète : aucun créneau proposé aux joueurs.
            courts = courts.none()

        exceptions, bookings = slot_rules.day_context(club, day)
        result = []
        for court in courts:
            slots = slot_rules.court_slots(court, day, exceptions, bookings)
            for slot in slots:
                booking = slot.pop('booking')
                if can_manage and booking is not None:
                    profile = getattr(booking.user, 'profile', None)
                    slot['booking'] = {
                        'id': booking.id,
                        'user_name': (profile.full_name if profile and profile.full_name else '') or booking.user.username,
                        'start_time': booking.start_time.strftime('%H:%M'),
                        'end_time': booking.end_time.strftime('%H:%M'),
                        'payment_status': booking.payment_status,
                    }
                if not can_manage:
                    slot.pop('exception_id', None)
            result.append({
                'id': court.id,
                'name': court.name,
                'court_type': court.court_type,
                'is_indoor': court.is_indoor,
                'is_available': court.is_available,
                'slot_duration': court.slot_duration,
                'slots': slots,
            })

        data = {'club': club.id, 'date': day.isoformat(), 'currency': club.currency, 'accepting_bookings': accepting,
                'courts': result}
        if can_manage:
            # Réservations du jour qui ne tombent pas pile sur un créneau (anciennes versions de l'app,
            # réservations déplacées) : le planning du dashboard les affiche aussi.
            data['bookings'] = [
                {
                    'id': b.id, 'court': b.court_id,
                    'start_time': b.start_time.strftime('%H:%M'), 'end_time': b.end_time.strftime('%H:%M'),
                    'user_name': (getattr(b.user, 'profile', None) and b.user.profile.full_name) or b.user.username,
                    'payment_status': b.payment_status,
                }
                for b in bookings
            ]
            data['exceptions'] = ScheduleExceptionSerializer(exceptions, many=True).data
        return Response(data)


# ============================================================================
# EXCEPTIONS AU PLANNING (fermetures, créneaux en plus)
# ============================================================================

class ScheduleExceptionListView(APIView):
    """GET/POST /api/clubs/<club_id>/schedule-exceptions/ (gestionnaire du club ou admin)."""
    permission_classes = [IsAuthenticated]

    def _club(self, request, club_id):
        club = get_object_or_404(Club, pk=club_id)
        if not check_club_manager_permission(request.user, club):
            return None
        return club

    def get(self, request, club_id):
        club = self._club(request, club_id)
        if club is None:
            return _error("Vous ne gérez pas ce club.", status.HTTP_403_FORBIDDEN)
        day_from = _parse_day(request.query_params.get('from'), default=timezone.localdate())
        day_to = _parse_day(request.query_params.get('to'))
        qs = club.schedule_exceptions.select_related('court').filter(date__gte=day_from)
        if day_to:
            qs = qs.filter(date__lte=day_to)
        return Response(ScheduleExceptionSerializer(qs[:500], many=True).data)

    def post(self, request, club_id):
        """Corps : kind (« closed » ou « extra »), date, date_to (fermeture sur plusieurs jours),
        court (vide = tous les terrains, fermeture seulement), start_time/end_time (vides = toute la
        journée, fermeture seulement), price (créneau en plus), reason."""
        club = self._club(request, club_id)
        if club is None:
            return _error("Vous ne gérez pas ce club.", status.HTTP_403_FORBIDDEN)
        refusal = incomplete_response(club)
        if refusal:
            return refusal

        data = request.data
        kind = data.get('kind')
        if kind not in ('closed', 'extra'):
            return _error('Choisissez une fermeture ou un créneau en plus.')

        court = None
        if data.get('court') not in (None, ''):
            court = Court.objects.filter(pk=data.get('court'), club=club).first()
            if court is None:
                return _error("Ce terrain n'appartient pas à ce club.")

        day = _parse_day(data.get('date'))
        if day is None:
            return _error('Indiquez une date valide.')
        day_to = _parse_day(data.get('date_to'), default=day) if kind == 'closed' else day
        if day_to is None or day_to < day:
            return _error('La date de fin doit être après la date de début.')
        if (day_to - day).days >= MAX_CLOSURE_DAYS:
            return _error(f'Une fermeture dure au plus {MAX_CLOSURE_DAYS} jours. Ajoutez-en une autre pour la suite.')
        if day < timezone.localdate():
            return _error('Cette date est déjà passée.')

        serializer = ScheduleExceptionSerializer(data={
            'kind': kind, 'court': court.id if court else None, 'date': day.isoformat(),
            'start_time': data.get('start_time') or None, 'end_time': data.get('end_time') or None,
            'price': data.get('price') if data.get('price') not in ('', None) else None,
            'reason': (data.get('reason') or '')[:200],
        })
        if not serializer.is_valid():
            return _error('Les heures ou le prix sont illisibles.', errors=serializer.errors)
        values = serializer.validated_data
        start, end = values.get('start_time'), values.get('end_time')

        if kind == 'extra':
            if court is None:
                return _error('Choisissez le terrain du créneau en plus.')
            if not (start and end):
                return _error('Indiquez l\'heure de début et de fin du créneau.')
        if (start is None) != (end is None):
            return _error('Indiquez l\'heure de début et l\'heure de fin, ou aucune pour toute la journée.')
        if start and end:
            s, e = slot_rules.to_minutes(start), slot_rules.to_minutes(end, is_end=True)
            if e <= s:
                return _error("L'heure de fin doit être après l'heure de début.")
            if kind == 'extra' and not (slot_rules.MIN_DURATION <= e - s <= slot_rules.MAX_DURATION):
                return _error('Un créneau dure entre 30 minutes et 4 heures.')
        if values.get('price') is not None and values['price'] < 0:
            return _error('Le prix doit être positif.')

        created = []
        with transaction.atomic():
            current = day
            while current <= day_to:
                created.append(ScheduleException.objects.create(
                    club=club, court=court, kind=kind, date=current, start_time=start, end_time=end,
                    price=values.get('price'), reason=values.get('reason', ''), created_by=request.user,
                ))
                current += timedelta(days=1)

        # Les réservations déjà prises sur une fermeture ne sont pas annulées automatiquement : le club
        # choisit pour chacune (prévenir le joueur, déplacer, annuler). On les lui signale.
        affected = []
        if kind == 'closed':
            qs = Booking.objects.filter(court__club=club, status='confirmed', date__gte=day, date__lte=day_to)
            if court:
                qs = qs.filter(court=court)
            for b in qs.select_related('court', 'user__profile'):
                if start and end:
                    bs, be = slot_rules.to_minutes(b.start_time), slot_rules.to_minutes(b.end_time, is_end=True)
                    if not (bs < slot_rules.to_minutes(end, is_end=True) and slot_rules.to_minutes(start) < be):
                        continue
                affected.append(b)

        return Response({
            'created': ScheduleExceptionSerializer(created, many=True).data,
            'affected_bookings': BookingDetailSerializer(affected, many=True).data,
        }, status=status.HTTP_201_CREATED)


class ScheduleExceptionDetailView(APIView):
    """DELETE /api/schedule-exceptions/<id>/ : rouvre (fermeture) ou retire (créneau en plus)."""
    permission_classes = [IsAuthenticated]

    def delete(self, request, exception_id):
        exc = get_object_or_404(ScheduleException.objects.select_related('club'), pk=exception_id)
        if not check_club_manager_permission(request.user, exc.club):
            return _error("Vous ne gérez pas ce club.", status.HTTP_403_FORBIDDEN)
        if exc.kind == 'extra' and exc.court_id and exc.start_time and exc.end_time:
            s, e = slot_rules.to_minutes(exc.start_time), slot_rules.to_minutes(exc.end_time, is_end=True)
            taken = Booking.objects.filter(court_id=exc.court_id, date=exc.date, status='confirmed')
            if any(slot_rules.to_minutes(b.start_time) == s and slot_rules.to_minutes(b.end_time, is_end=True) == e for b in taken):
                return _error('Ce créneau est réservé : annulez d\'abord la réservation.')
        exc.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


# ============================================================================
# ACTIONS DU CLUB SUR UNE RÉSERVATION
# ============================================================================

def _managed_booking(request, booking_id):
    booking = get_object_or_404(Booking.objects.select_related('court__club', 'user__profile'), pk=booking_id)
    if not check_club_manager_permission(request.user, booking.court.club):
        return None
    return booking


class BookingCancelView(APIView):
    """POST /api/bookings/<id>/cancel/ {reason, refund: {amount, method}} — par le club."""
    permission_classes = [IsAuthenticated]

    def post(self, request, booking_id):
        booking = _managed_booking(request, booking_id)
        if booking is None:
            return _error("Vous n'avez pas l'autorisation d'annuler cette réservation.", status.HTTP_403_FORBIDDEN)
        refund = request.data.get('refund') or None
        reason = request.data.get('reason', '')
        try:
            # Tout est contrôlé avant d'écrire : on n'annule pas pour échouer ensuite sur le remboursement.
            check_cancellable(booking)
            amount = None
            if refund:
                method = refund.get('method') or 'cash'
                amount = check_refund(booking, refund.get('amount'), method)
            with transaction.atomic():
                cancel_booking(booking, request.user, reason, notify=False)
                if amount:
                    booking, _ = record_refund(booking, request.user, amount, method,
                                               refund.get('reason') or reason, notify=False)
        except BookingActionError as exc:
            return _action_error(exc)
        booking.refresh_from_db()
        # Une seule notification au joueur : annulation, et remboursement s'il y en a un.
        notify_cancelled(booking, request.user, refund_amount=amount)
        return Response(BookingDetailSerializer(booking).data)


class BookingRefundView(APIView):
    """POST /api/bookings/<id>/refunds/ {amount, method, reason} — remboursement enregistré par le club."""
    permission_classes = [IsAuthenticated]

    def post(self, request, booking_id):
        booking = _managed_booking(request, booking_id)
        if booking is None:
            return _error("Vous n'avez pas l'autorisation de rembourser cette réservation.", status.HTTP_403_FORBIDDEN)
        try:
            booking, _ = record_refund(
                booking, request.user, request.data.get('amount'), request.data.get('method') or 'cash',
                request.data.get('reason', ''),
            )
        except BookingActionError as exc:
            return _action_error(exc)
        return Response(BookingDetailSerializer(booking).data, status=status.HTTP_201_CREATED)


def modify_booking_response(request, booking):
    """PATCH /api/bookings/<id>/ (appelé par BookingDetailView) : modification par le club."""
    try:
        booking = modify_booking(
            booking, request.user, request.data,
            can_use_court=lambda court: check_club_manager_permission(request.user, court.club),
            force=bool(request.data.get('force')),
        )
    except BookingActionError as exc:
        return _action_error(exc)
    return Response(BookingDetailSerializer(booking).data)


# ============================================================================
# COMPTES CLUB (admins)
# ============================================================================

def _dashboard_url():
    return getattr(settings, 'DASHBOARD_URL', 'https://www.padel-up.io').rstrip('/')


def password_link(user):
    uid = urlsafe_base64_encode(force_bytes(user.pk))
    token = default_token_generator.make_token(user)
    return f"{_dashboard_url()}/definir-mot-de-passe?uid={uid}&token={token}"


def _account_data(user):
    profile = getattr(user, 'profile', None)
    if not user.is_active:
        state = 'disabled'
    elif not user.has_usable_password():
        state = 'invited'
    else:
        state = 'active'
    clubs = [
        {'id': c.id, 'name': c.name, 'city': c.city, 'courts_count': c.courts.count(), 'is_draft': c.is_draft,
         'profile_percent': completion(c)['percent'], 'profile_complete': completion(c)['complete']}
        for c in user.managed_clubs.all().order_by('name')
    ]
    return {
        'id': user.id,
        'email': user.email,
        'full_name': profile.full_name if profile else '',
        'phone_number': profile.phone_number if profile else '',
        'is_active': user.is_active,
        'state': state,
        'last_login': user.last_login,
        'date_joined': user.date_joined,
        # Un compte gère un seul club ; « clubs » reste pour les comptes créés avant cette règle.
        'club': clubs[0] if clubs else None,
        'clubs': clubs,
    }


def _club_from(data, account=None):
    """Club choisi pour un compte (club_id, ou club_ids d'un seul élément), ou un message d'erreur.

    Un compte gère un seul club et un club a un seul compte : le club doit être libre, ou déjà relié
    à ce même compte."""
    raw = data.get('club_id')
    if raw in (None, '') and data.get('club_ids') not in (None, ''):
        ids = data.get('club_ids')
        ids = ids if isinstance(ids, (list, tuple)) else [ids]
        if len(ids) > 1:
            return None, 'Un compte club gère un seul club.'
        raw = ids[0] if ids else None
    if raw in (None, ''):
        return None, 'Choisissez le club de ce compte.'
    try:
        club = Club.objects.select_related('manager').get(pk=int(raw))
    except (Club.DoesNotExist, TypeError, ValueError):
        return None, 'Ce club est introuvable.'
    if club.manager_id and (account is None or club.manager_id != account.id):
        return None, (f'Ce club a déjà un compte club ({club.manager.email}). '
                      'Modifiez ce compte ou supprimez-le d\'abord.')
    return club, None


def _drop_abandoned_drafts(clubs):
    """Une fiche créée par une invitation et jamais publiée, sans terrain, n'a plus de raison d'exister
    quand son compte part ou change de club."""
    for old in clubs:
        if old.is_draft and not old.courts.exists():
            old.delete()


def _attach_club(user, club):
    """Le compte gère ce club, et lui seul ; le club passe partenaire."""
    previous = list(Club.objects.filter(manager=user).exclude(pk=club.pk))
    Club.objects.filter(pk__in=[c.pk for c in previous]).update(manager=None)
    _drop_abandoned_drafts(previous)
    club.manager = user
    club.is_partner = True
    club.save(update_fields=['manager', 'is_partner', 'updated_at'])


def _send_invitation(user):
    link = password_link(user)
    clubs = list(user.managed_clubs.all())
    run_in_background(send_club_account_invitation, user, link, clubs,
                      complete_profile=any(not is_complete(c) for c in clubs))
    return link


class ClubAccountListView(APIView):
    """GET/POST /api/admin/club-accounts/ — admins seulement."""
    permission_classes = [IsAdminUserRole]

    def get(self, request):
        users = (
            User.objects.filter(profile__role='manager', is_staff=False, is_superuser=False)
            .select_related('profile').prefetch_related('managed_clubs').order_by('-date_joined')
        )
        return Response([_account_data(u) for u in users])

    def post(self, request):
        """Corps : email, full_name, phone_number, send_invite, et soit club_id (club existant sans compte),
        soit new_club {name, city} : un club qui n'est pas encore dans PadelUp. Sa fiche est alors créée
        vide, cachée aux joueurs, et le club la complète à sa première connexion."""
        email = (request.data.get('email') or '').strip().lower()
        full_name = (request.data.get('full_name') or '').strip()
        if not email or '@' not in email:
            return _error('Indiquez une adresse e-mail valide.')
        if User.objects.filter(Q(email__iexact=email) | Q(username__iexact=email)).exists():
            return _error(
                'Un compte existe déjà avec cette adresse e-mail. Utilisez une autre adresse pour le compte club '
                '(un compte joueur ne peut pas devenir un compte club).'
            )
        new_club = request.data.get('new_club') or None
        club = None
        if new_club:
            if not isinstance(new_club, dict) or not (new_club.get('name') or '').strip():
                return _error('Indiquez le nom du club.')
        else:
            club, err = _club_from(request.data)
            if err:
                return _error(err)

        with transaction.atomic():
            if club is not None:
                # Verrou : deux admins ne peuvent pas donner le même club à deux comptes en même temps.
                club = Club.objects.select_for_update().get(pk=club.pk)
                if club.manager_id:
                    return _error('Ce club vient de recevoir un compte club. Rechargez la liste.')
            user = User(username=email[:150], email=email, is_active=True)
            user.set_unusable_password()
            user.save()
            profile = user.profile
            profile.role = 'manager'
            profile.full_name = full_name[:255]
            profile.phone_number = (request.data.get('phone_number') or '').strip()[:15]
            profile.is_verified = True
            profile.is_completed = True
            profile.save()
            if club is None:
                # Fiche vide : le club la remplit lui-même (adresse, téléphone, horaires…).
                club = Club.objects.create(
                    name=new_club['name'].strip()[:200], city=(new_club.get('city') or '').strip()[:100],
                    address='', postal_code='', latitude=0, longitude=0, phone='', email=email,
                    opening_hours={}, source='manual', is_draft=True,
                )
            _attach_club(user, club)

        link = _send_invitation(user) if request.data.get('send_invite', True) else password_link(user)
        data = _account_data(user)
        data['invite_link'] = link
        return Response(data, status=status.HTTP_201_CREATED)


class ClubAccountDetailView(APIView):
    """PATCH/DELETE /api/admin/club-accounts/<id>/ — admins seulement."""
    permission_classes = [IsAdminUserRole]

    def _get(self, user_id):
        return get_object_or_404(
            User.objects.select_related('profile'), pk=user_id, profile__role='manager', is_staff=False, is_superuser=False,
        )

    def patch(self, request, user_id):
        """Corps (tout facultatif) : email, full_name, phone_number, club_id, is_active."""
        user = self._get(user_id)
        data = request.data

        # Tout est vérifié avant d'écrire, pour ne jamais enregistrer une modification à moitié.
        email = None
        if 'email' in data:
            email = (data.get('email') or '').strip().lower()
            if not email or '@' not in email:
                return _error('Indiquez une adresse e-mail valide.')
            if User.objects.filter(Q(email__iexact=email) | Q(username__iexact=email)).exclude(pk=user.pk).exists():
                return _error('Un autre compte utilise déjà cette adresse e-mail.')
        club = None
        if 'club_id' in data or 'club_ids' in data:
            club, err = _club_from(data, account=user)
            if err:
                return _error(err)

        with transaction.atomic():
            if email is not None:
                if user.username.lower() == (user.email or '').lower():
                    user.username = email[:150]
                user.email = email
            if 'is_active' in data:
                user.is_active = bool(data.get('is_active'))
            user.save()
            profile = user.profile
            if 'full_name' in data:
                profile.full_name = (data.get('full_name') or '').strip()[:255]
            if 'phone_number' in data:
                profile.phone_number = (data.get('phone_number') or '').strip()[:15]
            profile.save()
            if club is not None:
                _attach_club(user, club)
        if not user.is_active:
            # Déconnecte le compte désactivé de toutes ses sessions.
            from rest_framework.authtoken.models import Token
            Token.objects.filter(user=user).delete()
        return Response(_account_data(user))

    def delete(self, request, user_id):
        user = self._get(user_id)
        clubs = list(user.managed_clubs.all())
        user.delete()  # Le club reste, sans compte (Club.manager SET_NULL)…
        _drop_abandoned_drafts(clubs)  # …sauf une fiche vide créée par l'invitation.
        return Response(status=status.HTTP_204_NO_CONTENT)


class ClubAccountInviteView(APIView):
    """POST /api/admin/club-accounts/<id>/invite/ : renvoie le lien pour choisir un mot de passe."""
    permission_classes = [IsAdminUserRole]

    def post(self, request, user_id):
        user = get_object_or_404(User, pk=user_id, profile__role='manager')
        if not user.is_active:
            return _error("Ce compte est désactivé : réactivez-le avant d'envoyer un lien.")
        return Response({'invite_link': _send_invitation(user), 'email': user.email})


# ============================================================================
# MOT DE PASSE DU DASHBOARD (invitation, mot de passe oublié)
# ============================================================================

def _user_from_link(uid, token):
    try:
        user = User.objects.get(pk=force_str(urlsafe_base64_decode(uid or '')))
    except (User.DoesNotExist, ValueError, TypeError, OverflowError):
        return None
    if not default_token_generator.check_token(user, token or ''):
        return None
    return user


class SetPasswordView(APIView):
    """GET ?uid=&token= : le lien est-il valable ? POST {uid, token, password} : choisit le mot de passe."""
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        user = _user_from_link(request.query_params.get('uid'), request.query_params.get('token'))
        if user is None or not user.is_active:
            return Response({'valid': False})
        return Response({'valid': True, 'email': user.email, 'full_name': user.profile.full_name,
                         'first_time': not user.has_usable_password()})

    def post(self, request):
        user = _user_from_link(request.data.get('uid'), request.data.get('token'))
        if user is None:
            return _error('Ce lien a expiré ou a déjà servi. Demandez un nouveau lien.')
        if not user.is_active:
            return _error('Ce compte est désactivé.')
        password = request.data.get('password') or ''
        try:
            validate_password(password, user)
        except ValidationError as exc:
            return _error(' '.join(exc.messages))
        user.set_password(password)
        user.save(update_fields=['password'])
        return Response({'message': 'Mot de passe enregistré. Vous pouvez vous connecter.', 'email': user.email})


class PasswordResetThrottle(AnonRateThrottle):
    rate = '5/hour'


class DashboardPasswordResetView(APIView):
    """POST {email} : envoie un lien de nouveau mot de passe aux comptes club et admin.

    La réponse est la même que l'adresse existe ou non, pour ne pas révéler qui a un compte."""
    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [PasswordResetThrottle]

    def post(self, request):
        email = (request.data.get('email') or '').strip()
        if email:
            user = User.objects.filter(email__iexact=email, is_active=True).select_related('profile').first()
            if user is not None and is_manager_or_admin(user):
                run_in_background(send_dashboard_password_reset, user, password_link(user))
        return Response({'message': 'Si un compte du dashboard utilise cette adresse, un lien vient de lui être envoyé.'})
