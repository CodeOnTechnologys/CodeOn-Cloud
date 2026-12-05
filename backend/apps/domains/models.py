"""Custom domains and their TLS certificates.

A domain only becomes ACTIVE after DNS has been verified to point at the
project's server *and* the reverse proxy health check succeeded.
"""

from __future__ import annotations

from django.db import models
from django.db.models import Q

from apps.core.models import UUIDModel
from apps.core.validators import validate_hostname


class Domain(UUIDModel):
    class Status(models.TextChoices):
        PENDING_DNS = "pending_dns", "Waiting for DNS"
        DNS_VERIFIED = "dns_verified", "DNS verified"
        CONFIGURING = "configuring", "Configuring proxy"
        ACTIVE = "active", "Active"
        ERROR = "error", "Error"

    class SSLStatus(models.TextChoices):
        DISABLED = "disabled", "Disabled"
        PENDING = "pending", "Pending issuance"
        ISSUED = "issued", "Issued"
        RENEWAL_DUE = "renewal_due", "Renewal due"
        FAILED = "failed", "Failed"

    hostname = models.CharField(max_length=253, unique=True, validators=[validate_hostname])
    project = models.ForeignKey(
        "projects.Project", null=True, blank=True, on_delete=models.SET_NULL, related_name="domains"
    )
    is_primary = models.BooleanField(default=False)
    redirect_to_primary = models.BooleanField(default=False)
    status = models.CharField(max_length=14, choices=Status.choices, default=Status.PENDING_DNS, db_index=True)
    status_message = models.CharField(max_length=300, blank=True)

    ssl_enabled = models.BooleanField(default=True)
    ssl_status = models.CharField(max_length=12, choices=SSLStatus.choices, default=SSLStatus.PENDING)
    https_redirect = models.BooleanField(default=True)
    certificate_issued_at = models.DateTimeField(null=True, blank=True)
    certificate_expires_at = models.DateTimeField(null=True, blank=True, db_index=True)

    dns_verified_at = models.DateTimeField(null=True, blank=True)
    last_checked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["hostname"]
        constraints = [
            models.UniqueConstraint(
                fields=["project"], condition=Q(is_primary=True), name="domains_one_primary_per_project"
            ),
        ]

    def __str__(self) -> str:
        return self.hostname

    def save(self, *args, **kwargs):
        self.hostname = self.hostname.lower().rstrip(".")
        super().save(*args, **kwargs)
