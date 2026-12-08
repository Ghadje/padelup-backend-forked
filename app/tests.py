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


class _FakeBucket:
    """Just enough of an S3 client for the backup code."""

    def __init__(self, keys=(), fail_upload=False):
        from datetime import datetime, timezone as tz
        self.objects = {k: b'old' for k in keys}
        self.fail_upload = fail_upload
        self._now = datetime(2026, 12, 1, tzinfo=tz.utc)

    def upload_file(self, path, bucket, key, ExtraArgs=None):
        if self.fail_upload:
            raise ConnectionError('bucket unreachable')
        with open(path, 'rb') as fh:
            self.objects[key] = fh.read()

    def head_object(self, Bucket, Key):
        return {'ContentLength': len(self.objects[Key])}

    def get_paginator(self, name):
        bucket = self

        class _Pages:
            def paginate(self, Bucket, Prefix):
                yield {'Contents': [
                    {'Key': k, 'Size': len(v), 'LastModified': bucket._now}
                    for k, v in bucket.objects.items() if k.startswith(Prefix)
                ]}
        return _Pages()

    def delete_object(self, Bucket, Key):
        del self.objects[Key]

    def generate_presigned_url(self, operation, Params, ExpiresIn):
        return f'https://signed.example/{Params["Key"]}?expires={ExpiresIn}'


BUCKET_ENV = {'BUCKET': 'padelup-backups-x1', 'ACCESS_KEY_ID': 'id', 'SECRET_ACCESS_KEY': 'secret',
              'ENDPOINT': 'https://t3.storageapi.dev', 'REGION': 'auto', 'BACKUP_KEEP': ''}


