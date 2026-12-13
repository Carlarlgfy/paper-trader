#!/bin/zsh
# Sets up "Shared Images": Trading Bot/Shared Images on the Mac <-> Desktop/Shared Images on the Brain.
# The Mac folder lives at ~/Shared Images (macOS blocks background helpers from the Desktop folder);
# Trading Bot/Shared Images points to it, so you use it like any folder.
set -e
HERE="${0:A:h}"
SUPPORT="$HOME/Library/Application Support/TheBrainPaperTrader"
AGENT="$HOME/Library/LaunchAgents/com.thebrain.shared-images.plist"
SHARE="$HOME/Shared Images"
SHORTCUT="$HOME/Desktop/Trading Bot/Shared Images"
mkdir -p "$SUPPORT" "$SHARE" "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
cp "$HERE/sync_shared_images.sh" "$SUPPORT/sync_shared_images.sh"; chmod +x "$SUPPORT/sync_shared_images.sh"
[[ -e "$SHORTCUT" ]] || ln -s "$SHARE" "$SHORTCUT"
/usr/bin/ssh brain 'mkdir -p "$HOME/Desktop/Shared Images"'
cat > "$AGENT" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.thebrain.shared-images</string>
  <key>ProgramArguments</key><array><string>/bin/zsh</string><string>$SUPPORT/sync_shared_images.sh</string></array>
  <key>WatchPaths</key><array><string>$SHARE</string></array>
  <key>StartInterval</key><integer>60</integer>
  <key>RunAtLoad</key><true/>
  <key>StandardOutPath</key><string>$HOME/Library/Logs/shared-images.log</string>
  <key>StandardErrorPath</key><string>$HOME/Library/Logs/shared-images.log</string>
</dict></plist>
PLIST
launchctl bootout "gui/$(id -u)/com.thebrain.shared-images" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$AGENT"
echo "Shared Images ready: $SHORTCUT <-> the Brain's Desktop/Shared Images"
