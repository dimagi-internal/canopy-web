from django.core.management.base import BaseCommand, CommandError

from canopy_sdk import errors
from canopy_sdk.products import ProductError


class Command(BaseCommand):
    help = "Send canopy one test error, to check that this product's errors reach it. It makes no problem there."

    def handle(self, *args, **options):
        try:
            answer = errors.send_test_error()
        except ProductError as exc:
            raise CommandError(f"canopy did not take it: {exc}") from exc
        self.stdout.write(f"canopy took a test error for {answer.get('product') or 'this product'}.")
