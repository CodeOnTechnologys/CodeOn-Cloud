from __future__ import annotations

import json

from django import forms
from django.core.exceptions import ValidationError

from apps.core.validators import validate_env_key
from apps.servers.models import Server

from .frameworks import apply_defaults
from .models import Project

_INPUT = {"class": "input"}
_CHECK = {"class": "rounded border-zinc-300 dark:border-zinc-700"}


class ServerChoiceField(forms.ModelChoiceField):
    """Server select whose options carry the runtimes reported by each agent,
    so the browser can hide unsupported methods (validated again server-side)."""

    def label_from_instance(self, obj: Server) -> str:
        return f"{obj.name} ({obj.get_effective_status_display()})"


class ServerSelect(forms.Select):
    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(name, value, label, selected, index, subindex, attrs)
        instance = getattr(value, "instance", None)
        if instance is not None:
            option["attrs"]["data-methods"] = json.dumps(instance.supported_deployment_methods)
        return option


class ProjectForm(forms.ModelForm):
    server = ServerChoiceField(queryset=Server.objects.order_by("name"), widget=ServerSelect(attrs={**_INPUT, "data-server-select": ""}))

    class Meta:
        model = Project
        fields = [
            "name", "slug", "description", "server", "deployment_method", "framework",
            "repository_url", "branch", "pinned_commit", "git_credential", "root_directory",
            "install_command", "build_command", "start_command", "static_output_directory",
            "app_port", "dockerfile_path", "compose_file_path", "compose_service",
            "health_check_type", "health_check_path", "health_check_expected_status",
            "health_check_expected_content", "health_check_timeout_seconds", "health_check_retries",
            "health_check_interval_seconds", "deploy_timeout_seconds", "release_retention",
            "cpu_limit", "memory_limit_mb", "is_paused",
        ]
        widgets = {
            "deployment_method": forms.Select(attrs={**_INPUT, "data-method-select": ""}),
            "is_paused": forms.CheckboxInput(attrs=_CHECK),
            "install_command": forms.TextInput(attrs={**_INPUT, "class": "input font-mono text-xs"}),
            "build_command": forms.TextInput(attrs={**_INPUT, "class": "input font-mono text-xs"}),
            "start_command": forms.TextInput(
                attrs={**_INPUT, "class": "input font-mono text-xs", "placeholder": ".venv/bin/gunicorn --bind 127.0.0.1:$PORT app:app"}
            ),
            "repository_url": forms.URLInput(attrs={**_INPUT, "placeholder": "https://github.com/owner/repo.git"}),
        }
        help_texts = {
            "slug": "Lowercase name used for the app user, service and directories. Cannot change later.",
            "install_command": "Leave blank to use the framework preset.",
            "build_command": "Leave blank to use the framework preset.",
            "start_command": "Must listen on $PORT (assigned per blue/green slot). Leave blank for the preset.",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name, field in self.fields.items():
            field.widget.attrs.setdefault("class", "input")
            if name == "is_paused":
                field.widget.attrs["class"] = _CHECK["class"]
        # UUID primary keys exist before saving, so use _state.adding, not pk.
        if not self.instance._state.adding:
            self.fields["slug"].disabled = True  # identifies on-disk resources; immutable

    def clean_slug(self) -> str:
        slug = self.cleaned_data["slug"]
        if not self.instance._state.adding:
            return self.instance.slug
        return slug

    def clean(self):
        data = super().clean()
        # Fill blank commands from the framework preset *before* model
        # validation, so the stored project shows exactly what will run.
        if data.get("framework"):
            from types import SimpleNamespace

            probe = SimpleNamespace(
                framework=data["framework"],
                **{f: data.get(f, "") for f in ("install_command", "build_command", "start_command", "static_output_directory")},
            )
            for field in apply_defaults(probe):
                data[field] = getattr(probe, field)
        server = data.get("server")
        method = data.get("deployment_method")
        if server and method and method not in server.supported_deployment_methods:
            self.add_error("deployment_method", f"Not available on {server.name} (as reported by its agent).")
        return data


class EnvVarForm(forms.Form):
    key = forms.CharField(max_length=128, validators=[validate_env_key], widget=forms.TextInput(attrs={**_INPUT, "class": "input font-mono"}))
    value = forms.CharField(required=False, widget=forms.Textarea(attrs={**_INPUT, "rows": 2, "class": "input font-mono text-xs"}))
    is_secret = forms.BooleanField(required=False, initial=True, widget=forms.CheckboxInput(attrs=_CHECK))


class ConfirmProjectNameForm(forms.Form):
    confirm_name = forms.CharField(widget=forms.TextInput(attrs={**_INPUT, "autocomplete": "off"}))

    def __init__(self, *args, expected: str, **kwargs):
        super().__init__(*args, **kwargs)
        self.expected = expected

    def clean_confirm_name(self) -> str:
        value = self.cleaned_data["confirm_name"].strip()
        if value != self.expected:
            raise ValidationError("The name does not match.")
        return value
