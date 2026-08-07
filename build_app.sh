#!/bin/bash
# Build AnyVideoToWebMp4Converter.app (+ DMG + ZIP) for Apple Silicon.
set -euo pipefail
cd "$(dirname "$0")"

PROJECT_NAME="AnyVideoToWebMp4Converter"
BUNDLE_ID="com.rpranjan11.anyvideotomp4"
VERSION="$(sed -n 's/^__version__ = "\(.*\)"/\1/p' app/__init__.py)"
ICON="assets/AppIcon.icns"
VOLNAME="$PROJECT_NAME"

# Static arm64 binaries from osxexperts.net, pinned by sha256 (recorded 2026-07-31).
# If a download fails the checksum, the site updated the build: verify it, then
# refresh the pin.
FFMPEG_URL="https://www.osxexperts.net/ffmpeg80arm.zip"
FFMPEG_SHA256="0d4efcaf6a098430a708e0af694a84792938921fa126162787ae98c6151d7a95"
FFPROBE_URL="https://www.osxexperts.net/ffprobe80arm.zip"
FFPROBE_SHA256="b46eb342707ec0d31d3e8337bb56831e59c9e20918f414fd7a9d65a32fcb348f"

echo "🚀 Building $PROJECT_NAME v$VERSION (Apple Silicon)"

# ---------------------------------------------------------------- binaries
fetch_tool() {
    local name="$1" url="$2" sha="$3"
    [ -f "bin/$name" ] && return 0
    # Always brace an expansion that is immediately followed by a multi-byte
    # character. macOS ships bash 3.2, which in a UTF-8 locale folds those bytes
    # into the variable name and then aborts under `set -u`. Braces make the
    # boundary explicit in every locale and bash version.
    echo "⬇️  Downloading ${name}…"
    mkdir -p bin
    local zip="bin/$name.zip"
    curl -fL --retry 3 "$url" -o "$zip"
    echo "$sha  $zip" | shasum -a 256 -c - || {
        echo "❌ Checksum mismatch for $name — refusing to bundle it."; rm -f "$zip"; exit 1;
    }
    unzip -o -q "$zip" "$name" -d bin
    chmod +x "bin/$name"
    rm -f "$zip"
    echo "✅ bin/$name ready"
}
fetch_tool ffmpeg  "$FFMPEG_URL"  "$FFMPEG_SHA256"
fetch_tool ffprobe "$FFPROBE_URL" "$FFPROBE_SHA256"
rm -rf bin/__MACOSX

# CI fetches the binaries alone so the integration suite can run without building.
if [ "${1:-}" = "--binaries-only" ]; then
    echo "✅ Binaries ready; stopping here (--binaries-only)."
    exit 0
fi

# ---------------------------------------------------------------- python env
PYTHON="${PYTHON:-}"
if [ -z "$PYTHON" ]; then
    for p in python3.13 python3.12 python3.11; do
        command -v "$p" >/dev/null && PYTHON="$p" && break
    done
    PYTHON="${PYTHON:-python3}"
fi
echo "🐍 Using $PYTHON ($($PYTHON --version 2>&1))"
if [ ! -d .venv-build ]; then
    "$PYTHON" -m venv .venv-build
fi
.venv-build/bin/pip install --quiet --upgrade pip
.venv-build/bin/pip install --quiet -r requirements-dev.txt

# ---------------------------------------------------------------- pyinstaller
rm -rf build dist "$PROJECT_NAME.spec"

# onedir (no --onefile): the old onefile build unpacked the 51MB ffmpeg to a
# temp dir on EVERY launch. onedir starts in a fraction of the time.
.venv-build/bin/python -m PyInstaller \
    --noconfirm \
    --clean \
    --windowed \
    --name "$PROJECT_NAME" \
    --osx-bundle-identifier "$BUNDLE_ID" \
    --icon "$ICON" \
    --add-data "ui:ui" \
    --add-data "bin:bin" \
    --target-arch arm64 \
    converter.py

