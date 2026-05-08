#!/usr/bin/env bash
set -euo pipefail

LABEL="com.airon.tts-server"
UID="$(id -u)"

launchctl kickstart -k "gui/$UID/$LABEL"
echo "Restart requested for $LABEL"
