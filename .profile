# ~/.profile: environment shared by sh, bash and zsh.
# shellcheck shell=sh
# POSIX sh only (dash reads this at login). .bashrc and .zshrc source it too,
# so it must be safe to run more than once: each directory is added to PATH at
# most once, and only if it exists.

# Prepend a directory to PATH if it exists and is not already there.
path_prepend() {
    [ -d "$1" ] || return 0
    case ":$PATH:" in
        *":$1:"*) ;;
        *) PATH="$1${PATH:+:$PATH}" ;;
    esac
}
# Append a directory to PATH if it exists and is not already there.
path_append() {
    [ -d "$1" ] || return 0
    case ":$PATH:" in
        *":$1:"*) ;;
        *) PATH="${PATH:+$PATH:}$1" ;;
    esac
}

# Keep the PATH the system gave us (NixOS puts /run/current-system/sw/bin
# etc. there); only fall back to FHS dirs when nothing is set.
[ -n "$PATH" ] || PATH=/usr/local/bin:/usr/bin:/bin

# Toolchains unpacked into ~/.local or /opt (lower priority than the system).
for d in "$HOME"/.local/arm-gnu-toolchain-*/bin "$HOME"/.local/node-v*/bin; do
    path_append "$d"
done
path_append /opt/rocm-6.2.0/lib/llvm/bin

# vcpkg (installed by ~/.bin/setup_vcpkg.yml).
if [ -d "$HOME/.local/vcpkg" ]; then
    export VCPKG_ROOT="$HOME/.local/vcpkg"
    path_prepend "$VCPKG_ROOT"
fi

# User tool bins win over the system: JDK/Go unpacked by hand, go install,
# cargo/rustup, uv/pip.
path_prepend "$HOME/jdk-current/bin"
path_prepend "$HOME/go-current/bin"
path_prepend "$HOME/go/bin"
path_prepend "$HOME/.cargo/bin"
path_prepend "$HOME/.local/bin"
path_prepend "$HOME/bin"

# Dev tools from the .bin/devtools flake, synced by `just ansible`. Highest
# priority, so the pinned LSPs, linters and formatters are the ones found.
path_prepend "$HOME/.local/state/nix/profiles/dotfiles-tools/bin"
export PATH

export EDITOR=vim

# Machine-specific settings (untracked).
# shellcheck source=/dev/null
[ -f "$HOME/.profile.local" ] && . "$HOME/.profile.local"
