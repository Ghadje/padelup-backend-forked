"""PadelUp+ dans le dashboard d'administration : abonnements (App Store et Google Play) et réservations auto.

Réservé aux administrateurs. Les achats de test (bac à sable Apple, testeurs Google Play) sont marqués et ne
comptent pas dans les chiffres : le dashboard peut les afficher à part pour vérifier un achat de test."""
from django.conf import settings
from django.db.models import Count, Q
from django.utils import timezone
from rest_framework.response import Response
from rest_framework.views import APIView

from app.views import IsAdminUserRole

from .models import AutoBookingUse, StoreSubscription

# Apple : « Sandbox » (et « Xcode » en développement) ; Google Play : « Test » pour les testeurs de licence.
TEST_ENVIRONMENTS = {'sandbox', 'xcode', 'test'}
LIST_LIMIT = 500
RECENT_USES = 50


def is_test(sub):
    return (sub.environment or '').lower() in TEST_ENVIRONMENTS


def plan_of(product_id):
    if 'annuel' in product_id:
        return 'yearly'
    if 'mensuel' in product_id:
        return 'monthly'
    return product_id


def status_of(sub, now):
    if sub.revoked_at:
        return 'revoked'
    return 'active' if sub.expires_at and sub.expires_at > now else 'expired'


def _player(user):
    profile = getattr(user, 'profile', None)
    return {
        'id': user.id,
        'username': user.username,
        'email': user.email,
        'full_name': (getattr(profile, 'full_name', '') or '').strip(),
    }


class PlusDashboardView(APIView):
    """GET : chiffres clés, abonnements (les plus récents d'abord) et dernières réservations auto."""
    permission_classes = [IsAdminUserRole]

    def get(self, request):
        now = timezone.now()
        subs = list(StoreSubscription.objects.select_related('user', 'user__profile').order_by('-updated_at')[:LIST_LIMIT])

        rows = []
        for sub in subs:
            rows.append({
                'id': sub.id,
                'player': _player(sub.user),
                'store': sub.store,
                'product_id': sub.product_id,
                'plan': plan_of(sub.product_id),
                'environment': sub.environment,
                'is_test': is_test(sub),
                'status': status_of(sub, now),
                'expires_at': sub.expires_at,
                'revoked_at': sub.revoked_at,
                'created_at': sub.created_at,
                'updated_at': sub.updated_at,
            })

        real_active = [r for r in rows if r['status'] == 'active' and not r['is_test']]
        uses = AutoBookingUse.objects.aggregate(
            n_total=Count('id'), n_free=Count('id', filter=Q(free=True)), n_paid=Count('id', filter=Q(free=False)),
            n_players=Count('user', distinct=True),
        )
        summary = {
            'active': len(real_active),
            'active_apple': sum(1 for r in real_active if r['store'] == 'apple'),
            'active_google': sum(1 for r in real_active if r['store'] == 'google'),
            'active_monthly': sum(1 for r in real_active if r['plan'] == 'monthly'),
            'active_yearly': sum(1 for r in real_active if r['plan'] == 'yearly'),
            'subscribers_ever': len({r['player']['id'] for r in rows if not r['is_test']}),
            'test_active': sum(1 for r in rows if r['status'] == 'active' and r['is_test']),
            'free_per_player': settings.AUTOBOOK_FREE,
            'uses_total': uses['n_total'],
            'uses_free': uses['n_free'],
            'uses_paid': uses['n_paid'],
            'uses_players': uses['n_players'],
        }

        recent = AutoBookingUse.objects.select_related('user', 'user__profile').order_by('-created_at')[:RECENT_USES]
        recent_uses = [{
            'id': u.id,
            'player': _player(u.user),
            'club_name': u.club_name,
            'provider': u.provider,
            'start': u.start,
            'free': u.free,
            'created_at': u.created_at,
        } for u in recent]

        return Response({'summary': summary, 'subscriptions': rows, 'recent_uses': recent_uses, 'generated_at': now})
