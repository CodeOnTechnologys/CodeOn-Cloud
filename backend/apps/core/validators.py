"""Reusable validators for user-supplied infrastructure configuration.

These guard values that later end up on a managed VPS (paths, commands,
hostnames, Git refs). They are a first line of defence; the Worker Agent
re-validates every job payload independently.
"""

from __future__ import annotations

import re
from pathlib import PurePosixPath
from urllib.parse import urlparse

from django.core.exceptions import ValidationError

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_GIT_REF_RE = re.compile(r"^(?!/)(?!.*//)(?!.*\.\.)(?!.*@\{)(?!.*\.lock$)[A-Za-z0-9._/\-]{1,200}(?<!/)(?<!\.)$")
_COMMIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_HOSTNAME_LABEL_RE = re.compile(r"^(?!-)[a-z0-9-]{1,63}(?<!-)$")
_SLUG_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")


def validate_relative_path(value: str) -> None:
    """A POSIX path relative to the repository root; no traversal, no absolute paths."""
    if not value:
        return
    if _CONTROL_CHARS_RE.search(value) or "\n" in value or "\\" in value:
        raise ValidationError("Path contains forbidden characters.")
    if value.startswith("/") or value.startswith("~"):
        raise ValidationError("Path must be relative to the repository root.")
    parts = PurePosixPath(value).parts
    if any(p == ".." for p in parts):
        raise ValidationError("Path must not contain '..'.")
    if len(value) > 255:
        raise ValidationError("Path is too long.")


def validate_command(value: str) -> None:
    """A single-line command entered by the administrator.

    Commands run inside the project's isolated build/run environment on the
    target VPS, never on the Control Plane. We reject control characters and
    newlines so a command cannot smuggle extra lines into generated unit files.
    """
    if not value:
        return
    if "\n" in value or "\r" in value or _CONTROL_CHARS_RE.search(value):
        raise ValidationError("Command must be a single line without control characters.")
    if len(value) > 1000:
        raise ValidationError("Command is too long (max 1000 characters).")


def validate_git_ref(value: str) -> None:
    if not value:
        return
    if not _GIT_REF_RE.match(value) or value.startswith("-"):
        raise ValidationError("Invalid Git branch or ref name.")


def validate_commit_sha(value: str) -> None:
    if value and not _COMMIT_SHA_RE.match(value):
        raise ValidationError("Commit must be a 7–40 character hexadecimal SHA.")


def validate_repository_url(value: str) -> None:
    """Only HTTPS Git URLs (credentials are injected separately, never embedded)."""
    parsed = urlparse(value)
    if parsed.scheme != "https":
        raise ValidationError("Repository URL must use https://.")
    if not parsed.hostname:
        raise ValidationError("Repository URL must include a host.")
    if parsed.username or parsed.password:
        raise ValidationError("Do not embed credentials in the URL; use a Git credential instead.")
    if parsed.query or parsed.fragment:
        raise ValidationError("Repository URL must not contain a query string or fragment.")
    if _CONTROL_CHARS_RE.search(value) or " " in value:
        raise ValidationError("Repository URL contains forbidden characters.")
    path = parsed.path.strip("/")
    if path.count("/") < 1 or ".." in path:
        raise ValidationError("Repository URL must look like https://host/owner/repository(.git).")


def validate_hostname(value: str) -> None:
    host = value.lower().rstrip(".")
    if len(host) > 253 or "." not in host:
        raise ValidationError("Enter a fully-qualified domain name, e.g. app.example.com.")
    labels = host.split(".")
    if labels[0] == "*":
        raise ValidationError("Wildcard domains are not supported.")
    if not all(_HOSTNAME_LABEL_RE.match(label) for label in labels):
        raise ValidationError("Domain contains invalid characters.")
    if labels[-1].isdigit():
        raise ValidationError("Enter a domain name, not an IP address.")


def validate_slug_name(value: str) -> None:
    if not _SLUG_RE.match(value):
        raise ValidationError("Use lowercase letters, digits and hyphens (max 63 chars).")


def validate_env_key(value: str) -> None:
    if not _ENV_KEY_RE.match(value):
        raise ValidationError("Variable names must start with a letter or underscore and contain only A–Z, 0–9, _.")