class BackupTests(TestCase):
    """Daily backup to a bucket: checked before upload, old ones deleted only after success."""

    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        self.user = User.objects.create_user('keeper', 'keeper@example.com', 'pw')

    def _old_keys(self, n):
        return [f'backups/padelup-2026-11-{day:02d}-0300.json.gz' for day in range(1, n + 1)]

    def test_backup_is_checked_uploaded_and_keeps_the_7_newest(self):
        from app import backups
        from app.models import MaintenanceRun

        bucket = _FakeBucket(self._old_keys(8))
        with patch.dict('os.environ', BUCKET_ENV), patch('app.backups._client', return_value=bucket):
            backups.claim(backups.BACKUP_TASK, since=backups.day_start())
            result = backups.run_backup()

        self.assertIsNotNone(result)
        self.assertIn(result['key'], bucket.objects)
        self.assertEqual(len(bucket.objects), 7)
        self.assertEqual(sorted(result['deleted']), self._old_keys(2))  # the two oldest
        self.assertGreaterEqual(result['rows_by_model']['auth.user'], 1)
        run = MaintenanceRun.objects.get(name=backups.BACKUP_TASK)
        self.assertEqual(run.error, '')
        self.assertIsNotNone(run.finished_at)

    def test_failed_upload_deletes_nothing(self):
        from app import backups
        from app.models import MaintenanceRun

        bucket = _FakeBucket(self._old_keys(8), fail_upload=True)
        with patch.dict('os.environ', BUCKET_ENV), patch('app.backups._client', return_value=bucket):
            backups.claim(backups.BACKUP_TASK, since=backups.day_start())
            self.assertIsNone(backups.run_backup())

        self.assertEqual(len(bucket.objects), 8)
        run = MaintenanceRun.objects.get(name=backups.BACKUP_TASK)
        self.assertIn('bucket unreachable', run.error)
        self.assertIsNone(run.finished_at)

    def test_a_backup_restores_with_the_same_ids_and_sends_nothing(self):
        import os
        import tempfile
        from django.core import mail
        from django.core.management import call_command
        from app import backups
        from app.models import Notification, PlayerStats, Profile

        self.user.profile.full_name = 'Kept Name'
        self.user.profile.save()
        club = Club.objects.create(name='Saved club', address='1 rue', city='Alger', postal_code='16000',
                                   latitude=36.75, longitude=3.05, phone='0000000000', email='c@example.com')
        match = Match.objects.create(title='Saved match', club=club, organizer=self.user,
                                     date_time=timezone.now() + timedelta(days=1))
        user_id, match_id = self.user.id, match.id

        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'padelup-test.json.gz')
            backups._dump(path)
            backups._verify(path)
            User.objects.filter(pk=user_id).delete()  # takes the profile and the match with it
            self.assertFalse(Match.objects.filter(pk=match_id).exists())
            notifications_before = Notification.objects.count()
            call_command('loaddata', path, verbosity=0)

        restored = User.objects.get(pk=user_id)
        self.assertEqual(restored.profile.full_name, 'Kept Name')
        self.assertEqual(Profile.objects.filter(user=restored).count(), 1)
        self.assertEqual(PlayerStats.objects.filter(user=restored).count(), 1)
        self.assertEqual(Match.objects.get(pk=match_id).organizer_id, user_id)
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(Notification.objects.count(), notifications_before)

    def test_variable_names_of_railway_presets_are_recognised(self):
        from app import backups

        bun = {'S3_BUCKET': 'b', 'S3_ACCESS_KEY_ID': 'i', 'S3_SECRET_ACCESS_KEY': 's', 'S3_ENDPOINT': 't3.storageapi.dev'}
        with patch.dict('os.environ', {**{k: '' for k in BUCKET_ENV}, **bun}):
            config, missing = backups._config()
        self.assertEqual(missing, [])
        self.assertEqual(config['endpoint'], 'https://t3.storageapi.dev')
        # Error reports show local variables by their repr: the keys never appear.
        self.assertNotIn("'s'", repr(config))
        self.assertNotIn("'i'", repr(config))
        self.assertIn('t3.storageapi.dev', repr(config))
        with patch.dict('os.environ', {'BACKUP_ADDRESSING_STYLE': '', 'AWS_USE_PATH_STYLE_ENDPOINT': 'true'}):
            self.assertEqual(backups._addressing_style(), 'path')
        with patch.dict('os.environ', {'BACKUP_ADDRESSING_STYLE': '', 'AWS_USE_PATH_STYLE_ENDPOINT': ''}):
            self.assertEqual(backups._addressing_style(), 'virtual')

    def test_not_configured(self):
        from app import backups

        with patch.dict('os.environ', {k: '' for k in BUCKET_ENV}):
            status = backups.backup_status()
            self.assertFalse(backups.start_if_due())
        self.assertFalse(status['configured'])
        self.assertEqual(status['missing'], ['BUCKET', 'ACCESS_KEY_ID', 'SECRET_ACCESS_KEY', 'ENDPOINT'])

    def test_download_links_only_for_our_backups(self):
        from app import backups

        bucket = _FakeBucket()
        with patch.dict('os.environ', BUCKET_ENV), patch('app.backups._client', return_value=bucket):
            self.assertIn('padelup-2026', backups.download_url('backups/padelup-2026-12-01-0300.json.gz'))
            self.assertIsNone(backups.download_url('other/secret.txt'))
            self.assertIsNone(backups.download_url('backups/padelup-../../x'))

    def test_one_backup_per_night_after_2am_with_hourly_retry(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        from app import backups
        from app.models import MaintenanceRun

        def at(day, hour, minute=0):
            return datetime(2026, 12, day, hour, minute, tzinfo=ZoneInfo('Africa/Tunis'))

        def due(when):
            with patch('django.utils.timezone.now', return_value=when), patch('app.backups.run_in_background'):
                return backups.start_if_due()

        def next_after(when):
            with patch('django.utils.timezone.now', return_value=when), \
                    patch('app.backups._client', return_value=_FakeBucket()):
                return backups.backup_status(refresh=True)['next_after']

        run = MaintenanceRun.objects.filter(name=backups.BACKUP_TASK)
        with patch.dict('os.environ', BUCKET_ENV):
            self.assertTrue(due(at(1, 15)))  # the first one right after setup
            run.update(finished_at=at(1, 15, 1))
            self.assertFalse(due(at(1, 23)))
            self.assertFalse(due(at(2, 1, 59)))
            self.assertEqual(next_after(at(1, 23)), at(2, 2))
            self.assertTrue(due(at(2, 2, 5)))  # first visit after 02:00
            run.update(finished_at=at(2, 2, 6))
            self.assertFalse(due(at(2, 14)))
            self.assertEqual(next_after(at(2, 14)), at(3, 2))
            # Nobody visits that night: it runs at the first visit in the morning.
            self.assertFalse(due(at(3, 1)))
            self.assertTrue(due(at(3, 9)))
            # That attempt fails: retried an hour later, not before.
            run.update(error='ConnectionError: bucket unreachable')
            self.assertFalse(due(at(3, 9, 30)))
            self.assertEqual(next_after(at(3, 9, 30)), at(3, 10))
            self.assertTrue(due(at(3, 10, 1)))


class AlertTests(TestCase):
    """Alerts open, e-mail admins once, remind daily, resolve, and survive unreadable data."""

    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        self.admin = User.objects.create_user('ops', 'ops@example.com', 'pw', is_staff=True)
        User.objects.create_user('player', 'player@example.com', 'pw')
        self.env = patch.dict('os.environ', {**{k: '' for k in BUCKET_ENV}, 'ALERT_EMAILS': ''})
        self.env.start()
        self.addCleanup(self.env.stop)

    def _run(self, findings=None, error=None):
        from app import alerts

        def check():
            if error:
                raise error
            return findings or []
        with patch('app.alerts.CHECKS', [(check, ('demo',))]):
            return alerts.run_alert_check()

    def test_alert_lifecycle(self):
        from django.core import mail
        from app.alerts import Finding
        from app.models import Alert

        problem = [Finding('demo', 'warning', 'Demo problem', 'Details')]
        self._run(problem)
        self.assertEqual([m.to for m in mail.outbox], [['ops@example.com']])  # admins only
        self.assertEqual(mail.outbox[0].subject, '[PadelUp] Demo problem')
        alert = Alert.objects.get(key='demo')
        self.assertIsNotNone(alert.notified_at)

        self._run(problem)  # still there 10 minutes later: no new e-mail
        self.assertEqual(len(mail.outbox), 1)

        Alert.objects.filter(pk=alert.pk).update(notified_at=timezone.now() - timedelta(hours=25))
        self._run(problem)  # daily reminder
        self.assertEqual(len(mail.outbox), 2)
        self.assertIn('Still open', mail.outbox[1].subject)

        self._run([])  # fixed
        self.assertEqual(len(mail.outbox), 3)
        self.assertIn('Resolved', mail.outbox[2].subject)
        self.assertIsNotNone(Alert.objects.get(pk=alert.pk).resolved_at)

    def test_unreadable_data_keeps_the_alert_open(self):
        from app.alerts import CheckUnavailable, Finding
        from app.models import Alert

        self._run([Finding('demo', 'critical', 'Demo', '')])
        self._run(error=CheckUnavailable('provider down'))
        self.assertIsNone(Alert.objects.get(key='demo').resolved_at)

    def test_real_checks_find_problems(self):
        from app import alerts
        from app.models import EmailLog, FailedLogin

        for _ in range(alerts.FAILED_LOGINS_HOUR):
            FailedLogin.objects.create(method='password', reason='unknown_account', ip_address='203.0.113.5')
        for _ in range(alerts.EMAIL_FAILURES_24H):
            EmailLog.objects.create(kind='welcome', success=False, error='SMTPServerDisconnected')
        external = {'domain': {'domain': 'padel-up.io', 'days_left': 12, 'expires_at': '2026-12-13'},
                    'certificates': [{'host': 'www.padel-up.io', 'days_left': 60}]}
        with patch('app.alerts._external', return_value=external):
            findings, unavailable, skipped = alerts.run_checks()

        keys = {f.key for f in findings}
        self.assertTrue({'failed_logins', 'email_failures', 'domain', 'backup'} <= keys, keys)
        self.assertNotIn('certificate:www.padel-up.io', keys)
        self.assertEqual(skipped, [])
        domain = next(f for f in findings if f.key == 'domain')
        self.assertEqual(domain.severity, 'warning')

    def test_overdue_backup_waits_for_the_backup_that_is_running(self):
        from app import alerts, backups
        from app.models import MaintenanceRun

        now = timezone.now()
        last = now - timedelta(hours=31)  # 02:00 yesterday, and nobody visited last night
        MaintenanceRun.objects.create(name=backups.BACKUP_TASK, started_at=last, finished_at=last + timedelta(minutes=1))
        with patch.dict('os.environ', BUCKET_ENV):
            self.assertEqual([f.title for f in alerts.check_backups()], ['No database backup for 30 hours'])
            # The first visit of the morning starts the backup and this check together.
            MaintenanceRun.objects.filter(name=backups.BACKUP_TASK).update(started_at=now)
            with self.assertRaises(alerts.CheckUnavailable):
                alerts.check_backups()
            # Still unfinished 20 minutes later: it died, so the alert goes out.
            MaintenanceRun.objects.filter(name=backups.BACKUP_TASK).update(started_at=now - timedelta(minutes=20))
            self.assertEqual(len(alerts.check_backups()), 1)

    def test_recipients(self):
        from app.alerts import recipients

        self.assertEqual(recipients(), ['ops@example.com'])
        with patch.dict('os.environ', {'ALERT_EMAILS': 'me@example.com, you@example.com'}):
            self.assertEqual(recipients(), ['me@example.com', 'you@example.com'])

    def test_endpoints_are_admin_only(self):
        client = APIClient()
        client.force_authenticate(User.objects.get(username='player'))
        for url in ('/api/admin/dashboard/alerts/', '/api/admin/dashboard/backups/'):
            self.assertEqual(client.get(url).status_code, 403)

        client.force_authenticate(self.admin)
        alerts_data = client.get('/api/admin/dashboard/alerts/').data
        self.assertEqual(alerts_data['recipients'], ['ops@example.com'])
        self.assertTrue(any(r['label'] == 'Backups' for r in alerts_data['rules']))
        self.assertFalse(client.get('/api/admin/dashboard/backups/').data['configured'])
        self.assertEqual(client.post('/api/admin/dashboard/backups/').status_code, 409)


# --- Clubs OpenStreetMap -----------------------------------------------------------------------------------------------

from datetime import datetime, timezone as dt_timezone

from rest_framework.authtoken.models import Token

OSM_PITCH = {'type': 'way', 'id': 1055573160, 'center': {'lat': 42.507958, 'lon': 1.527211},
             'tags': {'leisure': 'pitch', 'sport': 'padel', 'name': 'Padel Andorra', 'addr:city': 'Andorra la Vella',
                      'covered': 'yes'}}


class ClubFromOSMTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='osm', email='osm@example.com', password='pass12345')
        self.client = APIClient()
        self.client.credentials(HTTP_AUTHORIZATION='Token ' + Token.objects.create(user=self.user).key)

    def post(self, **body):
        return self.client.post('/api/clubs/from-osm/', body, format='json')

    def test_login_required(self):
        r = APIClient().post('/api/clubs/from-osm/', {'osm_id': 'way/1'}, format='json')
        self.assertEqual(r.status_code, 401)  # l'app voit ainsi que la route existe (404 = serveur pas à jour)

    def test_invalid_id(self):
        self.assertEqual(self.post(osm_id='way/abc').status_code, 400)
        self.assertEqual(self.post(osm_id='1055573160').status_code, 400)

    @patch('app.opendata.run_query', return_value=[OSM_PITCH])
    def test_create_then_reuse(self, run_query):
        r = self.post(osm_id='way/1055573160', name='nom envoyé', latitude=0, longitude=0)
        self.assertEqual(r.status_code, 201)
        club = Club.objects.get(osm_id='way/1055573160')
        self.assertEqual((club.name, club.city, club.source), ('Padel Andorra', 'Andorra la Vella', 'osm'))
        self.assertEqual(float(club.latitude), 42.507958)  # position lue chez OSM, pas celle envoyée
        self.assertEqual((float(club.price_min), float(club.price_max)), (0, 0))  # pas de prix inventé
        self.assertEqual(r.json()['id'], club.id)
        r = self.post(osm_id='way/1055573160')
        self.assertEqual((r.status_code, r.json()['id']), (200, club.id))
        self.assertEqual(run_query.call_count, 1)
        self.assertEqual(Club.objects.filter(osm_id='way/1055573160').count(), 1)

    @patch('app.opendata.run_query', return_value=[{**OSM_PITCH, 'tags': {'leisure': 'pitch', 'sport': 'tennis'}}])
    def test_not_padel(self, _):
        self.assertEqual(self.post(osm_id='way/1055573160').status_code, 404)
        self.assertFalse(Club.objects.filter(osm_id='way/1055573160').exists())

    @patch('app.opendata.run_query', side_effect=RuntimeError('Overpass indisponible'))
    def test_osm_down_uses_app_data(self, _):
        r = self.post(osm_id='node/42', name='Club du coin', latitude=48.85, longitude=2.35, city='Paris')
        self.assertEqual(r.status_code, 201)
        club = Club.objects.get(osm_id='node/42')
        self.assertEqual((club.name, club.city, club.source), ('Club du coin', 'Paris', 'osm'))
        self.assertEqual(self.post(osm_id='node/43').status_code, 502)
        self.assertEqual(self.post(osm_id='node/44', latitude=95, longitude=2).status_code, 400)


