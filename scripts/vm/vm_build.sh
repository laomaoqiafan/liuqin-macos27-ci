#!/bin/bash
# Build the liuqin macOS 27.3 boot.img on a cloud Apple Silicon Mac VM.
# Mirrors .github/workflows/macos.yml (steps 5-15) without GitHub Actions.
# Usage (inside the VM Terminal, as an admin user):
#   SUDO_PW=... GH_TOKEN=... bash /tmp/vm_build.sh 2>&1 | tee ~/vm_build.log
set -u
export SUDO_PW="${SUDO_PW:?SUDO_PW required}"
export GH_TOKEN="${GH_TOKEN:?GH_TOKEN required}"
REPO_SLUG="laomaoqiafan/liuqin-macos27-ci"
REPO_URL="https://github.com/${REPO_SLUG}.git"
WORK="${WORK:-$HOME/work}"
mkdir -p "$WORK"
cd "$WORK"
log() { echo "[$(date '+%H:%M:%S')] $*"; }

# ---- sudo keep-alive + passwordless sudo for the admin user (removed at the end)
if [ ! -f /etc/sudoers.d/qw-nopasswd ] && [ -f /etc/sudoers ]; then
  echo "$SUDO_PW" | sudo -S -p '' sh -c 'echo "qw ALL=(ALL) NOPASSWD: ALL" > /etc/sudoers.d/qw-nopasswd; chmod 440 /etc/sudoers.d/qw-nopasswd' 2>/dev/null && log "NOPASSWD sudoers entry installed"
fi
sudo -n true && log "passwordless sudo OK" || log "WARNING: passwordless sudo unavailable"
( while true; do sudo -n -v >/dev/null 2>&1 || echo "$SUDO_PW" | sudo -S -p '' -v >/dev/null 2>&1; sleep 45; done ) &
SUDO_KEEP=$!
trap 'kill $SUDO_KEEP 2>/dev/null' EXIT

# ---- china network fix: raw.githubusercontent.com is unreachable -> rewrite to api.github.com (Accept: raw)
mkdir -p "$WORK/pyfix"
cat > "$WORK/pyfix/sitecustomize.py" <<'PYFIX'
import os
import re
import urllib.request

_RAW = re.compile(r'^https://raw\.githubusercontent\.com/([^/]+)/([^/]+)/([^/]+)/(.+)$')
_TOKEN = os.environ.get('GITHUB_TOKEN') or os.environ.get('GH_TOKEN')
_orig_urlopen = urllib.request.urlopen


def _rewrite(url):
    m = _RAW.match(url)
    if not m:
        return url
    owner, repo, ref, path = m.groups()
    return 'https://api.github.com/repos/%s/%s/contents/%s?ref=%s' % (owner, repo, path, ref)


def urlopen(url, *args, **kw):
    if isinstance(url, str):
        new = _rewrite(url)
        if new != url:
            req = urllib.request.Request(new, headers={'Accept': 'application/vnd.github.raw', 'User-Agent': 'unixnu-vm-fix'})
            if _TOKEN:
                req.add_header('Authorization', 'Bearer ' + _TOKEN)
            return _orig_urlopen(req, *args, **kw)
    elif isinstance(url, urllib.request.Request):
        new = _rewrite(url.full_url)
        if new != url.full_url:
            r2 = urllib.request.Request(new, data=url.data, headers=dict(url.header_items()), method=url.get_method())
            r2.add_header('Accept', 'application/vnd.github.raw')
            if _TOKEN:
                r2.add_header('Authorization', 'Bearer ' + _TOKEN)
            url = r2
    return _orig_urlopen(url, *args, **kw)


urllib.request.urlopen = urlopen
PYFIX
export PYTHONPATH="$WORK/pyfix${PYTHONPATH:+:$PYTHONPATH}"
log "sitecustomize: raw.githubusercontent.com -> api.github.com"

