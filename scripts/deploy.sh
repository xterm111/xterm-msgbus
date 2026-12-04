#!/usr/bin/env bash
# deploy.sh -- deploy or upgrade xterm-msgbus on a k3s node (amd64 or arm64).
# Run it from the bundle directory that build.sh produced (all files side by side):
#
#   sudo ./deploy.sh [--config PATH] [--restart] [--send-test]
#
#   --config PATH   config.toml to use (default: next to this script)
#   --restart       force a rollout restart (image rebuilt under the same tag)
#   --send-test     send one silent test notification at the end
#
# No questions asked. Safe to re-run: existing client config and password
# files are never overwritten, and the pod only rolls when the config or the
# image tag changed.
#
# `sudo DRY_RUN=1 ./deploy.sh` (variable after sudo) prints the commands that
# would change something instead of running them. It still runs the read-only
# checks (checksums, config, mount point,
# image list, ClusterIP lookup), prints the rendered manifest and validates it
# with `kubectl apply --dry-run=client`. Logged to deploy-<timestamp>.log.
#
# The password and bot token are never printed.

set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
STAMP="$(date +%Y%m%d-%H%M%S)"
LOG="$SCRIPT_DIR/deploy-${STAMP}.log"
DRY_RUN="${DRY_RUN:-0}"
# Anything but 1 would deploy for real, so refuse "true", "yes" and the like.
case "$DRY_RUN" in
  0|1) ;;
  *) echo "DRY_RUN must be 0 or 1, got '$DRY_RUN'" >&2; exit 2 ;;
esac

# Environment overrides exist for testing. The manifest hardcodes the
# namespace, spool path and hostname, so change those there too.
NS="${NS:-xterm-msgbus}"
SPOOL_DIR="${SPOOL_DIR:-/mnt/data/xterm-msgbus/spool}"
SPOOL_MOUNT="${SPOOL_MOUNT:-/mnt/data}"
# The containerd socket lives under /run/k3s regardless of k3s's --data-dir,
# so pass it explicitly.
CONTAINERD_SOCK="${CONTAINERD_SOCK:-/run/k3s/containerd/containerd.sock}"
CLIENT_CONF_DIR="${CLIENT_CONF_DIR:-/etc/msgbus-notify}"
BIN_DIR="${BIN_DIR:-/usr/local/bin}"
HOST="${HOST:-messagebus.example.com}"

APP="xterm-msgbus"
SECRET="xterm-msgbus-config"
MANIFEST="xterm-msgbus-k8s.yaml"

usage() { echo "usage: sudo ./deploy.sh [--config PATH] [--restart] [--send-test]"; }

CONFIG=""
RESTART=0
SEND_TEST=0
while [ "$#" -gt 0 ]; do
  case "$1" in
    --config)
      if [ "$#" -lt 2 ] || [ -z "$2" ]; then usage >&2; exit 2; fi
      CONFIG="$2"
      shift 2
      ;;
    --restart) RESTART=1; shift ;;
    --send-test) SEND_TEST=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
done

# Resolve a relative --config against the caller's directory before cd'ing.
if [ -z "$CONFIG" ]; then
  CONFIG="$SCRIPT_DIR/config.toml"
