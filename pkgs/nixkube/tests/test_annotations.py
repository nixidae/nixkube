# SPDX-License-Identifier: Apache-2.0

import json
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from nri import nri_pb2
from src.nri.annotations import (
    ResultRefused,
    StoreMountRefused,
    _parse_store_mounts_for_name,
    container_result,
    extract_container_store_paths,
    parse_nix_exclude,
    parse_nix_rw,
    parse_pod_exclude,
    parse_store_mounts,
    pod_store_result,
    resolves_in_container,
)
from src.store import RESULT_ANNOTATION


def _make_req(
    container_name: str,
    annotations: dict[str, str],
    env: list[str] | None = None,
    args: list[str] | None = None,
) -> nri_pb2.CreateContainerRequest:
    """Build a minimal CreateContainerRequest-like object for testing."""
    return cast(
        nri_pb2.CreateContainerRequest,
        SimpleNamespace(
            pod=SimpleNamespace(annotations=annotations),
            container=SimpleNamespace(
                name=container_name,
                env=env or [],
                args=args or [],
            ),
        ),
    )


# A valid store-path prefix for test sources: /nix/store/<32 chars>-. A store mount
# source must be a store path now, so the fake short paths of the past no longer parse
# (nixidae/security#31).
H = "/nix/store/00000000000000000000000000000000-"


