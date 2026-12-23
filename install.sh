#!/bin/sh
# First-install entry point for audiobook-pipeline-rev2.
#
# Wraps the documented install path (deploy/README.md, `python3 -m cli
# <role> install --state ...`) with flag-driven state-file generation so a
# host can be installed in one command:
#
#   sudo sh install.sh standalone
#   sudo sh install.sh coordinator [--advertise 10.0.0.5]
#   sudo sh install.sh node --coordinator-url http://10.0.0.5:8000/api/v1 \
#        --operator-api-key <key> --node-id gpu-study \
#        --redis-password <password> --llm-url http://10.0.0.5:8080/v1
#
# The state file stays the source of truth for reconfiguration: after install,
# edit /etc/audiobook/<role>.yaml and rerun this script (or the CLI directly).
# This script never overwrites an existing state file unless --force-state is
# given.
#
# Cannot be hidden by any installer, stated up front:
#   - first start builds Docker images (minutes when GPU recipes are enabled;
#     GPU recipe images are skipped by default, opt in with --gpu-images)
#   - GPU nodes need the NVIDIA driver already installed
#   - firewall Redis (6379) so only the coordinator and nodes can reach it
set -eu

REPO_OWNER=TyTech99
REPO_NAME=audiobook-pipeline-rev2
SRC_DIR=/opt/audiobook/src
VENV_DIR=/opt/audiobook/venv
DEFAULT_REF=main

