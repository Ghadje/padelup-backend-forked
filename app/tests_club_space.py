"""Espace club : créneaux, réservations gérées par le club, remboursements, comptes club."""
from datetime import time, timedelta
from html import unescape
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core import mail
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from app import slots as slot_rules
from app.models import Booking, Club, Court, Notification, ScheduleException


def _run_now(func, *args, **kwargs):
    func(*args, **kwargs)


def make_user(username, role='player', **extra):
    user = User.objects.create_user(username=username, email=f'{username}@example.com', password='Motdepasse-123', **extra)
    user.profile.role = role
    user.profile.is_completed = True
    user.profile.full_name = username.title()
    user.profile.save()
    return user


def make_club(name, manager=None, hours=None):
    return Club.objects.create(
        name=name, address='1 rue du Padel', city='Lyon', postal_code='69000', latitude=45.75, longitude=4.85,
        phone='0400000000', email=f'{name.lower()}@example.com', manager=manager,
        opening_hours=hours if hours is not None else {d: '08:00-12:00' for d in slot_rules.DAYS},
    )


def client_for(user):
    client = APIClient()
    if user is not None:
        client.credentials(HTTP_AUTHORIZATION=f'Token {Token.objects.get_or_create(user=user)[0].key}')
    return client


def future_weekday(days_ahead=7):
    """Un mardi à venir : ni week-end, ni aujourd'hui (les créneaux du jour dépendent de l'heure)."""
    day = timezone.localdate() + timedelta(days=days_ahead)
    while day.weekday() != 1:
        day += timedelta(days=1)
    return day


@patch('app.booking_actions.run_in_background', _run_now)
@patch('app.club_space.run_in_background', _run_now)
class SlotTests(TestCase):
    def setUp(self):
        self.club = make_club('Alpha')
        self.court = Court.objects.create(club=self.club, name='Terrain 1', price_per_hour=Decimal('30'))
        self.day = future_weekday()
        self.player = make_user('joueur')

    def slots(self, user=None, day=None):
        res = client_for(user).get(f'/api/clubs/{self.club.id}/slots/', {'date': (day or self.day).isoformat()})
        self.assertEqual(res.status_code, 200, res.content)
        return res.json()

    def test_weekly_hours_make_slots(self):
        data = self.slots()
        slots = data['courts'][0]['slots']
        self.assertEqual([(s['start'], s['end']) for s in slots], [('08:00', '09:00'), ('09:00', '10:00'), ('10:00', '11:00'), ('11:00', '12:00')])
        self.assertTrue(all(s['status'] == 'free' for s in slots))
        self.assertEqual(slots[0]['price'], '30.00')

    def test_court_schedule_and_duration_override_club_hours(self):
        self.court.schedule = {d: '18:00-00:00' for d in slot_rules.DAYS}
        self.court.slot_duration = 90
        self.court.save()
        slots = self.slots()['courts'][0]['slots']
        self.assertEqual([(s['start'], s['end']) for s in slots], [('18:00', '19:30'), ('19:30', '21:00'), ('21:00', '22:30'), ('22:30', '24:00')])
        self.assertEqual(slots[0]['price'], '45.00')

    def test_club_without_hours_keeps_old_default(self):
        self.club.opening_hours = {}
        self.club.save()
        slots = self.slots()['courts'][0]['slots']
        self.assertEqual((slots[0]['start'], slots[-1]['end']), ('08:00', '23:00'))

    def test_peak_and_weekend_prices(self):
        self.court.prices = {'peak': 40, 'peak_start': '10:00', 'peak_end': '12:00', 'weekend': 50}
        self.court.save()
        prices = [s['price'] for s in self.slots()['courts'][0]['slots']]
        self.assertEqual(prices, ['30.00', '30.00', '40.00', '40.00'])
        saturday = self.day + timedelta(days=4)
        prices = [s['price'] for s in self.slots(day=saturday)['courts'][0]['slots']]
        self.assertEqual(prices[:2], ['50.00', '50.00'])

    def test_booked_closed_and_extra_slots(self):
        booking = Booking.objects.create(court=self.court, user=self.player, date=self.day,
                                         start_time=time(8), end_time=time(9), duration=60)
        ScheduleException.objects.create(club=self.club, kind='closed', date=self.day, start_time=time(10), end_time=time(11))
        ScheduleException.objects.create(club=self.club, court=self.court, kind='extra', date=self.day,
                                         start_time=time(20), end_time=time(21, 30), price=Decimal('55'))
        public = self.slots()['courts'][0]['slots']
        self.assertEqual([s['status'] for s in public], ['booked', 'free', 'closed', 'free', 'free'])
        self.assertEqual(public[-1]['price'], '55.00')
        self.assertNotIn('booking', public[0])  # Les joueurs ne voient pas qui a réservé.

        manager = make_user('gerant', role='manager')
        self.club.manager = manager
        self.club.save()
        mine = self.slots(user=manager)
        self.assertEqual(mine['courts'][0]['slots'][0]['booking']['id'], booking.id)
        self.assertEqual(len(mine['exceptions']), 2)

    def test_bad_hours_are_refused(self):
        manager = make_user('gerant', role='manager')
        self.club.manager = manager
        self.club.save()
        res = client_for(manager).patch(f'/api/clubs/{self.club.id}/', {'opening_hours': {'monday': 'tôt le matin'}}, format='json')
        self.assertEqual(res.status_code, 400)
        res = client_for(manager).put(f'/api/courts/{self.court.id}/', {'slot_duration': 10}, format='json')
        self.assertEqual(res.status_code, 400)


