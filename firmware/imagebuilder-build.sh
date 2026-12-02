#!/bin/sh
# Build the controller firmware images. Runs INSIDE the OpenWrt ImageBuilder
# (the Dockerfile's firmware stage); use build.sh to run it locally.
#
#   imagebuilder-build.sh <out-dir> <image-version>
#
# Writes the images, profiles.json, sha256sums and a manifest.json (sysupgrade
# images, their boards and sha256) that the controller reads.
set -eu

OUT=$1
VERSION=$2
HERE=$(cd "$(dirname "$0")" && pwd)
# shellcheck source=firmware/config.sh
. "$HERE/config.sh"

[ -n "$VERSION" ] || { echo "image version is required" >&2; exit 1; }

# Refuse to build when this ImageBuilder is not the release/target config.sh
# names (e.g. a stale Dockerfile ARG default).
TARGET_PATH=$(echo "$OPENWRT_TARGET" | tr '-' '/')
grep -q "/releases/$OPENWRT_RELEASE/targets/$TARGET_PATH/" repositories || {
	echo "ImageBuilder is not OpenWrt $OPENWRT_RELEASE $OPENWRT_TARGET (see firmware/config.sh)" >&2
	exit 1
}

# Marker the controller reads over SSH to tell its own image from a stock one.
FILES=$(mktemp -d)
mkdir -p "$FILES/etc"
cat > "$FILES/etc/apctl-image" <<MARK
APCTL_IMAGE_VERSION='$VERSION'
APCTL_OPENWRT_RELEASE='$OPENWRT_RELEASE'
MARK

mkdir -p "$OUT"
for PROFILE in $PROFILES; do
	echo ">>> building $PROFILE ($VERSION)"
	make image PROFILE="$PROFILE" PACKAGES="$PACKAGES" \
		FILES="$FILES" BIN_DIR="$OUT" EXTRA_IMAGE_NAME=apctl
done
rm -rf "$FILES"

python3 - "$OUT" "$VERSION" "$OPENWRT_RELEASE" <<'PY'
import hashlib, json, sys
from pathlib import Path

out, version, release = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
profiles = json.loads((out / "profiles.json").read_text())
images = []
for pid, prof in sorted(profiles["profiles"].items()):
    for img in prof.get("images", []):
        if img.get("type") != "sysupgrade":
            continue
        path = out / img["name"]
        images.append({
            "profile": pid,
            "boards": prof.get("supported_devices", []),
            "file": img["name"],
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "size": path.stat().st_size,
        })
manifest = {"version": version, "release": release, "target": profiles.get("target"), "images": images}
(out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
print(json.dumps(manifest, indent=2))
PY