RES_RECORDS = [
    {'inst_numero': 'I595080012', 'inst_nom': 'FOOTSAL RONCQ', 'inst_adresse': "2 bis Avenue de l'Europe", 'inst_cp': '59223',
     'new_name': 'Roncq', 'equip_coordonnees': {'lat': 50.75, 'lon': 3.12}, 'equip_nature': 'Intérieur',
     'inst_hs_bool': 'Non', 'equip_url': 'www.footsal.fr'},
    {'inst_numero': 'I595080012', 'inst_nom': 'FOOTSAL RONCQ', 'inst_adresse': '', 'inst_cp': '59223', 'new_name': 'Roncq',
     'equip_coordonnees': {'lat': 50.7502, 'lon': 3.1202}, 'equip_nature': 'Découvert', 'inst_hs_bool': 'Non', 'equip_url': None},
    {'inst_numero': 'I000000001', 'inst_nom': 'Hors service', 'equip_coordonnees': {'lat': 48.0, 'lon': 2.0}, 'inst_hs_bool': 'Oui'},
]


def sirene_row(**kw):
    row = {'siret': '12345678900021', 'company': 'COPAINS COMPANY', 'full_name': 'COPAINS COMPANY (ALL IN PADEL)',
           'signs': [], 'address': '12 RUE DU SPORT 59000 LILLE', 'postcode': '59000', 'city': 'LILLE',
           'lat': '50.63', 'lon': '3.06', 'open': True, 'naf': '93.11Z', 'legal': '5710', 'head_office': False}
    row.update(kw)
    return row


