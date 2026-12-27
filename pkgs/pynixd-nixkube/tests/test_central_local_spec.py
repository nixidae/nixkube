# SPDX-License-Identifier: Apache-2.0

"""The central pod's store is the PVC's, with `stores.local` from the settings laid over it.

pynixd manages both the central pod's store and a builder's, and runs no
Nix daemon for either (nixidae/nixidae#1855).
"""

from collections.abc import Callable
from pathlib import Path

import pytest
from pynixd.config import LocalSocketStoreSpec, PynixdSettings

from pynixd_nixkube.central_store import BUILD_DIR, CENTRAL_STORE, builder_local_spec, central_local_spec


def _settings(local: dict[str, object] | None) -> PynixdSettings:
    return PynixdSettings.model_validate({"stores": {} if local is None else {"local": local}})


def test_no_local_store_in_the_settings_serves_the_pvc_with_no_daemon() -> None:
    spec = central_local_spec(_settings(None))
    assert spec.store_path == CENTRAL_STORE
    assert spec.monitor is False
    assert spec.managed is True
    assert spec.owned


def test_a_key_the_settings_leave_out_keeps_the_pvcs_default() -> None:
    spec = central_local_spec(_settings({"type": "local-socket", "no_schedule": True}))
    assert spec.store_path == CENTRAL_STORE
    assert spec.monitor is False
    assert spec.no_schedule is True


def test_a_key_the_settings_name_wins() -> None:
    spec = central_local_spec(_settings({"type": "local-socket", "store_path": "/elsewhere"}))
    assert spec.store_path == Path("/elsewhere")


def test_a_local_store_of_another_type_is_refused() -> None:
    with pytest.raises(ValueError, match="local-socket"):
        central_local_spec(_settings({"type": "http-binary-cache", "url": "https://cache.example"}))


@pytest.mark.parametrize("spec", [central_local_spec, builder_local_spec])
def test_a_pod_builds_only_in_the_sandbox_unless_the_settings_say_otherwise(
    spec: Callable[[PynixdSettings], LocalSocketStoreSpec],
) -> None:
    assert spec(_settings(None)).enforce_sandbox
    assert spec(_settings({"type": "local-socket", "no_schedule": True})).enforce_sandbox
    assert not spec(_settings({"type": "local-socket", "enforce_sandbox": False})).enforce_sandbox


def test_a_builder_s_store_is_its_volume_with_no_daemon() -> None:
    stock = builder_local_spec(_settings(None))
    assert (stock.store_path, stock.managed) == (Path("/"), True)
    assert stock.owned
    assert stock.extra_args == ["--option", "build-dir", BUILD_DIR]