@patch('app.booking_actions.run_in_background', _run_now)
@patch('app.club_space.run_in_background', _run_now)
class PlayerBookingTests(TestCase):
    def setUp(self):
        self.club = make_club('Alpha')
        self.court = Court.objects.create(club=self.club, name='Terrain 1', price_per_hour=Decimal('30'))
        self.day = future_weekday()
        self.player = make_user('joueur')
        self.client = client_for(self.player)

    def book(self, start, end, court=None):
        return self.client.post('/api/bookings/', {
            'user': self.player.id, 'court': (court or self.court).id, 'date': self.day.isoformat(),
            'start_time': start, 'end_time': end,
        }, format='json')

    def test_booking_inside_hours_gets_price_and_duration(self):
        res = self.book('09:00', '10:30')
        self.assertEqual(res.status_code, 201, res.content)
        self.assertEqual(res.json()['duration'], 90)
        self.assertEqual(Decimal(res.json()['total_amount']), Decimal('45.00'))

    def test_refused_outside_hours_closed_or_overlapping(self):
        self.assertEqual(self.book('12:00', '13:00').status_code, 400)
        ScheduleException.objects.create(club=self.club, kind='closed', date=self.day)
        res = self.book('09:00', '10:00')
        self.assertEqual(res.status_code, 400)
        self.assertIn('fermé', res.json()['error'])
        ScheduleException.objects.all().delete()
        self.assertEqual(self.book('09:00', '10:30').status_code, 201)
        self.assertEqual(self.book('10:00', '11:00').status_code, 400)  # chevauche 09:00-10:30

    def test_past_slot_is_refused(self):
        self.day = timezone.localdate() - timedelta(days=1)
        self.assertEqual(self.book('09:00', '10:00').status_code, 400)

    def test_cancelled_booking_frees_the_slot(self):
        first = self.book('09:00', '10:00').json()
        self.assertEqual(self.client.delete(f"/api/bookings/{first['id']}/").status_code, 200)
        self.assertEqual(self.book('09:00', '10:00').status_code, 201)

    def test_extra_slot_uses_club_price(self):
        ScheduleException.objects.create(club=self.club, court=self.court, kind='extra', date=self.day,
                                         start_time=time(21), end_time=time(22, 30), price=Decimal('60'))
        res = self.book('21:00', '22:30')
        self.assertEqual(res.status_code, 201, res.content)
        self.assertEqual(Decimal(res.json()['total_amount']), Decimal('60'))

    def test_player_cannot_set_price_or_status(self):
        res = self.client.post('/api/bookings/', {
            'court': self.court.id, 'date': self.day.isoformat(), 'start_time': '09:00', 'end_time': '10:00',
            'total_amount': '1.00', 'status': 'completed', 'payment_status': 'refunded',
        }, format='json')
        self.assertEqual(res.status_code, 201)
        self.assertEqual((res.json()['status'], res.json()['payment_status'], res.json()['total_amount']),
                         ('confirmed', 'pending', '30.00'))


