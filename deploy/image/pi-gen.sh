#!/bin/bash
# Native pi-gen build. Run on an expendable Linux builder with loop devices.
set -euo pipefail
cd "$(dirname "$0")/../.."
version=${1:-v1.0.0-rc3}
revision=$(python3 -c 'from deploy.image.build import PI_GEN; print(PI_GEN)')
checkout=$(mktemp -d "${TMPDIR:-/tmp}/pamr-pi-gen.XXXXXXXX")
echo "Building pi-gen in $checkout"
git -C "$checkout" init -q
git -C "$checkout" fetch --depth=1 https://github.com/RPi-Distro/pi-gen.git "$revision"
git -C "$checkout" checkout --detach FETCH_HEAD
test "$(git -C "$checkout" rev-parse HEAD)" = "$revision"

# Stage 2 is Raspberry Pi OS Lite. Build the common OS and packages once.
mkdir "$checkout/stage2/90-pamr"
python3 -c 'from deploy.installer import PACKAGES; print(*PACKAGES)' \
    > "$checkout/stage2/90-pamr/00-packages-nr"
cat > "$checkout/config" <<'EOF'
STAGE_LIST="stage0 stage1 stage2"
IMG_NAME=pamr
IMG_FILENAME=pamr
RELEASE=trixie
PI_GEN_RELEASE="Pi Audio Multi Relay"
ENABLE_CLOUD_INIT=1
ENABLE_SSH=0
DEPLOY_COMPRESSION=none
EOF
(
    cd "$checkout"
    sudo ./build.sh
)
python3 -m deploy.image.build --pi-gen-image "$checkout/deploy/pamr-lite.img" --version "$version"
echo "Completed. The pi-gen work tree remains in $checkout."
