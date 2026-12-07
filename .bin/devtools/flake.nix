{
  # Every editor/dev tool the dotfiles need, from one pinned nixpkgs instead
  # of npm -g / cargo install / go install / curl | sh. Two outputs:
  #   packages.default — a buildEnv; install.yml syncs it into the
  #     ~/.local/state/nix/profiles/dotfiles-tools profile so vim/ALE always
  #     find the tools on PATH.
  #   devShells.default — the same tool set as an ephemeral shell:
  #     nix develop ~/.bin/devtools
  # Update: bump flake.lock (nix flake update), re-run `just ansible`.
  description = "Dev tools for the dotfiles: LSPs, linters, formatters";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs = { self, nixpkgs }:
    let
      systems = [ "x86_64-linux" "aarch64-linux" "x86_64-darwin" "aarch64-darwin" ];
      forAll = f: nixpkgs.lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});
      toolsFor = pkgs: with pkgs; [
        # core toolchains
        just
        uv
        gh
        rustup # toolchain + rustfmt/clippy/rust-analyzer components (install.yml)
        go
        nodejs # coc.nvim needs node >= 19

        # shell
        shellcheck
        shfmt
        bash-language-server

        # python
        ruff
        pyright
        black
        isort
        python3Packages.flake8
        yamllint

        # js / ts / web / config formats
        prettier
        eslint
        typescript
        typescript-language-server
        yaml-language-server
        vscode-langservers-extracted
        jq # ALE json linter (jsonlint is gone from nixpkgs)
        markdownlint-cli

        # go
        gopls
        gotools # goimports
        golangci-lint

        # c / c++
        clang-tools # clang-format, clangd

        # lua / vimscript
        stylua
        vim-vint
      ];
    in
    {
      packages = forAll (pkgs: {
        default = pkgs.buildEnv {
          name = "dotfiles-tools";
          paths = toolsFor pkgs;
        };
      });
      devShells = forAll (pkgs: {
        default = pkgs.mkShell { packages = toolsFor pkgs; };
      });
    };
}
