{
  description = "Nix flake for FluxCast; Miracast/WFD streamer for Linux";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs = {
    self,
    nixpkgs,
  }: let
    systems = ["x86_64-linux"];
    forSystems = fn: nixpkgs.lib.genAttrs systems (system: fn nixpkgs.legacyPackages.${system});
  in {
    formatter = forSystems (pkgs: pkgs.alejandra);
    overlays.default = final: _prev: {
      fluxcast = final.callPackage ./package.nix {};
    };
    packages = forSystems (pkgs: {
      fluxcast = (self.overlays.default pkgs pkgs).fluxcast;
      default = self.packages.${pkgs.stdenv.hostPlatform.system}.fluxcast;
    });
    checks = forSystems (pkgs: self.packages.${pkgs.stdenv.hostPlatform.system}.fluxcast.passthru.tests);
    nixosModules.default = {pkgs, ...}: {
      imports = [./module.nix];
      config.services.fluxcast.package = nixpkgs.lib.mkDefault self.packages.${pkgs.stdenv.hostPlatform.system}.default;
    };
  };
}
