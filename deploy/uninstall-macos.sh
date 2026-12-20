#!/bin/bash
# Stop and remove the LaunchAgent: ./deploy/uninstall-macos.sh [--live]
set -euo pipefail
MODE="paper"; [[ "${1:-}" == "--live" ]] && MODE="live"
LABEL="com.amagent.${MODE}"
launchctl bootout "gui/$(id -u)/${LABEL}" 2>/dev/null || true
rm -f "$HOME/Library/LaunchAgents/${LABEL}.plist"
echo "removed ${LABEL}"
