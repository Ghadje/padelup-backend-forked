"""PadelUp+ : réservation auto payante (abonnement App Store, réservations offertes)."""
from datetime import timedelta
from unittest import mock

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from . import apple
from .models import AutoBookingUse, StoreSubscription


def make_user(name):
    return User.objects.create_user(username=name, email=f'{name}@example.com', password='pass12345')


TEST_BUNDLE = 'com.padelup.padelup-test'
MONTHLY, YEARLY = 'padelup.test.plus.mensuel', 'padelup.test.plus.annuel'
PRODUCTS = {TEST_BUNDLE: [MONTHLY, YEARLY]}


def sub_tx(user=None, days=30, **extra):
    now_ms = int(timezone.now().timestamp() * 1000)
    data = {'bundleId': TEST_BUNDLE, 'productId': MONTHLY, 'transactionId': '3000000001', 'originalTransactionId': '3000000001',
            'purchaseDate': now_ms, 'expiresDate': now_ms + days * 86400000, 'revocationDate': None, 'environment': 'Sandbox',
            'type': 'Auto-Renewable Subscription', 'appAccountToken': str(apple.account_token(user)) if user else None,
            'quantity': 1}
    data.update(extra)
    return data


@override_settings(AUTOBOOK_PRODUCTS=PRODUCTS, AUTOBOOK_FREE=3)
class AutoBookingPaywallTests(TestCase):
    def setUp(self):
        self.api = APIClient()
        self.me = make_user('me')
        self.api.force_authenticate(self.me)

    def use(self, key):
        return self.api.post('/api/store/autobook/use/', {'key': key, 'club': 'Padel Club', 'provider': 'Playtomic',
                                                          'start': '2026-12-10T18:00:00Z'}, format='json')

    def test_three_free_then_payment_required(self):
        r = self.api.get(f'/api/store/autobook/?bundle={TEST_BUNDLE}')
        self.assertEqual(r.status_code, 200)
        self.assertEqual((r.data['free_left'], r.data['can_autobook'], r.data['subscribed']), (3, True, False))
        self.assertEqual(r.data['products'], [MONTHLY, YEARLY])
        self.assertEqual(r.data['account_token'], str(apple.account_token(self.me)))
        for i in range(3):
            self.assertEqual(self.use(f'r1:{i}').status_code, 200)
        # La même réservation renvoyée (réseau coupé, nouvel essai) n'est pas comptée deux fois.
        r = self.use('r1:2')
        self.assertEqual((r.status_code, r.data['counted'], r.data['free_left']), (200, False, 0))
        r = self.use('r1:3')
        self.assertEqual(r.status_code, 402)
        self.assertFalse(r.data['can_autobook'])
        self.assertEqual(AutoBookingUse.objects.filter(user=self.me).count(), 3)
        # Un autre joueur a ses propres réservations offertes.
        other = APIClient()
        other.force_authenticate(make_user('other'))
        self.assertEqual(other.get('/api/store/autobook/').data['free_left'], 3)

    def test_subscription_unlocks_and_is_tied_to_one_account(self):
        for i in range(3):
            self.use(f'k{i}')
        with mock.patch('store.apple.verify_signed_transaction', return_value=sub_tx(self.me)):
            r = self.api.post('/api/store/autobook/subscription/', {'signed_transactions': ['a.b.c'], 'bundle': TEST_BUNDLE},
                              format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertTrue(r.data['subscribed'])
        self.assertEqual(r.data['plan'], MONTHLY)
        r = self.use('k3')
        self.assertEqual(r.status_code, 200)
        self.assertFalse(AutoBookingUse.objects.get(key='k3').free)
        # Acheté avec un autre compte PadelUp (identifiant d'achat différent) : refusé.
        other_user = make_user('other')
        other = APIClient()
        other.force_authenticate(other_user)
        with mock.patch('store.apple.verify_signed_transaction', return_value=sub_tx(self.me)):
            r = other.post('/api/store/autobook/subscription/', {'signed_transactions': ['a.b.c']}, format='json')
        self.assertEqual(r.status_code, 400)
        # Même abonnement Apple sans identifiant d'achat, déjà lié à un autre compte : refusé aussi.
        with mock.patch('store.apple.verify_signed_transaction', return_value=sub_tx(None)):
            r = other.post('/api/store/autobook/subscription/', {'signed_transactions': ['a.b.c']}, format='json')
        self.assertEqual(r.status_code, 400)
        self.assertIn('autre compte', r.data['error'])
        self.assertEqual(StoreSubscription.objects.get().user, self.me)

    def test_other_products_and_expired_or_refunded(self):
        with mock.patch('store.apple.verify_signed_transaction', return_value=sub_tx(self.me, productId='autre.produit')):
            r = self.api.post('/api/store/autobook/subscription/', {'signed_transactions': ['a.b.c']}, format='json')
        self.assertFalse(r.data['subscribed'])
        self.assertEqual(StoreSubscription.objects.count(), 0)
        with mock.patch('store.apple.verify_signed_transaction', return_value=sub_tx(self.me, days=-1)):
            r = self.api.post('/api/store/autobook/subscription/', {'signed_transactions': ['a.b.c']}, format='json')
        self.assertFalse(r.data['subscribed'])
        with mock.patch('store.apple.verify_signed_transaction', side_effect=apple.PurchaseError('Signature invalide')):
            r = self.api.post('/api/store/autobook/subscription/', {'signed_transactions': ['a.b.c']}, format='json')
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.data['error'], 'Signature invalide')

    def test_apple_notifications_renew_and_refund(self):
        with mock.patch('store.apple.verify_signed_transaction', return_value=sub_tx(self.me, productId=YEARLY, days=2)):
            self.api.post('/api/store/autobook/subscription/', {'signed_transactions': ['a.b.c']}, format='json')
        sub = StoreSubscription.objects.get()
        anon = APIClient()
        renewed = sub_tx(None, productId=YEARLY, days=367, transactionId='3000000002')
        with mock.patch('store.apple.verify_notification', return_value=('DID_RENEW', None, renewed)):
            r = anon.post('/api/store/apple/notifications/', {'signedPayload': 'x.y.z'}, format='json')
        self.assertEqual(r.status_code, 200)
        sub.refresh_from_db()
        self.assertGreater(sub.expires_at, timezone.now() + timedelta(days=360))
        self.assertEqual(sub.last_transaction_id, '3000000002')
        # Une transaction plus ancienne arrivée en retard ne raccourcit pas l'abonnement.
        with mock.patch('store.apple.verify_notification', return_value=('DID_RENEW', None, sub_tx(None, productId=YEARLY, days=2))):
            anon.post('/api/store/apple/notifications/', {'signedPayload': 'x.y.z'}, format='json')
        sub.refresh_from_db()
        self.assertGreater(sub.expires_at, timezone.now() + timedelta(days=360))
        with mock.patch('store.apple.verify_notification', return_value=('REFUND', None, renewed)):
            anon.post('/api/store/apple/notifications/', {'signedPayload': 'x.y.z'}, format='json')
        sub.refresh_from_db()
        self.assertIsNotNone(sub.revoked_at)
        self.assertFalse(self.api.get('/api/store/autobook/').data['subscribed'])
        # Abonnement inconnu : rien n'est créé. Signature refusée : 400.
        with mock.patch('store.apple.verify_notification', return_value=('SUBSCRIBED', None, sub_tx(None, originalTransactionId='9'))):
            anon.post('/api/store/apple/notifications/', {'signedPayload': 'x.y.z'}, format='json')
        self.assertEqual(StoreSubscription.objects.count(), 1)
        with mock.patch('store.apple.verify_notification', side_effect=apple.PurchaseError('non')):
            self.assertEqual(anon.post('/api/store/apple/notifications/', {'signedPayload': 'x'}, format='json').status_code, 400)

    def test_login_required(self):
        anon = APIClient()
        self.assertEqual(anon.get('/api/store/autobook/').status_code, 401)
        self.assertEqual(anon.post('/api/store/autobook/use/', {'key': 'a'}, format='json').status_code, 401)