elif [[ $CONFIG != /* ]]; then
  CONFIG="$PWD/$CONFIG"
fi
cd "$SCRIPT_DIR"

exec > >(tee -a "$LOG") 2>&1

trap 'echo; echo "!! FAILED at line $LINENO. Check $LOG -- everything here is idempotent, fix the cause and re-run."; exit 1' ERR

die() { echo "ERROR: $*"; exit 1; }
warn() { echo "WARN: $*"; }
step() { echo; echo "=== step: $1 ==="; }

echo "=== deploy.sh started $(date -Iseconds), log: $LOG, dry-run: $DRY_RUN ==="

if [ "$(id -u)" -ne 0 ]; then
  if [ "${DEPLOY_ALLOW_NONROOT:-0}" = "1" ] && [ "$DRY_RUN" = "1" ]; then
    echo "not root; continuing because DEPLOY_ALLOW_NONROOT=1 and DRY_RUN=1"
  else
    die "run this with sudo: sudo ./deploy.sh"
  fi
fi

# The "+ ..." echo goes to stderr so it never ends up inside a pipe.
run() {
  echo "+ $*" >&2
  if [ "$DRY_RUN" != "1" ]; then "$@"; fi
}

kc() { run k3s kubectl "$@"; }
ctr_() { run k3s ctr --address "$CONTAINERD_SOCK" -n k8s.io "$@"; }

# kc_generate_apply ARGS... : `kubectl ARGS | kubectl apply -f -`
kc_generate_apply() {
  if [ "$DRY_RUN" = "1" ]; then
    echo "+ k3s kubectl $* | k3s kubectl apply -f -"
  else
    kc "$@" | kc apply -f -
  fi
}

# ---- preflight -----------------------------------------------------------

step "preflight"
MACHINE="$(uname -m)"
case "$MACHINE" in
  x86_64|amd64) ARCH="amd64" ;;
  aarch64|arm64) ARCH="arm64" ;;
  *) die "unsupported architecture '$MACHINE': only amd64 and arm64 images are built" ;;
esac
echo "architecture: $ARCH"
command -v k3s >/dev/null 2>&1 || die "k3s not found in PATH"

step "checksum"
[ -f SHA256SUMS ] || die "SHA256SUMS not found in $SCRIPT_DIR -- run this from the bundle directory"
sha256sum -c SHA256SUMS || die "checksum verification failed -- transfer the bundle again"
[ -f VERSION ] || die "VERSION not found in $SCRIPT_DIR"
VERSION="$(cat VERSION)"
IMAGE="localhost/$APP:$VERSION"
TAR="$APP-$VERSION-$ARCH.tar"
[ -f "$TAR" ] || die "this bundle has no $ARCH image ($TAR) -- build one that does with ./build.sh bundle"

step "config"
[ -f "$CONFIG" ] || die "config not found: $CONFIG (copy config.example.toml to config.toml and fill it in, or use --config PATH)"
# Report line numbers only: the lines themselves may hold secrets.
PLACEHOLDER_LINES="$(awk '/CHANGE_ME/ { printf "%s%d", sep, NR; sep=", " }' "$CONFIG")"
[ -z "$PLACEHOLDER_LINES" ] || die "$CONFIG still contains CHANGE_ME (line $PLACEHOLDER_LINES; comments count too)"
run chmod 600 "$CONFIG"

if ! mountpoint -q "$SPOOL_MOUNT"; then
  warn "$SPOOL_MOUNT is not a mount point – the spool would land on the root filesystem (SSD not mounted?). Mount it and re-run if that is not intended."
fi

# ---- image ---------------------------------------------------------------

step "import"
ctr_ images import "$TAR"

step "image assert"
# Read-only, so it runs in DRY_RUN too.
IMAGES="$(k3s ctr --address "$CONTAINERD_SOCK" -n k8s.io images ls -q)"
if grep -Fx -- "$IMAGE" <<<"$IMAGES" >/dev/null; then
  echo "image present: $IMAGE"
elif [ "$DRY_RUN" = "1" ]; then
  warn "image $IMAGE is not in containerd (expected in a dry run before the first import)"
else
  echo "images in containerd's k8s.io namespace matching $APP:"
  grep -F -- "$APP" <<<"$IMAGES" || echo "  (none)"
  die "expected $IMAGE after the import"
fi

# ---- spool ---------------------------------------------------------------

step "spool"
# The pod runs as 65532 and fsGroup does not apply to hostPath volumes.
run install -d -m 0700 -o 65532 -g 65532 "$SPOOL_DIR"
run chown -R 65532:65532 "$SPOOL_DIR"

# ---- kubernetes ----------------------------------------------------------

step "namespace"
kc_generate_apply create namespace "$NS" --dry-run=client -o yaml

step "secret"
# The generated YAML contains the config, so it is only ever piped, never
# shown (in DRY_RUN it is not even generated).
SECRET_ARGS=(-n "$NS" create secret generic "$SECRET" --from-file=config.toml="$CONFIG" --dry-run=client -o yaml)
if [ "$DRY_RUN" = "1" ]; then
  kc_generate_apply "${SECRET_ARGS[@]}"
else
  # kubectl can quote object data in apply errors: filter long base64 runs.
  kc "${SECRET_ARGS[@]}" | kc apply -f - 2>&1 | sed -E 's|[A-Za-z0-9+/]{40,}={0,2}|<redacted>|g'
fi

step "manifest"
HASH="$(sha256sum "$CONFIG" | cut -c1-64)"
echo "config sha256: $HASH"
if [ "$DRY_RUN" = "1" ]; then
  echo "--- BEGIN rendered manifest ---"
  sed "s/CONFIG_SHA256/$HASH/" "$MANIFEST"
  echo "--- END rendered manifest ---"
  echo "+ sed s/CONFIG_SHA256/$HASH/ $MANIFEST | k3s kubectl apply -f -"
  # Changes nothing on the cluster; checks that the rendered manifest parses.
  echo "dry-run validation: k3s kubectl apply -f - --dry-run=client"
  sed "s/CONFIG_SHA256/$HASH/" "$MANIFEST" | k3s kubectl apply -f - --dry-run=client \
    || warn "client-side validation of the manifest failed (is the cluster reachable?)"
else
  sed "s/CONFIG_SHA256/$HASH/" "$MANIFEST" | kc apply -f -
fi
if [ "$RESTART" = "1" ]; then
  kc -n "$NS" rollout restart "deployment/$APP"
fi

step "rollout"
if ! kc -n "$NS" rollout status "deployment/$APP" --timeout=120s; then
  echo
  echo "Rollout did not finish. Recent logs and pod description:"
  kc -n "$NS" logs "deploy/$APP" --tail=50 || true
  kc -n "$NS" describe pod -l "app.kubernetes.io/name=$APP" || true
  die "rollout of deployment/$APP failed"
fi

# ---- health --------------------------------------------------------------

step "health"
CLUSTER_IP="$(k3s kubectl -n "$NS" get svc "$APP" -o jsonpath='{.spec.clusterIP}' 2>/dev/null || true)"
if [ -z "$CLUSTER_IP" ]; then
  [ "$DRY_RUN" = "1" ] || die "could not read the ClusterIP of service $APP"
  CLUSTER_IP="<cluster-ip>"
fi
if [[ $CLUSTER_IP == *:* ]]; then CLUSTER_IP="[$CLUSTER_IP]"; fi

# Fatal: the service itself must answer.
run curl -fsS "http://$CLUSTER_IP:8080/healthz" || die "ClusterIP health check failed"
echo

# Warnings only from here: these depend on cluster infra outside this app.
INGRESS_CHECK="ok"
if ! run curl -fsS --resolve "$HOST:443:127.0.0.1" "https://$HOST/healthz"; then
  INGRESS_CHECK="FAILED"
  warn "ingress/certificate check for https://$HOST failed. Check that the wildcard Certificate's dnsNames include *.example.com and that ingress-nginx's --default-ssl-certificate is set. (A brand-new Ingress can also take a few seconds to be picked up: re-run to check again.)"
fi
echo

DNS_CHECK="ok"
if ! run getent hosts "$HOST"; then
  DNS_CHECK="FAILED"
  warn "$HOST does not resolve on this host. Add a Pi-hole Local DNS record for it, or the wildcard address=/example.com/<node-ip>."
fi
if [ "$DRY_RUN" = "1" ]; then
  INGRESS_CHECK="skipped (dry run)"
  DNS_CHECK="skipped (dry run)"
fi

# ---- client --------------------------------------------------------------

step "client"
NOTIFY_CONF="$CLIENT_CONF_DIR/notify.conf"
PASSWORD_FILE="$CLIENT_CONF_DIR/password"

run install -m 0755 notify.sh "$BIN_DIR/msgbus-notify"
[ -d "$CLIENT_CONF_DIR" ] || run install -d -m 0755 "$CLIENT_CONF_DIR"

if [ -e "$NOTIFY_CONF" ] || [ -L "$NOTIFY_CONF" ]; then
  echo "$NOTIFY_CONF exists, left untouched"
elif [ "$DRY_RUN" = "1" ]; then
  echo "would write $NOTIFY_CONF (0600)"
else
  (
    umask 077
    printf '%s\n' \
      "NOTIFY_URL=https://$HOST/notify" \
      "NOTIFY_PASSWORD_FILE=$PASSWORD_FILE" \
      "NOTIFY_RESOLVE=127.0.0.1" > "$NOTIFY_CONF"
  )
  echo "wrote $NOTIFY_CONF (0600)"
fi

if [ -e "$PASSWORD_FILE" ] || [ -L "$PASSWORD_FILE" ]; then
  echo "$PASSWORD_FILE exists, left untouched (delete it and re-run if api_password changed)"
else
  # Deliberately strict: a plain double-quoted value, no escapes, nothing
  # else on the line. Anything cleverer is left for you to copy by hand.
  PW_RE='^[[:space:]]*api_password[[:space:]]*=[[:space:]]*"([^"\\]*)"[[:space:]]*$'
  PW=""
  while IFS= read -r LINE || [ -n "$LINE" ]; do
    if [[ $LINE =~ $PW_RE ]]; then
      PW="${BASH_REMATCH[1]}"
      break
    fi
  done < "$CONFIG"

  if [ -z "$PW" ]; then
    warn "could not extract api_password from $CONFIG; $PASSWORD_FILE not written. The line must look like api_password = \"...\" with no trailing comment or backslashes. Fix it and re-run, or create the file yourself (mode 0600)."
  elif [ "$DRY_RUN" = "1" ]; then
    echo "would write $PASSWORD_FILE (0600)"
  else
    # printf is a shell builtin: the password never appears in any argv.
    ( umask 077; printf '%s\n' "$PW" > "$PASSWORD_FILE" )
    echo "wrote $PASSWORD_FILE (0600)"
  fi
  unset PW LINE
fi

# ---- test notification ---------------------------------------------------

SEND_TEST_RESULT="not requested"
if [ "$SEND_TEST" = "1" ]; then
  step "send-test"
  if run env \
      "NOTIFY_URL=https://$HOST/notify" \
      "NOTIFY_PASSWORD_FILE=$PASSWORD_FILE" \
      "NOTIFY_RESOLVE=127.0.0.1" \
      "NOTIFY_STRICT=1" \
      "$BIN_DIR/msgbus-notify" --silent info "$APP $VERSION deployed on $(hostname)"; then
    SEND_TEST_RESULT="queued (look for a 'delivered' event in the logs)"
  else
    SEND_TEST_RESULT="FAILED"
    warn "the test notification was not accepted; see the message above."
  fi
  if [ "$DRY_RUN" = "1" ]; then SEND_TEST_RESULT="skipped (dry run)"; fi
fi

# ---- summary -------------------------------------------------------------

step "summary"
echo "image:          $IMAGE"
echo "namespace:      $NS"
echo "spool:          $SPOOL_DIR"
echo "URL:            https://$HOST/notify"
echo "ingress check:  $INGRESS_CHECK"
echo "DNS check:      $DNS_CHECK"
echo "client:         $BIN_DIR/msgbus-notify (config in $CLIENT_CONF_DIR)"
echo "test message:   $SEND_TEST_RESULT"
echo "logs:           k3s kubectl -n $NS logs deploy/$APP"
echo "Keep this bundle (including the image tarballs) on this machine: pruning unused images can delete it from containerd."
echo
echo "=== deploy.sh finished $(date -Iseconds) ==="
echo "Log: $LOG"
[ "$SEND_TEST_RESULT" != "FAILED" ] || exit 1