# ---- github over flaky cn links: HTTP/1.1 + generous buffer; brew from USTC mirror when reachable
git config --global http.version HTTP/1.1
git config --global http.postBuffer 524288000
export HOMEBREW_BREW_GIT_REMOTE="https://mirrors.ustc.edu.cn/brew.git"
export HOMEBREW_CORE_GIT_REMOTE="https://mirrors.ustc.edu.cn/homebrew-core.git"
if [ -z "${https_proxy:-}${HTTPS_PROXY:-}${all_proxy:-}${ALL_PROXY:-}" ]; then
  export HOMEBREW_API_DOMAIN="https://mirrors.ustc.edu.cn/homebrew-bottles/api"
  export HOMEBREW_ARTIFACT_DOMAIN="https://mirrors.ustc.edu.cn/homebrew-bottles"
  export HOMEBREW_ARTIFACT_DOMAIN_NO_FALLBACK=1
  export HOMEBREW_BOTTLE_DOMAIN="https://mirrors.ustc.edu.cn/homebrew-bottles"
fi

# ---- 1. Homebrew
if [ ! -x /opt/homebrew/bin/brew ]; then
  log "installing Homebrew (USTC mirror)"
  if curl -fsSL -H "Authorization: Bearer $GH_TOKEN" -H "Accept: application/vnd.github.raw" -o /tmp/brew_install.sh "https://api.github.com/repos/Homebrew/install/contents/install.sh"; then
    NONINTERACTIVE=1 /bin/bash /tmp/brew_install.sh || { log "Homebrew install failed"; exit 1; }
  else
    log "Homebrew installer download failed"; exit 1
  fi
fi
eval "$(/opt/homebrew/bin/brew shellenv)"
export HOMEBREW_NO_AUTO_UPDATE=1 HOMEBREW_NO_INSTALL_CLEANUP=1 HOMEBREW_NO_ENV_HINTS=1
grep -q 'brew shellenv' "$HOME/.zprofile" 2>/dev/null || echo 'eval "$(/opt/homebrew/bin/brew shellenv)"' >> "$HOME/.zprofile"

# ---- 2. host tools (workflow: Install host tools)
if ! command -v llvm-nm >/dev/null 2>&1 || ! command -v mformat >/dev/null 2>&1 || ! command -v dtc >/dev/null 2>&1; then
  log "brew install tools"
  brew install llvm lld mtools dtc nasm glslang bison shaderc spirv-tools pkgconf openssl@3 zstd python@3.13 cmake ninja meson blacktop/tap/ipsw || log "brew install returned nonzero, continuing to checks"
  brew install unifdef 2>/dev/null || true
fi
export PATH="/opt/homebrew/opt/bison/bin:/opt/homebrew/opt/llvm/bin:/opt/homebrew/opt/python@3.13/libexec/bin:/opt/homebrew/bin:$PATH"
log "tool check: $(command -v clang) | $(command -v llvm-nm) | $(command -v mformat) | $(command -v dtc) | $(command -v bison) | $(command -v cmake) | $(command -v ninja) | $(command -v meson) | $(command -v ipsw) | $(python3 -V)"
for t in llvm-nm llvm-objcopy ld.lld mformat mcopy dtc nasm bison pkgconf cmake ninja meson ipsw unifdef; do
  command -v "$t" >/dev/null 2>&1 || log "WARNING missing: $t"
done

# ---- 3. Rust 1.98.0 + rust-src
export PATH="$HOME/.cargo/bin:$PATH"
if ! command -v rustup >/dev/null 2>&1; then
  log "installing rustup"
  curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y --profile minimal --default-toolchain none || log "rustup install failed"
fi
export PATH="$HOME/.cargo/bin:$PATH"
if ! rustup toolchain list 2>/dev/null | grep -q '^1.98.0'; then
  log "installing rust 1.98.0"
  rustup toolchain install 1.98.0 --profile minimal --component rust-src || log "rust toolchain install failed"
fi
rustup run 1.98.0 rustc --version || true

# ---- 4. repositories
cd "$WORK"
if [ ! -d core/.git ]; then
  log "clone core"
  git clone --depth 1 "$REPO_URL" core || exit 1
