#!/usr/bin/env bash
# =============================================================================
# CodeOn Cloud — Worker Agent installer (Ubuntu / Debian)
#
#   sudo ./installer/agent-install.sh --control-plane-url https://cloud.example.com \
#        --source ./worker-agent
#
# The enrollment token is read from a hidden prompt (or --token-file) and passed
# to the agent on stdin: it never appears in process arguments, shell history,
# or on disk. Re-running the script is safe (idempotent): existing configuration
# and identity are kept unless you explicitly ask to replace them.
#
# Do NOT pipe this script from the network into a root shell. Download the
# release archive, verify its SHA-256, then run the script from it.
# =============================================================================
set -Eeuo pipefail
umask 027

readonly AGENT_USER="codeon-agent"
readonly INSTALL_DIR="/opt/codeon-agent"
readonly VENV_DIR="${INSTALL_DIR}/venv"
readonly SRC_DIR="${INSTALL_DIR}/src"
readonly CONFIG_DIR="/etc/codeon-agent"
readonly CONFIG_FILE="${CONFIG_DIR}/config.toml"
readonly STATE_DIR="/var/lib/codeon-agent"
readonly UNIT_PATH="/etc/systemd/system/codeon-agent.service"
readonly APPS_ROOT="/opt/codeon"
readonly MIN_PY_MINOR=12
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
readonly SCRIPT_DIR

CONTROL_PLANE_URL=""
SOURCE_DIR=""
ARCHIVE=""
ARCHIVE_SHA256=""
WHEELHOUSE=""
TOKEN_FILE=""
ALLOW_INSECURE_HTTP="false"
ENABLE_DOCKER_GROUP="false"
RECONFIGURE="false"
REENROLL="false"
ASSUME_YES="false"
ENABLE_DEPLOYMENTS="true"
WORK_DIR=""

# ----------------------------------------------------------------- helpers
c_red=$'\033[31m'; c_grn=$'\033[32m'; c_ylw=$'\033[33m'; c_rst=$'\033[0m'
[[ -t 1 ]] || { c_red=""; c_grn=""; c_ylw=""; c_rst=""; }
info()  { printf '%s==>%s %s\n' "$c_grn" "$c_rst" "$*"; }
warn()  { printf '%s[warn]%s %s\n' "$c_ylw" "$c_rst" "$*" >&2; }
die()   { printf '%s[error]%s %s\n' "$c_red" "$c_rst" "$*" >&2; exit 1; }
cleanup() { [[ -n "$WORK_DIR" && -d "$WORK_DIR" ]] && rm -rf -- "$WORK_DIR"; unset CODEON_TOKEN || true; }
trap cleanup EXIT
trap 'die "Installation failed at line $LINENO."' ERR

confirm() {
  [[ "$ASSUME_YES" == "true" ]] && return 0
  local reply
  read -r -p "$1 [y/N] " reply </dev/tty || return 1
  [[ "$reply" =~ ^[Yy]$ ]]
}

usage() {
  cat <<'EOF'
Usage: agent-install.sh --control-plane-url URL (--source DIR | --archive FILE --sha256 HEX) [options]

Required:
  --control-plane-url URL   HTTPS URL of the CodeOn Control Plane
  --source DIR              Path to the worker-agent source directory, or
  --archive FILE            Release tarball (.tar.gz) containing worker-agent/
  --sha256 HEX              Expected SHA-256 of --archive (mandatory with --archive)

Options:
  --token-file FILE         Read the enrollment token from FILE (default: hidden prompt)
  --wheelhouse DIR          Install Python dependencies offline from DIR
  --allow-insecure-http     Permit http:// for a localhost Control Plane (development only)
  --enable-docker-group     Add the agent user to the 'docker' group (root-equivalent!)
  --reconfigure             Rewrite the existing config.toml (asks for confirmation)
  --reenroll                Replace the existing agent identity (asks for confirmation)
  --no-deployments          Monitoring only: do not install the root deployment helper
  --yes                     Answer yes to confirmations
  -h, --help                Show this help
EOF
}