class OpenDataFrClubsTests(TestCase):
    """Clubs français absents d'OpenStreetMap : Recensement des équipements sportifs et répertoire Sirene."""

    def setUp(self):
        self.user = User.objects.create_user(username='fr', email='fr@example.com', password='pass12345')
        self.client = APIClient()
        self.client.credentials(HTTP_AUTHORIZATION='Token ' + Token.objects.create(user=self.user).key)

    def post(self, **body):
        return self.client.post('/api/clubs/from-osm/', body, format='json')

    def test_res_group_and_merge(self):
        from app import res_clubs
        clubs = res_clubs.group(RES_RECORDS)
        self.assertEqual([(c['id'], c['name'], c['courts'], c['website']) for c in clubs],
                         [('res/I595080012', 'Footsal Roncq', 2, 'https://www.footsal.fr')])
        self.assertIsNone(res_clubs.parse_id('res/I59"or 1=1'))
        self.assertEqual(res_clubs.fetch_installation('I1" or "1"="1'), [])
        osm_near = {'id': 'way/2', 'name': '', 'lat': 50.7505, 'lon': 3.1205, 'courts': 0}
        merged, added, completed = res_clubs.merge([osm_near], clubs)
        self.assertEqual((len(merged), added, completed, osm_near['name']), (1, 0, 1, 'Footsal Roncq'))

    def test_res_add_for_match(self):
        with patch('app.res_clubs.fetch_installation', return_value=RES_RECORDS[:2]) as fetch:
            r = self.post(osm_id='res/I595080012', name='ignoré')
            self.assertEqual(r.status_code, 201, r.content)
            club = Club.objects.get(osm_id='res/I595080012')
            self.assertEqual((club.source, club.name, club.city, float(club.price_min)), ('res', 'Footsal Roncq', 'Roncq', 0))
            self.assertEqual(self.post(osm_id='res/I595080012').status_code, 200)
            self.assertEqual(fetch.call_count, 1)
        with patch('app.res_clubs.fetch_installation', return_value=[]):
            self.assertEqual(self.post(osm_id='res/I999999999').status_code, 404)
        with patch('app.res_clubs.fetch_installation', side_effect=OSError('injoignable')):
            self.assertEqual(self.post(osm_id='res/I888888888', name='Padel', latitude=50.6, longitude=3.0).status_code, 201)
            self.assertEqual(Club.objects.get(osm_id='res/I888888888').source, 'res')
            self.assertEqual(self.post(osm_id='res/I777777777').status_code, 502)
        self.assertEqual(self.post(osm_id='res/xyz').status_code, 400)

    def test_sirene_venue_rules(self):
        from app import sirene_clubs
        self.assertTrue(sirene_clubs.is_venue(sirene_row()))
        self.assertEqual(sirene_clubs.to_club(sirene_row())['name'], 'All In Padel')
        self.assertFalse(sirene_clubs.is_venue(sirene_row(address='3 RUE DES LILAS APT 12 59000 LILLE')))
        self.assertFalse(sirene_clubs.is_venue(sirene_row(legal='1000')))  # entrepreneur individuel
        self.assertFalse(sirene_clubs.is_venue(sirene_row(head_office=True)))  # siège en ville
        self.assertTrue(sirene_clubs.is_venue(sirene_row(head_office=True, address='ZA DU MOULIN 59000 LILLE')))
        self.assertIsNone(sirene_clubs.fetch_establishment('1 or 1=1'))

    def test_sirene_add_for_match(self):
        with patch('app.sirene_clubs.fetch_establishment', return_value=sirene_row()) as fetch:
            r = self.post(osm_id='sirene/12345678900021', name='ignoré')
            self.assertEqual(r.status_code, 201, r.content)
            club = Club.objects.get(osm_id='sirene/12345678900021')
            self.assertEqual((club.source, club.name, club.city), ('sirene', 'All In Padel', 'Lille'))
            self.assertEqual(self.post(osm_id='sirene/12345678900021').status_code, 200)
            self.assertEqual(fetch.call_count, 1)
        with patch('app.sirene_clubs.fetch_establishment', return_value=sirene_row(siret='22222222200022', head_office=True)):
            self.assertEqual(self.post(osm_id='sirene/22222222200022').status_code, 404)
        with patch('app.sirene_clubs.fetch_establishment', side_effect=OSError('injoignable')):
            self.assertEqual(self.post(osm_id='sirene/33333333300033', latitude=50.6, longitude=3.0).status_code, 502)
        self.assertEqual(self.post(osm_id='sirene/123').status_code, 400)


