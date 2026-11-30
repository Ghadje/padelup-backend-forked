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
