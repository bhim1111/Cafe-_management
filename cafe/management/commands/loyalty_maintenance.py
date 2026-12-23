"""Check loyalty balances against the ledger and delete old one-time codes.

Run daily (e.g. a Render cron job):  python manage.py loyalty_maintenance
"""

from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from cafe import loyalty
from cafe.models import OTPVerification, Restaurant
from cafe.tenant_context import restaurant_context


class Command(BaseCommand):
    help = "Report customers whose cached points/stamps differ from the ledger, and purge expired SMS codes."

    def add_arguments(self, parser):
        parser.add_argument("--keep-days", type=int, default=7, help="Keep one-time code records this many days.")

    def handle(self, *args, keep_days, **options):
        problems = 0
        for restaurant in Restaurant.objects.all():
            with restaurant_context(restaurant.pk):
                for customer, points, stamps in loyalty.ledger_mismatches():
                    problems += 1
                    self.stdout.write(
                        self.style.WARNING(
                            f"{restaurant.slug}: customer {customer.pk} cached {customer.loyalty_points} points/"
                            f"{customer.stamps_balance} stamps, ledger {points}/{stamps}"
                        )
                    )
        deleted, _ = OTPVerification.all_objects.filter(
            created_at__lt=timezone.now() - timedelta(days=keep_days)
        ).delete()
        self.stdout.write(f"Ledger mismatches: {problems}. Old one-time codes deleted: {deleted}.")
        if problems:
            raise SystemExit(1)