usage() {
  cat <<'EOF'
usage: install.sh <standalone|coordinator|node> [flags]

roles:
  standalone   coordinator + one local node on this host
  coordinator  coordinator host; other machines join as nodes
  node         worker machine joining an existing coordinator

common flags:
  --ref <git-ref>     repo ref to install (default: main)
  --source <dir>      use this repo checkout instead of downloading
  --dry-run           print the state file and commands; change nothing
  --force-state       overwrite an existing /etc/audiobook/<role>.yaml
  --help              this text

standalone flags:
  --node-id <id>       local node id (default: local)
  --queues <list>      comma list (default: prep,convert with a GPU, else prep
                       with --tts-api-url, else prep)
  --llm-url <url>      OpenAI-compatible endpoint, required
  --llm-api-key <key>  optional key for the LLM endpoint
  --llm-slots <n>      advertised seat count (default: 4)

coordinator flags:
  --advertise <ip>    private IP nodes use to reach this host
                      (default: this host's primary private address)
  --s3-endpoint <url> external S3 endpoint; installs never deploy storage
  --s3-access-key <key>  with --s3-endpoint; black-box S3 credentials
  --s3-secret-key <key>  with --s3-endpoint

standalone also accepts the three --s3-* flags; without them the install
uses local file storage (single host only).

node flags:
  --coordinator-url <url>  required
  --operator-api-key <key> required; the script runs the invite itself
  --node-id <id>           required
  --queues <list>          default: prep
  --redis-host <ip>        default: host part of --coordinator-url
  --redis-password <pw>    required
  --llm-url <url>           OpenAI-compatible endpoint, required
  --llm-api-key <key>       optional
  --llm-slots <n>           advertised seat count (default: 8)

GPU / TTS-API flags (standalone and node only):
  --gpu-images             build the heavy GPU recipe images (default: skip)
  --tts-api-url <url>      OpenAI-compatible TTS API base URL
  --tts-api-key <key>      optional bearer token for the TTS API
  --tts-api-model <id>     required with --tts-api-url
  --tts-api-voice <id>     optional named voice id
EOF
}

die() {
  cat >&2 <<EOF
install.sh: $*

Install failed at step: ${FAIL_STEP:-preflight}

Do not work around this by hand. File a GitHub issue in
$REPO_OWNER/$REPO_NAME with: role ($ROLE), ref ($REF), the failing step,
and the command output above. Sanitize secrets before filing.
EOF
  exit 1
}

step() {
  FAIL_STEP="$1"
}

# YAML double-quoted scalar: escape backslash and double quote.
yq() {
  printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g'
}

ROLE=""
REF="$DEFAULT_REF"
SOURCE=""
DRY_RUN=0
FORCE_STATE=0
NODE_ID=""
QUEUES=""
LLM_URL=""
LLM_API_KEY=""
LLM_SLOTS=""
ADVERTISE=""
S3_ENDPOINT=""
S3_ACCESS_KEY=""
S3_SECRET_KEY=""
COORDINATOR_URL=""
OPERATOR_API_KEY=""
REDIS_HOST=""
REDIS_PASSWORD=""
# Filled by the invite step (node role only); empty in a dry run.
NODE_API_KEY=""
COORDINATOR_ID=""
GPU_IMAGES=0
TTS_API_URL=""
TTS_API_KEY=""
TTS_API_MODEL=""
TTS_API_VOICE=""

while [ $# -gt 0 ]; do
  case "$1" in
    standalone|coordinator|node)
      [ -n "$ROLE" ] && die "role given twice"
      ROLE="$1"
      ;;
    --ref) REF="${2:?--ref needs a value}"; shift ;;
    --source) SOURCE="${2:?--source needs a value}"; shift ;;
    --dry-run) DRY_RUN=1 ;;
    --force-state) FORCE_STATE=1 ;;
    --help|-h) usage; exit 0 ;;
    --node-id) NODE_ID="${2:?--node-id needs a value}"; shift ;;
    --queues) QUEUES="${2:?--queues needs a value}"; shift ;;
    --llm-url) LLM_URL="${2:?--llm-url needs a value}"; shift ;;
    --llm-api-key) LLM_API_KEY="${2:?--llm-api-key needs a value}"; shift ;;
    --llm-slots) LLM_SLOTS="${2:?--llm-slots needs a value}"; shift ;;
    --advertise) ADVERTISE="${2:?--advertise needs a value}"; shift ;;
    --s3-endpoint) S3_ENDPOINT="${2:?--s3-endpoint needs a value}"; shift ;;
    --s3-access-key) S3_ACCESS_KEY="${2:?--s3-access-key needs a value}"; shift ;;
    --s3-secret-key) S3_SECRET_KEY="${2:?--s3-secret-key needs a value}"; shift ;;
    --coordinator-url) COORDINATOR_URL="${2:?--coordinator-url needs a value}"; shift ;;
    --operator-api-key) OPERATOR_API_KEY="${2:?--operator-api-key needs a value}"; shift ;;
    --redis-host) REDIS_HOST="${2:?--redis-host needs a value}"; shift ;;
    --redis-password) REDIS_PASSWORD="${2:?--redis-password needs a value}"; shift ;;
    --gpu-images) GPU_IMAGES=1 ;;
    --tts-api-url) TTS_API_URL="${2:?--tts-api-url needs a value}"; shift ;;
    --tts-api-key) TTS_API_KEY="${2:?--tts-api-key needs a value}"; shift ;;
    --tts-api-model) TTS_API_MODEL="${2:?--tts-api-model needs a value}"; shift ;;
    --tts-api-voice) TTS_API_VOICE="${2:?--tts-api-voice needs a value}"; shift ;;
    *) usage >&2; die "unknown argument: $1" ;;
  esac
  shift
done

[ -n "$ROLE" ] || { usage >&2; die "role required: standalone, coordinator, or node"; }

# GPU / TTS-API flags are for the node roles only (coordinator holds no node config).
if [ "$ROLE" = coordinator ] && { [ "$GPU_IMAGES" = 1 ] || [ -n "$TTS_API_URL$TTS_API_KEY$TTS_API_MODEL$TTS_API_VOICE" ]; }; then
  die "--gpu-images and --tts-api-* flags are not valid for the coordinator role"
fi
if [ -n "$TTS_API_URL" ] && [ -z "$TTS_API_MODEL" ]; then
  die "--tts-api-model is required with --tts-api-url"
fi

detect_private_ip() {
  # First private address the default route uses. Falls back to hostname -I.
  ip route get 1.1.1.1 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p' | head -n 1 \
    || true
}

has_gpu() {
  command -v nvidia-smi >/dev/null 2>&1 && nvidia-smi -L >/dev/null 2>&1
}