@patch('app.booking_actions.run_in_background', _run_now)
@patch('app.club_space.run_in_background', _run_now)
class ClubManagesBookingsTests(TestCase):
    def setUp(self):
        self.manager = make_user('gerant', role='manager')
        self.other_manager = make_user('autre', role='manager')
        self.club = make_club('Alpha', manager=self.manager)
        self.other_club = make_club('Beta', manager=self.other_manager)
        self.court = Court.objects.create(club=self.club, name='Terrain 1', price_per_hour=Decimal('40'))
        self.court2 = Court.objects.create(club=self.club, name='Terrain 2', price_per_hour=Decimal('40'))
        self.other_court = Court.objects.create(club=self.other_club, name='Central')
        self.player = make_user('joueur')
        self.day = future_weekday()
        self.booking = Booking.objects.create(court=self.court, user=self.player, date=self.day, start_time=time(9),
                                              end_time=time(10), duration=60, total_amount=Decimal('40'))
        self.client = client_for(self.manager)

    def test_list_only_shows_own_clubs(self):
        Booking.objects.create(court=self.other_court, user=self.player, date=self.day, start_time=time(9), end_time=time(10))
        ids = [b['id'] for b in self.client.get('/api/bookings/').json()]
        self.assertEqual(ids, [self.booking.id])

    def test_other_club_cannot_touch_the_booking(self):
        other = client_for(self.other_manager)
        self.assertEqual(other.get(f'/api/bookings/{self.booking.id}/').status_code, 403)
        self.assertEqual(other.post(f'/api/bookings/{self.booking.id}/cancel/', {}, format='json').status_code, 403)
        self.assertEqual(other.post(f'/api/bookings/{self.booking.id}/refunds/', {'amount': 5}, format='json').status_code, 403)
        self.assertEqual(other.patch(f'/api/bookings/{self.booking.id}/', {'start_time': '10:00'}, format='json').status_code, 403)
        self.assertEqual(other.delete(f'/api/bookings/{self.booking.id}/').status_code, 403)

    def test_cancel_with_refund_notifies_the_player_once(self):
        res = self.client.post(f'/api/bookings/{self.booking.id}/cancel/', {
            'reason': 'Terrain inondé', 'refund': {'amount': '40', 'method': 'card'},
        }, format='json')
        self.assertEqual(res.status_code, 200, res.content)
        data = res.json()
        self.assertEqual((data['status'], data['payment_status'], data['refunded_amount']), ('cancelled', 'refunded', '40.00'))
        self.assertTrue(data['cancelled_by_club'])
        self.assertEqual(len(data['refunds']), 1)
        notes = Notification.objects.filter(user=self.player)
        self.assertEqual(notes.count(), 1)
        self.assertIn('Terrain inondé', notes[0].message)
        self.assertIn('remboursé', notes[0].message)
        self.assertEqual(len(mail.outbox), 1)

    def test_refund_cannot_exceed_price_and_bad_refund_keeps_booking(self):
        res = self.client.post(f'/api/bookings/{self.booking.id}/cancel/', {'refund': {'amount': '50'}}, format='json')
        self.assertEqual(res.status_code, 400)
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.status, 'confirmed')  # rien n'a été écrit

        self.assertEqual(self.client.post(f'/api/bookings/{self.booking.id}/refunds/', {'amount': '15'}, format='json').status_code, 201)
        self.booking.refresh_from_db()
        self.assertEqual((self.booking.payment_status, self.booking.refunded_amount), ('partially_refunded', Decimal('15')))
        res = self.client.post(f'/api/bookings/{self.booking.id}/refunds/', {'amount': '30'}, format='json')
        self.assertEqual(res.status_code, 400)
        self.assertIn('25.00', res.json()['error'])

    def test_move_booking(self):
        res = self.client.patch(f'/api/bookings/{self.booking.id}/', {'court': self.court2.id, 'start_time': '10:00'}, format='json')
        self.assertEqual(res.status_code, 200, res.content)
        self.booking.refresh_from_db()
        self.assertEqual((self.booking.court_id, self.booking.start_time, self.booking.end_time), (self.court2.id, time(10), time(11)))
        self.assertTrue(Notification.objects.filter(user=self.player, type='booking_updated').exists())

    def test_move_refused_on_overlap_or_other_club_and_needs_confirmation_outside_hours(self):
        Booking.objects.create(court=self.court2, user=self.player, date=self.day, start_time=time(10, 30), end_time=time(11, 30))
        res = self.client.patch(f'/api/bookings/{self.booking.id}/', {'court': self.court2.id, 'start_time': '10:00'}, format='json')
        self.assertEqual(res.status_code, 400)
        res = self.client.patch(f'/api/bookings/{self.booking.id}/', {'court': self.other_court.id}, format='json')
        self.assertEqual(res.status_code, 403)
        res = self.client.patch(f'/api/bookings/{self.booking.id}/', {'start_time': '19:00'}, format='json')
        self.assertEqual(res.status_code, 409)
        self.assertTrue(res.json()['needs_confirmation'])
        res = self.client.patch(f'/api/bookings/{self.booking.id}/', {'start_time': '19:00', 'force': True}, format='json')
        self.assertEqual(res.status_code, 200, res.content)

    def test_change_price_only(self):
        res = self.client.patch(f'/api/bookings/{self.booking.id}/', {'total_amount': '32,50'}, format='json')
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.json()['total_amount'], '32.50')
        self.assertFalse(Notification.objects.filter(user=self.player).exists())

    def test_closure_lists_affected_bookings(self):
        res = self.client.post(f'/api/clubs/{self.club.id}/schedule-exceptions/', {
            'kind': 'closed', 'date': self.day.isoformat(), 'date_to': (self.day + timedelta(days=2)).isoformat(),
            'reason': 'Travaux',
        }, format='json')
        self.assertEqual(res.status_code, 201, res.content)
        self.assertEqual(len(res.json()['created']), 3)
        self.assertEqual([b['id'] for b in res.json()['affected_bookings']], [self.booking.id])
        other = client_for(self.other_manager)
        self.assertEqual(other.post(f'/api/clubs/{self.club.id}/schedule-exceptions/', {'kind': 'closed', 'date': self.day.isoformat()}, format='json').status_code, 403)
        exc_id = res.json()['created'][0]['id']
        self.assertEqual(other.delete(f'/api/schedule-exceptions/{exc_id}/').status_code, 403)
        self.assertEqual(self.client.delete(f'/api/schedule-exceptions/{exc_id}/').status_code, 204)

    def test_club_account_limits_on_clubs_and_courts(self):
        res = self.client.patch(f'/api/clubs/{self.club.id}/', {'manager': self.other_manager.id, 'is_partner': True, 'phone': '0499999999'}, format='json')
        self.assertEqual(res.status_code, 200)
        self.club.refresh_from_db()
        self.assertEqual((self.club.manager_id, self.club.is_partner, self.club.phone), (self.manager.id, False, '0499999999'))
        self.assertEqual(self.client.patch(f'/api/clubs/{self.other_club.id}/', {'phone': '1'}, format='json').status_code, 403)
        self.assertEqual(self.client.post('/api/clubs/', {'name': 'Nouveau'}, format='json').status_code, 403)
        res = self.client.put(f'/api/courts/{self.court.id}/', {'club': self.other_club.id, 'name': 'Renommé'}, format='json')
        self.assertEqual(res.status_code, 200)
        self.court.refresh_from_db()
        self.assertEqual((self.court.club_id, self.court.name), (self.club.id, 'Renommé'))
        res = self.client.post(f'/api/clubs/{self.club.id}/courts/', {'name': 'Terrain 3', 'slot_duration': 90}, format='json')
        self.assertEqual(res.status_code, 201, res.content)
        self.assertEqual(self.client.post(f'/api/clubs/{self.other_club.id}/courts/', {'name': 'X'}, format='json').status_code, 403)
        # Un terrain avec une réservation à venir ne se supprime pas (ses réservations partiraient avec lui).
        res = self.client.delete(f'/api/courts/{self.court.id}/')
        self.assertEqual(res.status_code, 400)
        self.assertIn('1 réservation', res.json()['error'])
        self.assertEqual(self.client.delete(f'/api/courts/{self.court2.id}/').status_code, 204)


