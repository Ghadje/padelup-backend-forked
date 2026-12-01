from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from app.models import Club, Match, MatchParticipant


def _run_now(func, *args, **kwargs):
    """Stand-in for run_in_background: run inline so tests are deterministic."""
    func(*args, **kwargs)


class MatchCreateTests(TestCase):
    """Creating a match must be safe to retry: the app may time out while the
    server has already saved the match, and the user taps "Créer" again."""

    def setUp(self):
        self.organizer = User.objects.create_user('orga', 'orga@example.com', 'pw')
        self.organizer.profile.is_completed = True
        self.organizer.profile.save()
        self.club = Club.objects.create(
            name='Club', address='1 rue du Padel', city='Alger', postal_code='16000',
            latitude=36.75, longitude=3.05, phone='0000000000', email='club@example.com',
        )
        self.client = APIClient()
        self.client.force_authenticate(self.organizer)
        self.payload = {
            'title': 'Padel du jeudi', 'description': '', 'match_type': 'casual',
            'club': self.club.id,
            'date_time': (timezone.now() + timedelta(days=2)).replace(microsecond=0).isoformat(),
            'duration': 90, 'max_players': 4, 'min_skill_level': 1, 'max_skill_level': 8,
            'evaluation_type': 'new', 'price_per_player': 0, 'is_public': True,
        }

    def _create(self, **changes):
        return self.client.post('/api/matches/', {**self.payload, **changes}, format='json')

    @patch('app.views.run_in_background', _run_now)
    @patch('app.views.send_match_creation_confirmation')
    def test_retry_returns_the_existing_match(self, email):
        first = self._create()
        retry = self._create()

        self.assertEqual(first.status_code, 201, first.data)
        self.assertEqual(retry.status_code, 200, retry.data)
        self.assertEqual(retry.data['id'], first.data['id'])
        self.assertEqual(Match.objects.filter(organizer=self.organizer).count(), 1)
        email.assert_called_once()  # no second confirmation email

    @patch('app.views.run_in_background', _run_now)
    @patch('app.views.send_match_creation_confirmation')
    def test_a_different_match_is_still_created(self, _email):
        self._create()
        later = (timezone.now() + timedelta(days=3)).replace(microsecond=0).isoformat()
        other = self._create(date_time=later)

        self.assertEqual(other.status_code, 201, other.data)
        self.assertEqual(Match.objects.filter(organizer=self.organizer).count(), 2)

    @patch('app.views.run_in_background', _run_now)
    @patch('app.views.send_match_creation_confirmation')
    def test_a_cancelled_match_is_not_reused(self, _email):
        first = self._create()
        Match.objects.filter(id=first.data['id']).update(status='cancelled')

        again = self._create()

        self.assertEqual(again.status_code, 201, again.data)
        self.assertNotEqual(again.data['id'], first.data['id'])

    @patch('app.views.send_match_creation_confirmation')
    @patch('app.views.run_in_background')
    def test_email_is_not_sent_during_the_request(self, background, email):
        response = self._create()

        self.assertEqual(response.status_code, 201, response.data)
        email.assert_not_called()  # the app doesn't wait on SMTP
        background.assert_called_once()


class EndOfMatchNotificationTests(TestCase):
    """The end-of-match check runs inside page loads (match list, match page,
    pending check), so it must not make the app wait on emails."""

    def setUp(self):
        self.organizer = User.objects.create_user('orga', 'orga@example.com', 'pw')
        self.player = User.objects.create_user('yass', 'yass@example.com', 'pw')
        club = Club.objects.create(
            name='Club', address='1 rue du Padel', city='Alger', postal_code='16000',
            latitude=36.75, longitude=3.05, phone='0000000000', email='club@example.com',
        )
        # Ended an hour ago.
        self.match = Match.objects.create(
            title='Padel du jeudi', club=club, organizer=self.organizer,
            date_time=timezone.now() - timedelta(hours=2), duration=60,
        )
        MatchParticipant.objects.create(match=self.match, user=self.player, status='confirmed')

    @patch('app.email_service.send_match_ended_email')
    @patch('app.models.run_in_background')
    def test_ending_a_match_does_not_email_during_the_request(self, background, email):
        self.match.update_status()

        self.match.refresh_from_db()
        self.assertEqual(self.match.status, 'completed')
        self.assertTrue(self.match.end_notification_sent)
        email.assert_not_called()  # the page load doesn't wait on SMTP
        background.assert_called_once()

    @patch('app.fcm_service.create_notification')
    @patch('app.email_service.send_match_ended_email')
    @patch('app.models.run_in_background', _run_now)
    def test_every_player_is_emailed_once(self, email, _notify):
        self.match.update_status()
        self.match.update_status()  # a second page load must not resend

        emailed = sorted(c.args[0].username for c in email.call_args_list)
        self.assertEqual(emailed, ['orga', 'yass'])


