#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
export CLANG_MODULE_CACHE_PATH="${TMPDIR:-/tmp}/sudoai-clang-cache"
export SWIFTPM_MODULECACHE_OVERRIDE="${TMPDIR:-/tmp}/sudoai-swift-cache"
CACHE="${TMPDIR:-/tmp}/sudoai-spm-cache"
VERSION=1.5.2
SHA=65c1d2f78b9f2fb20082c38cbe47c951ad5839345876e46941612ee87f9a7ce1
# Reuse an explicitly provisioned local identity; never create one at build time.
PIN_FILE="$PWD/.cache/signing/identity.json"
IDENTITY="${SIGN_IDENTITY:--}"
CERT_PIN="${SIGN_CERTIFICATE_SHA256:-}"
LOCAL_IDENTITY=0
if [[ -z "${SIGN_IDENTITY:-}" && -f "$PIN_FILE" ]]; then
  LOCAL_IDENTITY=1
  IDENTITY="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["certificate_sha1"])' "$PIN_FILE")"
  CERT_PIN="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["certificate_sha256"])' "$PIN_FILE")"
fi
PERSIST_SIGN_IN=0
if [[ "$IDENTITY" != '-' && "$CERT_PIN" =~ ^[[:xdigit:]]{64}$ ]]; then
  PERSIST_SIGN_IN=1
elif [[ "${REQUIRE_PERSISTENT_SIGN_IN:-0}" == 1 ]]; then
  printf '%s\n' 'Persistent sign-in requires an approved stable signing identity and certificate pin.' >&2
  exit 1
fi
mkdir -p .cache dist
ARCHIVE="${OPUS_ARCHIVE:-$PWD/.cache/opus-$VERSION.tar.gz}"
if [[ ! -f "$ARCHIVE" ]]; then
  curl --fail --location --retry 3 --output "$ARCHIVE" "https://downloads.xiph.org/releases/opus/opus-$VERSION.tar.gz"
fi
printf '%s  %s\n' "$SHA" "$ARCHIVE" | shasum -a 256 -c -
if [[ ! -f ".cache/opus-$VERSION/.libs/libopus.0.dylib" ]]; then
  tar -xzf "$ARCHIVE" -C .cache
  (
    cd ".cache/opus-$VERSION"
    export MACOSX_DEPLOYMENT_TARGET=14.2
    lt_cv_sys_max_cmd_len=262144 ./configure --disable-static --enable-shared --disable-doc --disable-extra-programs
    make -j "${BUILD_JOBS:-4}"
  )
fi
swift build -c release -debug-info-format none --cache-path "$CACHE" --disable-sandbox
BIN="$(swift build -c release -debug-info-format none --show-bin-path --cache-path "$CACHE" --disable-sandbox)"
APP="$PWD/dist/SudoAI.app"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Frameworks" "$APP/Contents/Resources"
cp "$BIN/SudoAI" "$APP/Contents/MacOS/"
cp Info.plist "$APP/Contents/"
cp ".cache/opus-$VERSION/.libs/libopus.0.dylib" "$APP/Contents/Frameworks/"
cp ".cache/opus-$VERSION/COPYING" "$APP/Contents/Resources/libopus-LICENSE.txt"
install_name_tool -id @rpath/libopus.0.dylib "$APP/Contents/Frameworks/libopus.0.dylib"
if [[ "$PERSIST_SIGN_IN" == 1 ]]; then
  plutil -replace SudoAIUsePersistentSignIn -bool YES "$APP/Contents/Info.plist"
  plutil -replace SudoAISigningCertificateSHA256 -string "$CERT_PIN" "$APP/Contents/Info.plist"
else
  plutil -replace SudoAIUsePersistentSignIn -bool NO "$APP/Contents/Info.plist"
  plutil -remove SudoAISigningCertificateSHA256 "$APP/Contents/Info.plist" 2>/dev/null || true
fi
SIGN_ARGS=(--force --sign "$IDENTITY")
if [[ "$IDENTITY" != '-' ]]; then
  if [[ "$LOCAL_IDENTITY" == 1 ]]; then
    # Match the current local-development runtime policy; this is not a
    # notarized distribution identity or a Developer ID substitute.
    SIGN_ARGS+=(--timestamp=none)
  else
    SIGN_ARGS+=(--options runtime --timestamp)
  fi
fi
codesign "${SIGN_ARGS[@]}" "$APP/Contents/Frameworks/libopus.0.dylib"
codesign "${SIGN_ARGS[@]}" --entitlements SudoAI.entitlements "$APP"
codesign --verify --deep --strict "$APP"
if [[ "$IDENTITY" != '-' && "$CERT_PIN" =~ ^[[:xdigit:]]{64}$ ]]; then
  CERT_DIR="$(mktemp -d "${TMPDIR:-/tmp}/sudoai-cert-check.XXXXXX")"
  trap 'rm -rf "$CERT_DIR"' EXIT
  codesign -d --extract-certificates="$CERT_DIR/cert" "$APP" 2>/dev/null
  ACTUAL_PIN="$(shasum -a 256 "$CERT_DIR/cert0" | cut -d ' ' -f 1)"
  if [[ "$(printf '%s' "$CERT_PIN" | tr '[:upper:]' '[:lower:]')" != "$ACTUAL_PIN" ]]; then
    printf '%s\n' 'Signed leaf certificate does not match persistent-sign-in pin.' >&2
    exit 1
  fi
  REQUIREMENT="$(codesign -d -r- "$APP" 2>&1)"
  if [[ "$REQUIREMENT" == *'designated => cdhash '* ]]; then
    printf '%s\n' 'Persistent sign-in refuses a code-hash-only identity.' >&2
    exit 1
  fi
  rm -rf "$CERT_DIR"
  trap - EXIT
fi
plutil -lint "$APP/Contents/Info.plist"
ditto -c -k --keepParent "$APP" "$PWD/dist/SudoAI-macos-$(uname -m).zip"
printf 'Packaged %s\n' "$APP"
