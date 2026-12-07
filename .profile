# Prepend a directory to PATH if it exists and is not already there.
pathpre() {
    if [ -d "$1" ] && [[ ":$PATH:" != *":$1:"* ]]; then
        PATH="$1${PATH:+":$PATH"}"
    fi
}
# Append a directory to PATH if it exists and is not already there.
pathadd() {
    if [ -d "$1" ] && [[ ":$PATH:" != *":$1:"* ]]; then
        PATH="${PATH:+"$PATH:"}$1"
    fi
}

# Keep the PATH the system gave us (NixOS puts /run/current-system/sw/bin
# etc. there); only fall back to FHS dirs when nothing is set.
[ -n "$PATH" ] || PATH=/usr/local/bin:/usr/bin:/bin

# Dev tools from the .bin/devtools flake, synced by `just ansible`.
pathpre $HOME/.local/state/nix/profiles/dotfiles-tools/bin
pathpre $HOME/.local/bin
pathpre $HOME/go-current/bin
pathpre $HOME/jdk-current/bin
pathpre $HOME/bin
pathpre $HOME/.cargo/bin
#[ -x $HOME/.dotfiles/auto-nfs.sh ] && $HOME/.dotfiles/auto-nfs.sh 2>&1 >/dev/null
[ -f "$HOME/.cargo/env" ] && . "$HOME/.cargo/env"

pathadd $HOME/.local/arm-gnu-toolchain-13.2.Rel1-x86_64-arm-none-eabi/bin
pathadd $HOME/.local/node-v22.17.0-linux-x64/bin
pathadd /opt/rocm-6.2.0/lib/llvm/bin
export PATH

[ -f "$HOME/.local/bin/env" ] && . "$HOME/.local/bin/env"
