#!/usr/bin/env bash
# build.sh -- build the xterm-msgbus image (run on the build host).
#
#   ./build.sh amd64|arm64          one image: localhost/xterm-msgbus:<version>-<arch>
#   ./build.sh bundle               amd64 and arm64 images plus
#                                   dist/xterm-msgbus-<version>/, the directory you
#                                   copy to the k3s node and run deploy.sh from
#   ./build.sh bundle amd64|arm64   the same, with only that image (half the size)
#
# The Containerfile has no RUN steps, so neither architecture needs emulation.

set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

NAME="xterm-msgbus"
INIT="app/xterm_msgbus/__init__.py"
MANIFEST="k8s/xterm-msgbus-k8s.yaml"

usage() { echo "usage: ./build.sh amd64|arm64 | ./build.sh bundle [amd64|arm64]" >&2; exit 2; }
die() { echo "build.sh: $*" >&2; exit 1; }

ALL_ARCHES=(amd64 arm64)
TARGET="${1:-}"
case "$TARGET" in
  amd64|arm64)
    [ "$#" -eq 1 ] || usage
    ;;
  bundle)
    case "$#:${2:-}" in
      1:) ARCHES=("${ALL_ARCHES[@]}") ;;
      2:amd64|2:arm64) ARCHES=("$2") ;;
      *) usage ;;
    esac
    ;;
  *) usage ;;
esac

[ -f "$INIT" ] || die "$INIT not found"
VERSION="$(sed -n "s/^__version__[[:space:]]*=[[:space:]]*[\"']\([^\"']*\)[\"'].*/\1/p" "$INIT")"
[[ $VERSION =~ ^[0-9A-Za-z][0-9A-Za-z._-]*$ ]] || die "cannot read __version__ from $INIT"
IMAGE="localhost/$NAME:$VERSION"

grep -Eq "image:[[:space:]]*localhost/$NAME:${VERSION//./\\.}([[:space:]]|\$)" "$MANIFEST" \
  || die "$MANIFEST does not contain 'image: $IMAGE' -- bump it to match $INIT"

# build_image ARCH: build $IMAGE-ARCH and check that it really is that.
build_image() {
  local got
  podman build --pull=always --platform "linux/$1" -t "$IMAGE-$1" .
  got="$(podman image inspect --format '{{.Architecture}}' "$IMAGE-$1")"
  [ "$got" = "$1" ] || die "image $IMAGE-$1 has architecture '$got', expected $1"
}

if [ "$TARGET" != "bundle" ]; then
  build_image "$TARGET"
  echo
  echo "Built $IMAGE-$TARGET"
  exit 0
fi

# ---- bundle --------------------------------------------------------------

for arch in "${ARCHES[@]}"; do
  build_image "$arch"
done

OUT="dist/$NAME-$VERSION"

rm -rf -- "$OUT"
mkdir -p -- "$OUT"

# Each tarball holds one architecture under the same name, the one the manifest
# asks for; deploy.sh imports whichever matches the node.
TARS=()
for arch in "${ARCHES[@]}"; do
  tar="$NAME-$VERSION-$arch.tar"
  podman tag "$IMAGE-$arch" "$IMAGE"
  podman save --format docker-archive -o "$OUT/$tar" "$IMAGE"
  podman untag "$IMAGE-$arch" "$IMAGE"
  TARS+=("$tar")
done

cp -- "$MANIFEST" scripts/deploy.sh scripts/notify.sh config.example.toml README.md "$OUT/"
chmod 0755 "$OUT/deploy.sh" "$OUT/notify.sh"
printf '%s\n' "$VERSION" > "$OUT/VERSION"

# Every file in the bundle except SHA256SUMS itself.
(
  cd "$OUT"
  sha256sum -- "${TARS[@]}" "$NAME-k8s.yaml" deploy.sh notify.sh config.example.toml README.md VERSION > SHA256SUMS
)

echo
echo "Bundle ready (${ARCHES[*]}): $SCRIPT_DIR/$OUT"
echo "Transfer it to the k3s node with:"
echo "  scp -r $OUT <node>:~/"
