#!/usr/bin/env bash
# build.sh -- build the xterm-msgbus image (run on the build host, not the board).
#
#   ./build.sh amd64    local test image  localhost/xterm-msgbus:<version>-amd64
#   ./build.sh bundle   arm64 image plus dist/xterm-msgbus-<version>/, the
#                       directory you copy to the board and run deploy.sh from
#
# The Containerfile has no RUN steps, so the arm64 build needs no emulation.

set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

NAME="xterm-msgbus"
INIT="app/xterm_msgbus/__init__.py"
MANIFEST="k8s/xterm-msgbus-k8s.yaml"

usage() { echo "usage: ./build.sh amd64|bundle" >&2; exit 2; }
die() { echo "build.sh: $*" >&2; exit 1; }

[ "$#" -eq 1 ] || usage
TARGET="$1"
case "$TARGET" in
  amd64|bundle) ;;
  *) usage ;;
esac

[ -f "$INIT" ] || die "$INIT not found"
VERSION="$(sed -n "s/^__version__[[:space:]]*=[[:space:]]*[\"']\([^\"']*\)[\"'].*/\1/p" "$INIT")"
[[ $VERSION =~ ^[0-9A-Za-z][0-9A-Za-z._-]*$ ]] || die "cannot read __version__ from $INIT"
IMAGE="localhost/$NAME:$VERSION"

grep -Eq "image:[[:space:]]*localhost/$NAME:${VERSION//./\\.}([[:space:]]|\$)" "$MANIFEST" \
  || die "$MANIFEST does not contain 'image: $IMAGE' -- bump it to match $INIT"

if [ "$TARGET" = "amd64" ]; then
  podman build --pull=always --platform linux/amd64 -t "$IMAGE-amd64" .
  echo
  echo "Built $IMAGE-amd64"
  exit 0
fi

# ---- bundle --------------------------------------------------------------

podman build --pull=always --platform linux/arm64 -t "$IMAGE" .

ARCH="$(podman image inspect --format '{{.Architecture}}' "$IMAGE")"
[ "$ARCH" = "arm64" ] || die "image $IMAGE has architecture '$ARCH', expected arm64"

OUT="dist/$NAME-$VERSION"
TAR="$NAME-$VERSION-arm64.tar"

rm -rf -- "$OUT"
mkdir -p -- "$OUT"

podman save --format docker-archive -o "$OUT/$TAR" "$IMAGE"
cp -- "$MANIFEST" scripts/deploy.sh scripts/notify.sh config.example.toml README.md "$OUT/"
chmod 0755 "$OUT/deploy.sh" "$OUT/notify.sh"
printf '%s\n' "$VERSION" > "$OUT/VERSION"

# Every file in the bundle except SHA256SUMS itself.
(
  cd "$OUT"
  sha256sum -- "$TAR" "$NAME-k8s.yaml" deploy.sh notify.sh config.example.toml README.md VERSION > SHA256SUMS
)

echo
echo "Bundle ready: $SCRIPT_DIR/$OUT"
echo "Transfer it to the board with:"
echo "  scp -r $OUT <board>:~/"
