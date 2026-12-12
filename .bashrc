# ~/.bashrc: interactive bash. The environment (PATH etc.) lives in ~/.profile.
# shellcheck shell=bash
# shellcheck source=/dev/null
[ -f "$HOME/.profile" ] && . "$HOME/.profile"

# shellcheck source=/dev/null
[ -f /etc/profile.d/bash_completion.sh ] && . /etc/profile.d/bash_completion.sh
[ -x /usr/bin/lesspipe.sh ] && eval "$(SHELL=/bin/sh lesspipe.sh)"

# Fallback prompt; airprompt replaces it at the end of this file.
PS1='\[\e[32m\]\u@\h:\W\$\[\e[m\] '

alias vi=vim
alias rm='rm -i'
alias mv='mv -i'
if ls --color=auto / >/dev/null 2>&1; then
    alias ls='ls --color=auto' # GNU ls
else
    alias ls='ls -G' # BSD/macOS ls
fi

# Dotfiles bare repo alias: manage tracked dotfiles with: dotfiles <git-cmd>
alias dotfiles='git --git-dir=$HOME/.dotfiles --work-tree=$HOME'

# airprompt (https://github.com/jvishnefske/airprompt, installed by
# .bin/install.sh into ~/.cargo/bin); keeps the PS1 above when it is missing.
if command -v airprompt >/dev/null; then
    eval "$(airprompt init bash)"
fi

# Machine-specific settings (untracked).
# shellcheck source=/dev/null
[ -f "$HOME/.bashrc.local" ] && . "$HOME/.bashrc.local"
