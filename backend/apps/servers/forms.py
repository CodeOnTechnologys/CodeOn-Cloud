from __future__ import annotations

import re

from django import forms
from django.core.exceptions import ValidationError

from apps.agents.services.jobs import DIAGNOSTIC_JOB_TYPES, HealthCheckPayload
from apps.deployments.models import DeploymentJob

from .models import Server, ServerTag

_TAG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
_HOST_RE = re.compile(r"^(?=.{1,253}$)[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?$")


class ServerForm(forms.ModelForm):
    tags_text = forms.CharField(
        label="Tags",
        required=False,
        help_text="Comma-separated, e.g. production, eu-west",
        widget=forms.TextInput(attrs={"class": "input", "placeholder": "production, eu-west"}),
    )

    class Meta:
        model = Server
        fields = ["name", "hostname", "ip_address", "location", "notes", "is_control_plane"]
        widgets = {
            "name": forms.TextInput(attrs={"class": "input", "placeholder": "web-1", "autofocus": True}),
            "hostname": forms.TextInput(attrs={"class": "input", "placeholder": "web-1.example.com"}),
            "ip_address": forms.TextInput(attrs={"class": "input", "placeholder": "203.0.113.10"}),
            "location": forms.TextInput(attrs={"class": "input", "placeholder": "Frankfurt"}),
            "notes": forms.Textarea(attrs={"class": "input", "rows": 4}),
            "is_control_plane": forms.CheckboxInput(attrs={"class": "rounded border-zinc-300 dark:border-zinc-700"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.fields["tags_text"].initial = ", ".join(t.name for t in self.instance.tags.all())

    def clean_name(self) -> str:
        name = self.cleaned_data["name"].strip()
        if not re.match(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,79}$", name):
            raise ValidationError("Use letters, digits, spaces, dots, dashes or underscores.")
        return name

    def clean_hostname(self) -> str:
        hostname = self.cleaned_data.get("hostname", "").strip()
        if hostname and not _HOST_RE.match(hostname):
            raise ValidationError("Enter a valid hostname.")
        return hostname

    def clean_tags_text(self) -> list[str]:
        raw = self.cleaned_data.get("tags_text", "")
        tags = sorted({t.strip().lower() for t in raw.split(",") if t.strip()})
        if len(tags) > 10:
            raise ValidationError("At most 10 tags.")
        bad = [t for t in tags if not _TAG_RE.match(t)]
        if bad:
            raise ValidationError(f"Invalid tag(s): {', '.join(bad)}. Use lowercase letters, digits and dashes.")
        return tags

    def save(self, commit: bool = True) -> Server:
        server = super().save(commit=commit)
        if commit:
            server.tags.set([ServerTag.objects.get_or_create(name=t)[0] for t in self.cleaned_data["tags_text"]])
        return server


class EnrollmentForm(forms.Form):
    ttl_minutes = forms.TypedChoiceField(
        label="Token valid for",
        coerce=int,
        choices=[(5, "5 minutes"), (15, "15 minutes"), (30, "30 minutes"), (60, "1 hour")],
        initial=15,
        widget=forms.Select(attrs={"class": "input"}),
    )


class ConfirmNameForm(forms.Form):
    """Type-the-name confirmation for destructive actions."""

    confirm_name = forms.CharField(widget=forms.TextInput(attrs={"class": "input", "autocomplete": "off"}))
    reason = forms.CharField(required=False, max_length=200, widget=forms.TextInput(attrs={"class": "input"}))

    def __init__(self, *args, expected: str, **kwargs):
        super().__init__(*args, **kwargs)
        self.expected = expected

    def clean_confirm_name(self) -> str:
        value = self.cleaned_data["confirm_name"].strip()
        if value != self.expected:
            raise ValidationError("The name does not match.")
        return value


class JobForm(forms.Form):
    job_type = forms.ChoiceField(
        choices=[(t, DeploymentJob.JobType(t).label) for t in DIAGNOSTIC_JOB_TYPES],
        widget=forms.Select(attrs={"class": "input"}),
    )
    url = forms.CharField(
        label="Local URL (health check only)",
        required=False,
        max_length=300,
        widget=forms.TextInput(attrs={"class": "input", "placeholder": "http://127.0.0.1:8000/health"}),
    )

    def clean(self):
        data = super().clean()
        if data.get("job_type") == DeploymentJob.JobType.HEALTH_CHECK and data.get("url"):
            try:
                HealthCheckPayload(url=data["url"])
            except ValueError as exc:
                self.add_error("url", str(exc).splitlines()[-1])
        elif data.get("url"):
            self.add_error("url", "A URL is only used by health checks.")
        return data

    def payload(self) -> dict:
        if self.cleaned_data["job_type"] == DeploymentJob.JobType.HEALTH_CHECK and self.cleaned_data.get("url"):
            return {"url": self.cleaned_data["url"]}
        return {}