class TestParseStoreMountsForName:
    """Test _parse_store_mounts_for_name annotation parsing."""

    def test_basic_store_path_mount(self) -> None:
        """Parse a basic store path mount."""
        annotations = {"nixkube/pod": f"/etc/ssl={H}cacert-1.0/etc/ssl"}
        result = _parse_store_mounts_for_name(annotations, "pod", "x86_64-linux")
        assert result == {Path("/etc/ssl"): Path(f"{H}cacert-1.0/etc/ssl")}

    def test_multiple_suffixes(self) -> None:
        """Parse multiple mounts with different suffixes."""
        annotations = {
            "nixkube/pod-ssl": f"/etc/ssl/certs={H}cacert-1.0/etc/ssl/certs",
            "nixkube/pod-passwd": f"/etc/passwd={H}fakeNss/etc/passwd",
        }
        result = _parse_store_mounts_for_name(annotations, "pod", "x86_64-linux")
        assert len(result) == 2
        assert Path("/etc/ssl/certs") in result
        assert Path("/etc/passwd") in result

    def test_system_specific_mount(self) -> None:
        """Parse system-specific annotations."""
        annotations = {
            "nixkube/pod@x86_64-linux": f"/etc/myapp={H}x86-hash",
            "nixkube/pod@aarch64-linux": f"/etc/myapp={H}aarch64-hash",
        }
        # Should match x86_64-linux
        result_x86 = _parse_store_mounts_for_name(annotations, "pod", "x86_64-linux")
        assert result_x86 == {Path("/etc/myapp"): Path(f"{H}x86-hash")}

        # Should match aarch64-linux
        result_arm = _parse_store_mounts_for_name(annotations, "pod", "aarch64-linux")
        assert result_arm == {Path("/etc/myapp"): Path(f"{H}aarch64-hash")}

    def test_system_mismatch_filtered(self) -> None:
        """System-specific annotations are filtered out if system doesn't match."""
        annotations = {
            "nixkube/pod@aarch64-linux": f"/etc/myapp={H}aarch64-hash",
        }
        result = _parse_store_mounts_for_name(annotations, "pod", "x86_64-linux")
        assert result == {}

    def test_all_systems_backward_compat(self) -> None:
        """Annotations without @system apply to all systems."""
        annotations = {"nixkube/pod": f"/etc/ssl={H}cacert/etc/ssl"}
        result_x86 = _parse_store_mounts_for_name(annotations, "pod", "x86_64-linux")
        result_arm = _parse_store_mounts_for_name(annotations, "pod", "aarch64-linux")

        assert result_x86 == {Path("/etc/ssl"): Path(f"{H}cacert/etc/ssl")}
        assert result_arm == {Path("/etc/ssl"): Path(f"{H}cacert/etc/ssl")}

    def test_system_specific_with_index(self) -> None:
        """Parse system-specific annotations with index suffix (system before index)."""
        annotations = {
            "nixkube/pod@x86_64-linux-1": f"/etc/ssl={H}x86-cacert",
            "nixkube/pod@aarch64-linux-1": f"/etc/ssl={H}arm-cacert",
        }
        result_x86 = _parse_store_mounts_for_name(annotations, "pod", "x86_64-linux")
        assert result_x86 == {Path("/etc/ssl"): Path(f"{H}x86-cacert")}
        result_arm = _parse_store_mounts_for_name(annotations, "pod", "aarch64-linux")
        assert result_arm == {Path("/etc/ssl"): Path(f"{H}arm-cacert")}

    def test_old_format_suffix_before_system_is_unfiltered(self) -> None:
        """Old format (suffix before system: nixkube/pod-1@system) is treated as
        an unqualified annotation (no system filtering) because the @system part
        is absorbed into the index group and doesn't match the system group."""
        annotations = {
            "nixkube/pod-1@aarch64-linux": f"/etc/ssl={H}arm-cacert",
        }
        # The old format is NOT correctly filtered — it matches on any system
        # This test documents the behaviour so users know to use the new format
        result_x86 = _parse_store_mounts_for_name(annotations, "pod", "x86_64-linux")
        result_arm = _parse_store_mounts_for_name(annotations, "pod", "aarch64-linux")
        assert result_x86 == result_arm  # both match: system filter is lost

    def test_container_specific_prefix(self) -> None:
        """Parse container-specific annotations."""
        annotations = {
            "nixkube/myapp": f"/etc/myapp={H}myapp-1.0",
            "nixkube/myapp-ssl": f"/etc/ssl={H}cacert",
        }
        result = _parse_store_mounts_for_name(annotations, "myapp", "x86_64-linux")
        assert len(result) == 2
        assert result[Path("/etc/myapp")] == Path(f"{H}myapp-1.0")
        assert result[Path("/etc/ssl")] == Path(f"{H}cacert")

    def test_container_specific_with_system(self) -> None:
        """Parse container-specific system-filtered annotations."""
        annotations = {
            "nixkube/myapp@x86_64-linux": f"/etc/myapp={H}x86-app",
            "nixkube/myapp@aarch64-linux": f"/etc/myapp={H}arm-app",
        }
        result_x86 = _parse_store_mounts_for_name(annotations, "myapp", "x86_64-linux")
        assert result_x86 == {Path("/etc/myapp"): Path(f"{H}x86-app")}

    def test_invalid_annotation_skipped(self) -> None:
        """Annotations without '=' are skipped."""
        annotations = {
            "nixkube/pod": "invalid",
            "nixkube/pod-valid": f"/etc/ssl={H}cacert",
        }
        result = _parse_store_mounts_for_name(annotations, "pod", "x86_64-linux")
        assert len(result) == 1
        assert result[Path("/etc/ssl")] == Path(f"{H}cacert")

    def test_flake_reference_refused(self) -> None:
        """A flake reference is not a store path, so the node will not bind it
        (nixidae/security#31). NRI builds no flake reference."""
        annotations = {"nixkube/pod": "/etc/myapp=github:nixos/nixpkgs#legacyPackages.x86_64-linux.hello"}
        with pytest.raises(StoreMountRefused):
            _parse_store_mounts_for_name(annotations, "pod", "x86_64-linux")

    def test_nix_expression_refused(self) -> None:
        """A Nix expression is not a store path, so the node will not bind it
        (nixidae/security#31). NRI builds no expression."""
        annotations = {"nixkube/pod": '/etc/result=builtins.toFile "test" "value"'}
        with pytest.raises(StoreMountRefused):
            _parse_store_mounts_for_name(annotations, "pod", "x86_64-linux")


