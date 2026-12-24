# SPDX-License-Identifier: Apache-2.0

# What the `central-ha` deployment names on the node: the pair's PostgreSQL
# database and their shared bucket directory. Both pods run on this one node.
{ lib, ... }:
{
  services.postgresql = {
    enable = true;
    enableTCPIP = true;
    ensureDatabases = [ "pynixd" ];
    ensureUsers = [
      {
        name = "pynixd";
        ensureDBOwnership = true;
      }
    ];
    # The guest's own LAN and the pods' network; nothing else reaches the guest.
    authentication = lib.mkOverride 10 ''
      local all all trust
      host all all 0.0.0.0/0 trust
    '';
  };
  networking.firewall.allowedTCPPorts = [ 5432 ];
  systemd.tmpfiles.rules = [ "d /var/lib/pynixd-bucket 0755 root root -" ];
}