class CancelledMatchTests(TestCase):
    """A cancelled match must never lead to the "declare the winner" flow,
    and cancelling must not notify the person who did it."""

    def setUp(self):
        self.organizer = User.objects.create_user('orga', 'orga@example.com', 'pw')
        self.player = User.objects.create_user('yass', 'yass@example.com', 'pw')
        self.club = Club.objects.create(
            name='Club', address='1 rue du Padel', city='Alger', postal_code='16000',
            latitude=36.75, longitude=3.05, phone='0000000000', email='club@example.com',
        )
        self.client = APIClient()

    def _match(self, starts_in):
        match = Match.objects.create(
            title='Padel du jeudi', club=self.club, organizer=self.organizer,
            date_time=timezone.now() + starts_in, duration=60,
        )
        MatchParticipant.objects.create(match=match, user=self.player, status='confirmed')
        return match

    def test_pending_rating_skips_cancelled_match(self):
        # Cancelled, and its scheduled time has passed (ended 2 h ago).
        match = self._match(starts_in=-timedelta(hours=3))
        match.status = 'cancelled'
        match.save()

        self.client.force_authenticate(self.organizer)
        response = self.client.get('/api/matches/pending-rating/')

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.data['has_pending_rating'])

    @patch('app.views.run_in_background', _run_now)
    @patch('app.views.send_match_cancelled_email')
    @patch('app.views.create_notification')
    def test_cancel_notifies_players_but_not_the_canceller(self, notify, _email):
        match = self._match(starts_in=timedelta(days=1))

        self.client.force_authenticate(self.organizer)
        response = self.client.put(
            f'/api/matches/{match.id}/', {'action': 'cancel'}, format='json')

        self.assertEqual(response.status_code, 200)
        match.refresh_from_db()
        self.assertEqual(match.status, 'cancelled')
        notified = [c.kwargs['user'] for c in notify.call_args_list]
        self.assertEqual(notified, [self.player])

    @patch('app.views.run_in_background', _run_now)
    @patch('app.views.send_match_cancelled_email')
    @patch('app.views.create_notification')
    def test_admin_cancel_still_notifies_the_organizer(self, notify, _email):
        admin = User.objects.create_user('admin', 'admin@example.com', 'pw', is_staff=True)
        match = self._match(starts_in=timedelta(days=1))

        self.client.force_authenticate(admin)
        self.client.put(f'/api/matches/{match.id}/', {'action': 'cancel'}, format='json')

        notified = {c.kwargs['user'] for c in notify.call_args_list}
        self.assertEqual(notified, {self.organizer, self.player})

    @patch('app.views.send_match_cancelled_email')
    @patch('app.views.create_notification')
    @patch('app.views.run_in_background')
    def test_cancel_does_not_send_emails_during_the_request(self, background, notify, email):
        match = self._match(starts_in=timedelta(days=1))

        self.client.force_authenticate(self.organizer)
        response = self.client.put(
            f'/api/matches/{match.id}/', {'action': 'cancel'}, format='json')

        self.assertEqual(response.status_code, 200)
        email.assert_not_called()   # the app doesn't wait on SMTP
        notify.assert_not_called()  # nor on push
        background.assert_called_once()