APP="dist/$PROJECT_NAME.app"
[ -d "$APP" ] || { echo "❌ App build failed."; exit 1; }

# ---------------------------------------------------------------- Info.plist
PLIST="$APP/Contents/Info.plist"
plist_set() {
    /usr/libexec/PlistBuddy -c "Set :$1 $3" "$PLIST" 2>/dev/null \
        || /usr/libexec/PlistBuddy -c "Add :$1 $2 $3" "$PLIST"
}
plist_set CFBundleShortVersionString string "$VERSION"
plist_set CFBundleVersion string "$VERSION"
plist_set LSMinimumSystemVersion string "11.0"
plist_set NSHighResolutionCapable bool true
plist_set LSApplicationCategoryType string "public.app-category.video"
plist_set CFBundleIconFile string "AppIcon"
plist_set NSHumanReadableCopyright string "Ranjan Ram Pratap"

# Editing Info.plist invalidates the ad-hoc signature PyInstaller applied.
codesign --force --deep --sign - "$APP"
echo "✅ App bundle ready: $APP"

# ---------------------------------------------------------------- DMG + ZIP
rm -f "dist/$PROJECT_NAME.dmg" "dist/$PROJECT_NAME.zip"

if command -v create-dmg >/dev/null; then
    echo "📀 Creating DMG…"
    # Standard macOS layout: the app on the left, the Applications alias on the
    # right, so the gesture is simply "drag across". The volume icon is the app
    # icon so the mounted disk looks like the product.
    STAGE="$(mktemp -d)/$VOLNAME"
    mkdir -p "$STAGE"
    cp -R "$APP" "$STAGE/"
    cp "$ICON" "$STAGE/.VolumeIcon.icns"
    cat > "$STAGE/Installation Instructions.txt" <<TXT
$PROJECT_NAME $VERSION
=======================================

INSTALL
  1. Drag $PROJECT_NAME onto the Applications folder in this window.
  2. Open Applications and launch $PROJECT_NAME.
  3. Installation complete — you can now eject this disk image and delete the
     downloaded .dmg file.

FIRST LAUNCH
  The app is not signed with an Apple Developer ID, so macOS blocks it the first
  time. To allow it:
    1. Try to open the app once, then click Done on the warning.
    2. Open System Settings > Privacy & Security and scroll to Security.
    3. Next to "$PROJECT_NAME was blocked", click Open Anyway,
       enter your password and confirm Open.
  Terminal alternative:
    xattr -cr /Applications/$PROJECT_NAME.app

WHAT IT DOES
  Converts any video into a web-ready MP4 (H.264 + AAC-LC, fast-start) that
  plays and seeks correctly in every modern browser. Text subtitles are written
  alongside the MP4 as WebVTT (.vtt) files.

Logs: ~/Library/Logs/$PROJECT_NAME/app.log
TXT

    create-dmg \
        --volname "$VOLNAME" \
        --volicon "$ICON" \
        --window-pos 200 120 \
        --window-size 640 400 \
        --icon-size 120 \
        --icon "$PROJECT_NAME.app" 160 185 \
        --hide-extension "$PROJECT_NAME.app" \
        --app-drop-link 480 185 \
        --icon "Installation Instructions.txt" 320 330 \
        --no-internet-enable \
        "dist/$PROJECT_NAME.dmg" \
        "$STAGE" || {
            echo "❌ DMG creation failed."; exit 1;
        }
    rm -rf "$(dirname "$STAGE")"
    echo "✅ dist/$PROJECT_NAME.dmg"
else
    echo "⚠️  create-dmg not installed (brew install create-dmg) — skipping DMG."
fi

echo "📦 Creating ZIP…"
ditto -c -k --keepParent "$APP" "dist/$PROJECT_NAME.zip"
echo "✅ dist/$PROJECT_NAME.zip"

echo "🎉 Build complete: v$VERSION"
