#!/bin/bash
set -euo pipefail

root="$(cd "$(dirname "$0")/.." && pwd)"
version="$(node -p "require(process.argv[1]).dependencies.electron" "$root/apps/desktop/package.json")"
case "$(uname -s):$(uname -m)" in
  Darwin:arm64) arch=arm64 ;;
  Darwin:x86_64) arch=x64 ;;
  *) echo "AutoLoop.app requires macOS" >&2; exit 1 ;;
esac

output="${1:-$HOME/Applications}"
mkdir -p "$output"
stage="$(mktemp -d "$output/.autoloop-build.XXXXXX")"
trap 'rm -rf "$stage"' EXIT
runtime="electron-v$version-darwin-$arch.zip"
archive="${AUTOLOOP_ELECTRON_ARCHIVE:-$(find "$HOME/Library/Caches/electron" -name "$runtime" -print -quit 2>/dev/null || true)}"
if [[ -z "$archive" ]]; then
  archive="$stage/$runtime"
  release="https://github.com/electron/electron/releases/download/v$version"
  curl -fsSL "$release/$runtime" -o "$archive"
  curl -fsSL "$release/SHASUMS256.txt" -o "$stage/checksums"
  (cd "$stage" && awk -v file="$runtime" '$2 == file' checksums | shasum -a 256 -c -)
fi
ditto -x -k "$archive" "$stage"
mv "$stage/Electron.app" "$stage/AutoLoop.app"
bundle="$stage/AutoLoop.app/Contents"
plist="$bundle/Info.plist"
set_plist() { /usr/libexec/PlistBuddy -c "Set :$2 $3" "$1"; }
set_plist "$plist" CFBundleName AutoLoop
set_plist "$plist" CFBundleDisplayName AutoLoop
set_plist "$plist" CFBundleExecutable AutoLoop
set_plist "$plist" CFBundleIdentifier local.autoloop.workbench
set_plist "$plist" CFBundleIconFile AutoLoop.icns
/usr/libexec/PlistBuddy -c "Delete :ElectronAsarIntegrity" "$plist"
app_version="1.0.2"
set_plist "$plist" CFBundleShortVersionString "$app_version"
set_plist "$plist" CFBundleVersion "$app_version"
mv "$bundle/MacOS/Electron" "$bundle/MacOS/AutoLoop"

for helper in "$bundle/Frameworks/"*.app; do
  helper_plist="$helper/Contents/Info.plist"
  helper_id="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleIdentifier' "$helper_plist")"
  set_plist "$helper_plist" CFBundleIdentifier "local.autoloop.workbench${helper_id#com.github.Electron}"
done

mkdir "$stage/AutoLoop.iconset"
for size in 16 32 128 256 512; do
  sips -z "$size" "$size" "$root/packaging/autoloop/icon.png" --out "$stage/AutoLoop.iconset/icon_${size}x${size}.png" >/dev/null
  sips -z "$((size * 2))" "$((size * 2))" "$root/packaging/autoloop/icon.png" --out "$stage/AutoLoop.iconset/icon_${size}x${size}@2x.png" >/dev/null
done
iconutil -c icns "$stage/AutoLoop.iconset" -o "$bundle/Resources/AutoLoop.icns"
mkdir -p "$bundle/Resources/app"/{autoloop,window}
cp "$root/apps/desktop/src/autoloop/"{*.cjs,titlebar.css} "$bundle/Resources/app/autoloop/"
cp "$root/apps/desktop/src/window/macos-titlebar.json" "$bundle/Resources/app/window/"
printf '{"name":"autoloop-workbench","productName":"AutoLoop","version":"%s","main":"autoloop/main.cjs","candidate":"%s"}\n' \
  "$app_version" "$(git -C "$root" rev-parse HEAD)" > "$bundle/Resources/app/package.json"
rm -f "$bundle/Resources/default_app.asar"
codesign --force --deep --sign - "$stage/AutoLoop.app"
codesign --verify --deep "$stage/AutoLoop.app"
if [[ -e "$output/AutoLoop.app" ]]; then
  mv "$output/AutoLoop.app" "$stage/previous.app"
fi
if ! mv "$stage/AutoLoop.app" "$output/AutoLoop.app"; then
  if [[ -e "$stage/previous.app" ]]; then mv "$stage/previous.app" "$output/AutoLoop.app"; fi
  exit 1
fi
printf '%s\n' "$output/AutoLoop.app"