class DataRetentionTests(TestCase):
    """Logs and short-lived records are deleted once past their retention."""

    def setUp(self):
        from app.models import Notification
        self.user = User.objects.create_user('retention', 'retention@example.com', 'pw')
        self.notification_type = Notification._meta.get_field('type').choices[0][0]

    def _age(self, model, obj, field, days):
        model.objects.filter(pk=obj.pk).update(**{field: timezone.now() - timedelta(days=days)})

    def test_cleanup_deletes_only_expired_rows(self):
        from app.models import DeviceToken, EmailVerificationCode, MaintenanceRun, Notification
        from app.retention import CLEANUP_TASK, run_cleanup

        old_note = Notification.objects.create(user=self.user, type=self.notification_type, message='old')
        new_note = Notification.objects.create(user=self.user, type=self.notification_type, message='new')
        self._age(Notification, old_note, 'created_at', 120)
        old_code = EmailVerificationCode.objects.create(user=self.user, code='123456')
        self._age(EmailVerificationCode, old_code, 'created_at', 8)
        stale = DeviceToken.objects.create(user=self.user, token='stale-token')
        active = DeviceToken.objects.create(user=self.user, token='active-token')
        self._age(DeviceToken, stale, 'updated_at', 151)
        self._age(DeviceToken, active, 'updated_at', 30)

        results = run_cleanup()

        self.assertEqual(results['notifications'], 1)
        self.assertEqual(results['email_verification_codes'], 1)
        self.assertEqual(results['stale_device_tokens'], 1)
        self.assertTrue(Notification.objects.filter(pk=new_note.pk).exists())
        self.assertTrue(DeviceToken.objects.filter(pk=active.pk).exists())
        self.assertFalse(DeviceToken.objects.filter(pk=stale.pk).exists())
        run = MaintenanceRun.objects.get(name=CLEANUP_TASK)
        self.assertIsNotNone(run.finished_at)
        self.assertEqual(run.result['notifications'], 1)

    def test_dry_run_deletes_nothing(self):
        from app.models import Notification
        from app.retention import run_cleanup

        note = Notification.objects.create(user=self.user, type=self.notification_type, message='old')
        self._age(Notification, note, 'created_at', 120)

        self.assertEqual(run_cleanup(dry_run=True)['notifications'], 1)
        self.assertTrue(Notification.objects.filter(pk=note.pk).exists())

    def test_daily_run_is_claimed_once_a_day(self):
        from app.models import MaintenanceRun
        from app.retention import CLEANUP_TASK, _claim_daily_run

        self.assertTrue(_claim_daily_run())
        self.assertFalse(_claim_daily_run())  # another worker, same day
        MaintenanceRun.objects.filter(name=CLEANUP_TASK).update(started_at=timezone.now() - timedelta(hours=25))
        self.assertTrue(_claim_daily_run())


class DashboardAnalyticsTests(TestCase):
    """Dashboard home endpoints: admins see everything, managers their clubs."""

    def setUp(self):
        self.admin = User.objects.create_user('boss', 'boss@example.com', 'pw', is_staff=True)
        self.manager = User.objects.create_user('manager', 'manager@example.com', 'pw')
        self.manager.profile.role = 'manager'
        self.manager.profile.save()
        self.player = User.objects.create_user('player', 'player@example.com', 'pw')
        club = dict(address='1 rue du Padel', city='Alger', postal_code='16000', latitude=36.75,
                    longitude=3.05, phone='0000000000', email='club@example.com')
        self.mine = Club.objects.create(name='Mine', manager=self.manager, **club)
        self.other = Club.objects.create(name='Other', **club)
        when = timezone.now() + timedelta(days=1)
        for club_obj, count in ((self.mine, 2), (self.other, 3)):
            for i in range(count):
                Match.objects.create(title=f'{club_obj.name} {i}', club=club_obj, organizer=self.player, date_time=when)
        self.client = APIClient()

    def test_access_by_role(self):
        self.client.force_authenticate(self.player)
        self.assertEqual(self.client.get('/api/admin/dashboard/analytics/').status_code, 403)
        self.assertEqual(self.client.get('/api/admin/dashboard/system/').status_code, 403)

        self.client.force_authenticate(self.manager)
        self.assertEqual(self.client.get('/api/admin/dashboard/analytics/').status_code, 200)
        self.assertEqual(self.client.get('/api/admin/dashboard/system/').status_code, 403)

    @patch('app.dashboard_analytics._external_checks', return_value={'certificates': [], 'domain': {}})
    def test_admin_sees_everything(self, _checks):
        self.client.force_authenticate(self.admin)
        analytics = self.client.get('/api/admin/dashboard/analytics/?refresh=1')
        system = self.client.get('/api/admin/dashboard/system/?refresh=1')

        self.assertEqual(analytics.status_code, 200)
        self.assertEqual(analytics.data['matches']['total'], 5)
        self.assertEqual(len(analytics.data['matches']['created_per_week']), 12)
        self.assertEqual(analytics.data['users']['total'], 3)
        self.assertEqual(system.status_code, 200)
        self.assertIn('rules', system.data['maintenance'])

    def test_manager_sees_only_their_clubs(self):
        self.client.force_authenticate(self.manager)
        data = self.client.get('/api/admin/dashboard/analytics/?refresh=1').data

        self.assertEqual(data['matches']['total'], 2)
        self.assertEqual([c['name'] for c in data['matches']['top_clubs']], ['Mine'])
        self.assertIsNone(data['users'])
        self.assertIsNone(data['platforms'])


class _FakeResponse:
    def __init__(self, payload=None, status=200, headers=None, text=None):
        self._payload, self.status_code, self.headers = payload, status, headers or {}
        self.text = text if text is not None else ''

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests
            raise requests.HTTPError(f'{self.status_code}')


