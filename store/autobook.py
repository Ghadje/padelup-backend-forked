"""PadelUp+ : la réservation auto est payante (abonnement App Store ou Google Play, au mois ou à l'année) ; les
AUTOBOOK_FREE premières réservations auto sont offertes. Tout le reste de l'app reste gratuit (créneaux libres,
réservation assistée, « Comment réserver ici ? »).

iPhone : l'app envoie la transaction signée par Apple (StoreKit 2) ; le serveur la vérifie (store/apple.py). Les
renouvellements, expirations et remboursements arrivent aussi par les notifications serveur d'Apple (App Store Server
Notifications V2, à régler dans App Store Connect vers /api/store/apple/notifications/).

Android : l'app envoie le jeton d'achat Google Play ; le serveur relit l'abonnement chez Google et confirme l'achat
(store/google.py). Les renouvellements et remboursements arrivent par les notifications Google Play (Pub/Sub, à régler
vers /api/store/google/notifications/?token=<GOOGLE_PLAY_RTDN_TOKEN>).

Un abonnement appartient au compte PadelUp : acheté sur iPhone, il vaut aussi sur Android, et inversement.
"""
import hmac
from datetime import datetime, timezone as dt_timezone

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from . import apple, google
from .models import AutoBookingUse, StoreSubscription


def _paused():
    """PadelUp+ en pause (settings.PADELUP_PLUS) : 404, l'app ne montre plus l'abonnement et ne bloque rien."""
    if settings.PADELUP_PLUS:
        return None
    return Response({'error': 'PadelUp+ est en pause : la réservation auto est gratuite.'}, status=status.HTTP_404_NOT_FOUND)


def _ms(value):
    return datetime.fromtimestamp(value / 1000, tz=dt_timezone.utc) if value else None


def products_for(bundle_id):
    return list(settings.AUTOBOOK_PRODUCTS.get(bundle_id or '', ()))


def all_products():
    return {p for ids in settings.AUTOBOOK_PRODUCTS.values() for p in ids}


def active_subscription(user, now=None):
    now = now or timezone.now()
    return (StoreSubscription.objects.filter(user=user, revoked_at__isnull=True, expires_at__gt=now)
            .order_by('-expires_at').first())


def state(user, bundle_id=None):
    sub = active_subscription(user)
    used = AutoBookingUse.objects.filter(user=user, free=True).count()
    free_total = settings.AUTOBOOK_FREE
    free_left = max(0, free_total - used)
    return {
        'subscribed': sub is not None,
        'plan': sub.product_id if sub else None,
        'expires_at': sub.expires_at if sub else None,
        'free_total': free_total,
        'free_used': min(used, free_total),
        'free_left': free_left,
        'can_autobook': sub is not None or free_left > 0,
        'account_token': str(apple.account_token(user)),
        'products': products_for(bundle_id),
    }


