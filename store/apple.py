"""Vérification des achats intégrés Apple (StoreKit 2).

L'app envoie la transaction signée par Apple (JWS). On vérifie la chaîne de certificats jusqu'au certificat racine
d'Apple (store/certs/AppleRootCA-G3.cer), la signature, l'app (bundle) et l'environnement, avec la bibliothèque
officielle d'Apple (app-store-server-library). Rien n'est envoyé à Apple : la signature suffit.
"""
import base64
import json
import os
import uuid

from django.conf import settings

CERTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'certs')


class PurchaseError(Exception):
    """Achat refusé : le message est montré au joueur."""


def _root_certificates():
    certs = []
    for name in sorted(os.listdir(CERTS_DIR)) if os.path.isdir(CERTS_DIR) else []:
        if name.endswith('.cer'):
            with open(os.path.join(CERTS_DIR, name), 'rb') as f:
                certs.append(f.read())
    if not certs:
        raise PurchaseError("Vérification des achats indisponible sur ce serveur (certificat d'Apple manquant).")
    return certs


def _unverified_payload(jws):
    """Lit l'environnement annoncé (pour choisir le vérificateur) : rien n'est cru avant la vérification complète."""
    try:
        part = jws.split('.')[1]
        return json.loads(base64.urlsafe_b64decode(part + '=' * (-len(part) % 4)))
    except Exception:
        raise PurchaseError('Achat illisible.')


def account_token(user):
    """Identifiant d'achat propre à chaque compte (appAccountToken) : l'app le joint à l'achat, le serveur le vérifie.
    Un achat fait pour un compte ne peut pas servir à un autre."""
    return uuid.uuid5(uuid.NAMESPACE_URL, f'padelup:{settings.SECRET_KEY[:12]}:user:{user.pk}')


def accepted_bundles():
    """Apps dont on accepte les achats : APPLE_BUNDLE_IDS, plus celles qui vendent l'abonnement de réservation auto."""
    return set(settings.APPLE_BUNDLE_IDS) | set(getattr(settings, 'AUTOBOOK_PRODUCTS', {}))


def _verifier(bundle_id, env_name):
    from appstoreserverlibrary.models.Environment import Environment
    from appstoreserverlibrary.signed_data_verifier import SignedDataVerifier

    if bundle_id not in accepted_bundles():
        raise PurchaseError("Cet achat ne vient pas de l'app PadelUp.")
    if env_name == 'Production':
        environment = Environment.PRODUCTION
        app_id = settings.APPLE_APP_IDS.get(bundle_id)
        if not app_id:
            raise PurchaseError('Achats réels pas encore activés sur ce serveur (identifiant Apple de l\'app manquant).')
    elif env_name == 'Sandbox' and settings.APPLE_ALLOW_SANDBOX:
        # TestFlight et la vérification d'Apple (App Review) achètent en « Sandbox », y compris contre la production.
        environment, app_id = Environment.SANDBOX, None
    else:
        raise PurchaseError('Environnement d\'achat non accepté.')

    return SignedDataVerifier(_root_certificates(), settings.APPLE_ONLINE_CHECKS, environment, bundle_id, app_id)


def verify_signed_transaction(jws):
    """Renvoie la transaction décodée (dict) si Apple l'a bien signée pour une de nos apps, sinon PurchaseError."""
    from appstoreserverlibrary.signed_data_verifier import VerificationException

    if not isinstance(jws, str) or jws.count('.') != 2:
        raise PurchaseError('Achat illisible.')
    claimed = _unverified_payload(jws)
    env_name = claimed.get('environment')
    verifier = _verifier(claimed.get('bundleId'), env_name)
    try:
        decoded = verifier.verify_and_decode_signed_transaction(jws)
    except (VerificationException, ValueError, TypeError, AttributeError, KeyError) as e:
        raise PurchaseError("Achat refusé : la signature d'Apple n'est pas valide.") from e
    except Exception as e:  # certificat ou format inattendu : on refuse plutôt que de laisser passer
        raise PurchaseError("Achat refusé : vérification impossible.") from e
    data = {}
    for key in ('bundleId', 'productId', 'transactionId', 'originalTransactionId', 'purchaseDate', 'revocationDate',
                'appAccountToken', 'quantity', 'expiresDate'):
        data[key] = getattr(decoded, key, None)
    data['environment'] = getattr(decoded.environment, 'value', str(decoded.environment)) if decoded.environment else env_name
    data['type'] = getattr(decoded.type, 'value', decoded.type) if getattr(decoded, 'type', None) else None
    return data


def verify_notification(signed_payload):
    """Notification serveur d'Apple (App Store Server Notifications V2) : renouvellement, expiration, remboursement…
    Renvoie (type, sous-type, transaction décodée ou None) si Apple l'a bien signée, sinon PurchaseError."""
    from appstoreserverlibrary.signed_data_verifier import VerificationException

    if not isinstance(signed_payload, str) or signed_payload.count('.') != 2:
        raise PurchaseError('Notification illisible.')
    data = _unverified_payload(signed_payload).get('data') or {}
    verifier = _verifier(data.get('bundleId'), data.get('environment'))
    try:
        decoded = verifier.verify_and_decode_notification(signed_payload)
    except (VerificationException, ValueError, TypeError, AttributeError, KeyError) as e:
        raise PurchaseError("Notification refusée : la signature d'Apple n'est pas valide.") from e
    except Exception as e:
        raise PurchaseError('Notification refusée : vérification impossible.') from e
    kind = getattr(decoded.notificationType, 'value', decoded.notificationType)
    subtype = getattr(decoded.subtype, 'value', decoded.subtype) if decoded.subtype else None
    signed_tx = getattr(decoded.data, 'signedTransactionInfo', None) if decoded.data else None
    return kind, subtype, (verify_signed_transaction(signed_tx) if signed_tx else None)
