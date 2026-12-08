from django.core.management.base import BaseCommand, CommandError

from django.utils import timezone

from inventory.login_notifications import MAX_ATTEMPTS, send_pending_login_notifications
from inventory.models import LoginEmailNotification


class Command(BaseCommand):
    help = 'Retry due sign-in email receipts, including records left after a server restart.'

    def add_arguments(self, parser):
        parser.add_argument('--limit', type=int, default=100)
        parser.add_argument('--retry-failed', action='store_true', help='Requeue receipts that exhausted automatic retries.')

    def handle(self, *args, **options):
        if options['limit'] < 1:
            raise CommandError('--limit must be positive')
        if options['retry_failed']:
            LoginEmailNotification.objects.filter(
                sent_at__isnull=True, attempt_count__gte=MAX_ATTEMPTS,
            ).update(attempt_count=0, next_attempt_at=timezone.now())
        count = send_pending_login_notifications(limit=options['limit'])
        self.stdout.write(f'Sent {count} sign-in email receipt(s).')
