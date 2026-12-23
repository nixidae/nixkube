{
  nixkube.nixosHost.enable = true;

  kubernetes.objects.none.NixOSRollout.workers.spec = {
    nodeSelector.matchLabels."node-role.kubernetes.io/worker" = "";
    source = {
      url = "https://github.com/example/infrastructure.git";
      rev = "0123456789abcdef0123456789abcdef01234567";
      attribute = "deployment.toplevels.worker";
    };
    maxUnavailable = 1;
  };
}
