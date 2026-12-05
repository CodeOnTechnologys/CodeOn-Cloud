"""Administrator accounts and tracked login sessions.

There is no public registration. Accounts are created by the installer
(``createsuperuser``) or by an existing administrator.
"""

from __future__ import annotations

import uuid

from django.contrib.auth.models import AbstractUser
from django.db import models


class User(AbstractUser):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    email = models.EmailField("email address", blank=True)
    password_changed_at = models.DateTimeField(null=True, blank=True)
    # Reserved for future TOTP 2FA: the login flow checks this flag so a
    # second step can be inserted without changing session handling.
    two_factor_enabled = models.BooleanField(default=False)

    class Meta:
        db_table = "accounts_user"

    def __str__(self) -> str:
        return self.get_username()


class UserSession(models.Model):
    """Metadata about an authenticated session, enabling listing and revocation."""

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="tracked_sessions")
    session_key = models.CharField(max_length=40, unique=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-last_seen_at"]
        indexes = [models.Index(fields=["user", "-last_seen_at"])]

    def __str__(self) -> str:
        return f"{self.user} @ {self.ip_address or 'unknown'}"
