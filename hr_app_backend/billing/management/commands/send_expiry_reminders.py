from django.core.management.base import BaseCommand

from hr_app_backend.billing.services import send_plan_expiry_reminders


class Command(BaseCommand):
    help = 'Email companies whose plan ends in 5, 2 or 1 day(s). Run once a day.'

    def handle(self, *args, **options):
        count = send_plan_expiry_reminders()
        self.stdout.write(self.style.SUCCESS(f'Sent {count} plan expiry reminder(s).'))
