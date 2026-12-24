# SPDX-License-Identifier: Apache-2.0

{
  config,
  lib,
  ...
}:
let
  cfg = config.nixkube;
in
{
  config = lib.mkIf cfg.enable {
    kubernetes.resources.none = {
      # The node DaemonSet's account. It holds this role and nothing in the
      # namespace: the node pod builds for tenants.
      ClusterRole.nixkube-node = {
        metadata.labels = cfg.labels;
        rules = [
          {
            apiGroups = [ "" ];
            resources = [ "pods" ];
            verbs = [
              "get"
              "list"
            ];
          }
          # NixKubeBundle (RFC-009 Proposal 6): NRI reads a pod's resource.
          {
            apiGroups = [ "nixkube.nixidae.org" ];
            resources = [ "nixkubebundles" ];
            verbs = [ "get" ];
          }
          # The kubelet's own `/configz`, for the CRI socket. Not
          # `nodes/proxy`: the kubelet takes that for a command in any pod.
          {
            apiGroups = [ "" ];
            resources = [ "nodes/configz" ];
            verbs = [ "get" ];
          }
          # The host check, the userns probe and NRI label their own node.
          # `ValidatingAdmissionPolicy.nixkube-node` refuses any other.
          {
            apiGroups = [ "" ];
            resources = [ "nodes" ];
            verbs = [
              "get"
              "list"
              "patch"
            ];
          }
          # Report events using events.k8s.io/v1 API across all namespaces
          {
            apiGroups = [ "events.k8s.io" ];
            resources = [ "events" ];
            verbs = [
              "get"
              "list"
              "create"
              "patch"
            ];
          }
        ];
      };
      ClusterRoleBinding.nixkube-node = {
        metadata.labels = cfg.labels;
        subjects = lib.mkNamedList {
          nixkube-node = {
            kind = "ServiceAccount";
            inherit (cfg) namespace;
          };
        };
        roleRef = {
          kind = "ClusterRole";
          name = "nixkube-node";
          apiGroup = "rbac.authorization.k8s.io";
        };
      };

      # RBAC cannot say "its own node". The token says which node its pod is on.
      ValidatingAdmissionPolicy.nixkube-node = {
        metadata.labels = cfg.labels;
        spec = {
          failurePolicy = "Fail";
          matchConstraints.resourceRules = [
            {
              apiGroups = [ "" ];
              apiVersions = [ "v1" ];
              operations = [ "UPDATE" ];
              resources = [ "nodes" ];
            }
          ];
          matchConditions = [
            {
              name = "from-the-node-daemonset";
              expression = "request.userInfo.username == 'system:serviceaccount:${cfg.namespace}:nixkube-node'";
            }
          ];
          validations = [
            {
              expression = "request.name in request.userInfo.extra[?'authentication.kubernetes.io/node-name'].orValue([])";
              message = "a nixkube node pod changes its own node alone";
            }
          ];
        };
      };
      ValidatingAdmissionPolicyBinding.nixkube-node = {
        metadata.labels = cfg.labels;
        spec = {
          policyName = "nixkube-node";
          validationActions = [ "Deny" ];
        };
      };

      # The controllers beside pynixd.
      ClusterRole.nixkube = {
        metadata.labels = cfg.labels;
        rules = [
          # Builder manager discovers cluster node architectures, and writes
          # the probe result back as a label and an annotation.
          {
            apiGroups = [ "" ];
            resources = [ "nodes" ];
            verbs = [
              "get"
              "list"
              "watch"
              "patch"
            ];
          }
          # Which nodes have the nixkube CSI driver registered. kubelet writes
          # this on plugin registration, so it is the fact a builder's volume
          # depends on rather than a proxy for it. Read-only: nothing here
          # ever writes a CSINode.
          {
            apiGroups = [ "storage.k8s.io" ];
            resources = [ "csinodes" ];
            verbs = [
              "get"
              "list"
              "watch"
            ];
          }
          # Report events using events.k8s.io/v1 API across all namespaces
          {
            apiGroups = [ "events.k8s.io" ];
            resources = [ "events" ];
            verbs = [
              "get"
              "list"
              "create"
              "patch"
            ];
          }
        ];
      };
      ClusterRoleBinding.nixkube = {
        metadata.labels = cfg.labels;
        subjects = lib.mkNamedList {
          nixkube = {
            kind = "ServiceAccount";
            inherit (cfg) namespace;
          };
        };
        roleRef = {
          kind = "ClusterRole";
          name = "nixkube";
          apiGroup = "rbac.authorization.k8s.io";
        };
      };
    };
    kubernetes.resources.${cfg.namespace} = {
      # The init Job, which makes the Secrets, and pynixd with its controllers.
      ServiceAccount.nixkube = {
        metadata.labels = cfg.labels;
      };
      ServiceAccount.nixkube-node = {
        metadata.labels = cfg.labels;
      };

      Role.nixkube = {
        metadata.labels = cfg.labels;
        rules = [
          # Builder manager watches builder pods
          {
            apiGroups = [ "" ];
            resources = [ "pods" ];
            verbs = [
              "get"
              "list"
              "watch"
              "delete"
            ];
          }
          # ssh secret, CRUD
          {
            apiGroups = [ "" ];
            resources = [
              "secrets"
              "configmaps"
            ];
            verbs = [
              "get"
              "list"
              "create"
              "patch"
              "delete"
            ];
          }
          # Builder manager creates and deletes Jobs for ephemeral builders
          {
            apiGroups = [ "batch" ];
            resources = [ "jobs" ];
            verbs = [
              "get"
              "list"
              "watch"
              "create"
              "delete"
            ];
          }
          # Builder manager reads PodTemplate for builder pod spec
          {
            apiGroups = [ "" ];
            resources = [ "podtemplates" ];
            verbs = [
              "get"
              "list"
            ];
          }
        ];
      };

      # Binds the Role to the ServiceAccount.
      RoleBinding.nixkube = {
        metadata.labels = cfg.labels;
        subjects = lib.mkNamedList {
          nixkube.kind = "ServiceAccount";
        };
        roleRef = {
          kind = "Role";
          name = "nixkube";
          apiGroup = "rbac.authorization.k8s.io";
        };
      };
    };
  };
}