fi
cd core
git pull --ff-only 2>/dev/null || true
if [ ! -d device/.git ]; then
  log "clone device"
  git clone --depth 1 "$REPO_URL" device || exit 1
fi
if [ ! -d uefi-sheng/Platforms ]; then
  log "fetch uefi-sheng @ b303410"
  rm -rf uefi-sheng
  mkdir uefi-sheng
  (
    cd uefi-sheng
    git init -q
    git remote add origin https://github.com/UniXNU/uefi-sheng.git
    git fetch -q --depth 1 origin b303410c8e401fc9419ae65a024356ed09a438ef
    git checkout -q FETCH_HEAD
    git submodule update --init --depth 1 -- Common/Mu Common/Mu_OEM_Sample Mu_Basecore Silicium-ACPI Silicon/Silicium/OpensslPkg/Library/OpensslLib/openssl \
      || git submodule update --init -- Common/Mu Common/Mu_OEM_Sample Mu_Basecore Silicium-ACPI Silicon/Silicium/OpensslPkg/Library/OpensslLib/openssl \
      || log "WARNING uefi-sheng submodules failed"
  )
fi
if [ ! -d ath12k-shared/.git ]; then
  log "fetch Ath12kWifi @ 61c3fac"
  git init --quiet ath12k-shared
  git -C ath12k-shared remote add origin https://github.com/UniXNU/Ath12kWifi.git
  git -C ath12k-shared fetch --quiet --depth 1 origin 61c3fac122ccfdc54c4adc70eae93c545918928c || log "WARNING ath12k fetch failed"
  git -C ath12k-shared checkout --quiet FETCH_HEAD || true
fi
if [ ! -d linux-ath11k/drivers/net/wireless/ath ]; then
  log "clone linux v7.0.14 ath11k (sparse)"
  rm -rf linux-ath11k
  git clone --depth 1 --branch v7.0.14 --filter=blob:none --sparse https://github.com/gregkh/linux.git linux-ath11k || log "WARNING linux clone failed"
  git -C linux-ath11k sparse-checkout set drivers/net/wireless/ath drivers/bus/mhi drivers/soc/qcom include/linux include/net include/uapi/linux include/kunit include/crypto lib || log "WARNING sparse-checkout failed"
fi

# ---- 5. environment for the build (workflow env)
export DEVELOPER_DIR=/Applications/Xcode.app/Contents/Developer
export UNIXNU_DEVICE="$WORK/core/device"
export UNIXNU_UEFI="$WORK/core/uefi-sheng"
export LIUQIN_ATH12K_SHARED="$WORK/core/ath12k-shared"
export LIUQIN_LINUX_ATH11K="$WORK/core/linux-ath11k"
export UNIXNU_UNIQUE_CHIP_ID=0x84750A0B0C0D0001
export UNIXNU_LAB_PASSWORD=unixnu
export GITHUB_TOKEN="$GH_TOKEN"

# ---- 6. resolve configuration and fetch sources
cd "$WORK/core"
log "unixnu defconfig"
./unixnu defconfig liuqin_macos_defconfig -D device --os macos-27 || { log "defconfig failed"; exit 1; }
log "unixnu fetch"
FETCH_OK=0
for i in 1 2 3 4 5 6 7 8; do
  if ./unixnu fetch -D device --os macos-27; then FETCH_OK=1; break; fi
  log "fetch attempt $i failed; retry in 5s"
  sleep 5
done
[ "$FETCH_OK" = 1 ] || { log "fetch failed"; exit 1; }
./unixnu status -D device --os macos-27 | tail -30 || true

# ---- 7. prepare macOS installation (Data seed + root policies)
log "prepare-macos-install"
python3 device/scripts/prepare-macos-install.py --reuse-policies || { log "prepare-macos-install failed"; exit 1; }

