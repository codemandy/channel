#!/bin/zsh
# Builds "CHANNEL.app" with the Command Line Tools (no Xcode needed).
#
#   ./mac/build.sh            build into build.noindex/
#   ./mac/build.sh --install  build and copy to ~/Applications
#   ./mac/update.sh           pull, rebuild, install and reopen
set -euo pipefail

ROOT=${0:A:h:h}
# .noindex keeps Spotlight (and the Apps launcher) from listing the build copy.
BUILD="$ROOT/build.noindex"
APP="$BUILD/CHANNEL.app"

rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"

swiftc -O -swift-version 5 -target "$(uname -m)-apple-macos13.0" \
  -o "$APP/Contents/MacOS/Channel" "$ROOT/mac/Channel.swift" "$ROOT/mac/MenuBar.swift"

cp "$ROOT/server.py" "$ROOT/museums.py" "$ROOT/style.css" "$ROOT/arena_archive.py" "$ROOT/publish.py" "$ROOT/r2.py" "$APP/Contents/Resources/"

"$APP/Contents/MacOS/Channel" --make-icon "$BUILD/AppIcon.iconset"
iconutil -c icns -o "$APP/Contents/Resources/AppIcon.icns" "$BUILD/AppIcon.iconset"
rm -rf "$BUILD/AppIcon.iconset"

cat > "$APP/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key><string>CHANNEL</string>
  <key>CFBundleDisplayName</key><string>CHANNEL</string>
  <!-- Kept from the app's first name: the settings (iCloud mode, archive folder) live under it. -->
  <key>CFBundleIdentifier</key><string>studio.oxoy.arena-archive</string>
  <key>CFBundleExecutable</key><string>Channel</string>
  <key>CFBundleIconFile</key><string>AppIcon</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>1.0</string>
  <key>CFBundleVersion</key><string>$(git -C "$ROOT" rev-list --count HEAD 2>/dev/null || echo 1)</string>
  <!-- Read by the app to compare versions between Macs and to run mac/update.sh. -->
  <key>CHANNELCommit</key><string>$(git -C "$ROOT" rev-parse --short HEAD 2>/dev/null || echo unknown)</string>
  <key>CHANNELSourcePath</key><string>$ROOT</string>
  <key>LSMinimumSystemVersion</key><string>13.0</string>
  <key>LSApplicationCategoryType</key><string>public.app-category.productivity</string>
  <key>NSHighResolutionCapable</key><true/>
  <key>NSAppTransportSecurity</key><dict><key>NSAllowsLocalNetworking</key><true/></dict>
  <!-- Any file can be opened with the app, which puts it in Finder's Open With menu. -->
  <key>CFBundleDocumentTypes</key>
  <array>
    <dict>
      <key>CFBundleTypeName</key><string>Anything</string>
      <key>CFBundleTypeRole</key><string>Viewer</string>
      <key>LSHandlerRank</key><string>Alternate</string>
      <key>LSItemContentTypes</key><array><string>public.item</string></array>
    </dict>
  </array>
</dict>
</plist>
PLIST

# Ad-hoc signature: free, and enough for an app you build yourself.
codesign --force --sign - "$APP"

echo "Built $APP"

if [[ "${1:-}" == "--install" ]]; then
  mkdir -p "$HOME/Applications"
  rm -rf "$HOME/Applications/CHANNEL.app"
  cp -R "$APP" "$HOME/Applications/"
  echo "Installed to ~/Applications/CHANNEL.app"
fi