# ------------------------------------------------------------- arguments
while [[ $# -gt 0 ]]; do
  case "$1" in
    --control-plane-url) CONTROL_PLANE_URL="${2:-}"; shift 2 ;;
    --source) SOURCE_DIR="${2:-}"; shift 2 ;;
    --archive) ARCHIVE="${2:-}"; shift 2 ;;
    --sha256) ARCHIVE_SHA256="${2:-}"; shift 2 ;;
    --wheelhouse) WHEELHOUSE="${2:-}"; shift 2 ;;
    --token-file) TOKEN_FILE="${2:-}"; shift 2 ;;
    --allow-insecure-http) ALLOW_INSECURE_HTTP="true"; shift ;;
    --enable-docker-group) ENABLE_DOCKER_GROUP="true"; shift ;;
    --reconfigure) RECONFIGURE="true"; shift ;;
    --reenroll) REENROLL="true"; shift ;;
    --yes|-y) ASSUME_YES="true"; shift ;;
    --no-deployments) ENABLE_DEPLOYMENTS="false"; shift ;;
    --token) die "--token is not supported: tokens must not appear in process arguments. Use the prompt or --token-file." ;;
    -h|--help) usage; exit 0 ;;
    *) usage; die "Unknown option: $1" ;;
  esac
done