case "$ROLE" in
  standalone)
    [ -n "$LLM_URL" ] || die "--llm-url is required (install fails without an LLM endpoint)"
    : "${NODE_ID:=local}"
    if [ -z "$QUEUES" ]; then
      if has_gpu || [ -n "$TTS_API_URL" ]; then QUEUES="prep,convert"; else QUEUES="prep"; fi
    fi
    : "${LLM_SLOTS:=4}"
    ;;
  coordinator)
    if [ -z "$ADVERTISE" ]; then
      ADVERTISE="$(detect_private_ip)"
      [ -n "$ADVERTISE" ] || die "could not detect this host's private address; pass --advertise <ip>"
    fi
    ;;
  node)
    [ -n "$COORDINATOR_URL" ] || die "--coordinator-url is required"
    [ -n "$OPERATOR_API_KEY" ] || die "--operator-api-key is required"
    [ -n "$NODE_ID" ] || die "--node-id is required"
    [ -n "$REDIS_PASSWORD" ] || die "--redis-password is required"
    [ -n "$LLM_URL" ] || die "--llm-url is required (install fails without an LLM endpoint)"
    if [ -z "$REDIS_HOST" ]; then
      REDIS_HOST="${COORDINATOR_URL#*://}"
      REDIS_HOST="${REDIS_HOST%%[:/]*}"
    fi
    : "${QUEUES:=prep}"
    : "${LLM_SLOTS:=8}"
    ;;
esac

STATE_PATH="/etc/audiobook/$ROLE.yaml"

# S3 flags are one all-or-nothing set, and only coordinator/standalone take
# them: nodes hold no S3 configuration (issue #289, black-box storage).
if [ -n "$S3_ENDPOINT$S3_ACCESS_KEY$S3_SECRET_KEY" ]; then
  if [ "$ROLE" = node ]; then
    die "nodes hold no S3 configuration; storage is delivered per job by the coordinator"
  fi
  [ -n "$S3_ENDPOINT" ] || die "--s3-endpoint is required with --s3-access-key/--s3-secret-key"
  { [ -n "$S3_ACCESS_KEY" ] && [ -n "$S3_SECRET_KEY" ]; } \
    || die "--s3-access-key and --s3-secret-key are required with --s3-endpoint"
fi

render_state() {
  GPU_IMAGES_YAML=false
  [ "$GPU_IMAGES" = 1 ] && GPU_IMAGES_YAML=true
  case "$ROLE" in
    standalone)
      cat <<EOF
role: standalone
node_id: "$(yq "$NODE_ID")"
coordinator_id: ""
api_url: http://127.0.0.1:8000/api/v1
redis_bind: 127.0.0.1
redis_advertise: 127.0.0.1
s3_endpoint: "$(yq "$S3_ENDPOINT")"
s3_access_key: "$(yq "$S3_ACCESS_KEY")"
s3_secret_key: "$(yq "$S3_SECRET_KEY")"
operator_api_key: ""
llm:
  base_url: "$(yq "$LLM_URL")"
  api_key: "$(yq "$LLM_API_KEY")"
  model: ""
  timeout_seconds: 120
  slots: $LLM_SLOTS
queues: [$(yq "$QUEUES")]
gpu_images: $GPU_IMAGES_YAML
tts_api:
  base_url: "$(yq "$TTS_API_URL")"
  api_key: "$(yq "$TTS_API_KEY")"
  model: "$(yq "$TTS_API_MODEL")"
  voice: "$(yq "$TTS_API_VOICE")"
working_hours:
  enabled: false
  start: "00:00"
  end: "23:59"
  timezone: UTC
probe_image: audiobook-probe:dev
EOF
      ;;
    coordinator)
      cat <<EOF
role: coordinator
coordinator_id: ""
api_url: http://$(yq "$ADVERTISE"):8000/api/v1
redis_bind: "$(yq "$ADVERTISE")"
redis_advertise: "$(yq "$ADVERTISE")"
s3_endpoint: "$(yq "$S3_ENDPOINT")"
s3_access_key: "$(yq "$S3_ACCESS_KEY")"
s3_secret_key: "$(yq "$S3_SECRET_KEY")"
operator_api_key: ""
redis_password: ""
postgres_password: ""
tls:
  mode: "off"
EOF
      ;;
    node)
      cat <<EOF
