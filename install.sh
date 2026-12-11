#!/usr/bin/env bash
# Build /Applications/DocuCloak.app, a shortcut that starts the local server.
# No LaunchAgent: nothing starts at login. The bundle only runs
# ./server.sh start in this folder, which opens the browser on the port
# configured in app.conf.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_NAME="DocuCloak"
APP_DEST="${APP_DEST:-/Applications/${APP_NAME}.app}"
MARKER_FILE="$APP_DEST/Contents/Resources/.docucloak-bundle"
LAUNCHER="$APP_DEST/Contents/MacOS/$APP_NAME"
ICON_FILE="$APP_DEST/Contents/Resources/$APP_NAME.icns"
SVG_FILE="$SCRIPT_DIR/logo.svg"

case "$APP_DEST" in
  "" | "/" | "$HOME")
    echo "Refusing to install over '$APP_DEST'." >&2
    exit 1
    ;;
esac

if [[ -e "$APP_DEST" && ! -f "$MARKER_FILE" ]]; then
  echo "Refusing to replace '$APP_DEST': it is not a DocuCloak bundle installed by this script." >&2
  exit 1
fi

echo "Installing $APP_NAME shortcut to $APP_DEST..."
rm -rf -- "$APP_DEST"
mkdir -p "$APP_DEST/Contents/MacOS" "$APP_DEST/Contents/Resources"

# Icon from logo.svg with the macOS built-in tools. Any failure just leaves
# the bundle with the default icon; it never fails the install.
make_icon() {
  local tmp_dir rendered iconset size double
  tmp_dir="$(mktemp -d)"
  if ! qlmanage -t -s 1024 -o "$tmp_dir" "$SVG_FILE" >/dev/null 2>&1; then
    rm -rf -- "$tmp_dir"
    return 1
  fi
  rendered="$tmp_dir/$(basename "$SVG_FILE").png"
  if [[ ! -f "$rendered" ]]; then
    rm -rf -- "$tmp_dir"
    return 1
  fi
  iconset="$tmp_dir/$APP_NAME.iconset"
  mkdir -p "$iconset"
  for size in 16 32 64 128 256 512; do
    double=$((size * 2))
    if ! sips -z "$size" "$size" "$rendered" --out "$iconset/icon_${size}x${size}.png" >/dev/null 2>&1 \
      || ! sips -z "$double" "$double" "$rendered" --out "$iconset/icon_${size}x${size}@2x.png" >/dev/null 2>&1; then
      rm -rf -- "$tmp_dir"
      return 1
    fi
  done
  if ! iconutil -c icns "$iconset" -o "$ICON_FILE" >/dev/null 2>&1; then
    rm -rf -- "$tmp_dir"
    return 1
  fi
  rm -rf -- "$tmp_dir"
}

if [[ -f "$SVG_FILE" ]] && command -v qlmanage >/dev/null 2>&1 \
  && command -v sips >/dev/null 2>&1 && command -v iconutil >/dev/null 2>&1; then
  if make_icon; then
    echo "  Icon generated from logo.svg."
  else
    echo "  Icon generation failed, using the default icon."
  fi
else
  echo "  Icon tools not available, using the default icon."
fi

cat > "$APP_DEST/Contents/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleExecutable</key>
    <string>$APP_NAME</string>
    <key>CFBundleIdentifier</key>
    <string>com.docucloak.launcher</string>
    <key>CFBundleName</key>
    <string>$APP_NAME</string>
    <key>CFBundleIconFile</key>
    <string>$APP_NAME</string>
    <key>CFBundlePackageType</key>
    <string>APPL</string>
    <key>CFBundleVersion</key>
    <string>1.0</string>
    <key>LSUIElement</key>
    <true/>
</dict>
</plist>
EOF

{
  printf '#!/usr/bin/env bash\n'
  printf "export PATH=\"/opt/homebrew/bin:/usr/local/bin:\$PATH\"\n"
  printf 'REPO_DIR=%q\n' "$SCRIPT_DIR"
  cat <<'LAUNCHER'
if [[ ! -x "$REPO_DIR/server.sh" ]]; then
  message="DocuCloak moved, run install.sh again from its new folder."
  echo "$message" >&2
  if command -v osascript >/dev/null 2>&1; then
    osascript -e "display dialog \"$message\" buttons {\"OK\"} default button \"OK\" with icon stop" >/dev/null 2>&1 || true
  fi
  exit 1
fi
cd "$REPO_DIR" || exit 1
exec ./server.sh start
LAUNCHER
} > "$LAUNCHER"
chmod +x "$LAUNCHER"

printf 'DocuCloak launcher bundle\nrepo: %s\n' "$SCRIPT_DIR" > "$MARKER_FILE"

echo "Installed $APP_DEST."
echo "Open $APP_NAME from /Applications to start it. On first launch, right-click the app and choose Open."
