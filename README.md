# dotfiles

Shell (bash/zsh), Vim/Neovim, git and dev-tool setup, managed as a **bare git
repo** whose work tree is `$HOME`. No symlink farm, no copying.

## Install

```bash
curl -fsSL https://raw.githubusercontent.com/jvishnefske/dotfiles/main/.bin/install.sh | bash
```

This:

1. clones the repo bare into `~/.dotfiles` and checks it out into `$HOME`
   (files it would overwrite are moved to `~/.dotfiles-backup/`);
2. adds the `dotfiles` alias to `.bashrc` and `.zshrc` if it is missing;
3. offers to install [uv](https://docs.astral.sh/uv/) (needed to run ansible);
4. runs `~/.bin/install.yml`, which needs no sudo: it syncs the pinned dev
   tools from `~/.bin/devtools` (a nix flake) into the `dotfiles-tools` nix
   profile and sets up Vim/Neovim plugins;
5. builds [airprompt](https://github.com/jvishnefske/airprompt) when the repo is
   reachable (via `gh` or HTTPS), and hooks it into both shells.

`~/.bin/justfile` runs the same steps one at a time (`just --list`).

System packages (git, vim, neovim, gcc, go, node, clang tools, gh) need root
and are a separate step. On NixOS they belong in `configuration.nix` instead.

```bash
~/.bin/install-system.sh
```

Both are idempotent; re-run them any time.

## Daily use

```bash
dotfiles status
dotfiles add ~/.vimrc
dotfiles commit -m "vim: ..."
dotfiles push
```

`dotfiles` is an alias for `git --git-dir=$HOME/.dotfiles --work-tree=$HOME`,
defined in `.bashrc` and `.zshrc`. Untracked files are hidden from `status`.

## Layout

```
.profile        environment: PATH, EDITOR, VCPKG_ROOT (POSIX sh, sourced by both shells)
.bashrc         interactive bash: aliases, airprompt
.zshrc          interactive zsh: history, completion, key bindings, airprompt
.gitconfig      identity, gh credential helper
.vimrc, vim/    Vim config (also used by Neovim through nvim/init.lua)
.bin/           install.sh, justfile, install.yml (user), system.yml (root),
                setup_vcpkg.yml, devtools/ (pinned tool flake)
.config/system/ machine-specific systemd units, fstab and synergy snippets (not installed)
```

vcpkg is opt-in; `.profile` puts it on PATH once it exists:

```bash
uvx --from ansible-core ansible-playbook ~/.bin/setup_vcpkg.yml
```

## Machine-specific settings

Put untracked overrides in `~/.profile.local`, `~/.bashrc.local` or
`~/.zshrc.local`; each is sourced last if present. Per-directory git identity:

```gitconfig
[includeIf "gitdir:~/work/"]
    path = ~/.gitconfig.work
```

## Troubleshooting

- **Dev tools missing:** install nix (https://nixos.org/download), then re-run
  `just ansible` in `~/.bin`.
- **Plain prompt instead of airprompt:** the airprompt repo is private; run
  `gh auth login`, then `just airprompt airprompt-init`.
- **IDEs don't see the repo:** expected for bare repos; use the `dotfiles` alias.