class MonitoringTests(TestCase):
    """Phase 2 providers: parsing, signing and the "not configured" state."""

    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        self.admin = User.objects.create_user('ops', 'ops@example.com', 'pw', is_staff=True)
        self.client = APIClient()
        self.client.force_authenticate(self.admin)

    def test_unconfigured_providers_say_what_is_missing(self):
        keys = ['RAILWAY_API_TOKEN', 'OVH_APPLICATION_KEY', 'UPTIMEROBOT_API_KEY', 'SENTRY_AUTH_TOKEN']
        with patch.dict('os.environ', {k: '' for k in keys}):
            data = self.client.get('/api/admin/dashboard/monitoring/?refresh=1').data
        for provider in ('railway', 'ovh', 'uptime', 'sentry'):
            self.assertFalse(data[provider]['configured'], provider)
            self.assertTrue(data[provider]['missing'], provider)

    def test_players_cannot_read_monitoring(self):
        player = User.objects.create_user('nosy', 'nosy@example.com', 'pw')
        self.client.force_authenticate(player)
        self.assertEqual(self.client.get('/api/admin/dashboard/monitoring/').status_code, 403)

    def test_railway(self):
        from app import monitoring
        env = {'RAILWAY_API_TOKEN': 't', 'RAILWAY_PROJECT_ID': 'p', 'RAILWAY_ENVIRONMENT_ID': 'e', 'RAILWAY_SERVICE_ID': 'web'}

        def fake_post(url, json=None, headers=None, timeout=None):
            self.assertEqual(headers['Authorization'], 'Bearer t')
            query = json['query']
            if 'Overview' in query:
                return _FakeResponse({'data': {
                    'project': {'name': 'padelup'},
                    'environment': {'name': 'production', 'serviceInstances': {'edges': [
                        {'node': {'serviceId': 'db', 'serviceName': 'Postgres',
                                  'latestDeployment': {'status': 'SUCCESS', 'createdAt': '2026-11-01T10:00:00Z'}}},
                        {'node': {'serviceId': 'web', 'serviceName': 'backend',
                                  'latestDeployment': {'status': 'SUCCESS', 'createdAt': '2026-11-30T10:00:00Z'}}},
                    ]}, 'volumeInstances': {'edges': [
                        {'node': {'serviceId': 'db', 'mountPath': '/var/lib/postgresql/data', 'currentSizeMB': 250.5,
                                  'sizeMB': 5000, 'state': 'READY', 'volume': {'name': 'pg-data'}}},
                    ]}},
                }})
            if 'Metrics' in query:
                return _FakeResponse({'data': {'metrics': [
                    {'measurement': 'MEMORY_USAGE_GB', 'tags': {'serviceId': 'web'},
                     'values': [{'ts': 1764496800, 'value': 0.4}, {'ts': 1764498600, 'value': 0.5}]},
                    {'measurement': 'MEMORY_LIMIT_GB', 'tags': {'serviceId': 'web'}, 'values': [{'ts': 1764498600, 'value': 8}]},
                    {'measurement': 'CPU_USAGE', 'tags': {'serviceId': 'web'}, 'values': [{'ts': 1764498600, 'value': 0.05}]},
                ]}})
            return _FakeResponse({'data': {'project': {'workspace': {'name': 'ws', 'customer': {
                'currentUsage': 3.0, 'billingPeriod': {'start': '2026-11-01T00:00:00Z', 'end': '2026-12-01T00:00:00Z'},
                'usageLimit': {'softLimit': 10, 'hardLimit': 20, 'isOverLimit': False},
            }}}}})

        with patch.dict('os.environ', env), patch('app.monitoring.requests.post', side_effect=fake_post):
            data = monitoring.railway_status()

        self.assertIsNone(data['error'])
        backend = data['services'][0]
        self.assertTrue(backend['is_backend'])
        self.assertEqual(backend['name'], 'backend')
        self.assertEqual(backend['memory_gb']['current'], 0.5)
        self.assertEqual(backend['memory_gb']['limit'], 8)
        self.assertEqual(len(backend['memory_gb']['series']), 2)
        self.assertEqual(data['volumes'][0]['service'], 'Postgres')
        self.assertEqual(data['billing']['current_usd'], 3.0)
        self.assertGreaterEqual(data['billing']['projected_usd'], 3.0)

    def test_railway_project_token_uses_its_header_and_skips_billing(self):
        from app import monitoring
        env = {'RAILWAY_PROJECT_TOKEN': 'pt', 'RAILWAY_API_TOKEN': '', 'RAILWAY_PROJECT_ID': 'p', 'RAILWAY_ENVIRONMENT_ID': 'e'}
        seen = []

        def fake_post(url, json=None, headers=None, timeout=None):
            seen.append(headers)
            if 'Billing' in json['query']:
                raise AssertionError('billing must not be queried with a project token')
            if 'Overview' in json['query']:
                return _FakeResponse({'data': {'project': {'name': 'padelup'}, 'environment': {
                    'name': 'production', 'serviceInstances': {'edges': []}, 'volumeInstances': {'edges': []}}}})
            return _FakeResponse({'data': {'metrics': []}})

        with patch.dict('os.environ', env), patch('app.monitoring.requests.post', side_effect=fake_post):
            data = monitoring.railway_status()

        self.assertTrue(all(h.get('Project-Access-Token') == 'pt' and 'Authorization' not in h for h in seen))
        self.assertIsNone(data['billing'])
        self.assertIn('project token', data['billing_error'])

    def test_ovh_signs_requests_and_reads_renewal(self):
        import hashlib
        from app import monitoring
        env = {'OVH_APPLICATION_KEY': 'ak', 'OVH_APPLICATION_SECRET': 'as', 'OVH_CONSUMER_KEY': 'ck', 'OVH_ENDPOINT': 'ovh-eu'}
        base = 'https://eu.api.ovh.com/1.0'

        def fake_get(url, timeout=None, headers=None):
            if url.endswith('/auth/time'):
                return _FakeResponse(text='1764500000')
            expected = '$1$' + hashlib.sha1(f'as+ck+GET+{url}++1764500000'.encode()).hexdigest()
            self.assertEqual(headers['X-Ovh-Signature'], expected)
            self.assertEqual(headers['X-Ovh-Application'], 'ak')
            if url == f'{base}/domain/padel-up.io/serviceInfos':
                return _FakeResponse({'expiration': '2027-10-17', 'status': 'ok',
                                      'renew': {'automatic': True, 'deleteAtExpiration': False}})
            if url == f'{base}/domain/padel-up.io':
                return _FakeResponse({'transferLockStatus': 'locked'})
            return _FakeResponse({'message': 'This service does not exist'}, status=404)

        with patch.dict('os.environ', env), patch('app.monitoring.requests.get', side_effect=fake_get):
            data = monitoring.ovh_domain('padel-up.io')

        self.assertTrue(data['auto_renew'])
        self.assertEqual(data['transfer_lock'], 'locked')
        self.assertEqual(data['expires_on'], '2027-10-17')
        self.assertIsNone(data['dnssec'])  # zone not at OVH: ignored, not an error

    def test_uptimerobot(self):
        from app import monitoring
        payload = {'stat': 'ok', 'monitors': [{
            'id': 1, 'friendly_name': 'API', 'url': 'https://api.padel-up.io/api/app-version/', 'status': 2,
            'custom_uptime_ratio': '100.000-99.950-99.990', 'average_response_time': '231.5',
            'response_times': [{'datetime': 1764500000, 'value': 250}, {'datetime': 1764499700, 'value': 210}],
            'logs': [{'type': 2, 'datetime': 1764400000}, {'type': 1, 'datetime': 1764300000, 'duration': 180}],
        }]}
        with patch.dict('os.environ', {'UPTIMEROBOT_API_KEY': 'ur-key'}), \
                patch('app.monitoring.requests.post', return_value=_FakeResponse(payload)):
            data = monitoring.uptime_monitors()

        monitor = data['monitors'][0]
        self.assertEqual(monitor['status'], 'up')
        self.assertEqual(monitor['uptime'], {'24h': 100.0, '7d': 99.95, '30d': 99.99})
        self.assertEqual([p['value'] for p in monitor['response_times']], [210, 250])  # oldest first
        self.assertEqual(monitor['last_down']['duration_s'], 180)

    def test_sentry_reads_org_and_project_from_the_dsn(self):
        from app import monitoring
        env = {'SENTRY_AUTH_TOKEN': 'st', 'SENTRY_DSN': 'https://key@o123.ingest.de.sentry.io/456',
               'SENTRY_ORG': '', 'SENTRY_PROJECT_ID': '', 'SENTRY_API_URL': ''}
        calls = []

        def fake_get(url, params=None, timeout=None, headers=None):
            calls.append((url, params))
            if url.endswith('/stats_v2/'):
                return _FakeResponse({'intervals': ['2026-11-29T00:00:00Z', '2026-11-30T00:00:00Z'],
                                      'groups': [{'series': {'sum(quantity)': [4, 7]}}]})
            if 'firstSeen' in params['query']:
                return _FakeResponse([], headers={'X-Hits': '2'})
            return _FakeResponse([{'id': '9', 'shortId': 'BACKEND-9', 'title': 'KeyError', 'count': '12',
                                   'userCount': 3, 'level': 'error', 'permalink': 'https://sentry.io/x'}],
                                 headers={'X-Hits': '5'})

        with patch.dict('os.environ', env), patch('app.monitoring.requests.get', side_effect=fake_get):
            data = monitoring.sentry_errors()

        self.assertTrue(calls[0][0].startswith('https://de.sentry.io/api/0/organizations/123/'))
        self.assertEqual(calls[0][1]['project'], '456')
        self.assertEqual(data['unresolved'], 5)
        self.assertEqual(data['new_24h'], 2)
        self.assertEqual(data['errors_per_day'], [{'day': '2026-11-29', 'count': 4}, {'day': '2026-11-30', 'count': 7}])
        self.assertEqual(data['top_issues'][0]['count'], 12)

    def test_a_failing_provider_returns_an_error_instead_of_crashing(self):
        import requests
        with patch.dict('os.environ', {'UPTIMEROBOT_API_KEY': 'ur-key'}), \
                patch('app.monitoring.requests.post', side_effect=requests.ConnectionError('down')):
            response = self.client.get('/api/admin/dashboard/monitoring/?refresh=1')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data['uptime']['error'])