class TestParseStoreMounts:
    """Test parse_store_mounts with wildcard and container-specific merging."""

    def test_wildcard_and_container_merge(self) -> None:
        """Container-specific mounts override wildcard mounts."""
        annotations = {
            "nixkube/pod": f"/etc/ssl={H}cacert-default",
            "nixkube/myapp": f"/etc/ssl={H}cacert-myapp",
        }
        result = parse_store_mounts(annotations, "myapp", "x86_64-linux")
        # Container-specific should override wildcard
        assert result[Path("/etc/ssl")] == Path(f"{H}cacert-myapp")

    def test_wildcard_plus_container_specific_paths(self) -> None:
        """Merge wildcard and container-specific mounts for different paths."""
        annotations = {
            "nixkube/pod": f"/etc/ssl={H}cacert",
            "nixkube/myapp": f"/opt/app={H}myapp",
        }
        result = parse_store_mounts(annotations, "myapp", "x86_64-linux")
        assert len(result) == 2
        assert result[Path("/etc/ssl")] == Path(f"{H}cacert")
        assert result[Path("/opt/app")] == Path(f"{H}myapp")

    def test_system_specific_wildcard_override(self) -> None:
        """System-specific wildcard annotations apply when system matches."""
        annotations = {
            "nixkube/pod": f"/etc/ssl={H}cacert-default",
            "nixkube/pod@x86_64-linux": f"/etc/ssl={H}cacert-x86",
        }
        result_x86 = parse_store_mounts(annotations, "myapp", "x86_64-linux")
        result_arm = parse_store_mounts(annotations, "myapp", "aarch64-linux")

        # x86 should get system-specific version
        assert result_x86[Path("/etc/ssl")] == Path(f"{H}cacert-x86")
        # aarch64 should get default (no system-specific match)
        assert result_arm[Path("/etc/ssl")] == Path(f"{H}cacert-default")

    def test_system_specific_container_override(self) -> None:
        """System-specific container annotations override wildcards."""
        annotations = {
            "nixkube/pod@x86_64-linux": f"/opt/lib={H}lib-x86",
            "nixkube/myapp@x86_64-linux": f"/opt/lib={H}lib-myapp-x86",
        }
        result = parse_store_mounts(annotations, "myapp", "x86_64-linux")
        assert result[Path("/opt/lib")] == Path(f"{H}lib-myapp-x86")


class TestStoreMountConfinement:
    """A store mount binds as the node's root, so its source is held to the store or the
    result link, and `..` is refused in either side (nixidae/security#31).

    Without the fix `parse_store_mounts` returned the mount for any source, including a
    node file, and the mount worker bound it read-write into the container -- an
    undeclared node-file mount primitive and, through a writable `/proc/sys`, a way out to
    the node.
    """

    def test_a_node_file_source_is_refused(self) -> None:
        annotations = {"nixkube/pod": "/mnt/escape=/etc/passwd"}
        with pytest.raises(StoreMountRefused):
            parse_store_mounts(annotations, "myapp", "x86_64-linux")

    def test_a_proc_source_is_refused(self) -> None:
        """The reported escape: a writable /proc/sys reaches core_pattern on the node."""
        annotations = {"nixkube/pod": "/mnt=/proc/sys"}
        with pytest.raises(StoreMountRefused):
            parse_store_mounts(annotations, "myapp", "x86_64-linux")

    def test_a_dotdot_source_is_refused(self) -> None:
        annotations = {"nixkube/pod": f"/mnt={H}pkg/../../../etc/shadow"}
        with pytest.raises(StoreMountRefused):
            parse_store_mounts(annotations, "myapp", "x86_64-linux")

    def test_a_dotdot_destination_is_refused(self) -> None:
        annotations = {"nixkube/pod": f"/opt/../../etc/cron.d/x={H}pkg/bin/sh"}
        with pytest.raises(StoreMountRefused):
            parse_store_mounts(annotations, "myapp", "x86_64-linux")

    def test_a_relative_destination_is_refused(self) -> None:
        annotations = {"nixkube/pod": f"relative/path={H}pkg"}
        with pytest.raises(StoreMountRefused):
            parse_store_mounts(annotations, "myapp", "x86_64-linux")

    def test_a_store_path_source_is_allowed(self) -> None:
        annotations = {"nixkube/pod": f"/etc/ssl/certs={H}cacert/etc/ssl/certs"}
        result = parse_store_mounts(annotations, "myapp", "x86_64-linux")
        assert result == {Path("/etc/ssl/certs"): Path(f"{H}cacert/etc/ssl/certs")}

    def test_a_bare_store_path_source_is_allowed(self) -> None:
        annotations = {"nixkube/pod": f"/opt/app={H}app-1.0"}
        result = parse_store_mounts(annotations, "myapp", "x86_64-linux")
        assert result == {Path("/opt/app"): Path(f"{H}app-1.0")}

    def test_a_result_link_source_is_allowed(self) -> None:
        """The mount worker resolves `/nix/var/result` inside the container."""
        annotations = {"nixkube/pod": "/opt/hello=/nix/var/result/bin/hello"}
        result = parse_store_mounts(annotations, "myapp", "x86_64-linux")
        assert result == {Path("/opt/hello"): Path("/nix/var/result/bin/hello")}

    def test_the_containers_own_store_is_allowed(self) -> None:
        """Only the mount worker resolves it, inside the container: on the node it is the node's store."""
        annotations = {"nixkube/myapp-mount": "/srv/store=/nix/store"}
        result = parse_store_mounts(annotations, "myapp", "x86_64-linux")
        assert result == {Path("/srv/store"): Path("/nix/store")}
        assert resolves_in_container(Path("/nix/store"))
        assert not resolves_in_container(Path(f"{H}app-1.0"))

    @pytest.mark.parametrize("source", ["/nix", "/nix/var", "/nix/store/.links", "/nix/store/x", "/nix/var/nix/db"])
    def test_the_rest_of_nix_is_refused(self, source: str) -> None:
        with pytest.raises(StoreMountRefused):
            parse_store_mounts({"nixkube/pod": f"/mnt={source}"}, "myapp", "x86_64-linux")

    def test_a_store_lookalike_prefix_is_refused(self) -> None:
        """A path that only starts with /nix/store but is not a store path is refused."""
        annotations = {"nixkube/pod": "/mnt=/nix/store-of-mine/secret"}
        with pytest.raises(StoreMountRefused):
            parse_store_mounts(annotations, "myapp", "x86_64-linux")


