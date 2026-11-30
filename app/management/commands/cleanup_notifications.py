from django.core.management.base import BaseCommand

from app.retention import RULES, purge


class Command(BaseCommand):
    help = 'Clean up old notifications (also done daily by cleanup_old_data).'

    def handle(self, *args, **kwargs):
        rule = next(r for r in RULES if r.key == 'notifications')
        deleted_count = purge(rule)
        self.stdout.write(self.style.SUCCESS(
            f"Successfully deleted {deleted_count} notifications older than {rule.days} days."
        ))