class CleanClubsTests(TestCase):
    """nettoyer_clubs : notes sans avis et prix par défaut retirés ; vraies valeurs et clubs gardés."""

    def club(self, name, **extra):
        return Club.objects.create(name=name, address='1 rue', city='Alger', postal_code='16000', latitude=36.75,
                                   longitude=3.05, phone='0000000000', email='c@example.com', **extra)

    def test_clean(self):
        from decimal import Decimal
        from io import StringIO
        from django.core.management import call_command
        from app.models import Court
        fake = self.club('Note inventée', rating=Decimal('4.0'))
        real = self.club('Vrais avis', rating=Decimal('4.5'), review_count=12)
        placeholder = self.club('Sans terrain')
        priced = self.club('Avec terrain')
        Court.objects.create(club=priced, name='Court 1')
        own_price = self.club('Prix saisi', price_min=Decimal('20'), price_max=Decimal('40'))

        out = StringIO()
        call_command('nettoyer_clubs', stdout=out)
        self.assertIn('Aperçu seulement', out.getvalue())
        fake.refresh_from_db()
        self.assertEqual(fake.rating, Decimal('4.0'))

        call_command('nettoyer_clubs', '--apply', stdout=StringIO())
        for c in (fake, real, placeholder, priced, own_price):
            c.refresh_from_db()
        self.assertEqual(fake.rating, 0)
        self.assertEqual(real.rating, Decimal('4.5'))
        self.assertEqual((placeholder.price_min, placeholder.price_max), (0, 0))
        self.assertEqual((priced.price_min, priced.price_max), (Decimal('25'), Decimal('60')))
        self.assertEqual((own_price.price_min, own_price.price_max), (Decimal('20'), Decimal('40')))
        self.assertEqual(Club.objects.count(), 5)