@override_settings(DASHBOARD_URL='https://dashboard.test')
@patch('app.club_space.run_in_background', _run_now)
class ClubAccountTests(TestCase):
    def setUp(self):
        self.admin = make_user('admin', role='admin')
        self.club = make_club('Alpha')
        self.client = client_for(self.admin)

    def create(self, **extra):
        payload = {'email': 'Contact@Alpha.fr', 'full_name': 'Club Alpha', 'phone_number': '0400000000', 'club_ids': [self.club.id]}
        payload.update(extra)
        return self.client.post('/api/admin/club-accounts/', payload, format='json')

    def test_admin_creates_club_account_and_club_sets_password(self):
        res = self.create()
        self.assertEqual(res.status_code, 201, res.content)
        data = res.json()
        self.assertEqual((data['email'], data['state'], [c['id'] for c in data['clubs']]), ('contact@alpha.fr', 'invited', [self.club.id]))
        self.club.refresh_from_db()
        user = User.objects.get(email='contact@alpha.fr')
        self.assertEqual((self.club.manager_id, self.club.is_partner, user.profile.role), (user.id, True, 'manager'))
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(data['invite_link'], unescape(mail.outbox[0].alternatives[0][0]))
        self.assertTrue(data['invite_link'].startswith('https://dashboard.test/definir-mot-de-passe?uid='))

        query = data['invite_link'].split('?', 1)[1]
        params = dict(p.split('=', 1) for p in query.split('&'))
        anon = APIClient()
        self.assertTrue(anon.get('/api/auth/set-password/', params).json()['valid'])
        self.assertEqual(anon.post('/api/auth/set-password/', {**params, 'password': '123'}, format='json').status_code, 400)
        res = anon.post('/api/auth/set-password/', {**params, 'password': 'Un-bon-mot-de-passe-2026'}, format='json')
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(anon.post('/api/auth/set-password/', {**params, 'password': 'Un-autre-mot-2026'}, format='json').status_code, 400)
        res = anon.post('/api/auth/login/', {'email': 'contact@alpha.fr', 'password': 'Un-bon-mot-de-passe-2026'}, format='json')
        self.assertEqual(res.status_code, 200)

    def test_only_admins_and_unique_email(self):
        make_user('pris')
        self.assertEqual(self.create(email='pris@example.com').status_code, 400)
        self.assertEqual(self.create(club_ids=[]).status_code, 400)
        manager = make_user('gerant', role='manager')
        self.assertEqual(client_for(manager).post('/api/admin/club-accounts/', {'email': 'x@y.fr', 'club_ids': [self.club.id]}, format='json').status_code, 403)
        self.assertEqual(client_for(manager).get('/api/admin/club-accounts/').status_code, 403)

    def test_change_clubs_and_disable(self):
        user_id = self.create().json()['id']
        beta = make_club('Beta')
        res = self.client.patch(f'/api/admin/club-accounts/{user_id}/', {'club_ids': [beta.id]}, format='json')
        self.assertEqual([c['id'] for c in res.json()['clubs']], [beta.id])
        self.club.refresh_from_db()
        self.assertIsNone(self.club.manager_id)
        res = self.client.patch(f'/api/admin/club-accounts/{user_id}/', {'is_active': False}, format='json')
        self.assertEqual(res.json()['state'], 'disabled')
        self.assertEqual(self.client.post(f'/api/admin/club-accounts/{user_id}/invite/').status_code, 400)

    def test_one_account_per_club_and_one_club_per_account(self):
        beta = make_club('Beta')
        # Un seul club par compte.
        self.assertEqual(self.create(club_ids=[self.club.id, beta.id]).status_code, 400)
        first = self.create(club_id=self.club.id, club_ids=None)
        self.assertEqual(first.status_code, 201, first.content)
        self.assertEqual(first.json()['club']['id'], self.club.id)
        # Un club déjà relié à un compte n'en reçoit pas un second.
        res = self.create(email='autre@alpha.fr', club_id=self.club.id, club_ids=None)
        self.assertEqual(res.status_code, 400)
        self.assertIn('contact@alpha.fr', res.json()['error'])
        second = self.create(email='autre@beta.fr', club_id=beta.id, club_ids=None).json()
        res = self.client.patch(f"/api/admin/club-accounts/{second['id']}/", {'club_id': self.club.id, 'email': 'change@beta.fr'}, format='json')
        self.assertEqual(res.status_code, 400)
        self.assertTrue(User.objects.filter(email='autre@beta.fr').exists())  # rien n'a été écrit
        # Même règle depuis la fiche du club (formulaire admin).
        res = self.client.patch(f'/api/clubs/{beta.id}/', {'manager': first.json()['id']}, format='json')
        self.assertEqual(res.status_code, 400)
        # Liste des clubs disponibles : sans compte, triés par nom.
        gamma = make_club('Gamma')
        res = self.client.get('/api/clubs/', {'available': 'true', 'ordering': 'name', 'page_size': 50})
        self.assertEqual([c['id'] for c in res.json()['results']], [gamma.id])
        # Le filtre n'a d'effet que pour les admins.
        res = client_for(None).get('/api/clubs/', {'available': 'true', 'page_size': 50})
        self.assertEqual(len(res.json()['results']), 3)

    def test_forgotten_password_only_for_dashboard_accounts(self):
        make_user('joueur')
        anon = APIClient()
        self.assertEqual(anon.post('/api/auth/dashboard-password-reset/', {'email': 'joueur@example.com'}, format='json').status_code, 200)
        self.assertEqual(len(mail.outbox), 0)
        make_user('gerant', role='manager')
        anon.post('/api/auth/dashboard-password-reset/', {'email': 'gerant@example.com'}, format='json')
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('https://dashboard.test/definir-mot-de-passe', mail.outbox[0].alternatives[0][0])


