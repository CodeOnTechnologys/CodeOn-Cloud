from django.core.management.base import BaseCommand

from apps.core.crypto import generate_key_entry


class Command(BaseCommand):
    help = "Generate a new AES-256 encryption key entry ('id:base64') for CODEON_ENCRYPTION_KEYS."

    def add_arguments(self, parser):
        parser.add_argument("--id", dest="key_id", default=None, help="Key identifier (default: random).")

    def handle(self, *args, key_id=None, **options):
        self.stdout.write(generate_key_entry(key_id))
