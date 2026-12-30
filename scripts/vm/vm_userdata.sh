#!/bin/bash
# Build the liuqin userdata root image (SHNGROOT: OS + SystemOS + App) on the cloud Mac VM, then split it
# into 1900 MiB chunks with a SHA256SUMS.txt for transfer. Mirrors the CI `userdata` scope of macos.yml.
# Usage (as the admin user):  bash scripts/vm/vm_userdata.sh > /tmp/userdata.log 2>&1
set -u
WORK="${WORK:-$HOME/work}"
cd "$WORK/core" || exit 1
log() { echo "[$(date '+%H:%M:%S')] $*"; }
export PATH="/opt/homebrew/opt/python@3.13/libexec/bin:/opt/homebrew/bin:$PATH"
export DEVELOPER_DIR=/Applications/Xcode.app/Contents/Developer
export UNIXNU_DEVICE="$WORK/core/device"
export UNIXNU_UEFI="$WORK/core/uefi-sheng"
export LIUQIN_ATH12K_SHARED="$WORK/core/ath12k-shared"
export LIUQIN_LINUX_ATH11K="$WORK/core/linux-ath11k"
export UNIXNU_UNIQUE_CHIP_ID=0x84750A0B0C0D0001
export UNIXNU_LAB_PASSWORD=unixnu

for component in "Cryptex1,SystemOS" "Cryptex1,AppOS"; do
  log "parallel fetch $component"
  python3 scripts/vm/pdl.py "$component" --threads 24 || { log "fetch $component failed"; exit 1; }
done
log "userdata dry run"
./unixnu build userdata --dry-run -D device --os macos-27 || { log "dry run failed"; exit 1; }
log "userdata build"
./unixnu build userdata -D device --os macos-27 || { log "userdata build failed"; exit 1; }
IMG=$(ls out/liuqin/*/*/userdata/userdata-root.img 2>/dev/null | head -1)
[ -n "$IMG" ] || { log "userdata-root.img not found"; exit 1; }
DIR=$(dirname "$IMG")
log "image $IMG ($(ls -lh "$IMG" | awk '{print $5}'))"
( cd "$DIR" && rm -f chunk-* SHA256SUMS.txt && split -b 1900m userdata-root.img chunk- &&
  shasum -a 256 userdata-root.img chunk-* > SHA256SUMS.txt ) || { log "split failed"; exit 1; }
log "chunks: $(ls "$DIR" | tr '\n' ' ')"
log "free disk: $(df -h /System/Volumes/Data | tail -1 | awk '{print $4}')"
log "USERDATA DONE"
