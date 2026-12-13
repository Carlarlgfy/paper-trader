#!/bin/zsh
# Stops syncing. Files stay in ~/Shared Images on the Mac and in Desktop/Shared Images on the Brain.
launchctl bootout "gui/$(id -u)/com.thebrain.shared-images" 2>/dev/null || true
rm -f "$HOME/Library/LaunchAgents/com.thebrain.shared-images.plist"
rm -f "$HOME/Library/Application Support/TheBrainPaperTrader/sync_shared_images.sh"
echo "Shared Images sync removed; your files were kept on both machines."
