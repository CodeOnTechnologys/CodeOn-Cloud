# Native Deployment

Runs applications directly on the VPS under systemd, one sandboxed service per blue/green slot, with Nginx in front.

## Server requirements
- Ubuntu 24.04+ or Debian 13+, with the agent installed with deployments enabled (`codeon-helper.socket` active).
- `git`, `systemd-run`, `systemctl` and `useradd` (part of the base system on supported distributions).
- The language runtimes your projects need (`python3` with `python3-venv`, `node`/`npm`, `php`/`composer`). Detected runtimes appear on the server page.
- **Nginx** for public routing (optional). Without it, deployments still start and pass health checks, and routing is reported as *deferred*.

## Layout
```
/opt/codeon/apps/<app>/
  current -> releases/<release>          repointed atomically after a healthy switch
  releases/<release>/                    checkout + build output (owned by the app user)
  shared/{logs,storage,uploads}          persistent data: never deleted by CodeOn
  shared/.home                           HOME for builds and the app (caches)
  config/<release>.env                   environment for that release (root:app 0640)
  config/<release>.json                  release manifest (start command, limits, …)
/etc/systemd/system/codeon-app-<app>-{blue,green}.service
/etc/nginx/codeon/upstreams/<app>.conf   upstream codeon_app_<app> → 127.0.0.1:<active port>
```
Each app runs as its own system user, `codeon-app-<app>`, with no shell or login. Long slugs are shortened to fit Linux's 32-character limit with a hash suffix.

## Pipeline
| Stage | What happens |
|---|---|
| validating | Required tools present; app user and directories created; new release directory; env file and manifest written |
| cloning | `git fetch --depth=1` of the exact commit (pinned) or branch head, run as the app user; the resolved SHA is recorded; `.git` removed |
| building | `install_command`, then `build_command`, each as the app user in a sandboxed transient unit (see BUILD_SECURITY.md) |
| deploying | Unit for the **inactive** slot generated from a fixed template, checked with `systemd-analyze verify`, installed (static sites: `index.html` verified instead) |
| starting | `systemctl start codeon-app-<app>-<slot>` |
| health_checking | HTTP / TCP / process checks against `127.0.0.1:<slot port>`, with retries; the process must still be running |
| switching_traffic | Nginx upstream switched (tested and reloaded, restored on failure); `current` repointed; new slot enabled; old slot stopped and disabled |

If a step fails after `starting`, the new slot is stopped and the previous routing restored. The deployment ends **rolled back**, and the previous release kept serving throughout.

## Framework presets
Blank commands are filled from the preset when the project is saved, so the UI always shows exactly what will run:

| Framework | Install | Build | Start |
|---|---|---|---|
| Django | venv + `pip install -r requirements.txt` | `collectstatic` | *(set yours: `.venv/bin/gunicorn --bind 127.0.0.1:$PORT mysite.wsgi`)* |
| Flask | venv + pip | — | `.venv/bin/gunicorn --bind 127.0.0.1:$PORT app:app` |
| FastAPI | venv + pip | — | `.venv/bin/uvicorn main:app --host 127.0.0.1 --port $PORT` |
| Python | venv + pip | — | *(yours; TCP health check by default)* |
| Node.js | `npm ci` | — | `npm start` (must read `PORT`) |
| Next.js | `npm ci` | `npm run build` | `npx next start -H 127.0.0.1 -p $PORT` |
| React | `npm ci` | `npm run build` | static, served from `build/` |
| Static | — | — | static, served from the repo root or the output directory |
| PHP | — | — | `php -S 127.0.0.1:$PORT -t public` ⚠ |
| Laravel | `composer install --no-dev …` | `config:cache`, `route:cache` | `php artisan serve --host=127.0.0.1 --port=$PORT` ⚠ |

⚠ PHP's built-in server is fine for small internal apps but is not production-grade. Use FrankenPHP, RoadRunner or similar as the start command for real traffic. PHP-FPM pools are not managed by CodeOn yet.

Every release gets its own virtual environment or `node_modules`, so a rollback never runs old code against new dependencies.

## Environment
The resolved variables (groups, then project, then deployment override) are written to `config/<release>.env` in systemd `EnvironmentFile` format, with escaping applied so multi-line values are preserved. The unit also sets `PORT`, `CODEON_APP`, `CODEON_RELEASE` and `HOME`, which projects cannot override.

## Service unit (generated)
The unit file contains only fixed directives. Project values appear only as escaped *values*: the start command is quoted as one `/bin/sh -c` argument with `%`, `$`, `"` and `\` escaped, and newlines are rejected. Sandbox settings: `User=` (app user), `NoNewPrivileges`, `ProtectSystem=strict`, `ProtectHome`, `PrivateTmp`, `PrivateDevices`, kernel protections, an empty capability set, `ReadWritePaths=` limited to its release and `shared/`, `TasksMax`, and optional `MemoryMax`/`CPUQuota`.

## Database migrations
CodeOn never runs migrations implicitly. Put them in the build command if you want them per deploy (for example `.venv/bin/python manage.py migrate --noinput`). Migrations then run **before** the switch, against the live database. Write backward-compatible migrations so the previous release keeps working during the overlap. See [ROLLBACK.md](ROLLBACK.md).
