"""RetroFold's compatibility reports."""
from django.core.cache import cache
from django.test import TestCase
from rest_framework.test import APIClient

from .models import CompatCount

GAME = 'a' * 64
OTHER = 'b' * 64
REPORT, GAMES = '/api/retrofold/compat/report/', '/api/retrofold/compat/games/'


class CompatTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()

    def report(self, **data):
        return self.client.post(REPORT, {'game': GAME, 'device': 'iPhone18,3', **data}, format='json')

    def test_a_report_counts_without_an_account(self):
        response = self.report(status='great')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['games'], {GAME: {'iPhone18,3': [1, 0, 0]}})
        self.assertEqual(response.json()['devices']['iPhone18,3'], 'iPhone 17')

    def test_a_changed_report_takes_the_old_one_back(self):
        self.report(status='great')
        self.report(status='great')
        response = self.report(status='broken', was='great')
        self.assertEqual(response.json()['games'][GAME]['iPhone18,3'], [1, 0, 1])

    def test_the_same_report_sent_again_changes_nothing(self):
        self.report(status='playable')
        response = self.report(status='playable', was='playable')
        self.assertEqual(response.json()['games'][GAME]['iPhone18,3'], [0, 1, 0])

    def test_a_count_never_goes_below_zero(self):
        response = self.report(status='playable', was='broken')
        self.assertEqual(response.json()['games'][GAME]['iPhone18,3'], [0, 1, 0])

    def test_what_is_not_a_report_is_refused(self):
        self.assertEqual(self.report(status='amazing').status_code, 400)
        self.assertEqual(self.client.post(REPORT, {'game': 'Some Game', 'status': 'great'}, format='json').status_code, 400)
        self.assertEqual(self.client.post(REPORT, ['x'], format='json').status_code, 400)
        self.assertEqual(CompatCount.objects.count(), 0)

    def test_an_unknown_device_is_filed_as_other(self):
        response = self.report(status='great', device='<script>')
        self.assertEqual(response.json()['games'], {GAME: {'other': [1, 0, 0]}})

    def test_the_reports_of_a_list_of_games(self):
        self.report(status='great')
        self.report(status='broken', device='iPhone17,1')
        response = self.client.post(GAMES, {'games': [GAME, OTHER, 'not a game', 7]}, format='json')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['games'], {GAME: {'iPhone18,3': [1, 0, 0], 'iPhone17,1': [0, 0, 1]}})
        self.assertEqual(self.client.post(GAMES, {'games': 'x'}, format='json').status_code, 400)

    def test_reports_are_limited_by_address(self):
        codes = [self.report(status='great').status_code for _ in range(45)]
        self.assertEqual(codes.count(200), 40)
        self.assertEqual(codes[-1], 429)
