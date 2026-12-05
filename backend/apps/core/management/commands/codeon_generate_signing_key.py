"""Generate the Control Plane Ed25519 job-signing key (base64 32-byte seed)."""

import base64
import os

from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Print a new base64 Ed25519 seed for CODEON_SIGNING_KEY (or write it to a file)."

    def add_arguments(self, parser):
        parser.add_argument("--output", help="Write to this file with 0600 permissions instead of stdout.")

    def handle(self, *args, output=None, **options):
        seed = base64.b64encode(os.urandom(32)).decode()
        if not output:
            self.stdout.write(seed)
            return
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        fd = os.open(output, flags, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(seed + "\n")
        self.stdout.write(self.style.SUCCESS(f"Wrote signing key to {output}"))