class ActivityLogTests(TestCase):
    """Phase 3: last seen and app versions, failed sign-ins, e-mail log, report."""

    def setUp(self):
        from django.core.cache import cache
        from rest_framework.authtoken.models import Token
        from app import activity

        cache.clear()
        activity._recent.clear()
        self.player = User.objects.create_user('lena', 'lena@example.com', 'secret-pw')
        self.admin = User.objects.create_user('chief', 'chief@example.com', 'pw', is_staff=True)
        self.token = Token.objects.create(user=self.player)
        self.client = APIClient()

    def _call(self, user_token=None, **headers):
        token = user_token or self.token
        return self.client.get('/api/notifications/', HTTP_AUTHORIZATION=f'Token {token.key}', **headers)

    def test_app_request_records_last_seen_version_and_day(self):
        from app.models import DailyActiveUser, UserActivity

        self.assertEqual(self._call(HTTP_X_APP_VERSION='1.0.7', HTTP_X_APP_PLATFORM='ios').status_code, 200)
        activity = UserActivity.objects.get(user=self.player)
        self.assertEqual((activity.app_platform, activity.app_version), ('ios', '1.0.7'))
        self.assertIsNotNone(activity.app_seen_at)
        self.assertIsNone(activity.web_seen_at)
        self.assertEqual(list(DailyActiveUser.objects.values_list('source', flat=True)), ['ios'])

        # Within 5 minutes, same client: no new write.
        first_seen = activity.last_seen_at
        self._call(HTTP_X_APP_VERSION='1.0.7', HTTP_X_APP_PLATFORM='ios')
        self.assertEqual(UserActivity.objects.get(user=self.player).last_seen_at, first_seen)

        # An app update is written straight away.
        self._call(HTTP_X_APP_VERSION='1.0.8', HTTP_X_APP_PLATFORM='ios')
        self.assertEqual(UserActivity.objects.get(user=self.player).app_version, '1.0.8')
        self.assertEqual(DailyActiveUser.objects.count(), 1)

    def test_browser_and_old_app_are_told_apart(self):
        from rest_framework.authtoken.models import Token
        from app.models import DailyActiveUser, UserActivity

        self._call(HTTP_ORIGIN='https://www.padel-up.io')
        self.assertIsNotNone(UserActivity.objects.get(user=self.player).web_seen_at)

        old_app_user = User.objects.create_user('old', 'old@example.com', 'pw')
        self._call(Token.objects.create(user=old_app_user))
        old = UserActivity.objects.get(user=old_app_user)
        self.assertEqual((old.app_platform, old.app_version), ('', ''))
        self.assertEqual(dict(DailyActiveUser.objects.values_list('user__username', 'source')),
                         {'lena': 'web', 'old': 'app'})

    def test_anonymous_requests_record_nothing(self):
        from app.models import UserActivity

        self.client.get('/api/app-version/')
        self.assertFalse(UserActivity.objects.exists())

    def test_failed_sign_ins_are_logged(self):
        from app.models import FailedLogin

        self.client.post('/api/auth/login/', {'username': 'lena', 'password': 'nope'},
                         format='json', HTTP_X_REAL_IP='203.0.113.9')
        self.client.post('/api/auth/login/', {'username': 'ghost@example.com', 'password': 'nope'}, format='json')
        self.client.post('/api/auth/password-reset/confirm/',
                         {'email': 'lena@example.com', 'code': '000000', 'new_password': 'long-enough-1'}, format='json')
        self.client.post('/api/auth/login/', {'username': 'lena', 'password': 'secret-pw'}, format='json')

        rows = list(FailedLogin.objects.order_by('id').values_list('method', 'reason', 'user__username', 'ip_address'))
        self.assertEqual(rows[0], ('password', 'wrong_password', 'lena', '203.0.113.9'))
        self.assertEqual(rows[1][:3], ('password', 'unknown_account', None))
        self.assertEqual(rows[2][:3], ('reset_code', 'wrong_code', 'lena'))
        self.assertEqual(len(rows), 3)  # the successful sign-in is not logged

    def test_sent_and_failed_emails_are_logged(self):
        from smtplib import SMTPServerDisconnected
        from app.email_service import send_welcome_email
        from app.models import EmailLog

        self.assertTrue(send_welcome_email(self.player))
        with patch('app.email_service.EmailMultiAlternatives.send', side_effect=SMTPServerDisconnected('gone')):
            self.assertFalse(send_welcome_email(self.player))

        rows = list(EmailLog.objects.order_by('id').values_list('kind', 'success', 'user__username', 'error'))
        self.assertEqual(rows[0], ('welcome', True, 'lena', ''))
        self.assertEqual(rows[1], ('welcome', False, 'lena', 'SMTPServerDisconnected: gone'))

    def test_report_for_admins_only(self):
        from app.models import AppVersion, EmailLog, FailedLogin
        from app.activity import record_activity

        AppVersion.objects.create(platform='all', min_version='1.0.5', latest_version='1.0.7')
        record_activity(self.player.pk, 'android', 'android', '1.0.4')
        record_activity(self.admin.pk, 'web')
        FailedLogin.objects.create(method='password', reason='wrong_password', user=self.player, ip_address='198.51.100.7')
        EmailLog.objects.create(kind='welcome', success=True, user=self.player)

        self.client.force_authenticate(self.player)
        self.assertEqual(self.client.get('/api/admin/dashboard/activity/').status_code, 403)

        self.client.force_authenticate(self.admin)
        data = self.client.get('/api/admin/dashboard/activity/?refresh=1').data
        self.assertEqual(data['active_users']['today'], 2)
        self.assertEqual(len(data['active_users']['per_day']), 30)
        self.assertEqual(data['app_versions']['versions'], [
            {'platform': 'android', 'version': '1.0.4', 'users': 1, 'below_minimum': True, 'is_latest': False},
        ])
        self.assertEqual(data['security']['failed_24h'], 1)
        self.assertEqual(data['security']['top_ips'][0]['ip'], '198.51.100.7')
        self.assertEqual([s['username'] for s in data['security']['staff']], ['chief'])
        self.assertEqual(data['emails']['last_24h'], {'sent': 1, 'failed': 0})

    def test_logs_are_cleaned_up_after_5_months(self):
        from app.models import DailyActiveUser, EmailLog, FailedLogin
        from app.retention import run_cleanup

        old = timezone.now() - timedelta(days=151)
        failed = FailedLogin.objects.create(method='password', reason='unknown_account')
        email = EmailLog.objects.create(kind='welcome', success=True)
        FailedLogin.objects.filter(pk=failed.pk).update(created_at=old)
        EmailLog.objects.filter(pk=email.pk).update(created_at=old)
        DailyActiveUser.objects.create(day=timezone.localdate(old), user=self.player, source='ios')
        DailyActiveUser.objects.create(day=timezone.localdate(), user=self.player, source='ios')

        results = run_cleanup()

        self.assertEqual((results['failed_logins'], results['email_log'], results['daily_active_users']), (1, 1, 1))
        self.assertEqual(DailyActiveUser.objects.count(), 1)


