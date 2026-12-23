"""PadelUp+ : réservation auto payante (abonnement App Store ou Google Play, réservations offertes)."""
from datetime import timedelta
from unittest import mock

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from . import apple, google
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
@override_settings(PADELUP_PLUS=True)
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


# ── Android : abonnement Google Play ──────────────────────────────────────────

ANDROID = 'com.padelup.padel_up'
GOOGLE_PRODUCTS = {**PRODUCTS, ANDROID: ['padelup.plus.mensuel', 'padelup.plus.annuel']}
TOKEN = 'jeton-google-play-1'


def g_tx(user=None, days=30, **extra):
    """Abonnement tel que google.fetch_subscription le renvoie (déjà relu chez Google)."""
    now_ms = int(timezone.now().timestamp() * 1000)
    data = {'store': 'google', 'bundleId': ANDROID, 'productId': 'padelup.plus.mensuel', 'transactionId': 'GPA.1111-2222-3333-44444',
            'originalTransactionId': 'google:GPA.1111-2222-3333-44444', 'purchaseToken': TOKEN,
            'expiresDate': now_ms + days * 86400000, 'revocationDate': None, 'environment': 'Test',
            'appAccountToken': str(apple.account_token(user)) if user else None, 'acknowledged': False,
            'state': 'SUBSCRIPTION_STATE_ACTIVE'}
    data.update(extra)
    return data


def rtdn(payload):
    """Corps d'une notification Google Play poussée par Pub/Sub."""
    import base64
    import json
    return {'message': {'data': base64.b64encode(json.dumps(payload).encode()).decode(), 'messageId': '1'},
            'subscription': 'projects/padelup/subscriptions/rtdn'}


@override_settings(AUTOBOOK_PRODUCTS=GOOGLE_PRODUCTS, AUTOBOOK_FREE=3, GOOGLE_PLAY_PACKAGES=[ANDROID],
                   GOOGLE_PLAY_RTDN_TOKEN='secret-rtdn')
