{
  description = "toybox: an assortment of scripts and one-off tools";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-26.05";
  };

  outputs =
    { nixpkgs, ... }:
    let
      systems = [
        "x86_64-linux"
        "aarch64-linux"
        "x86_64-darwin"
        "aarch64-darwin"
      ];
      forAllSystems = nixpkgs.lib.genAttrs systems;
    in
    {
      packages = forAllSystems (
        system:
        let
          pkgs = nixpkgs.legacyPackages.${system};

          # mirrors `#! nix-shell -i <interp> -p <pkgs…>`
          mkScript =
            {
              name,
              interpreter,
              runtimeInputs ? [ ],
              file,
            }:
            pkgs.writeShellApplication {
              inherit name runtimeInputs;
              text = ''exec ${interpreter} ${file} "$@"'';
            };

          scripts = {
            epub2cbz = mkScript {
              name = "epub2cbz";
              interpreter = "${pkgs.python3}/bin/python3";
              runtimeInputs = [ pkgs.efficient-compression-tool ];
              file = ./scripts/epub2cbz.py;
            };
          };
        in
        scripts
        // {
          # everything at once
          default = pkgs.buildEnv {
            name = "toybox";
            paths = builtins.attrValues scripts;
          };
        }
      );
    };
}