class TestParseNixExclude:
    """`parse_nix_exclude`, for a container that brings its own store.

    `appstarter-init` is the case. It mounts the claim at `/nix-volume`, so
    the `/nix` check in `CreateContainer` does not cover it, and it cannot
    mount `/nix` either — that shadows the image store its fallback lives in.
    Without an opt-out, NRI reads `APPSTARTER_WANTED` from its environment
    and realises pynixd's closure into the node's store, whose only
    substituter is the pynixd this pod is starting. Issue #55.
    """

    def test_nothing_is_excluded_by_default(self) -> None:
        """The negative control. A default of true would silence NRI
        everywhere and look like a working cluster with no store mounted."""
        assert parse_nix_exclude({}, "myapp", "x86_64-linux") is False

    def test_a_named_container_is_excluded(self) -> None:
        annotations = {"nixkube/appstarter-init-exclude": "true"}
        assert parse_nix_exclude(annotations, "appstarter-init", "x86_64-linux") is True

    def test_a_named_container_does_not_exclude_its_neighbours(self) -> None:
        """The pynixd pod carries this annotation and its main container must
        still be handled normally."""
        annotations = {"nixkube/appstarter-init-exclude": "true"}
        assert parse_nix_exclude(annotations, "pynixd", "x86_64-linux") is False

    def test_pod_wide_exclude_covers_every_container(self) -> None:
        annotations = {"nixkube/pod-exclude": "true"}
        assert parse_nix_exclude(annotations, "anything", "x86_64-linux") is True

    def test_a_container_can_opt_back_in(self) -> None:
        """Same precedence as `-rw`: container-specific wins, including an
        explicit false against a pod-wide true."""
        annotations = {
            "nixkube/pod-exclude": "true",
            "nixkube/myapp-exclude": "false",
        }
        assert parse_nix_exclude(annotations, "myapp", "x86_64-linux") is False

    def test_the_system_variant_is_honoured(self) -> None:
        annotations = {
            "nixkube/myapp-exclude@x86_64-linux": "true",
            "nixkube/myapp-exclude@aarch64-linux": "false",
        }
        assert parse_nix_exclude(annotations, "myapp", "x86_64-linux") is True
        assert parse_nix_exclude(annotations, "myapp", "aarch64-linux") is False


