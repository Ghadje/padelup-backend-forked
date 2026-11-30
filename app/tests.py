from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from app.models import Club, Match, MatchParticipant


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

    @patch('app.views.send_match_cancelled_email')
    @patch('app.views.create_notification')
    def test_admin_cancel_still_notifies_the_organizer(self, notify, _email):
        admin = User.objects.create_user('admin', 'admin@example.com', 'pw', is_staff=True)
        match = self._match(starts_in=timedelta(days=1))

        self.client.force_authenticate(admin)
        self.client.put(f'/api/matches/{match.id}/', {'action': 'cancel'}, format='json')

        notified = {c.kwargs['user'] for c in notify.call_args_list}
        self.assertEqual(notified, {self.organizer, self.player})
