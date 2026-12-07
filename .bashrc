#export PATH=$HOME/bin:$HOME/jdk-current/bin:$HOME/go-current/bin:/usr/bin:/usr/sbin:$HOME/bin/node-current/bin:/bin:/usr/local/bin:$HOME/.local/bin
[ -f /etc/profild.d/bash_completion.sh ] && . /etc/profile.d/bash_completion.sh 
#export PS1="\[\e[32m\][\u@\h:\W]\\$\[\e[m\]"
# Fallback prompt; airprompt replaces it at the end of this file.
export PS1="\[\e[32m\]\u@\h:\W\\$\[\e[m\]"
[ -x /usr/bin/lesspipe.sh ] && eval "$(SHELL=/bin/sh lesspipe.sh)"
export WORKON_HOME=$HOME/.virtualenvs
export PROJECT_HOME=$HOME/src
export VIRTUALENVWRAPPER_SCRIPT=$HOME/.bin/virtualenvwrapper.sh
[ -f $VIRTUALENVWRAPPER_SCRIPT ] && source $VIRTUALENVWRAPPER_SCRIPT
export PCLINT_PATH=$HOME/bin/pclint9/
export GOPATH=$HOME
alias vi=vim
alias rm='rm -i'
alias mv='mv -i'
alias ls='ls --color'


export PATH="/home/j/.local/bin:$PATH"
[ -f "$HOME/.cargo/env" ] && . "$HOME/.cargo/env"
# Vcpkg environment variables
export VCPKG_ROOT="/home/j/.local/vcpkg"
export PATH="$VCPKG_ROOT:$PATH"

# Dotfiles bare repo alias — manage tracked dotfiles with: dotfiles <git-cmd>
alias dotfiles="git --git-dir=$HOME/.dotfiles --work-tree=$HOME"

# Go tool binaries for vim/ALE (gopls, goimports, shfmt); cargo bin added above
export PATH="$HOME/go/bin:$PATH"

# Dev tools (LSPs, linters, formatters) from the .bin/devtools flake,
# synced into this profile by `just ansible`.
export PATH="$HOME/.local/state/nix/profiles/dotfiles-tools/bin:$PATH"

[ -f "$HOME/.local/bin/env" ] && . "$HOME/.local/bin/env"

# airprompt (https://github.com/jvishnefske/airprompt, installed by
# .bin/install.sh into ~/.cargo/bin); keeps the PS1 above when it is missing.
if command -v airprompt >/dev/null; then
    eval "$(airprompt init bash)"
fi