class TestParseNixRW:
    """Test parse_nix_rw RW flag parsing."""

    def test_pod_wide_rw_enabled(self) -> None:
        """Pod-wide RW flag enables RW for all containers."""
        annotations = {"nixkube/pod-rw": "true"}
        assert parse_nix_rw(annotations, "myapp", "x86_64-linux") is True

    def test_pod_wide_rw_disabled(self) -> None:
        """Absent RW flag defaults to false."""
        annotations: dict[str, str] = {}
        assert parse_nix_rw(annotations, "myapp", "x86_64-linux") is False

    def test_pod_wide_rw_explicit_false(self) -> None:
        """Explicit false disables RW."""
        annotations = {"nixkube/pod-rw": "false"}
        assert parse_nix_rw(annotations, "myapp", "x86_64-linux") is False

    def test_container_specific_override(self) -> None:
        """Container-specific RW overrides pod-wide setting."""
        annotations = {
            "nixkube/pod-rw": "true",
            "nixkube/myapp-rw": "false",
        }
        assert parse_nix_rw(annotations, "myapp", "x86_64-linux") is False

    def test_system_specific_pod_rw(self) -> None:
        """System-specific pod-wide RW flag applies to matching system."""
        annotations = {
            "nixkube/pod-rw@x86_64-linux": "true",
            "nixkube/pod-rw@aarch64-linux": "false",
        }
        assert parse_nix_rw(annotations, "myapp", "x86_64-linux") is True
        assert parse_nix_rw(annotations, "myapp", "aarch64-linux") is False

    def test_system_specific_container_rw(self) -> None:
        """System-specific container-specific RW overrides pod-wide."""
        annotations = {
            "nixkube/pod-rw": "true",
            "nixkube/myapp-rw@aarch64-linux": "false",
        }
        # x86 gets pod-wide true
        assert parse_nix_rw(annotations, "myapp", "x86_64-linux") is True
        # aarch64 gets container-specific false
        assert parse_nix_rw(annotations, "myapp", "aarch64-linux") is False

    def test_container_takes_precedence_over_system_pod(self) -> None:
        """Container-specific (any system) takes precedence over system-specific pod."""
        annotations = {
            "nixkube/pod-rw@x86_64-linux": "true",
            "nixkube/myapp-rw": "false",
        }
        assert parse_nix_rw(annotations, "myapp", "x86_64-linux") is False

    def test_system_specific_container_without_system_specific_pod(self) -> None:
        """System-specific container RW works with default pod RW."""
        annotations = {
            "nixkube/pod-rw": "false",
            "nixkube/myapp-rw@x86_64-linux": "true",
        }
        assert parse_nix_rw(annotations, "myapp", "x86_64-linux") is True
        assert parse_nix_rw(annotations, "myapp", "aarch64-linux") is False


class TestExtractContainerStorePaths:
    """Test extract_container_store_paths combining env, args, and annotations."""

    STORE_PATH = "/nix/store/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-hello-1.0"

    def test_extracts_from_env(self) -> None:
        req = _make_req("myapp", {}, env=[f"NIX_PATH={self.STORE_PATH}"])
        result = extract_container_store_paths(req, "x86_64-linux")
        assert Path(self.STORE_PATH) in result

    def test_extracts_from_args(self) -> None:
        req = _make_req("myapp", {}, args=[self.STORE_PATH])
        result = extract_container_store_paths(req, "x86_64-linux")
        assert Path(self.STORE_PATH) in result

    def test_extracts_from_pod_annotation(self) -> None:
        req = _make_req("myapp", {"nixkube/pod": self.STORE_PATH})
        result = extract_container_store_paths(req, "x86_64-linux")
        assert Path(self.STORE_PATH) in result

    def test_extracts_from_container_annotation(self) -> None:
        req = _make_req("myapp", {"nixkube/myapp": self.STORE_PATH})
        result = extract_container_store_paths(req, "x86_64-linux")
        assert Path(self.STORE_PATH) in result

    def test_system_filtered_annotation(self) -> None:
        store_x86 = "/nix/store/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-x86-1.0"
        store_arm = "/nix/store/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb-arm-1.0"
        req = _make_req(
            "myapp",
            {
                "nixkube/pod@x86_64-linux": store_x86,
                "nixkube/pod@aarch64-linux": store_arm,
            },
        )
        result_x86 = extract_container_store_paths(req, "x86_64-linux")
        result_arm = extract_container_store_paths(req, "aarch64-linux")
        assert Path(store_x86) in result_x86
        assert Path(store_arm) not in result_x86
        assert Path(store_arm) in result_arm
        assert Path(store_x86) not in result_arm

    def test_other_container_annotation_ignored(self) -> None:
        """Annotations for a different container are not extracted."""
        req = _make_req("myapp", {"nixkube/otherapp": self.STORE_PATH})
        result = extract_container_store_paths(req, "x86_64-linux")
        assert result == set()

    def test_deduplication(self) -> None:
        """Same store path appearing in env and annotation is deduplicated."""
        req = _make_req(
            "myapp",
            {"nixkube/pod": self.STORE_PATH},
            env=[f"PATH={self.STORE_PATH}/bin"],
        )
        result = extract_container_store_paths(req, "x86_64-linux")
        assert result == {Path(self.STORE_PATH)}