def apply_transaction(tx, user=None):
    """Enregistre (ou met à jour) l'abonnement d'une transaction vérifiée (Apple, ou Google : tx['store']). Sans `user`
    (notification d'Apple ou de Google), seul un abonnement déjà connu est mis à jour. Renvoie l'abonnement, ou lève
    apple.PurchaseError."""
    if tx.get('productId') not in products_for(tx.get('bundleId')):
        raise apple.PurchaseError("Cet achat n'est pas l'abonnement PadelUp+.")
    original = str(tx.get('originalTransactionId') or tx.get('transactionId') or '')
    if not original:
        raise apple.PurchaseError('Achat illisible.')
    if user is not None:
        token = tx.get('appAccountToken')
        if token and str(token).lower() != str(apple.account_token(user)).lower():
            raise apple.PurchaseError('Cet abonnement a été acheté avec un autre compte PadelUp.')
    from_google = tx.get('store') == 'google'
    purchase_token = str(tx.get('purchaseToken') or '')
    expires = _ms(tx.get('expiresDate'))
    revoked = _ms(tx.get('revocationDate'))
    with transaction.atomic():
        subs = StoreSubscription.objects.select_for_update()
        sub = subs.filter(original_transaction_id=original).first()
        if sub is None and from_google and purchase_token:
            sub = subs.filter(store='google', purchase_token=purchase_token).first()
        if sub is None:
            if user is None:
                return None
            sub = StoreSubscription(user=user, original_transaction_id=original)
        elif user is not None and sub.user_id != user.id:
            raise apple.PurchaseError('Cet abonnement est déjà lié à un autre compte PadelUp.')
        sub.store = 'google' if from_google else 'apple'
        if purchase_token:
            sub.purchase_token = purchase_token
        sub.product_id = tx['productId']
        sub.bundle_id = tx.get('bundleId') or ''
        sub.environment = tx.get('environment') or ''
        sub.last_transaction_id = str(tx.get('transactionId') or '')
        if from_google:
            # Google : l'état vient d'être relu chez Google, il fait foi (jamais une transaction en retard).
            if expires:
                sub.expires_at = expires
        # Apple : une transaction plus ancienne (renvoyée en retard) ne raccourcit pas l'abonnement.
        elif expires and (sub.expires_at is None or expires > sub.expires_at or revoked):
            sub.expires_at = expires
        sub.revoked_at = revoked
        sub.save()
    return sub


