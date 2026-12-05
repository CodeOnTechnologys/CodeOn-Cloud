"""Framework presets for native deployments.

Presets only fill *empty* fields when a project is saved, so the exact
commands that will run are always visible (and editable) in the UI — the
agent never invents commands. Every start command binds to ``$PORT``, which
the agent assigns per blue/green slot.

PHP and Laravel presets use PHP's built-in server, which is acceptable for
small internal apps but is not a production-grade PHP runtime; replace the
start command (e.g. with FrankenPHP or RoadRunner) for production traffic.
"""

from __future__ import annotations

from dataclasses import dataclass

from .models import Framework

PY_VENV = "python3 -m venv .venv && .venv/bin/pip install --no-cache-dir -r requirements.txt"


@dataclass(frozen=True)
class Preset:
    install: str = ""
    build: str = ""
    start: str = ""
    static_output: str = ""
    health_type: str = "http"


PRESETS: dict[str, Preset] = {
    Framework.DJANGO: Preset(
        install=PY_VENV,
        build=".venv/bin/python manage.py collectstatic --noinput",
        start="",  # WSGI module differs per project: e.g. .venv/bin/gunicorn --bind 127.0.0.1:$PORT mysite.wsgi
    ),
    Framework.FLASK: Preset(install=PY_VENV, start=".venv/bin/gunicorn --bind 127.0.0.1:$PORT app:app"),
    Framework.FASTAPI: Preset(install=PY_VENV, start=".venv/bin/uvicorn main:app --host 127.0.0.1 --port $PORT"),
    Framework.PYTHON: Preset(install=PY_VENV, health_type="tcp"),
    Framework.NODEJS: Preset(install="npm ci", start="npm start"),
    Framework.NEXTJS: Preset(install="npm ci", build="npm run build", start="npx next start -H 127.0.0.1 -p $PORT"),
    Framework.REACT: Preset(install="npm ci", build="npm run build", static_output="build"),
    Framework.STATIC: Preset(static_output=""),
    Framework.PHP: Preset(start="php -S 127.0.0.1:$PORT -t public"),
    Framework.LARAVEL: Preset(
        install="composer install --no-dev --no-interaction --optimize-autoloader",
        build="php artisan config:cache && php artisan route:cache",
        start="php artisan serve --host=127.0.0.1 --port=$PORT",
    ),
    Framework.CUSTOM: Preset(),
}


def apply_defaults(project) -> list[str]:
    """Fill blank command fields from the framework preset. Returns changed field names."""
    preset = PRESETS.get(project.framework, Preset())
    changed = []
    for field, value in (
        ("install_command", preset.install),
        ("build_command", preset.build),
        ("start_command", preset.start),
        ("static_output_directory", preset.static_output),
    ):
        if value and not getattr(project, field):
            setattr(project, field, value)
            changed.append(field)
    return changed
