# Plain zsh setup (oh-my-zsh was removed; the prompt comes from airprompt,
# see the end of this file).

# ---------- History ----------
HISTFILE="$HOME/.zsh_history"
HISTSIZE=50000
SAVEHIST=10000
setopt extended_history       # record timestamp and duration
setopt hist_expire_dups_first # drop duplicates first when trimming
setopt hist_ignore_dups       # no consecutive duplicates
setopt hist_ignore_space      # commands starting with a space are not saved
setopt hist_verify            # show !-expansions before running them
setopt share_history          # share history between sessions

# ---------- Directories ----------
setopt auto_cd auto_pushd pushd_ignore_dups pushdminus
alias -- -='cd -'
alias ...='../..'
alias ....='../../..'

# ---------- Completion ----------
autoload -Uz compinit && compinit
zmodload -i zsh/complist
setopt complete_in_word always_to_end
unsetopt menu_complete flowcontrol
setopt auto_menu
zstyle ':completion:*' menu select
zstyle ':completion:*' matcher-list 'm:{[:lower:][:upper:]}={[:upper:][:lower:]}' 'r:|=*' 'l:|=* r:|=*'
zstyle ':completion:*' list-colors ''
zstyle ':completion:*' use-cache yes
zstyle ':completion:*' cache-path "${XDG_CACHE_HOME:-$HOME/.cache}/zsh"

# ---------- Key bindings ----------
bindkey -e                                  # emacs mode, as oh-my-zsh set it
autoload -Uz up-line-or-beginning-search down-line-or-beginning-search
zle -N up-line-or-beginning-search
zle -N down-line-or-beginning-search
bindkey '^[[A' up-line-or-beginning-search  # Up: prefix history search
bindkey '^[[B' down-line-or-beginning-search
bindkey '^[OA' up-line-or-beginning-search
bindkey '^[OB' down-line-or-beginning-search
bindkey '^[[H' beginning-of-line            # Home
bindkey '^[[F' end-of-line                  # End
bindkey '^[[3~' delete-char                 # Delete
bindkey '^[[1;5C' forward-word              # Ctrl-Right
bindkey '^[[1;5D' backward-word             # Ctrl-Left
autoload -Uz edit-command-line
zle -N edit-command-line
bindkey '^X^E' edit-command-line

# ---------- Misc ----------
setopt interactive_comments
autoload -Uz colors && colors
alias ls='ls --color=tty'
alias l='ls -lah'
alias ll='ls -lh'
alias la='ls -lAh'
alias grep='grep --color=auto'

# A few git aliases from the oh-my-zsh git plugin.
alias g='git'
alias ga='git add'
alias gst='git status'
alias gd='git diff'
alias gco='git checkout'
alias gc='git commit --verbose'
alias gp='git push'
alias gl='git pull'
alias glog='git log --oneline --decorate --graph'

# colored-man-pages: color bold/underline in man pages via less.
man() {
    LESS_TERMCAP_mb=$'\e[1;31m' LESS_TERMCAP_md=$'\e[1;31m' \
    LESS_TERMCAP_me=$'\e[0m'    LESS_TERMCAP_se=$'\e[0m' \
    LESS_TERMCAP_so=$'\e[1;44;33m' LESS_TERMCAP_ue=$'\e[0m' \
    LESS_TERMCAP_us=$'\e[1;32m' GROFF_NO_SGR=1 command man "$@"
}

# command-not-found: suggest the package that provides a missing command.
if [ -r /etc/zsh_command_not_found ]; then
    . /etc/zsh_command_not_found                          # Debian/Ubuntu
elif [ -r /usr/libexec/pk-command-not-found ] && [ -r /etc/profile.d/PackageKit.sh ]; then
    command_not_found_handler() {                         # Fedora/RHEL
        /usr/libexec/pk-command-not-found "$@"
    }
fi

# ssh-agent: reuse one agent across shells, only when there is a private key.
if [ -z "$SSH_AUTH_SOCK" ] && [ -n "$(find "$HOME/.ssh" -maxdepth 1 -name 'id_*' ! -name '*.pub' 2>/dev/null | head -1)" ]; then
    _ssh_env="$HOME/.ssh/agent-env-$HOST"
    [ -r "$_ssh_env" ] && . "$_ssh_env" >/dev/null
    if [ -z "$SSH_AGENT_PID" ] || ! kill -0 "$SSH_AGENT_PID" 2>/dev/null; then
        (umask 077; ssh-agent -s | sed '/^echo/d' >| "$_ssh_env")
        . "$_ssh_env" >/dev/null
    fi
    unset _ssh_env
fi

export MANPATH="/usr/local/man:$MANPATH"

# You may need to manually set your language environment
# export LANG=en_US.UTF-8

# Preferred editor for local and remote sessions
# if [[ -n $SSH_CONNECTION ]]; then
#   export EDITOR='vim'
# else
#   export EDITOR='mvim'
# fi

# Compilation flags
# export ARCHFLAGS="-arch x86_64"
 
# Personal aliases go here. For a full list of active aliases, run `alias`.


#source $HOME/.profile
#export PATH=$PATH:$HOME/.local/ollama/bin
#export PATH=$HOME/build-scripts:$HOME/.local/bin:~/.local/venv/bin:$HOME/.local/build/depot_tools:$PATH

if [ -e /home/cnh/.nix-profile/etc/profile.d/nix.sh ]; then . /home/cnh/.nix-profile/etc/profile.d/nix.sh; fi # added by Nix installer
# alias code=flatpak run com.visualstudio.code
#alias docker-compose="docker compose"
#$. "$HOME/.cargo/env"
#export PATH=$PATH:$HOME/.local/arm-gnu-toolchain-13.2.Rel1-x86_64-arm-none-eabi/bin/
export PATH=$PATH:$HOME/.local/arm-gnu-toolchain-14.2.rel1-x86_64-arm-none-eabi/bin/
export PATH=$PATH:$HOME/.local/node-v22.17.0-linux-x64/bin

# Vcpkg environment variables
export VCPKG_ROOT="/home/j/.local/vcpkg"
export PATH="$VCPKG_ROOT:$PATH"

# Dotfiles bare repo alias — manage tracked dotfiles with: dotfiles <git-cmd>
alias dotfiles="git --git-dir=$HOME/.dotfiles --work-tree=$HOME"

# Tool binaries for vim/ALE fixers, linters and language servers
[ -f "$HOME/.cargo/env" ] && . "$HOME/.cargo/env"   # rustfmt, rust-analyzer, stylua
export PATH="$HOME/go/bin:$PATH"                     # gopls, goimports, shfmt

# Dev tools (LSPs, linters, formatters) from the .bin/devtools flake,
# synced into this profile by `just ansible`.
export PATH="$HOME/.local/state/nix/profiles/dotfiles-tools/bin:$PATH"

[ -f "$HOME/.local/bin/env" ] && . "$HOME/.local/bin/env"   # ~/.local/bin: prettier, black, pyright, ...

# ---------- Prompt ----------
# airprompt (https://github.com/jvishnefske/airprompt, installed by
# .bin/install.sh into ~/.cargo/bin); plain prompt when it is missing.
if command -v airprompt >/dev/null; then
    eval "$(airprompt init zsh)"
else
    PROMPT='%F{green}%n@%m%f:%F{blue}%~%f%# '
fi