@override_settings(PADELUP_PLUS=True)
class GooglePlayTests(TestCase):
    def setUp(self):
        self.api = APIClient()
        self.me = make_user('me')
        self.api.force_authenticate(self.me)

    def buy(self, client=None, tx=None, acknowledge=None):
        with mock.patch('store.google.fetch_subscription', return_value=tx or g_tx(self.me)) as fetch, \
                mock.patch('store.google.acknowledge', return_value=True) as ack:
            r = (client or self.api).post('/api/store/autobook/subscription/',
                                          {'purchase_tokens': [TOKEN], 'bundle': ANDROID}, format='json')
        return r, fetch, ack

    def test_purchase_unlocks_and_is_acknowledged_once(self):
        self.assertEqual(self.api.get(f'/api/store/autobook/?bundle={ANDROID}').data['products'],
                         ['padelup.plus.mensuel', 'padelup.plus.annuel'])
        r, fetch, ack = self.buy()
        self.assertEqual(r.status_code, 200, r.data)
        self.assertTrue(r.data['subscribed'])
        fetch.assert_called_once_with(ANDROID, TOKEN)
        ack.assert_called_once_with(ANDROID, 'padelup.plus.mensuel', TOKEN)
        sub = StoreSubscription.objects.get()
        self.assertEqual((sub.store, sub.purchase_token, sub.user), ('google', TOKEN, self.me))
        # Déjà confirmé chez Google : pas de nouvelle confirmation.
        _, _, ack = self.buy(tx=g_tx(self.me, acknowledged=True))
        ack.assert_not_called()
        self.assertEqual(StoreSubscription.objects.count(), 1)
        # Un abonnement acheté sur Android vaut sur iPhone : même compte PadelUp.
        self.assertTrue(self.api.get(f'/api/store/autobook/?bundle={TEST_BUNDLE}').data['subscribed'])

    def test_pending_payment_gives_no_access_and_is_not_acknowledged(self):
        r, _, ack = self.buy(tx=g_tx(self.me, expiresDate=None, state='SUBSCRIPTION_STATE_PENDING'))
        self.assertFalse(r.data['subscribed'])
        ack.assert_not_called()

    def test_other_account_and_errors_refused(self):
        self.buy()
        other = APIClient()
        other.force_authenticate(make_user('other'))
        r, _, ack = self.buy(client=other)
        self.assertEqual(r.status_code, 400)
        self.assertIn('autre compte', r.data['error'])
        ack.assert_not_called()
        # Achat sans identifiant de compte, déjà lié à un autre compte : refusé aussi.
        r, _, _ = self.buy(client=other, tx=g_tx(None))
        self.assertEqual(r.status_code, 400)
        with mock.patch('store.google.fetch_subscription', side_effect=apple.PurchaseError('Achat inconnu de Google Play.')):
            r = other.post('/api/store/autobook/subscription/', {'purchase_tokens': ['x'], 'bundle': ANDROID}, format='json')
        self.assertEqual((r.status_code, r.data['error']), (400, 'Achat inconnu de Google Play.'))
        self.assertEqual(StoreSubscription.objects.get().user, self.me)

    def test_notifications_renew_revoke_and_void(self):
        self.buy(tx=g_tx(self.me, days=2))
        anon = APIClient()
        url = '/api/store/google/notifications/?token=secret-rtdn'
        renewal = rtdn({'packageName': ANDROID, 'subscriptionNotification': {
            'notificationType': 2, 'purchaseToken': TOKEN, 'subscriptionId': 'padelup.plus.mensuel'}})
        with mock.patch('store.google.fetch_subscription', return_value=g_tx(None, days=32, transactionId='GPA.1111-2222-3333-44444..0')):
            r = anon.post(url, renewal, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        sub = StoreSubscription.objects.get()
        self.assertGreater(sub.expires_at, timezone.now() + timedelta(days=30))
        self.assertEqual(sub.last_transaction_id, 'GPA.1111-2222-3333-44444..0')
        # Révoqué (remboursé) : l'accès s'arrête.
        revoked = rtdn({'packageName': ANDROID, 'subscriptionNotification': {
            'notificationType': 12, 'purchaseToken': TOKEN, 'subscriptionId': 'padelup.plus.mensuel'}})
        with mock.patch('store.google.fetch_subscription', return_value=g_tx(None, days=32)):
            anon.post(url, revoked, format='json')
        sub.refresh_from_db()
        self.assertIsNotNone(sub.revoked_at)
        self.assertFalse(self.api.get('/api/store/autobook/').data['subscribed'])
        # Achat annulé par Google (voided) : révoqué aussi, sans relecture.
        StoreSubscription.objects.update(revoked_at=None)
        r = anon.post(url, rtdn({'packageName': ANDROID, 'voidedPurchaseNotification': {
            'purchaseToken': TOKEN, 'orderId': 'GPA.1111-2222-3333-44444', 'productType': 1}}), format='json')
        self.assertEqual(r.status_code, 200)
        self.assertIsNotNone(StoreSubscription.objects.get().revoked_at)

    def test_notifications_secret_test_message_and_google_down(self):
        anon = APIClient()
        msg = rtdn({'packageName': ANDROID, 'testNotification': {'version': '1.0'}})
        self.assertEqual(anon.post('/api/store/google/notifications/', msg, format='json').status_code, 403)
        self.assertEqual(anon.post('/api/store/google/notifications/?token=faux', msg, format='json').status_code, 403)
        r = anon.post('/api/store/google/notifications/?token=secret-rtdn', msg, format='json')
        self.assertEqual((r.status_code, r.data['type']), (200, 'test'))
        self.assertEqual(anon.post('/api/store/google/notifications/?token=secret-rtdn', {'message': {'data': '%%%'}},
                                   format='json').status_code, 400)
        # Google ne répond pas : 503, Pub/Sub renverra la notification plus tard.
        note = rtdn({'packageName': ANDROID, 'subscriptionNotification': {'notificationType': 2, 'purchaseToken': TOKEN}})
        with mock.patch('store.google.fetch_subscription', side_effect=google.GoogleUnavailable('Google Play ne répond pas')):
            self.assertEqual(anon.post('/api/store/google/notifications/?token=secret-rtdn', note, format='json').status_code, 503)
        # Abonnement inconnu du serveur : rien n'est créé.
        with mock.patch('store.google.fetch_subscription', return_value=g_tx(None)):
            anon.post('/api/store/google/notifications/?token=secret-rtdn', note, format='json')
        self.assertEqual(StoreSubscription.objects.count(), 0)


@override_settings(GOOGLE_PLAY_PACKAGES=[ANDROID])
class GooglePlayParsingTests(TestCase):
    def test_subscription_read_from_google(self):
        data = {
            'kind': 'androidpublisher#subscriptionPurchaseV2',
            'subscriptionState': 'SUBSCRIPTION_STATE_ACTIVE',
            'latestOrderId': 'GPA.3372-4150-8203-17209..2',
            'acknowledgementState': 'ACKNOWLEDGEMENT_STATE_PENDING',
            'testPurchase': {},
            'externalAccountIdentifiers': {'obfuscatedExternalAccountId': 'b1c2-d3'},
            'lineItems': [{'productId': 'padelup.plus.annuel', 'expiryTime': '2027-12-09T10:00:00.123456789Z'}],
        }
        tx = google.parse_subscription(ANDROID, TOKEN, data)
        self.assertEqual(tx['originalTransactionId'], 'google:GPA.3372-4150-8203-17209')
        self.assertEqual(tx['transactionId'], 'GPA.3372-4150-8203-17209..2')
        self.assertEqual((tx['productId'], tx['environment'], tx['appAccountToken'], tx['acknowledged']),
                         ('padelup.plus.annuel', 'Test', 'b1c2-d3', False))
        self.assertEqual(tx['expiresDate'], 1828346400123)
        pending = google.parse_subscription(ANDROID, TOKEN, {**data, 'subscriptionState': 'SUBSCRIPTION_STATE_PENDING'})
        self.assertIsNone(pending['expiresDate'])
        no_order = google.parse_subscription(ANDROID, TOKEN, {k: v for k, v in data.items() if k != 'latestOrderId'})
        self.assertTrue(no_order['originalTransactionId'].startswith('google:'))

    @override_settings(GOOGLE_PLAY_SERVICE_ACCOUNT_JSON='')
    def test_refused_without_service_account_or_from_another_app(self):
        google._session = None
        with self.assertRaisesMessage(apple.PurchaseError, 'compte de service manquant'):
            google.fetch_subscription(ANDROID, TOKEN)
        with self.assertRaisesMessage(apple.PurchaseError, "ne vient pas de l'app PadelUp"):
            google.fetch_subscription('com.autre.app', TOKEN)

    def test_google_answers_are_mapped(self):
        session = mock.Mock()
        with mock.patch('store.google._authorized_session', return_value=session):
            session.get.return_value = mock.Mock(status_code=410)
            with self.assertRaisesMessage(apple.PurchaseError, 'Achat inconnu'):
                google.fetch_subscription(ANDROID, TOKEN)
            session.get.return_value = mock.Mock(status_code=403)
            with self.assertRaisesMessage(apple.PurchaseError, "n'a pas accès"):
                google.fetch_subscription(ANDROID, TOKEN)
            session.get.return_value = mock.Mock(status_code=503)
            with self.assertRaises(google.GoogleUnavailable):
                google.fetch_subscription(ANDROID, TOKEN)
            session.get.return_value = mock.Mock(status_code=200, json=lambda: {
                'subscriptionState': 'SUBSCRIPTION_STATE_ACTIVE', 'latestOrderId': 'GPA.1',
                'lineItems': [{'productId': 'padelup.plus.mensuel', 'expiryTime': '2027-01-01T00:00:00Z'}]})
            self.assertEqual(google.fetch_subscription(ANDROID, 'a/b').get('productId'), 'padelup.plus.mensuel')
            # Le jeton est encodé dans l'adresse (un « / » ne change pas la route appelée).
            self.assertIn('/tokens/a%2Fb', session.get.call_args[0][0])
            session.post.return_value = mock.Mock(status_code=204)
            self.assertTrue(google.acknowledge(ANDROID, 'padelup.plus.mensuel', TOKEN))
            self.assertIn(':acknowledge', session.post.call_args[0][0])


@override_settings(AUTOBOOK_FREE=3)
@override_settings(PADELUP_PLUS=True)
class PlusDashboardTests(TestCase):
    URL = '/api/store/admin/plus/'

    def setUp(self):
        self.admin = make_user('chef')
        self.admin.is_staff = True
        self.admin.save()
        now = timezone.now()
        alice, bob, carl = make_user('alice'), make_user('bob'), make_user('carl')
        StoreSubscription.objects.create(user=alice, store='google', product_id='padelup.plus.mensuel',
                                         original_transaction_id='google:GPA.1', environment='Production',
                                         expires_at=now + timedelta(days=20))
        StoreSubscription.objects.create(user=bob, store='apple', product_id='padelup.plus.annuel',
                                         original_transaction_id='2000000001', environment='Production',
                                         expires_at=now - timedelta(days=1))
        StoreSubscription.objects.create(user=carl, store='apple', product_id='padelup.plus.mensuel',
                                         original_transaction_id='2000000002', environment='Production',
                                         expires_at=now + timedelta(days=5), revoked_at=now)
        # Achat de test Google Play : visible, mais hors des chiffres.
        StoreSubscription.objects.create(user=self.admin, store='google', product_id='padelup.plus.mensuel',
                                         original_transaction_id='google:GPA.2', environment='Test',
                                         expires_at=now + timedelta(minutes=5))
        AutoBookingUse.objects.create(user=alice, key='r1', club_name='Club A', provider='playtomic', free=True)
        AutoBookingUse.objects.create(user=alice, key='r2', club_name='Club A', provider='playtomic', free=False)

    def test_admins_only(self):
        api = APIClient()
        self.assertEqual(api.get(self.URL).status_code, 401)
        api.force_authenticate(make_user('joueur'))
        self.assertEqual(api.get(self.URL).status_code, 403)

    def test_summary_and_rows(self):
        api = APIClient()
        api.force_authenticate(self.admin)
        r = api.get(self.URL)
        self.assertEqual(r.status_code, 200)
        s = r.data['summary']
        self.assertEqual((s['active'], s['active_google'], s['active_apple'], s['active_monthly']), (1, 1, 0, 1))
        self.assertEqual((s['subscribers_ever'], s['test_active'], s['free_per_player']), (3, 1, 3))
        self.assertEqual((s['uses_total'], s['uses_free'], s['uses_paid'], s['uses_players']), (2, 1, 1, 1))
        by_user = {row['player']['username']: row for row in r.data['subscriptions']}
        self.assertEqual(by_user['alice']['status'], 'active')
        self.assertEqual(by_user['bob']['status'], 'expired')
        self.assertEqual(by_user['bob']['plan'], 'yearly')
        self.assertEqual(by_user['carl']['status'], 'revoked')
        self.assertTrue(by_user['chef']['is_test'])
        self.assertEqual(len(r.data['recent_uses']), 2)


@override_settings(PADELUP_PLUS=False)
class PlusPausedTests(TestCase):
    """PadelUp+ en pause : les routes répondent 404 (l'app n'affiche plus l'abonnement et ne bloque rien)."""

    def setUp(self):
        from django.contrib.auth.models import User
        from rest_framework.test import APIClient
        self.client = APIClient()
        self.client.force_authenticate(User.objects.create_user('libre', password='x'))

    def test_routes_answer_404(self):
        self.assertEqual(self.client.get('/api/store/autobook/').status_code, 404)
        self.assertEqual(self.client.post('/api/store/autobook/use/', {'key': 'k1'}, format='json').status_code, 404)
        self.assertEqual(self.client.post('/api/store/autobook/subscription/', {'signed_transactions': ['x']},
                                          format='json').status_code, 404)
