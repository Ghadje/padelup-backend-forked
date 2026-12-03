"""Retire des clubs les valeurs qui ne viennent pas de données réelles. Rien n'est supprimé.

  - une note sans aucun avis de joueur (saisie à la main ou par défaut) : remise à 0 ;
  - la fourchette de prix par défaut du serveur (25–60) d'un club qui n'a aucun terrain dans PadelUp : remise à 0.

    python manage.py nettoyer_clubs            # affiche seulement ce qui changerait
    python manage.py nettoyer_clubs --apply    # applique
"""
from decimal import Decimal

from django.core.management.base import BaseCommand

from app.models import Club

DEFAULT_PRICE = (Decimal('25.00'), Decimal('60.00'))


def placeholders():
    fake_ratings = Club.objects.filter(review_count=0).exclude(rating=0)
    default_prices = Club.objects.filter(courts__isnull=True, price_min=DEFAULT_PRICE[0], price_max=DEFAULT_PRICE[1])
    return fake_ratings, default_prices


def clean():
    fake_ratings, default_prices = placeholders()
    ratings = fake_ratings.update(rating=0)
    prices = Club.objects.filter(pk__in=list(default_prices.values_list('pk', flat=True))).update(price_min=0, price_max=0)
    return ratings, prices


class Command(BaseCommand):
    help = 'Retire les notes sans avis et les prix par défaut des clubs (rien n\'est supprimé).'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help='appliquer (sinon : aperçu seulement)')

    def handle(self, *args, **opts):
        fake_ratings, default_prices = placeholders()
        self.stdout.write(f'{fake_ratings.count()} club(s) avec une note sans aucun avis')
        for c in fake_ratings[:20]:
            self.stdout.write(f'  - {c.name} : {c.rating}')
        self.stdout.write(f'{default_prices.distinct().count()} club(s) sans terrain avec le prix par défaut 25–60')
        if not opts['apply']:
            self.stdout.write('Aperçu seulement : relancer avec --apply pour appliquer.')
            return
        ratings, prices = clean()
        self.stdout.write(self.style.SUCCESS(f'{ratings} note(s) et {prices} prix remis à 0.'))