class TestParsePodExclude:
    """`parse_pod_exclude`: the CSI driver fetches nothing a pod's spec names.

    The switch Job is the case. Its `TOPLEVEL` names the host system it
    switches to, which may be in the host's store only, and its volume holds
    the switch program alone. Fetching the spec's paths into the volume
    failed the mount: no substituter has that system.
    """

    def test_nothing_is_excluded_by_default(self) -> None:
        assert parse_pod_exclude({}, "x86_64-linux") is False

    def test_pod_wide_exclude(self) -> None:
        assert parse_pod_exclude({"nixkube/pod-exclude": "true"}, "x86_64-linux") is True

    def test_a_container_exclude_is_not_pod_wide(self) -> None:
        """A volume belongs to the pod, so only the pod-wide annotation speaks for it."""
        assert parse_pod_exclude({"nixkube/switch-exclude": "true"}, "x86_64-linux") is False

    def test_a_system_qualified_exclude(self) -> None:
        annotations = {"nixkube/pod-exclude@aarch64-linux": "true"}
        assert parse_pod_exclude(annotations, "aarch64-linux") is True
        assert parse_pod_exclude(annotations, "x86_64-linux") is False


X86 = "/nix/store/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-env"
ARM = "/nix/store/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb-env"
RESULTS = {RESULT_ANNOTATION: json.dumps({"app": {"x86_64-linux": X86, "aarch64-linux": ARM}})}


class TestResult:
    """`RESULT_ANNOTATION`: one package per container, a build for each system, linked at `/nix/var/result`."""

    def test_each_node_gets_its_own_systems_build(self) -> None:
        assert container_result(RESULTS, "app", "x86_64-linux") == Path(X86)
        assert container_result(RESULTS, "app", "aarch64-linux") == Path(ARM)

    def test_a_container_outside_the_map_gets_none(self) -> None:
        assert container_result(RESULTS, "sidecar", "x86_64-linux") is None
        assert container_result({}, "app", "x86_64-linux") is None

    def test_a_container_with_no_build_for_the_node_is_refused(self) -> None:
        with pytest.raises(ResultRefused, match="no build of 'app' for riscv64-linux"):
            container_result(RESULTS, "app", "riscv64-linux")

    @pytest.mark.parametrize(
        "value",
        [
            "not json",
            json.dumps([X86]),
            json.dumps({"app": X86}),
            json.dumps({"app": {}}),
            json.dumps({"app": {"x86_64-linux": "/usr/bin/env"}}),
        ],
    )
    def test_a_malformed_map_is_refused(self, value: str) -> None:
        with pytest.raises(ResultRefused):
            container_result({RESULT_ANNOTATION: value}, "app", "x86_64-linux")

    def test_the_map_is_not_scanned_as_the_containers_store_paths(self) -> None:
        """Every system's build is in it, and a node fetches its own alone."""
        req = _make_req("app", RESULTS)
        assert extract_container_store_paths(req, "x86_64-linux") == set()

    def test_a_pod_store_takes_the_pods_one_result_for_every_container(self) -> None:
        assert pod_store_result(RESULTS, "aarch64-linux") == Path(ARM)
        assert pod_store_result({}, "aarch64-linux") is None

    def test_a_pod_store_refuses_a_result_for_more_than_one_container(self) -> None:
        two = {RESULT_ANNOTATION: json.dumps({"a": {"x86_64-linux": X86}, "b": {"x86_64-linux": X86}})}
        with pytest.raises(ResultRefused, match="one /nix for the pod"):
            pod_store_result(two, "x86_64-linux")