class GooglePlacesTests(TestCase):
    """Google Places : clé côté serveur, plafond par jour, filtres, erreurs lisibles par l'app (Google simulé)."""

    SEARCH = {'places': [
        {'id': 'ChIJpadel000001', 'displayName': {'text': '4Padel Lille'}, 'formattedAddress': '1 Rue X, 59000 Lille, France',
         'addressComponents': [{'longText': 'Lille', 'types': ['locality']}, {'longText': '59000', 'types': ['postal_code']},
                               {'longText': 'France', 'shortText': 'FR', 'types': ['country']}],
         'location': {'latitude': 50.63, 'longitude': 3.06}, 'types': ['sports_complex'], 'businessStatus': 'OPERATIONAL'},
        {'id': 'ChIJstore00001', 'displayName': {'text': 'Decathlon'}, 'primaryType': 'sporting_goods_store',
         'location': {'latitude': 50.6, 'longitude': 3.0}},
        {'id': 'ChIJclosed0001', 'displayName': {'text': 'Old Padel'}, 'businessStatus': 'CLOSED_PERMANENTLY',
         'location': {'latitude': 50.6, 'longitude': 3.0}},
        {'id': 'ChIJtennis0001', 'displayName': {'text': 'Tennis Club Roubaix'}, 'types': ['sports_club'],
         'location': {'latitude': 50.69, 'longitude': 3.17}},
        {'id': 'ChIJbakery0001', 'displayName': {'text': 'Boulangerie du Padel Shop'}, 'primaryType': 'store',
         'location': {'latitude': 50.6, 'longitude': 3.0}},
        {'id': 'ChIJpickle0001', 'displayName': {'text': 'Pickleball Pays de Gex'}, 'types': ['sports_club'],
         'location': {'latitude': 46.27, 'longitude': 6.08}},
        {'id': 'ChIJmixed00001', 'displayName': {'text': 'Tennis, badminton et padel de Vernier'}, 'types': ['sports_club'],
         'location': {'latitude': 46.21, 'longitude': 6.08}},
    ]}
    DETAILS = {'id': 'ChIJpadel000001', 'displayName': {'text': '4Padel Lille'}, 'location': {'latitude': 50.63, 'longitude': 3.06},
               'websiteUri': 'https://playtomic.io/4padel-lille/abc', 'nationalPhoneNumber': '03 20 00 00 00',
               'rating': 4.6, 'userRatingCount': 213, 'currentOpeningHours': {'openNow': True},
               'regularOpeningHours': {'weekdayDescriptions': ['lundi: 08:00–23:00']},
               'photos': [{'name': 'places/ChIJpadel000001/photos/AbCdEfGhIjKl', 'widthPx': 1200, 'heightPx': 800,
                           'authorAttributions': [{'displayName': 'Marie', 'uri': 'https://maps.google.com/maps/contrib/1'}]},
                          {'name': '../../etc/passwd'}]}

    def setUp(self):
        self.user = User.objects.create_user(username='gplaces', email='gplaces@example.com', password='pass12345')
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def env(self, **kw):
        from unittest import mock
        values = {'GOOGLE_PLACES_API_KEY': 'k', 'GOOGLE_PLACES_DAILY_LIMIT': '2000', **kw}
        return mock.patch.dict('os.environ', values)

    def test_not_configured_and_login(self):
        from unittest import mock
        with mock.patch.dict('os.environ', {'GOOGLE_PLACES_API_KEY': ''}):
            r = self.client.get('/api/places/google/', {'lat': 50.63, 'lng': 3.06})
        self.assertEqual((r.status_code, r.json()['code']), (503, 'not_configured'))
        self.assertEqual(APIClient().get('/api/places/google/', {'lat': 50.63, 'lng': 3.06}).status_code, 401)
        self.assertEqual(self.client.get('/api/places/google/', {'lat': 'x', 'lng': 3}).status_code, 400)

    def test_search_filters_and_counts(self):
        from unittest import mock
        from app.models import ApiUsage
        with self.env(), mock.patch('app.google_places._request', return_value=self.SEARCH) as req:
            r = self.client.get('/api/places/google/', {'lat': 50.63, 'lng': 3.06, 'radius_km': 500})
        self.assertEqual(r.status_code, 200, r.content)
        places = r.json()['places']
        # Pas le magasin, ni le club fermé, ni le pickleball ; le club de tennis reste (souvent avec du padel).
        self.assertEqual([p['id'] for p in places], ['ChIJpadel000001', 'ChIJtennis0001', 'ChIJmixed00001'])
        self.assertEqual((places[0]['city'], places[0]['postcode'], places[0]['country']), ('Lille', '59000', 'FR'))
        method, path, fields, body = req.call_args.args
        self.assertEqual((method, path, body['textQuery']), ('POST', 'places:searchText', 'padel'))
        self.assertNotIn('rating', fields)  # recherche facturée au tarif « Pro », pas « Enterprise »
        rect = body['locationRestriction']['rectangle']
        self.assertAlmostEqual(rect['high']['latitude'] - rect['low']['latitude'], 2 * 30 / 111.0, places=3)  # 30 km au plus
        self.assertEqual(ApiUsage.objects.get(service='google_places').count, 1)

    def test_daily_limit(self):
        from unittest import mock
        with self.env(GOOGLE_PLACES_DAILY_LIMIT='2'), mock.patch('app.google_places._request', return_value={'places': []}):
            codes = [self.client.get('/api/places/google/', {'lat': 50.63, 'lng': 3.06}).status_code for _ in range(3)]
            r = self.client.get('/api/places/google/', {'lat': 50.63, 'lng': 3.06})
        self.assertEqual(codes, [200, 200, 503])
        self.assertEqual(r.json()['code'], 'quota')

    def test_details_match_and_photo(self):
        from unittest import mock
        with self.env(), mock.patch('app.google_places._request', return_value=self.DETAILS):
            r = self.client.get('/api/places/google/ChIJpadel000001/')
        self.assertEqual(r.status_code, 200, r.content)
        p = r.json()['place']
        self.assertEqual((p['rating'], p['rating_count'], p['open_now'], p['phone']), (4.6, 213, True, '03 20 00 00 00'))
        self.assertEqual(p['booking'], {'provider': 'playtomic', 'url': 'https://playtomic.io/4padel-lille/abc'})
        self.assertEqual([ph['name'] for ph in p['photos']], ['places/ChIJpadel000001/photos/AbCdEfGhIjKl'])
        self.assertEqual(p['photos'][0]['attributions'][0]['name'], 'Marie')
        self.assertEqual(self.client.get('/api/places/google/bad%20id/').status_code, 400)

        calls = []

        def fake(method, path, fields=None, body=None, params=None):
            calls.append((path, fields))
            return {'places': [{'id': 'ChIJpadel000001'}]} if path == 'places:searchText' else self.DETAILS
        with self.env(), mock.patch('app.google_places._request', side_effect=fake):
            r = self.client.get('/api/places/google/match/', {'name': 'Padel Horizon', 'lat': 50.63, 'lng': 3.06})
        self.assertEqual((r.status_code, r.json()['place']['id']), (200, 'ChIJpadel000001'))
        self.assertEqual(calls[0], ('places:searchText', 'places.id'))  # recherche « IDs only » : gratuite
        with self.env(), mock.patch('app.google_places._request', return_value={}):
            self.assertEqual(self.client.get('/api/places/google/match/', {'name': 'X', 'lat': 50.6, 'lng': 3.0}).status_code, 404)

        with self.env(), mock.patch('app.google_places._request', return_value={'photoUri': 'https://lh3.googleusercontent.com/p/xyz'}):
            r = self.client.get('/api/places/google/photo/', {'name': 'places/ChIJpadel000001/photos/AbCdEfGhIjKl', 'w': 600})
        self.assertEqual((r.status_code, r['Location']), (302, 'https://lh3.googleusercontent.com/p/xyz'))
        self.assertEqual(self.client.get('/api/places/google/photo/', {'name': 'https://evil.example/x'}).status_code, 400)

    def test_google_error_is_not_leaked(self):
        import io
        import urllib.error
        from unittest import mock
        err = urllib.error.HTTPError('u', 403, 'forbidden', {}, io.BytesIO(b'{"error": "API key AIzaSECRET invalid"}'))
        with self.env(), mock.patch('urllib.request.urlopen', side_effect=err):
            r = self.client.get('/api/places/google/', {'lat': 50.63, 'lng': 3.06})
        self.assertEqual(r.status_code, 502)
        self.assertNotIn('AIza', r.content.decode())


