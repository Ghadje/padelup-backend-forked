"""RetroFold (another app of the same owner, an iPhone game console): players' compatibility reports.

A player says how one of their own games runs on their iPhone: well, playable, or not at all. Nothing
says who: a report is a count, by game and by iPhone model. The game is a SHA-256 the app computes
(no title, no file name reaches this server).
"""
from django.db import models


class CompatCount(models.Model):
    game = models.CharField(max_length=64, db_index=True)
    # Apple's model identifier ("iPhone18,3"), or "other".
    device = models.CharField(max_length=24)
    great = models.PositiveIntegerField(default=0)
    playable = models.PositiveIntegerField(default=0)
    broken = models.PositiveIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['game', 'device'], name='retrofold_compat_game_device')]
        verbose_name = 'Compatibility count'

    def __str__(self):
        return f'{self.game[:12]} {self.device}: {self.great}/{self.playable}/{self.broken}'