role: node
node_id: "$(yq "$NODE_ID")"
display_name: "$(yq "$NODE_ID")"
coordinator_url: "$(yq "$COORDINATOR_URL")"
coordinator_id: "$(yq "$COORDINATOR_ID")"
coordinator_ca_file: ""
queues: [$(yq "$QUEUES")]
gpu_images: $GPU_IMAGES_YAML
tts_api:
  base_url: "$(yq "$TTS_API_URL")"
  api_key: "$(yq "$TTS_API_KEY")"
  model: "$(yq "$TTS_API_MODEL")"
  voice: "$(yq "$TTS_API_VOICE")"
working_hours:
  enabled: false
  start: "00:00"
  end: "23:59"
  timezone: UTC
node_api_key: "$(yq "$NODE_API_KEY")"
operator_api_key: "$(yq "$OPERATOR_API_KEY")"
probe_image: audiobook-probe:dev
redis:
  host: "$(yq "$REDIS_HOST")"
  port: 6379
  password: "$(yq "$REDIS_PASSWORD")"
llm:
  base_url: "$(yq "$LLM_URL")"
  api_key: "$(yq "$LLM_API_KEY")"
  model: ""
  timeout_seconds: 120
  slots: $LLM_SLOTS
EOF
      ;;
  esac
}

queue_list() {
  printf '%s' "$QUEUES" | tr ',' ' '
}

# --- dry run ---------------------------------------------------------------

if [ "$DRY_RUN" = 1 ]; then
  echo "# role: $ROLE"
  echo "# ref: $REF${SOURCE:+ (source: $SOURCE)}"
  echo "# state file: $STATE_PATH"
  [ "$ROLE" = node ] && echo "# invite: node invite against $COORDINATOR_URL as $NODE_ID queues $(queue_list)"
  echo "# --- $STATE_PATH ---"
  render_state
  echo "# --- commands ---"
  echo "# python3 -m venv $VENV_DIR"
  echo "# $VENV_DIR/bin/pip install -r $SRC_DIR/cli/requirements.txt"
  echo "# PYTHONPATH=$SRC_DIR $VENV_DIR/bin/python -m cli $ROLE install --state $STATE_PATH"
  echo "# dry run: nothing was written or executed"
  exit 0
fi

# --- preflight -------------------------------------------------------------

step preflight
[ "$(id -u)" = 0 ] || die "must run as root (try: sudo sh install.sh $ROLE ...)"
command -v python3 >/dev/null 2>&1 || die "python3 not found"
command -v curl >/dev/null 2>&1 || die "curl not found"

if [ -e "$STATE_PATH" ] && [ "$FORCE_STATE" != 1 ]; then
  die "$STATE_PATH already exists; edit it and run the CLI directly, or pass --force-state to regenerate"
fi

# --- fetch source ----------------------------------------------------------

step "fetch source ($REF)"
if [ -n "$SOURCE" ]; then
  SRC_DIR="$(cd "$SOURCE" && pwd)"
else
  command -v tar >/dev/null 2>&1 || die "tar not found"
  mkdir -p "$(dirname "$SRC_DIR")"
  TMP_TAR="$(mktemp)"
  trap 'rm -f "$TMP_TAR"' EXIT
  echo "Downloading $REPO_OWNER/$REPO_NAME ($REF)..."
  curl -fsSL "https://codeload.github.com/$REPO_OWNER/$REPO_NAME/tar.gz/refs/heads/$REF" \
    -o "$TMP_TAR" || die "download failed (ref: $REF)"
  rm -rf "$SRC_DIR"
  mkdir -p "$SRC_DIR"
  tar -xzf "$TMP_TAR" -C "$SRC_DIR" --strip-components=1 || die "extract failed"
fi
[ -f "$SRC_DIR/cli/main.py" ] || die "$SRC_DIR is not a repo checkout"

# --- python env ------------------------------------------------------------

step "python env ($VENV_DIR)"
if [ ! -x "$VENV_DIR/bin/python" ]; then
  echo "Creating venv in $VENV_DIR..."
  if ! python3 -m venv "$VENV_DIR" 2>/dev/null; then
    # Minimal Debian ships python3 without ensurepip; install the distro's
    # python3-venv package and retry once.
    echo "python3 -m venv failed; installing python3-venv and retrying..."
    if command -v apt-get >/dev/null 2>&1; then
      apt-get update -qq && apt-get install -y -qq python3-venv \
        || die "could not install python3-venv"
    else
      die "python3 -m venv failed and this distro's venv package name is unknown; install it and rerun"
    fi
    python3 -m venv "$VENV_DIR" || die "python3 -m venv failed"
  fi
