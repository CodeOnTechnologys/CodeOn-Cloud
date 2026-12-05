"""Validated names and paths for managed applications.

Everything the helper touches on disk, in systemd, in Nginx or in a
container engine is derived from an app slug, a release id and a slot through
these functions. No raw path from a request is ever used.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import PurePosixPath

SLUG_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
RELEASE_RE = re.compile(r"^[0-9]{8}T[0-9]{6}-[0-9a-f]{6}$")
REL_PATH_RE = re.compile(r"^[A-Za-z0-9._/-]*$")
SLOTS = ("blue", "green")


class InvalidName(ValueError):
    pass


def check_slug(app: str) -> str:
    if not isinstance(app, str) or not SLUG_RE.match(app):
        raise InvalidName(f"invalid app slug: {app!r}")
    return app


def check_release(release: str) -> str:
    if not isinstance(release, str) or not RELEASE_RE.match(release):
        raise InvalidName(f"invalid release id: {release!r}")
    return release


def check_slot(slot: str) -> str:
    if slot not in SLOTS:
        raise InvalidName(f"invalid slot: {slot!r}")
    return slot


def check_relative(path: str) -> str:
    """A path relative to a release: not absolute, no '..', safe characters only."""
    if not isinstance(path, str) or not REL_PATH_RE.match(path):
        raise InvalidName(f"invalid relative path: {path!r}")
    p = PurePosixPath(path)
    if p.is_absolute() or ".." in p.parts:
        raise InvalidName(f"path escapes the release: {path!r}")
    return "" if path in ("", ".") else str(p)


def app_user(app: str) -> str:
    """Per-application Linux user (names are limited to 32 characters)."""
    check_slug(app)
    name = f"codeon-app-{app}"
    if len(name) <= 32:
        return name
    return f"cap-{app[:21].rstrip('-')}-{hashlib.sha256(app.encode()).hexdigest()[:6]}"


def unit_name(app: str, slot: str) -> str:
    return f"codeon-app-{check_slug(app)}-{check_slot(slot)}.service"


def other_slot(slot: str) -> str:
    return "green" if check_slot(slot) == "blue" else "blue"


def image_name(app: str) -> str:
    return f"codeon/{check_slug(app)}"


def container_name(app: str, slot: str) -> str:
    return f"codeon-{check_slug(app)}-{check_slot(slot)}"


def compose_project(app: str, slot: str) -> str:
    return f"codeon-{check_slug(app)}-{check_slot(slot)}"


@dataclass(frozen=True)
class AppPaths:
    root: PurePosixPath  # /opt/codeon/apps/<app>

    @property
    def releases(self) -> PurePosixPath:
        return self.root / "releases"

    @property
    def shared(self) -> PurePosixPath:
        return self.root / "shared"

    @property
    def config(self) -> PurePosixPath:
        return self.root / "config"

    @property
    def current(self) -> PurePosixPath:
        return self.root / "current"

    @property
    def home(self) -> PurePosixPath:
        return self.shared / ".home"

    def release(self, release: str) -> PurePosixPath:
        return self.releases / check_release(release)

    def env_file(self, release: str, kind: str = "systemd") -> PurePosixPath:
        return self.config / f"{check_release(release)}.{'env' if kind == 'systemd' else 'docker.env'}"

    def manifest(self, release: str) -> PurePosixPath:
        return self.config / f"{check_release(release)}.json"