@override_settings(DASHBOARD_URL='https://dashboard.test')
@patch('app.club_space.run_in_background', _run_now)
class NewClubProfileTests(TestCase):
    """Club invité qui n'est pas encore dans PadelUp : il complète sa fiche avant toute autre chose."""

    def setUp(self):
        self.admin = make_user('admin', role='admin')
        res = client_for(self.admin).post('/api/admin/club-accounts/', {
            'email': 'contact@nouveau.fr', 'full_name': 'Sami', 'new_club': {'name': 'Nouveau Padel', 'city': 'Oran'},
        }, format='json')
        self.assertEqual(res.status_code, 201, res.content)
        self.account = User.objects.get(email='contact@nouveau.fr')
        self.club = Club.objects.get(manager=self.account)
        self.client = client_for(self.account)

    def complete_profile(self):
        return self.client.patch(f'/api/clubs/{self.club.id}/', {
            'address': '5 rue des Sports', 'postal_code': '31000', 'latitude': 35.6971, 'longitude': -0.6308,
            'phone': '0555123456', 'opening_hours': {'monday': '08:00-23:00', 'sunday': ''},
        }, format='json')

    def test_new_club_starts_as_hidden_draft(self):
        self.assertTrue(self.club.is_draft)
        self.assertEqual((self.club.name, self.club.city, self.club.email), ('Nouveau Padel', 'Oran', 'contact@nouveau.fr'))
        self.assertIn('complétez la fiche', mail.outbox[0].alternatives[0][0])
        anon = client_for(None)
        self.assertNotIn(self.club.id, [c['id'] for c in anon.get('/api/clubs/', {'page_size': 100}).json()['results']])
        self.assertEqual(anon.get(f'/api/clubs/{self.club.id}/').status_code, 404)
        self.assertEqual(anon.get(f'/api/clubs/{self.club.id}/slots/').status_code, 404)
        # Le club voit sa fiche, avec ce qu'il reste à remplir.
        data = self.client.get(f'/api/clubs/{self.club.id}/').json()
        profile = data['profile_completion']
        self.assertFalse(profile['complete'])
        self.assertEqual(profile['percent'], 27)  # nom, ville et e-mail remplis : 3 sur 11
        self.assertIn('Téléphone', profile['missing'])
        # Les joueurs ne reçoivent pas ce bloc.
        public = make_club('Public')
        self.assertNotIn('profile_completion', anon.get(f'/api/clubs/{public.id}/').json())

    def test_nothing_works_until_the_profile_is_complete(self):
        res = self.client.post(f'/api/clubs/{self.club.id}/courts/', {'name': 'Terrain 1'}, format='json')
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.json()['code'], 'club_profile_incomplete')
        self.assertIn("Horaires d'ouverture", res.json()['missing'])
        day = (timezone.localdate() + timedelta(days=3)).isoformat()
        res = self.client.post(f'/api/clubs/{self.club.id}/schedule-exceptions/', {'kind': 'closed', 'date': day}, format='json')
        self.assertEqual(res.json().get('code'), 'club_profile_incomplete')

        res = self.complete_profile()
        self.assertEqual(res.status_code, 200, res.content)
        self.assertTrue(res.json()['profile_completion']['complete'])
        self.assertFalse(res.json()['is_draft'])  # publiée d'elle-même
        self.assertEqual(client_for(None).get(f'/api/clubs/{self.club.id}/').status_code, 200)
        self.assertEqual(self.client.post(f'/api/clubs/{self.club.id}/courts/', {'name': 'Terrain 1'}, format='json').status_code, 201)

    def test_existing_club_with_account_but_missing_info(self):
        # Un club existant relié à un compte, à qui il manque des informations obligatoires.
        other = make_club('Ancien', hours={})
        court = Court.objects.create(club=other, name='T1')
        manager = make_user('gerant', role='manager')
        other.manager = manager
        other.save()
        res = client_for(manager).post(f'/api/clubs/{other.id}/courts/', {'name': 'T2'}, format='json')
        self.assertEqual(res.json().get('code'), 'club_profile_incomplete')
        # Les joueurs ne peuvent pas réserver, et ne voient aucun créneau.
        player = make_user('joueur')
        day = future_weekday().isoformat()
        res = client_for(player).post('/api/bookings/', {'court': court.id, 'date': day, 'start_time': '09:00', 'end_time': '10:00'}, format='json')
        self.assertEqual(res.status_code, 400)
        self.assertIn("n'accepte pas encore", res.json()['error'])
        slots = client_for(None).get(f'/api/clubs/{other.id}/slots/', {'date': day}).json()
        self.assertEqual((slots['accepting_bookings'], slots['courts']), (False, []))
        # Un club sans compte n'est pas concerné, même sans horaires.
        other.manager = None
        other.save()
        self.assertEqual(client_for(self.admin).post(f'/api/clubs/{other.id}/courts/', {'name': 'T2'}, format='json').status_code, 201)

    def test_abandoned_draft_is_removed(self):
        existing = make_club('Existant')
        res = client_for(self.admin).patch(f'/api/admin/club-accounts/{self.account.id}/', {'club_id': existing.id}, format='json')
        self.assertEqual(res.status_code, 200, res.content)
        self.assertFalse(Club.objects.filter(pk=self.club.pk).exists())
        existing.refresh_from_db()
        self.assertEqual(existing.manager_id, self.account.id)

    def test_new_club_needs_a_name(self):
        res = client_for(self.admin).post('/api/admin/club-accounts/', {'email': 'x@y.fr', 'new_club': {'name': ' '}}, format='json')
        self.assertEqual(res.status_code, 400)


class MidnightTests(TestCase):
    def test_booking_until_midnight_is_not_completed_early(self):
        club = make_club('Alpha', hours={d: '20:00-00:00' for d in slot_rules.DAYS})
        court = Court.objects.create(club=club, name='T1')
        player = make_user('joueur')
        today = timezone.localdate()
        booking = Booking.objects.create(court=court, user=player, date=today, start_time=time(23), end_time=time(0))
        client_for(player).get('/api/bookings/')
        booking.refresh_from_db()
        self.assertEqual(booking.status, 'confirmed')
        self.assertEqual(booking.end_datetime().date(), today + timedelta(days=1))