class EmailQuotaTests(TestCase):
    """The quota follows the email provider in EMAIL_HOST unless set by hand."""

    def _report(self):
        from app.dashboard_analytics import _emails
        today = timezone.localdate()
        return _emails(timezone.now(), [today])

    def test_resend_free_plan_limits_by_default(self):
        with self.settings(EMAIL_HOST='smtp.resend.com'), patch.dict('os.environ', {'EMAIL_DAILY_LIMIT': '', 'EMAIL_MONTHLY_LIMIT': ''}):
            data = self._report()
        self.assertEqual((data['provider'], data['daily_limit'], data['monthly_limit']), ('Resend', 100, 3000))

    def test_ovh_has_no_daily_or_monthly_quota(self):
        with self.settings(EMAIL_HOST='ssl0.ovh.net'), patch.dict('os.environ', {'EMAIL_DAILY_LIMIT': '', 'EMAIL_MONTHLY_LIMIT': ''}):
            data = self._report()
        self.assertEqual((data['provider'], data['daily_limit'], data['monthly_limit']), ('OVHcloud', None, None))

    def test_variables_override_and_zero_hides(self):
        with self.settings(EMAIL_HOST='smtp.resend.com'), patch.dict('os.environ', {'EMAIL_DAILY_LIMIT': '0', 'EMAIL_MONTHLY_LIMIT': '50000'}):
            data = self._report()
        self.assertEqual((data['daily_limit'], data['monthly_limit']), (None, 50000))


