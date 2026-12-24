"""RetroFold's compatibility reports: one address to send a report, one to read the reports of a
list of games. Open to the app without an account; a report is a count, nothing about the player."""
import re

from django.db import transaction
from django.db.models import F, Value
from django.db.models.functions import Greatest
from django.utils import timezone
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import SimpleRateThrottle
from rest_framework.views import APIView

from app.activity import client_ip

from .devices import DEVICE_NAMES
from .models import CompatCount

STATUSES = ('great', 'playable', 'broken')
GAME = re.compile(r'^[0-9a-f]{64}$')
DEVICE = re.compile(r'^(iPhone|iPad|iPod)\d{1,2},\d{1,2}$')
MAX_GAMES = 300


class _ByAddress(SimpleRateThrottle):
    """Counted by address, in memory (per process): enough to stop a loop, nothing is kept."""

    def get_cache_key(self, request, view):
        return f'retrofold_{self.scope}_{client_ip(request) or "unknown"}'


class ReportThrottle(_ByAddress):
    scope = 'compat_report'
    rate = '40/hour'


class ReadThrottle(_ByAddress):
    scope = 'compat_read'
    rate = '240/hour'


def reports_of(games):
    """{game: {device: [great, playable, broken]}} for the games that have reports."""
    out = {}
    for row in CompatCount.objects.filter(game__in=games):
        if row.great or row.playable or row.broken:
            out.setdefault(row.game, {})[row.device] = [row.great, row.playable, row.broken]
    return out


class _Open(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]


class CompatReportView(_Open):
    """POST {game, device, status, was?}: one more report; `was`, the report it replaces (the player
    changed their mind), is taken back."""
    throttle_classes = [ReportThrottle]

    def post(self, request):
        data = request.data if isinstance(request.data, dict) else {}
        game, status, was = data.get('game'), data.get('status'), data.get('was')
        if not isinstance(game, str) or not GAME.match(game) or status not in STATUSES:
            return Response({'error': 'invalid report'}, status=400)
        device = data.get('device')
        if not isinstance(device, str) or not DEVICE.match(device):
            device = 'other'
        if was != status:
            changes = {status: F(status) + 1, 'updated_at': timezone.now()}
            if was in STATUSES:
                changes[was] = Greatest(F(was) - 1, Value(0))
            with transaction.atomic():
                row, _ = CompatCount.objects.get_or_create(game=game, device=device)
                CompatCount.objects.filter(pk=row.pk).update(**changes)
        return Response({'games': reports_of([game]), 'devices': DEVICE_NAMES})


class CompatGamesView(_Open):
    """POST {games: [...]}: the reports of these games (a POST: the list is long)."""
    throttle_classes = [ReadThrottle]

    def post(self, request):
        data = request.data if isinstance(request.data, dict) else {}
        games = data.get('games')
        if not isinstance(games, list):
            return Response({'error': 'games: a list'}, status=400)
        games = [g for g in games[:MAX_GAMES] if isinstance(g, str) and GAME.match(g)]
        return Response({'games': reports_of(games), 'devices': DEVICE_NAMES})
