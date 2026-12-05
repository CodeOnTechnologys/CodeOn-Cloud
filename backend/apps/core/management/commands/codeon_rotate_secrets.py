"""Re-encrypt every EncryptedTextField value that is not under the primary key.

Workflow for key rotation:
1. Prepend a new key to CODEON_ENCRYPTION_KEYS (it becomes primary).
2. Run ``python manage.py codeon_rotate_secrets``.
3. Once it reports 0 remaining, remove the old key.
"""

from django.apps import apps
from django.core.management.base import BaseCommand
from django.db import connection, transaction

from apps.core import crypto
from apps.core.fields import EncryptedTextField


class Command(BaseCommand):
    help = "Re-encrypt stored secrets under the current primary encryption key."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, dry_run: bool = False, **options):
        qn = connection.ops.quote_name
        total = 0
        for model in apps.get_models():
            for field in (f for f in model._meta.concrete_fields if isinstance(f, EncryptedTextField)):
                aad = f"{model._meta.label_lower}.{field.name}"
                table, pk_col = qn(model._meta.db_table), qn(model._meta.pk.column)
                with connection.cursor() as cursor:
                    cursor.execute(f"SELECT {pk_col}, {qn(field.column)} FROM {table}")  # noqa: S608 - identifiers quoted
                    rows = cursor.fetchall()
                for pk, token in rows:
                    if not token or not crypto.needs_rotation(token):
                        continue
                    total += 1
                    if dry_run:
                        continue
                    with transaction.atomic(), connection.cursor() as cursor:
                        cursor.execute(
                            f"UPDATE {table} SET {qn(field.column)} = %s WHERE {pk_col} = %s",  # noqa: S608
                            [crypto.rotate(token, aad), pk],
                        )
        verb = "Would re-encrypt" if dry_run else "Re-encrypted"
        self.stdout.write(self.style.SUCCESS(f"{verb} {total} value(s)."))