[[ $EUID -eq 0 ]] || die "Run as root (sudo). The agent itself runs as the unprivileged '${AGENT_USER}' user."
[[ -n "$CONTROL_PLANE_URL" ]] || { usage; die "--control-plane-url is required."; }
if [[ "$CONTROL_PLANE_URL" =~ ^http:// ]]; then
  [[ "$ALLOW_INSECURE_HTTP" == "true" && "$CONTROL_PLANE_URL" =~ ^http://(localhost|127\.0\.0\.1)(:[0-9]+)?/?$ ]] \
    || die "The Control Plane URL must use https:// (http is only allowed for localhost with --allow-insecure-http)."
elif [[ ! "$CONTROL_PLANE_URL" =~ ^https://[A-Za-z0-9.-]+(:[0-9]+)?(/[A-Za-z0-9._/-]*)?$ ]]; then
  die "Invalid --control-plane-url: $CONTROL_PLANE_URL"
fi
CONTROL_PLANE_URL="${CONTROL_PLANE_URL%/}"

# ------------------------------------------------------------- 1. platform
info "Checking platform"
[[ -r /etc/os-release ]] || die "/etc/os-release not found; only Ubuntu and Debian are supported."
# shellcheck disable=SC1091
OS_ID="$(. /etc/os-release && echo "${ID:-}")"
OS_LIKE="$(. /etc/os-release && echo "${ID_LIKE:-}")"
OS_PRETTY="$(. /etc/os-release && echo "${PRETTY_NAME:-unknown}")"
case "$OS_ID $OS_LIKE" in
  *ubuntu*|*debian*) info "Detected ${OS_PRETTY}" ;;
  *) die "Unsupported distribution: ${OS_PRETTY}. Ubuntu or Debian is required." ;;
esac
command -v systemctl >/dev/null || die "systemd is required."

# --------------------------------------------------------------- 2. python
PYTHON=""
for candidate in python3.13 python3.12 python3; do
  if command -v "$candidate" >/dev/null 2>&1; then
    minor="$("$candidate" -c 'import sys; print(sys.version_info[1] if sys.version_info[0] == 3 else 0)')"
    if (( minor >= MIN_PY_MINOR )); then PYTHON="$(command -v "$candidate")"; break; fi
  fi
done
[[ -n "$PYTHON" ]] || die "Python 3.${MIN_PY_MINOR}+ is required (Ubuntu 24.04+, Debian 13+). Install it, then re-run."
info "Using $("$PYTHON" --version) at ${PYTHON}"
if ! "$PYTHON" -c 'import venv, ensurepip' >/dev/null 2>&1; then
  pyver="$("$PYTHON" -c 'import sys; print(f"{sys.version_info[0]}.{sys.version_info[1]}")')"
  info "Installing python${pyver}-venv"
  DEBIAN_FRONTEND=noninteractive apt-get update -qq
  DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "python${pyver}-venv" || \
    DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3-venv
fi

# --------------------------------------------------------------- 3. source
WORK_DIR="$(mktemp -d)"
if [[ -n "$ARCHIVE" ]]; then
  [[ -f "$ARCHIVE" ]] || die "Archive not found: $ARCHIVE"
  [[ "$ARCHIVE_SHA256" =~ ^[0-9a-fA-F]{64}$ ]] || die "--sha256 with a 64-character hex digest is required for --archive."
  info "Verifying archive checksum"
  echo "${ARCHIVE_SHA256,,}  ${ARCHIVE}" | sha256sum --check --status || die "SHA-256 mismatch: refusing to install."
  tar -xzf "$ARCHIVE" -C "$WORK_DIR" --no-same-owner --no-same-permissions
  SOURCE_DIR="$(find "$WORK_DIR" -maxdepth 3 -type f -name pyproject.toml -path '*worker-agent*' -printf '%h\n' | head -n1)"
  [[ -n "$SOURCE_DIR" ]] || die "Archive does not contain worker-agent/pyproject.toml"
fi
[[ -n "$SOURCE_DIR" ]] || die "Provide --source DIR or --archive FILE --sha256 HEX."
SOURCE_DIR="$(cd "$SOURCE_DIR" && pwd)"
[[ -f "${SOURCE_DIR}/pyproject.toml" && -d "${SOURCE_DIR}/codeon_agent" ]] || die "${SOURCE_DIR} is not the worker-agent package."
UNIT_TEMPLATE="${SOURCE_DIR}/../infrastructure/systemd/codeon-agent.service"
[[ -f "$UNIT_TEMPLATE" ]] || UNIT_TEMPLATE="${SCRIPT_DIR}/../infrastructure/systemd/codeon-agent.service"
[[ -f "$UNIT_TEMPLATE" ]] || die "systemd unit template not found (infrastructure/systemd/codeon-agent.service)."
NEW_VERSION="$(sed -n 's/^__version__ = "\(.*\)"/\1/p' "${SOURCE_DIR}/codeon_agent/__init__.py")"
info "Installing CodeOn agent ${NEW_VERSION}"

# ----------------------------------------------------------------- 4. user
if ! id -u "$AGENT_USER" >/dev/null 2>&1; then
  info "Creating system user ${AGENT_USER}"
  useradd --system --home-dir "$STATE_DIR" --no-create-home --shell /usr/sbin/nologin \
    --comment "CodeOn Cloud Worker Agent" "$AGENT_USER"
fi
if [[ "$ENABLE_DOCKER_GROUP" == "true" ]]; then
  if getent group docker >/dev/null; then
    warn "Membership in 'docker' grants root-equivalent access to this host."
    confirm "Add ${AGENT_USER} to the docker group?" && usermod -aG docker "$AGENT_USER"
  else
    warn "No 'docker' group exists; skipping."
  fi
fi

# ------------------------------------------------------------ 5. directories
install -d -o root -g root -m 0755 "$INSTALL_DIR"
install -d -o root -g "$AGENT_USER" -m 0750 "$CONFIG_DIR"
install -d -o "$AGENT_USER" -g "$AGENT_USER" -m 0700 "$STATE_DIR"

# ------------------------------------------- 6. code + virtual environment
info "Installing agent code to ${SRC_DIR}"
rm -rf -- "${SRC_DIR}.new"
install -d -o root -g root -m 0755 "${SRC_DIR}.new"
cp -a "${SOURCE_DIR}/pyproject.toml" "${SOURCE_DIR}/codeon_agent" "${SRC_DIR}.new/"
[[ -f "${SOURCE_DIR}/README.md" ]] && cp -a "${SOURCE_DIR}/README.md" "${SRC_DIR}.new/"
chown -R root:root "${SRC_DIR}.new"
chmod -R u=rwX,go=rX "${SRC_DIR}.new"
rm -rf -- "${SRC_DIR}.old"
[[ -d "$SRC_DIR" ]] && mv "$SRC_DIR" "${SRC_DIR}.old"
mv "${SRC_DIR}.new" "$SRC_DIR"

if [[ ! -x "${VENV_DIR}/bin/python" ]]; then
  info "Creating virtual environment"
  "$PYTHON" -m venv "$VENV_DIR"
fi
PIP_ARGS=(--disable-pip-version-check --no-cache-dir --quiet)
if [[ -n "$WHEELHOUSE" ]]; then
  PIP_ARGS+=(--no-index --find-links "$WHEELHOUSE")
fi
"${VENV_DIR}/bin/pip" install "${PIP_ARGS[@]}" --upgrade "$SRC_DIR"
chown -R root:root "$INSTALL_DIR"
chmod -R go-w "$INSTALL_DIR"
INSTALLED_VERSION="$("${VENV_DIR}/bin/codeon-agent" version)"
info "Agent version ${INSTALLED_VERSION} installed"

run_as_agent() { runuser -u "$AGENT_USER" -- "$@"; }

# --------------------------------------------------------------- 7. config
write_config() {
  local tmp
  tmp="$(mktemp "${CONFIG_DIR}/.config.XXXXXX")"
  cat >"$tmp" <<EOF
# CodeOn Cloud Worker Agent configuration. Contains no secrets.
# Generated by agent-install.sh on $(date -u +%Y-%m-%dT%H:%M:%SZ)
control_plane_url = "${CONTROL_PLANE_URL}"
state_dir = "${STATE_DIR}"
log_level = "INFO"
log_format = "json"
heartbeat_interval = 30
metrics_interval = 30
job_poll_interval = 10
max_backoff = 60
key_rotation_days = 30
allow_insecure_http = ${ALLOW_INSECURE_HTTP}
EOF
  chown root:"$AGENT_USER" "$tmp"
  chmod 0640 "$tmp"
  mv "$tmp" "$CONFIG_FILE"
}

if [[ -f "$CONFIG_FILE" ]]; then
  if [[ "$RECONFIGURE" == "true" ]] && confirm "Overwrite existing ${CONFIG_FILE}?"; then
    cp -p "$CONFIG_FILE" "${CONFIG_FILE}.bak.$(date +%s)"
    write_config
    info "Configuration rewritten (backup kept)"
  else
    info "Keeping existing configuration ${CONFIG_FILE}"
  fi
else
  write_config
  info "Configuration written to ${CONFIG_FILE}"
fi
run_as_agent "${VENV_DIR}/bin/codeon-agent" --config "$CONFIG_FILE" check-config >/dev/null \
  || die "Configuration is invalid; see: ${VENV_DIR}/bin/codeon-agent --config ${CONFIG_FILE} check-config"

# ------------------------------------------------------------- 8. enroll
ENROLLED="false"
if run_as_agent "${VENV_DIR}/bin/codeon-agent" --config "$CONFIG_FILE" status >/dev/null 2>&1; then
  ENROLLED="true"
fi
if [[ "$ENROLLED" == "true" && "$REENROLL" == "true" ]]; then
  confirm "Replace the existing agent identity? The old identity stops working." || REENROLL="false"
fi
if [[ "$ENROLLED" == "false" || "$REENROLL" == "true" ]]; then
  if [[ -n "$TOKEN_FILE" ]]; then
    [[ -r "$TOKEN_FILE" ]] || die "Cannot read token file ${TOKEN_FILE}"
    IFS= read -r CODEON_TOKEN <"$TOKEN_FILE" || true
  else
    read -r -s -p "Paste the enrollment token (input hidden): " CODEON_TOKEN </dev/tty
    echo
  fi
  [[ "$CODEON_TOKEN" =~ ^[A-Za-z0-9_-]{20,200}$ ]] || die "That does not look like an enrollment token."
  FORCE_ARGS=()
  [[ "$REENROLL" == "true" ]] && FORCE_ARGS=(--force)
  info "Enrolling with ${CONTROL_PLANE_URL}"
  # printf is a shell builtin: the token travels over a pipe, never argv.
  if ! printf '%s\n' "$CODEON_TOKEN" | run_as_agent "${VENV_DIR}/bin/codeon-agent" --config "$CONFIG_FILE" enroll "${FORCE_ARGS[@]}"; then
    unset CODEON_TOKEN
    die "Enrollment failed. Generate a new token in the dashboard (tokens are single-use and expire)."
  fi
  unset CODEON_TOKEN
else
  info "Agent already enrolled; keeping its identity (use --reenroll to replace it)"
fi

# --------------------------------------------- 9. deployment helper (root)
UNIT_DIR="$(dirname "$UNIT_TEMPLATE")"
if [[ "$ENABLE_DEPLOYMENTS" == "true" ]]; then
  info "Installing the deployment helper (socket-activated, root)"
  install -d -o root -g root -m 0755 "$APPS_ROOT" "${APPS_ROOT}/apps"
  install -d -o root -g root -m 0711 "${APPS_ROOT}/tmp"
  for unit in codeon-helper.socket codeon-helper.service; do
    [[ -f "${UNIT_DIR}/${unit}" ]] || die "missing ${UNIT_DIR}/${unit}"
    install -o root -g root -m 0644 "${UNIT_DIR}/${unit}" "/etc/systemd/system/${unit}"
  done
  if command -v nginx >/dev/null 2>&1; then
    NGINX_INCLUDE="${UNIT_DIR}/../nginx/codeon-upstreams.conf"
    install -d -o root -g root -m 0755 /etc/nginx/codeon /etc/nginx/codeon/upstreams
    if [[ ! -f /etc/nginx/conf.d/codeon-upstreams.conf ]]; then
      install -o root -g root -m 0644 "$NGINX_INCLUDE" /etc/nginx/conf.d/codeon-upstreams.conf
      if nginx -t >/dev/null 2>&1; then
        systemctl reload nginx || warn "nginx reload failed; check 'nginx -t'"
      else
        rm -f /etc/nginx/conf.d/codeon-upstreams.conf
        warn "nginx rejected the CodeOn include; removed it again. Native routing stays deferred."
      fi
    fi
  else
    warn "Nginx is not installed: apps will deploy and pass health checks, but public routing is deferred."
  fi
  command -v systemd-run >/dev/null || warn "systemd-run not found: native deployments will be refused."
fi

# ------------------------------------------------------------- 10. service
info "Installing systemd unit"
install -o root -g root -m 0644 "$UNIT_TEMPLATE" "$UNIT_PATH"
systemctl daemon-reload
if [[ "$ENABLE_DEPLOYMENTS" == "true" ]]; then
  systemctl enable --now codeon-helper.socket >/dev/null
fi
systemctl enable codeon-agent.service >/dev/null
systemctl restart codeon-agent.service

# -------------------------------------------------------------- 11. verify
info "Waiting for the service to become active"
for _ in $(seq 1 30); do
  systemctl is-active --quiet codeon-agent.service && break
  sleep 1
done
systemctl is-active --quiet codeon-agent.service || {
  journalctl -u codeon-agent.service -n 30 --no-pager >&2 || true
  die "codeon-agent.service did not start."
}
info "Verifying a signed heartbeat"
VERIFY_OUTPUT=""
for _ in $(seq 1 10); do
  if VERIFY_OUTPUT="$(run_as_agent "${VENV_DIR}/bin/codeon-agent" --config "$CONFIG_FILE" verify 2>/dev/null)"; then
    break
  fi
  sleep 3
done
[[ "$VERIFY_OUTPUT" == *'"verified": true'* ]] || die "Heartbeat verification failed: ${VERIFY_OUTPUT:-no response}"
rm -rf -- "${SRC_DIR}.old"

STATUS_JSON="$(run_as_agent "${VENV_DIR}/bin/codeon-agent" --config "$CONFIG_FILE" status)"
cat <<EOF

${c_grn}CodeOn Worker Agent installed and verified.${c_rst}
  Version        : ${INSTALLED_VERSION}
  Control Plane  : ${CONTROL_PLANE_URL}
  Heartbeat      : ${VERIFY_OUTPUT}
  Identity       : $(printf '%s' "$STATUS_JSON" | tr -d '\n' | sed 's/  */ /g')
  Service        : systemctl status codeon-agent
  Deployments    : $([[ "$ENABLE_DEPLOYMENTS" == "true" ]] && echo "enabled (codeon-helper.socket)" || echo "disabled (--no-deployments)")
  Logs           : journalctl -u codeon-agent -f
EOF
