#!/bin/bash
# Stop the Lana forward-test service. Open demo positions are NOT closed by this;
# close them with: cd ~/.amagent/app && python3 -m amagent --config ~/.amagent/lana-run.json --live kill
launchctl bootout "gui/$(id -u)/com.amagent.lana" 2>/dev/null && echo "stopped com.amagent.lana" || echo "not running"
rm -f "$HOME/Library/LaunchAgents/com.amagent.lana.plist"