class AutoBookingAccessView(APIView):
    """GET ?bundle= : abonnement en cours, réservations offertes restantes, produits à vendre pour cette app."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        if (paused := _paused()) is not None:
            return paused
        return Response(state(request.user, request.query_params.get('bundle')))


class AutoBookingSubscriptionView(APIView):
    """POST : achat, restauration ou renouvellement vu par l'app. Chaque achat est vérifié ; les autres produits sont
    ignorés.
    - iPhone : {"signed_transactions": ["<JWS StoreKit 2>", …], "bundle": "<bundle>"} ;
    - Android : {"purchase_tokens": ["<jeton Google Play>", …], "bundle": "<package>"} : relu chez Google, puis confirmé."""
    permission_classes = [IsAuthenticated]

    def post(self, request):
        if (paused := _paused()) is not None:
            return paused
        items = request.data.get('signed_transactions')
        if items is None and request.data.get('signed_transaction'):
            items = [request.data.get('signed_transaction')]
        tokens = request.data.get('purchase_tokens')
        items = items if isinstance(items, list) else []
        tokens = tokens if isinstance(tokens, list) else []
        if not items and not tokens:
            return Response({'error': 'Aucun achat à vérifier.'}, status=status.HTTP_400_BAD_REQUEST)
        errors = []
        for jws in items[:20]:
            try:
                tx = apple.verify_signed_transaction(jws)
                if tx.get('productId') in all_products():
                    apply_transaction(tx, request.user)
            except apple.PurchaseError as e:
                errors.append(str(e))
        package = request.data.get('bundle')
        for token in tokens[:20]:
            try:
                tx = google.fetch_subscription(package, token)
                if tx.get('productId') in all_products():
                    apply_transaction(tx, request.user)
                    # Confirmé seulement une fois payé (pas pendant un paiement en attente) et lié à ce compte.
                    if not tx.get('acknowledged') and tx.get('expiresDate'):
                        google.acknowledge(package, tx['productId'], token)
            except apple.PurchaseError as e:
                errors.append(str(e))
        body = state(request.user, request.data.get('bundle'))
        if errors and not body['subscribed']:
            return Response({**body, 'error': errors[0]}, status=status.HTTP_400_BAD_REQUEST)
        return Response(body)


class AutoBookingUseView(APIView):
    """POST {"key", "club", "provider", "start"} : une réservation auto vient d'être payée. Comptée une seule fois
    (même clé) ; offerte tant qu'il en reste, sinon il faut l'abonnement (402)."""
    permission_classes = [IsAuthenticated]

    def post(self, request):
        if (paused := _paused()) is not None:
            return paused
        key = str(request.data.get('key') or '').strip()[:200]
        if not key:
            return Response({'error': 'Réservation inconnue.'}, status=status.HTTP_400_BAD_REQUEST)
        user = request.user
        start = parse_datetime(str(request.data.get('start') or '')) if request.data.get('start') else None
        with transaction.atomic():
            # Verrou sur le compte : deux réservations en même temps ne prennent pas la même place offerte.
            type(user).objects.select_for_update().filter(pk=user.pk).first()
            if AutoBookingUse.objects.filter(user=user, key=key).exists():
                return Response({**state(user), 'counted': False})
            subscribed = active_subscription(user) is not None
            free_left = settings.AUTOBOOK_FREE - AutoBookingUse.objects.filter(user=user, free=True).count()
            if not subscribed and free_left <= 0:
                return Response({**state(user), 'error': 'Vos réservations auto offertes sont utilisées : abonnez-vous à '
                                 'PadelUp+ pour continuer.'}, status=status.HTTP_402_PAYMENT_REQUIRED)
            try:
                AutoBookingUse.objects.create(
                    user=user, key=key, club_name=str(request.data.get('club') or '')[:200],
                    provider=str(request.data.get('provider') or '')[:40], start=start, free=not subscribed)
            except IntegrityError:
                pass
        return Response({**state(user), 'counted': True})


class AppleNotificationsView(APIView):
    """Notifications serveur d'Apple (V2) : renouvellement, expiration, remboursement d'un abonnement PadelUp+.
    Ouverte sans connexion : seule une notification signée par Apple est prise en compte."""
    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request):
        try:
            kind, subtype, tx = apple.verify_notification(request.data.get('signedPayload'))
        except apple.PurchaseError as e:
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        if tx and tx.get('productId') in all_products():
            if kind in ('REFUND', 'REVOKE') and not tx.get('revocationDate'):
                tx = {**tx, 'revocationDate': int(timezone.now().timestamp() * 1000)}
            try:
                apply_transaction(tx)
            except apple.PurchaseError:
                pass
        return Response({'ok': True, 'type': kind, 'subtype': subtype})


class GoogleNotificationsView(APIView):
    """Notifications Google Play (RTDN, poussées par Pub/Sub) : renouvellement, résiliation, remboursement d'un
    abonnement PadelUp+. Ouverte sans connexion, protégée par le secret ?token= (GOOGLE_PLAY_RTDN_TOKEN). Le contenu
    n'est jamais cru : l'abonnement est relu chez Google. Réponse 503 si Google ne répond pas (Pub/Sub renvoie plus tard)."""
    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request):
        secret = getattr(settings, 'GOOGLE_PLAY_RTDN_TOKEN', '')
        if secret and not hmac.compare_digest(str(request.query_params.get('token') or ''), secret):
            return Response({'error': 'Notification refusée.'}, status=status.HTTP_403_FORBIDDEN)
        try:
            package, token, kind, what = google.parse_notification(request.data)
        except apple.PurchaseError as e:
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        if what == 'voided' and token:
            # Achat remboursé ou annulé par Google : l'accès s'arrête tout de suite.
            StoreSubscription.objects.filter(store='google', purchase_token=token, revoked_at__isnull=True).update(
                revoked_at=timezone.now())
        elif what == 'subscription' and token:
            try:
                tx = google.fetch_subscription(package, token)
                if tx.get('productId') in all_products():
                    if kind == google.SUBSCRIPTION_REVOKED:
                        tx = {**tx, 'revocationDate': int(timezone.now().timestamp() * 1000)}
                    apply_transaction(tx)
            except google.GoogleUnavailable as e:
                return Response({'error': str(e)}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
            except apple.PurchaseError:
                pass
        return Response({'ok': True, 'type': what, 'notification': kind})