fi
"$VENV_DIR/bin/pip" install -q -r "$SRC_DIR/cli/requirements.txt" \
  || die "pip install failed (cli/requirements.txt)"

PY="$VENV_DIR/bin/python"

# --- invite (node only) ----------------------------------------------------

if [ "$ROLE" = node ]; then
  step "node invite ($NODE_ID on $COORDINATOR_URL)"
  echo "Inviting node $NODE_ID on $COORDINATOR_URL..."
  INVITE_JSON="$(PYTHONPATH="$SRC_DIR" "$PY" -m cli --json node invite \
    --coordinator-url "$COORDINATOR_URL" \
    --operator-api-key "$OPERATOR_API_KEY" \
    --node-id "$NODE_ID" \
    --queues "$QUEUES" \
    --redis-host "$REDIS_HOST" \
    --redis-password "$REDIS_PASSWORD")" || die "invite failed"
  NODE_API_KEY="$(printf '%s' "$INVITE_JSON" | "$PY" -c 'import json,sys; d=json.load(sys.stdin); print(d.get("node_api_key",""))')"
  COORDINATOR_ID="$(printf '%s' "$INVITE_JSON" | "$PY" -c 'import json,sys; d=json.load(sys.stdin); print(d.get("coordinator_id",""))')"
  [ -n "$NODE_API_KEY" ] || die "invite returned no node_api_key"
  [ -n "$COORDINATOR_ID" ] || die "invite returned no coordinator_id"
fi

# --- state file ------------------------------------------------------------

step "write $STATE_PATH"
mkdir -p /etc/audiobook
umask 027
render_state > "$STATE_PATH"
echo "Wrote $STATE_PATH"

# --- install ---------------------------------------------------------------

step "cli $ROLE install"
PYTHONPATH="$SRC_DIR" "$PY" -m cli "$ROLE" install --state "$STATE_PATH" \
  || die "cli install failed; see its output above"

# --- post-install ----------------------------------------------------------

if [ "$ROLE" = coordinator ]; then
  cat <<EOF

Installed. Next steps:

  Read the generated secrets (never printed by the installer):
    sudo awk -F= '/^(COORDINATOR_ID|API_KEY_OPERATOR|REDIS_PASSWORD)=/ {print}' /etc/audiobook/coordinator.env

  Confirm the services (first start builds all images and is the slow one):
    systemctl status audiobook-coordinator.service --no-pager
    docker ps --filter name=audiobook

  Firewall Redis so only this host and node addresses can reach port 6379.

  Add worker machines with:
    sudo sh install.sh node --coordinator-url http://$(yq "$ADVERTISE"):8000/api/v1 \\
      --operator-api-key <API_KEY_OPERATOR> --node-id <id> \\
      --redis-password <REDIS_PASSWORD> --llm-url <llm endpoint>
EOF
elif [ "$ROLE" = standalone ]; then
  cat <<EOF

Installed. Next steps:

  Read the generated secrets (never printed by the installer):
    sudo awk -F= '/^(COORDINATOR_ID|API_KEY_OPERATOR|REDIS_PASSWORD)=/ {print}' /etc/audiobook/coordinator.env

  Confirm the services (first start builds all images and is the slow one):
    systemctl status audiobook-coordinator.service --no-pager
    systemctl status audiobook-supervisor.service --no-pager
    docker ps --filter name=audiobook

  Reconfigure by editing $STATE_PATH and rerunning:
    sudo sh install.sh $ROLE --source $SRC_DIR

  Note: standalone binds Redis to localhost, so other machines cannot join
  this instance as nodes.
EOF
else
  cat <<EOF

Installed as node $(yq "$NODE_ID"). Next steps:

  The supervisor registers on start; the node shows up as commissioned once:
    systemctl status audiobook-supervisor.service --no-pager
    docker ps --filter name=audiobook-supervisor

  First start builds all images (minutes; the TTS image pulls CUDA wheels).

  Reconfigure by editing $STATE_PATH and rerunning:
    sudo sh install.sh $ROLE --source $SRC_DIR
EOF
fi
