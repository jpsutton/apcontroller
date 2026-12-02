#!/bin/sh
# Build the controller firmware locally, through the same Dockerfile stage the
# CI release uses (needs Docker with buildx). For local testing only: release
# images are built and published by the GitHub workflow.
#
# Output: firmware/out/<version>/ (all images, manifest.json, sha256sums) and
# an out/latest symlink. Point APCTRL_FIRMWARE_DIR at it.
set -eu

HERE=$(cd "$(dirname "$0")" && pwd)
ROOT=$(cd "$HERE/.." && pwd)
# shellcheck source=firmware/config.sh
. "$HERE/config.sh"

REV=$(git -C "$ROOT" rev-parse --short HEAD)
[ -z "$(git -C "$ROOT" status --porcelain)" ] || REV="$REV-dirty"
VERSION="${OPENWRT_RELEASE}-apctl.${REV}"
OUT="$HERE/out/$VERSION"

rm -rf "$OUT"
docker buildx build "$ROOT" \
	--target firmware-artifacts \
	--build-arg OPENWRT_RELEASE="$OPENWRT_RELEASE" \
	--build-arg OPENWRT_TARGET="$OPENWRT_TARGET" \
	--build-arg FIRMWARE_VERSION="$VERSION" \
	--output "type=local,dest=$OUT"

ln -sfn "$VERSION" "$HERE/out/latest"
echo ">>> done: $OUT"
