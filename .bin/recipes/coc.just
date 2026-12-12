# coc.nvim support recipes. Imported by ../justfile, so run as `just coc-node`.

# Node for coc.nvim: coc needs global `crypto` (Node 19+), and the system node may be older.
# Prefers a suitable node already on PATH (e.g. from a nix profile — nvm's prebuilt
# binaries don't run on NixOS); otherwise installs the nvm Node version (default 24).
# Records the binary path in coc_node_file so common.vim can point g:coc_node_path at it.
coc_node_version := env_var_or_default("COC_NODE_VERSION", "24")
coc_node_file    := env_var("HOME") + "/.vim/coc-node-path"

coc-node:
    #!/usr/bin/env bash
    set -eu
    suitable() {
        "$1" -e 'const [major] = process.versions.node.split(".");
                 process.exit(major >= 20 && typeof globalThis.crypto === "object" ? 0 : 1)' \
            2>/dev/null
    }
    record() {
        mkdir -p "$(dirname "{{coc_node_file}}")"
        printf '%s\n' "$1" > "{{coc_node_file}}"
        echo "coc.nvim node: $1 (recorded in {{coc_node_file}})"
    }
    bin="$(command -v node || true)"
    if [ -n "$bin" ] && suitable "$bin"; then
        record "$bin"
        exit 0
    fi
    export NVM_DIR="${NVM_DIR:-$HOME/.nvm}"
    if [ ! -s "$NVM_DIR/nvm.sh" ]; then
        echo "Error: no node >= 20 on PATH and nvm not found at $NVM_DIR."
        echo "Install node (nix profile add nixpkgs#nodejs_24) or nvm first."
        exit 1
    fi
    # shellcheck source=/dev/null
    . "$NVM_DIR/nvm.sh"
    nvm install "{{coc_node_version}}" >/dev/null
    bin="$(nvm which "{{coc_node_version}}")"
    if ! suitable "$bin"; then
        echo "Error: $bin is too old or has no global crypto; coc.nvim will not start."
        exit 1
    fi
    record "$bin"
