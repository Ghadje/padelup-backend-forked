"""Vérification des achats Google Play (abonnement PadelUp+ sur Android).

L'app envoie le jeton d'achat (purchaseToken) donné par Google Play. Le serveur demande l'état de l'abonnement à l'API
Google Play Developer (purchases.subscriptionsv2), avec un compte de service invité dans la Play Console, puis confirme
l'achat (acknowledge) : sans confirmation sous 3 jours, Google rembourse l'abonnement. Rien n'est cru de l'app : seul
l'état lu chez Google compte.

Réglages (variables d'environnement) :
- GOOGLE_PLAY_SERVICE_ACCOUNT_JSON : la clé JSON du compte de service (Google Cloud), en entier ;
- GOOGLE_PLAY_PACKAGES : identifiants des apps Android qui vendent PadelUp+ (com.padelup.padel_up) ;
- GOOGLE_PLAY_RTDN_TOKEN : secret ajouté à l'adresse des notifications Google Play (?token=…), conseillé.
"""
import base64
import hashlib
import json
import re
from datetime import datetime
from urllib.parse import quote

from django.conf import settings

from .apple import PurchaseError

SCOPE = 'https://www.googleapis.com/auth/androidpublisher'
API = 'https://androidpublisher.googleapis.com/androidpublisher/v3/applications'

# États d'un abonnement (subscriptionsv2) qui ne donnent pas encore accès : paiement en attente.
PENDING_STATES = {'SUBSCRIPTION_STATE_PENDING', 'SUBSCRIPTION_STATE_PENDING_PURCHASE_CANCELED'}

# Type de notification Google Play (RTDN) : abonnement révoqué (remboursé), l'accès est retiré tout de suite.
SUBSCRIPTION_REVOKED = 12


class GoogleUnavailable(PurchaseError):
    """Google Play ne répond pas : à réessayer plus tard (une notification est alors renvoyée par Google)."""


_session = None


def accepted_packages():
    return set(getattr(settings, 'GOOGLE_PLAY_PACKAGES', []))


def _authorized_session():
    """Session HTTP signée avec le compte de service (jeton OAuth renouvelé tout seul)."""
    global _session
    if _session is None:
        raw = (getattr(settings, 'GOOGLE_PLAY_SERVICE_ACCOUNT_JSON', '') or '').strip()
        if not raw:
            raise PurchaseError('Achats Google Play pas encore activés sur ce serveur (compte de service manquant).')
        try:
            from google.auth.transport.requests import AuthorizedSession
            from google.oauth2 import service_account

            credentials = service_account.Credentials.from_service_account_info(json.loads(raw), scopes=[SCOPE])
        except Exception as e:
            raise PurchaseError('Achats Google Play indisponibles : clé du compte de service illisible.') from e
        _session = AuthorizedSession(credentials)
    return _session


_RFC3339 = re.compile(r'^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d+)?(Z|[+-]\d\d:\d\d)$')


def _ms(value):
    """« 2026-12-09T10:00:00.123456789Z » (format de Google) → millisecondes, comme les dates d'Apple."""
    m = _RFC3339.match(str(value or ''))
    if not m:
        return None
    fraction = (m.group(2) or '.0')[:7]  # Python lit 6 chiffres au plus
    zone = '+00:00' if m.group(3) == 'Z' else m.group(3)
    try:
        return int(datetime.fromisoformat(f'{m.group(1)}{fraction}{zone}').timestamp() * 1000)
    except ValueError:
        return None


def parse_subscription(package, token, data):
    """Réponse de purchases.subscriptionsv2.get → même forme qu'une transaction Apple vérifiée (voir
    autobook.apply_transaction)."""
    items = data.get('lineItems') or []
    item = max(items, key=lambda i: _ms(i.get('expiryTime')) or 0) if items else {}
    order = str(data.get('latestOrderId') or '')
    # « GPA.1234-5678-9012-34567..3 » : le 3e renouvellement de la commande GPA.1234-5678-9012-34567.
    base = order.split('..')[0]
    original = f'google:{base}' if base else 'google:' + hashlib.sha256(token.encode()).hexdigest()[:40]
    state = data.get('subscriptionState') or ''
    return {
        'store': 'google',
        'bundleId': package,
        'productId': item.get('productId'),
        'transactionId': order,
        'originalTransactionId': original,
        'purchaseToken': token,
        'expiresDate': None if state in PENDING_STATES else _ms(item.get('expiryTime')),
        'revocationDate': None,
        'environment': 'Test' if 'testPurchase' in data else 'Production',
        'appAccountToken': (data.get('externalAccountIdentifiers') or {}).get('obfuscatedExternalAccountId'),
        'acknowledged': data.get('acknowledgementState') == 'ACKNOWLEDGEMENT_STATE_ACKNOWLEDGED',
        'state': state,
    }


def fetch_subscription(package, token):
    """État actuel d'un abonnement, lu chez Google. Renvoie la transaction (dict) ou lève PurchaseError."""
    if package not in accepted_packages():
        raise PurchaseError("Cet achat ne vient pas de l'app PadelUp.")
    if not isinstance(token, str) or not token.strip() or len(token) > 1000:
        raise PurchaseError('Achat illisible.')
    session = _authorized_session()
    try:
        r = session.get(f'{API}/{quote(package)}/purchases/subscriptionsv2/tokens/{quote(token, safe="")}', timeout=15)
    except Exception as e:
        raise GoogleUnavailable('Google Play ne répond pas : réessayez dans un moment.') from e
    if r.status_code in (400, 404, 410):
        raise PurchaseError('Achat inconnu de Google Play.')
    if r.status_code in (401, 403):
        raise PurchaseError("Achats Google Play indisponibles : le compte de service n'a pas accès à la Play Console.")
    if r.status_code != 200:
        raise GoogleUnavailable('Google Play ne répond pas : réessayez dans un moment.')
    return parse_subscription(package, token, r.json())


def acknowledge(package, product_id, token):
    """Confirme l'achat chez Google (sinon remboursé au bout de 3 jours). L'app le confirme aussi de son côté : un
    échec ici n'est pas bloquant."""
    try:
        r = _authorized_session().post(
            f'{API}/{quote(package)}/purchases/subscriptions/{quote(product_id, safe="")}'
            f'/tokens/{quote(token, safe="")}:acknowledge',
            json={},
            timeout=15,
        )
        return r.status_code in (200, 204)
    except Exception:
        return False


def parse_notification(body):
    """Message Pub/Sub d'une notification Google Play (RTDN) → (app, jeton d'achat, type, genre) ; genre :
    « subscription », « voided » (achat remboursé), « test » ou « other ». Rien n'y est cru : l'état est relu chez Google."""
    try:
        message = body.get('message') or {}
        data = json.loads(base64.b64decode(message.get('data') or '').decode('utf-8'))
        if not isinstance(data, dict):
            raise ValueError
    except Exception as e:
        raise PurchaseError('Notification illisible.') from e
    package = data.get('packageName')
    sub = data.get('subscriptionNotification')
    if isinstance(sub, dict):
        try:
            kind = int(sub.get('notificationType') or 0)
        except (TypeError, ValueError):
            kind = 0
        return package, sub.get('purchaseToken'), kind, 'subscription'
    voided = data.get('voidedPurchaseNotification')
    if isinstance(voided, dict):
        return package, voided.get('purchaseToken'), None, 'voided'
    return package, None, None, 'test' if 'testNotification' in data else 'other'
