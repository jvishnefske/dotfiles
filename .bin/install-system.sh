#!/usr/bin/env bash
set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "=== System packages installer (requires sudo) ==="

if [[ -e /etc/NIXOS ]]; then
    echo "NixOS detected: system packages belong in configuration.nix"
    echo "(environment.systemPackages), not apt/dnf. Nothing to do here."
    exit 0
fi

uvx --from ansible-core ansible-playbook "$SCRIPT_DIR/system.yml" --ask-become-pass "$@"

echo ""
echo "System packages installation complete!"