class MatchListDashboardModeTests(TestCase):
    """?dashboard=true (every match, private ones included) is for admins and managers only."""

    def setUp(self):
        self.admin = User.objects.create_user('root', 'root@example.com', 'pw', is_staff=True)
        self.manager = User.objects.create_user('boss', 'boss@example.com', 'pw')
        self.manager.profile.role = 'manager'
        self.manager.profile.save()
        self.player = User.objects.create_user('nosy', 'nosy@example.com', 'pw')
        organizer = User.objects.create_user('host', 'host@example.com', 'pw')
        club = dict(address='1 rue du Padel', city='Alger', postal_code='16000', latitude=36.75,
                    longitude=3.05, phone='0000000000', email='club@example.com')
        managed = Club.objects.create(name='Managed', manager=self.manager, **club)
        other = Club.objects.create(name='Other', **club)
        when = timezone.now() + timedelta(days=2)
        Match.objects.create(title='Public', club=other, organizer=organizer, date_time=when)
        Match.objects.create(title='Private', club=other, organizer=organizer, date_time=when, is_public=False)
        Match.objects.create(title='Managed private', club=managed, organizer=organizer, date_time=when, is_public=False)
        self.client = APIClient()

    def _titles(self, user=None):
        self.client.force_authenticate(user)
        data = self.client.get('/api/matches/?dashboard=true').data
        items = data['results'] if isinstance(data, dict) else data
        return sorted(m['title'] for m in items)

    def test_anonymous_and_players_only_get_the_public_feed(self):
        self.assertEqual(self._titles(None), ['Public'])
        self.assertEqual(self._titles(self.player), ['Public'])

    def test_managers_see_their_clubs_and_admins_see_everything(self):
        self.assertEqual(self._titles(self.manager), ['Managed private'])
        self.assertEqual(self._titles(self.admin), ['Managed private', 'Private', 'Public'])


