from django.core.management.base import BaseCommand

from app.retention import RULES, run_cleanup


class Command(BaseCommand):
    help = 'Delete logs and short-lived records past their retention period (see app/retention.py).'

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true', help='Only count what would be deleted.')

    def handle(self, *args, dry_run=False, **options):
        results = run_cleanup(dry_run=dry_run)
        verb = 'would delete' if dry_run else 'deleted'
        for rule in RULES:
            count = results.get(rule.key, 'failed')
            self.stdout.write(f'{rule.label} (> {rule.days} days): {verb} {count}')
        self.stdout.write(self.style.SUCCESS('Done.'))
