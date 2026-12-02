#!/usr/bin/env bash
set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "=== System packages installer (requires sudo) ==="

if [ -e /etc/NIXOS ]; then
    echo "NixOS detected: system packages belong in configuration.nix"
    echo "(environment.systemPackages), not apt/dnf. Nothing to do here."
    exit 0
fi

uvx --from ansible-core ansible-playbook "$SCRIPT_DIR/system.yml" --ask-become-pass
uvx --from ansible-core ansible-playbook "$SCRIPT_DIR/install-system.yml" --ask-become-pass -e "install_github_cli=true"

echo ""
echo "System packages installation complete!"