# ---- 8. build kernel, package, firmware, payload and boot.img
cd "$WORK/core/device"
log "build start (free disk: $(df -h /System/Volumes/Data | tail -1 | awk '{print $4}'))"
CNT=$( (echo | xcrun --sdk iphoneos clang -arch arm64e -dM -E -x c /dev/null 2>/dev/null || true) | grep -c '__ARM_ARCH_8_2__' || true)
log "armv8.2 macro count: $CNT"
if [ "$CNT" = "0" ]; then
  export XNU_EXTRA_CFLAGS="-Wno-reserved-identifier -Wno-pre-c11-compat -Wno-missing-designated-field-initializers -Wno-suggest-override -Wno-unnecessary-virtual-specifier -Wno-suggest-destructor-override -Wno-ms-bitfield-padding -D__ARM_ARCH_8_2__=1 -D__ARM_ARCH_8_3__=1 -D__ARM_ARCH_8_4__=1 -D__ARM_ARCH_8_5__=1"
fi
bash scripts/package.sh --os macos-27 --uefi "$UNIXNU_UEFI"
RC=$?
log "package.sh exit=$RC"
if [ "$RC" != "0" ]; then
  for f in $(find "$WORK/core" -name '*.log' 2>/dev/null | sort); do
    if grep -qE 'error:|Undefined symbols|failed|AssertionError|Traceback' "$f" 2>/dev/null; then
      echo "=== $f (tail) ==="; tail -n 30 "$f"
    fi
  done
  log "BUILD FAILED"
  exit 1
fi

# ---- 9. locate the artifact and upload it to a GitHub release
BOOT=$(find "$WORK/core" -name boot.img -size +100M 2>/dev/null | head -1)
if [ -z "$BOOT" ]; then
  log "boot.img not found"; exit 1
fi
log "boot.img: $BOOT ($(ls -lh "$BOOT" | awk '{print $5}'))"
shasum -a 256 "$BOOT" | tee "$WORK/boot.sha256"
BASE=$(dirname "$BOOT")
STAGE=$(dirname "$BASE")
if [ -d "$STAGE/logs" ]; then
  tar czf "$WORK/logs.tgz" -C "$STAGE" logs 2>/dev/null || log "logs tar failed"
else
  log "no $STAGE/logs directory"
fi

TAG="vm-$(date +%Y%m%d-%H%M%S)"
RID=$(curl -fsSL -X POST -H "Authorization: Bearer $GH_TOKEN" -H "Accept: application/vnd.github+json" \
  "https://api.github.com/repos/$REPO_SLUG/releases" \
  -d "{\"tag_name\":\"$TAG\",\"name\":\"$TAG\",\"body\":\"cloud Mac VM build (Xcode $(xcodebuild -version | head -1))\"}" \
  | python3 -c 'import sys,json; print(json.load(sys.stdin).get("id",""))' 2>/dev/null)
if [ -z "$RID" ]; then
  log "release create failed"; exit 1
fi
log "release $TAG id=$RID"
curl -fsSL -X POST -H "Authorization: Bearer $GH_TOKEN" -H "Content-Type: application/octet-stream" \
  --data-binary @"$BOOT" "https://uploads.github.com/repos/$REPO_SLUG/releases/$RID/assets?name=boot.img" -o "$WORK/upload1.json" \
  && log "uploaded boot.img" || log "upload boot.img failed"
if [ -f "$WORK/logs.tgz" ]; then
  curl -fsSL -X POST -H "Authorization: Bearer $GH_TOKEN" -H "Content-Type: application/octet-stream" \
    --data-binary @"$WORK/logs.tgz" "https://uploads.github.com/repos/$REPO_SLUG/releases/$RID/assets?name=logs.tgz" -o "$WORK/upload2.json" \
    && log "uploaded logs.tgz" || log "upload logs failed"
fi
log "ALL DONE tag=$TAG release_id=$RID sha=$(cut -d' ' -f1 "$WORK/boot.sha256")"
rm -f "$HOME/.zsh_history" /Users/qq/.zsh_history 2>/dev/null || true
sudo -n rm -f /etc/sudoers.d/qw-nopasswd 2>/dev/null || true
