#!/bin/bash

set -e

# Always run from the directory this script lives in so relative paths
# (pdf_to_markdown.py, requirements.txt, frontend/, etc.) resolve correctly
# regardless of where the script is invoked from.
cd "$(dirname "$0")"

APP_NAME="Doc-2-Markdown"
VERSION=$(python3 -c "import re; m=re.search(r'__version__\s*=\s*\"([^\"]+)\"', open('pdf_to_markdown.py').read()); print(m.group(1) if m else 'dev')")
DMG_NAME="${APP_NAME}-${VERSION}-macOS.dmg"
STAGING_DIR="$(mktemp -d "$PWD/.build_staging.XXXXXXXX")"
trap 'rm -rf "$STAGING_DIR"' EXIT

runtime=(start_mac.sh app.py pdf_to_markdown.py rag_module.py requirements.txt
         frontend/index.html frontend/app.js frontend/index.css)
for file in "${runtime[@]}"; do
    if [[ ! -f "$file" || -L "$file" || -L frontend ]]; then
        echo "Invalid runtime file $file" >&2
        exit 1
    fi
done

echo "🍎 Building AppleScript Wrapper App..."
cat << 'EOF' > "$STAGING_DIR/launcher.applescript"
set app_path to POSIX path of (path to me)
set script_path to app_path & "Contents/Resources/app/start_mac.sh"
tell application "Terminal"
    do script quoted form of script_path
    activate
end tell
EOF

osacompile -o "$STAGING_DIR/${APP_NAME}.app" "$STAGING_DIR/launcher.applescript"

echo "📦 Bundling application files..."
APP_RESOURCES_DIR="$STAGING_DIR/${APP_NAME}.app/Contents/Resources/app"
mkdir -p "$APP_RESOURCES_DIR/frontend"
for file in "${runtime[@]}"; do
    cp "$file" "$APP_RESOURCES_DIR/$file"
done
chmod +x "$APP_RESOURCES_DIR/start_mac.sh"

echo "Creating installer..."
hdiutil create -volname "$APP_NAME" -srcfolder "$STAGING_DIR/${APP_NAME}.app" -format UDZO "$STAGING_DIR/$DMG_NAME"
hdiutil verify "$STAGING_DIR/$DMG_NAME"
mv -f "$STAGING_DIR/$DMG_NAME" "$DMG_NAME"
echo "Installer created at $(pwd)/$DMG_NAME"