class ClubBookingInfoTests(TestCase):
    """« Comment réserver ici ? » : réponses des joueurs, regroupées, la plus confirmée d'abord."""

    PT = 'https://playtomic.io/padel-gex/0b7d8c5e-1234-4abc-9def-0123456789ab?utm=share'

    def setUp(self):
        self.a, self.b, self.c = (User.objects.create_user(username=n, email=f'{n}@example.com', password='pass12345')
                                  for n in ('resa_a', 'resa_b', 'resa_c'))
        self.client = APIClient()

    def post(self, user, **data):
        self.client.force_authenticate(user)
        return self.client.post('/api/clubs/booking-info/', {'ref': 'way/123', **data}, format='json')

    def test_validation(self):
        self.assertEqual(APIClient().get('/api/clubs/booking-info/', {'ref': 'way/123'}).status_code, 401)
        cases = [
            ({'ref': 'nimporte quoi', 'method': 'phone', 'phone': '0450000000'}, 'Club inconnu.'),
            ({'method': 'fax'}, 'Choisis comment on réserve ce club.'),
            ({'method': 'playtomic', 'url': 'https://playtomic.com/clubs/padel-gex'}, 'Lien Playtomic incomplet'),
            ({'method': 'anybuddy', 'url': 'https://www.doinsport.club/x'}, 'Ce n\'est pas un lien Anybuddy.'),
            ({'method': 'site', 'url': 'javascript:alert(1)'}, 'Adresse du site invalide.'),
            ({'method': 'phone', 'phone': '12'}, 'Numéro de téléphone invalide.'),
            ({'method': 'members', 'release_days': 90, 'release_minutes': 0}, 'Ouverture des réservations invalide.'),
        ]
        for data, error in cases:
            self.client.force_authenticate(self.a)
            r = self.client.post('/api/clubs/booking-info/', {'ref': 'way/123', **data}, format='json')
            self.assertEqual(r.status_code, 400, data)
            self.assertIn(error, r.json()['error'])

    def test_votes_links_and_release(self):
        from app.models import ClubBookingInfo
        # Un lien Playtomic donné comme « site » est reconnu comme Playtomic.
        r = self.post(self.a, method='site', url=self.PT, release_days=7, release_minutes=0)
        self.assertEqual(r.status_code, 201, r.content)
        self.post(self.b, method='playtomic', url='playtomic.io/padel-gex/0b7d8c5e-1234-4abc-9def-0123456789ab')
        self.post(self.c, method='site', url='https://padel-gex.doinsport.club/reservation')
        r = self.client.get('/api/clubs/booking-info/', {'ref': 'way/123'})
        answers = r.json()['answers']
        self.assertEqual([(x['method'], x['votes']) for x in answers], [('playtomic', 2), ('site', 1)])
        self.assertEqual((answers[0]['release_days'], answers[0]['release_minutes']), (7, 0))
        self.assertEqual(answers[1]['system'], 'Doinsport')
        self.assertTrue(answers[1]['mine'])  # dernier connecté : resa_c
        # Une seule réponse par joueur : la nouvelle remplace l'ancienne.
        self.post(self.c, method='phone', phone='04 50 00 00 00')
        self.assertEqual(ClubBookingInfo.objects.filter(club_ref='way/123').count(), 3)
        # Plusieurs clubs d'un coup (onglets de la carte).
        self.client.force_authenticate(self.a)
        self.client.post('/api/clubs/booking-info/', {'ref': 'google/ChIJabcdefghij', 'method': 'anybuddy',
                                                      'url': 'https://www.anybuddyapp.com/fr/club/padel-gex'}, format='json')
        r = self.client.get('/api/clubs/booking-info/bulk/', {'refs': 'way/123,google/ChIJabcdefghij,way/999,bad ref'})
        clubs = r.json()['clubs']
        self.assertEqual(set(clubs), {'way/123', 'google/ChIJabcdefghij'})
        self.assertEqual((clubs['way/123']['method'], clubs['way/123']['votes']), ('playtomic', 2))
        self.assertEqual(clubs['google/ChIJabcdefghij']['method'], 'anybuddy')
        # Retirer sa réponse.
        r = self.client.delete('/api/clubs/booking-info/?ref=google/ChIJabcdefghij')
        self.assertEqual(r.json()['answers'], [])


