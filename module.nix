{
  config,
  lib,
  pkgs,
  ...
}: let
  cfg = config.services.fluxcast;
in {
  options.services.fluxcast = {
    enable = lib.mkEnableOption "FluxCast streamer";
    package = lib.mkPackageOption pkgs "fluxcast" {};
    openFirewall = lib.mkEnableOption "open TCP 7236 for WFD RTSP";
    enableWpaSupplicantPolicy = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = "Install wpa_supplicant D-Bus policy for P2P control.";
    };
  };

  config = lib.mkIf cfg.enable {
    environment.systemPackages = [cfg.package];

    services.dbus.packages = lib.mkIf cfg.enableWpaSupplicantPolicy [cfg.package];

    networking.firewall.allowedTCPPorts = lib.mkIf cfg.openFirewall [7236];
  };
}
