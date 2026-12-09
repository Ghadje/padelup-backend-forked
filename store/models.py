from django.contrib.auth.models import User
from django.db import models


class StoreSubscription(models.Model):
    """Abonnement PadelUp+ (réservation auto) acheté sur l'App Store ou sur Google Play, vérifié par le serveur.

    Un abonnement (identifiant d'origine Apple, ou commande Google Play « google:GPA.… ») appartient à un seul compte
    PadelUp. La date de fin suit les renouvellements (envoyés par l'app ou par les notifications d'Apple et de Google)."""
    STORES = [('apple', 'App Store'), ('google', 'Google Play')]

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='store_subscriptions')
    store = models.CharField(max_length=10, choices=STORES, default='apple')
    product_id = models.CharField(max_length=200)
    original_transaction_id = models.CharField(max_length=100, unique=True)
    # Google Play : jeton d'achat (le même à chaque renouvellement), pour relire l'abonnement et suivre les notifications.
    purchase_token = models.CharField(max_length=512, blank=True, db_index=True)
    last_transaction_id = models.CharField(max_length=100, blank=True)
    bundle_id = models.CharField(max_length=200, blank=True)
    environment = models.CharField(max_length=20, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-expires_at']
        verbose_name = 'Abonnement PadelUp+'
        verbose_name_plural = 'Abonnements PadelUp+'

    def is_active(self, now=None):
        from django.utils import timezone
        return bool(self.expires_at and not self.revoked_at and self.expires_at > (now or timezone.now()))

    def __str__(self):
        return f'{self.user.username} · {self.product_id} · fin {self.expires_at:%Y-%m-%d}' if self.expires_at else self.product_id


class AutoBookingUse(models.Model):
    """Une réservation faite par la réservation auto. Les premières sont offertes (AUTOBOOK_FREE), ensuite il faut
    l'abonnement. Une même réservation (règle + créneau) n'est comptée qu'une fois."""
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='autobook_uses')
    key = models.CharField(max_length=200)
    club_name = models.CharField(max_length=200, blank=True)
    provider = models.CharField(max_length=40, blank=True)
    start = models.DateTimeField(null=True, blank=True)
    free = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ('user', 'key')
        ordering = ['-created_at']
        verbose_name = 'Réservation auto'
        verbose_name_plural = 'Réservations auto'

    def __str__(self):
        return f'{self.user.username} · {self.club_name} · {"offerte" if self.free else "abonnement"}'
