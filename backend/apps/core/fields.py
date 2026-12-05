"""Model fields with transparent authenticated encryption."""

from __future__ import annotations

from typing import Any

from django.db import models

from . import crypto


class EncryptedTextField(models.TextField):
    """Stores text encrypted with AES-256-GCM (see :mod:`apps.core.crypto`).

    The associated data is ``<app_label>.<model>.<field>`` so ciphertext from one
    column can never be decrypted as another. Python-side values are plaintext;
    the database only ever contains ciphertext. Never use these fields in
    filters/lookups — ciphertext is randomized.
    """

    description = "Encrypted text"

    def _aad(self) -> str:
        return f"{self.model._meta.label_lower}.{self.name}"

    def from_db_value(self, value: Any, expression: Any, connection: Any) -> str | None:
        if value is None or value == "":
            return value
        return crypto.decrypt(value, self._aad())

    def get_prep_value(self, value: Any) -> str | None:
        value = super().get_prep_value(value)
        if value is None or value == "":
            return value
        if isinstance(value, str) and value.startswith(crypto.PREFIX):
            # Already encrypted (e.g. bulk re-encryption) — store as is.
            return value
        return crypto.encrypt(str(value), self._aad())

    def value_to_string(self, obj: Any) -> str:
        # Serialization (dumpdata/backups) emits ciphertext, never plaintext.
        value = self.value_from_object(obj)
        return self.get_prep_value(value) or ""
