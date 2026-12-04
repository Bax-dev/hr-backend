import time

from django.core.management.base import BaseCommand

from hr_app_backend.platform.bulk_notifications import process_email_queue


class Command(BaseCommand):
    help = 'Process queued employee notification emails.'

    def add_arguments(self, parser):
        parser.add_argument('--batch-size', type=int, default=100)
        parser.add_argument('--once', action='store_true', help='Drain the queue (up to ~4 minutes) and exit.')
        parser.add_argument('--poll-seconds', type=float, default=2)

    def handle(self, *args, **options):
        batch_size = max(1, options['batch_size'])
        # --once runs every 5 minutes from the scheduler: keep going while batches are
        # full, but stop before the next run starts.
        deadline = time.monotonic() + 240
        total = 0
        while True:
            count = process_email_queue(batch_size=batch_size)
            total += count
            if options['once'] and (count < batch_size or time.monotonic() >= deadline):
                self.stdout.write(self.style.SUCCESS(f'Processed {total} queued email(s).'))
                return
            if count == 0:
                time.sleep(max(0.1, options['poll_seconds']))
