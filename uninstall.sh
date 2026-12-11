#!/usr/bin/env bash
# Remove the /Applications shortcut built by install.sh. Only removes the
# bundle when the marker file install.sh wrote is inside it.
set -euo pipefail

APP_NAME="DocuCloak"
APP_DEST="${APP_DEST:-/Applications/${APP_NAME}.app}"
MARKER_FILE="$APP_DEST/Contents/Resources/.docucloak-bundle"

case "$APP_DEST" in
  "" | "/" | "$HOME")
    echo "Refusing to remove '$APP_DEST'." >&2
    exit 1
    ;;
esac

if [[ ! -e "$APP_DEST" ]]; then
  echo "$APP_DEST is not installed."
  exit 0
fi

if [[ ! -f "$MARKER_FILE" ]]; then
  echo "Refusing to remove '$APP_DEST': no DocuCloak bundle marker inside it." >&2
  exit 1
fi

rm -rf -- "$APP_DEST"
echo "Removed $APP_DEST."