class BookingListTests(TestCase):
    """GET /api/bookings/: query count doesn't grow with bookings, finished ones are completed."""

    def setUp(self):
        from app.models import Court
        self.admin = User.objects.create_user('desk', 'desk@example.com', 'pw', is_staff=True)
        self.club = Club.objects.create(name='Club', address='1 rue', city='Alger', postal_code='16000',
                                        latitude=36.75, longitude=3.05, phone='0000000000', email='c@example.com')
        self.court = Court.objects.create(club=self.club, name='Court 1')
        self.client = APIClient()
        self.client.force_authenticate(self.admin)

    def _book(self, n, days_from_now):
        from datetime import time
        from app.models import Booking
        player = User.objects.create_user(f'p{n}', f'p{n}@example.com', 'pw')
        return Booking.objects.create(court=self.court, user=player, date=timezone.localdate() + timedelta(days=days_from_now),
                                      start_time=time(8 + n), end_time=time(9 + n))

    def _queries_for_list(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get('/api/bookings/')
        self.assertEqual(response.status_code, 200)
        return len(ctx.captured_queries), response.data

    def test_query_count_does_not_grow_with_bookings(self):
        self._book(1, 3)
        few, _ = self._queries_for_list()
        for n in range(2, 7):
            self._book(n, 3)
        many, data = self._queries_for_list()
        self.assertEqual(len(data), 6)
        self.assertEqual(few, many)
        self.assertEqual(data[0]['club_name'], 'Club')

    def test_past_confirmed_bookings_become_completed(self):
        past = self._book(1, -2)
        future = self._book(2, 2)
        _, data = self._queries_for_list()
        statuses = {b['id']: b['status'] for b in data}
        self.assertEqual(statuses[past.id], 'completed')
        self.assertEqual(statuses[future.id], 'confirmed')