class SyntheticClubsHiddenTests(TestCase):
    """Liste des clubs : les clubs fictifs du dashboard (« Adresse synthétique - … ») sont cachés aux joueurs."""

    def setUp(self):
        base = dict(city='Cambrai', postal_code='59400', latitude=50.17, longitude=3.23, phone='0000000000')
        Club.objects.create(name='Padel Garden Cambrai', address='Adresse synthétique - 59400 Cambrai',
                            email='garden@example.invalid', **base)
        Club.objects.create(name='Vrai club', address='3 rue du Padel', email='contact@vrai.fr', **base)

    def names(self, client):
        r = client.get('/api/clubs/', {'page_size': 100})
        self.assertEqual(r.status_code, 200)
        return sorted(c['name'] for c in r.data['results'])

    def test_hidden_for_players(self):
        self.assertEqual(self.names(APIClient()), ['Vrai club'])
        player = User.objects.create_user('joueur', password='x')
        client = APIClient()
        client.force_authenticate(player)
        self.assertEqual(self.names(client), ['Vrai club'])
        r = APIClient().get('/api/clubs/', {'search': 'Garden'})
        self.assertEqual(r.data['results'], [])

    def test_visible_for_dashboard_admins(self):
        admin = User.objects.create_user('admin', password='x', is_staff=True)
        client = APIClient()
        client.force_authenticate(admin)
        self.assertEqual(self.names(client), ['Padel Garden Cambrai', 'Vrai club'])


class ClubPhotosTests(TestCase):
    """Photos de clubs des joueurs : à vérifier avant d'être vues de tous, signalables."""

    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        self.alice = User.objects.create_user('alice', password='x')
        self.bob = User.objects.create_user('bob', password='x')

    def client_for(self, user):
        c = APIClient()
        c.force_authenticate(user)
        return c

    def upload(self, user, ref='way/123'):
        from django.core.files.uploadedfile import SimpleUploadedFile
        f = SimpleUploadedFile('club.jpg', b'\xff\xd8\xff' + b'0' * 100, content_type='image/jpeg')
        with patch('app.views._upload_image_to_freeimage', return_value='https://iili.io/abc.jpg'):
            return self.client_for(user).post('/api/clubs/photos/', {'ref': ref, 'name': 'Padel Break', 'photo': f},
                                              format='multipart')

    def test_pending_until_approved(self):
        from app.models import ClubPhoto
        r = self.upload(self.alice)
        self.assertEqual(r.status_code, 201)
        self.assertEqual(r.data['photos'], [{'id': ClubPhoto.objects.get().id, 'url': 'https://iili.io/abc.jpg',
                                             'mine': True, 'pending': True}])
        # Les autres ne la voient pas encore, ni dans la liste groupée.
        self.assertEqual(self.client_for(self.bob).get('/api/clubs/photos/', {'ref': 'way/123'}).data['photos'], [])
        self.assertEqual(APIClient().get('/api/clubs/photos/bulk/', {'refs': 'way/123'}).data['photos'], {})
        ClubPhoto.objects.update(status='approved')
        self.assertEqual(len(APIClient().get('/api/clubs/photos/', {'ref': 'way/123'}).data['photos']), 1)
        self.assertEqual(APIClient().get('/api/clubs/photos/bulk/', {'refs': 'way/123,club/4'}).data['photos'],
                         {'way/123': 'https://iili.io/abc.jpg'})

    def test_refused_inputs(self):
        self.assertEqual(self.upload(self.alice, ref='../../etc').status_code, 400)
        self.assertEqual(APIClient().post('/api/clubs/photos/', {'ref': 'way/1'}).status_code, 401)
        self.assertEqual(self.upload(self.alice, ref='playtomic/1b2c3d4e-0000').status_code, 201)

    def test_reports_hide_and_author_deletes(self):
        from app.models import ClubPhoto
        self.upload(self.alice)
        photo = ClubPhoto.objects.get()
        ClubPhoto.objects.update(status='approved')
        for i in range(3):
            u = User.objects.create_user(f'r{i}', password='x')
            self.client_for(u).post(f'/api/clubs/photos/{photo.id}/report/')
            self.client_for(u).post(f'/api/clubs/photos/{photo.id}/report/')  # deux fois : compte une seule
        photo.refresh_from_db()
        self.assertEqual((photo.reports, photo.status), (3, 'pending'))
        r = self.client_for(self.alice).post(f'/api/clubs/photos/{photo.id}/report/')
        self.assertEqual(r.data, {'deleted': True})
        self.assertFalse(ClubPhoto.objects.exists())
