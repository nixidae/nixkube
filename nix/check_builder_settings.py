"""Load the rendered settings of a node builder as the pod does: ``check_builder_settings.py CONFIG_JSON``.

pynixd refuses some settings together, and the pod then restarts for ever.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from pynixd.config import PynixdSettings
from pynixd_nixkube.central_store import builder_local_spec


def main() -> None:
    settings = PynixdSettings.model_validate(json.loads(Path(sys.argv[1]).read_text()))
    store = builder_local_spec(settings)
    if store.gc_elsewhere:
        if store.gc_max_age is not None or store.gc_target_usage is not None or settings.gc_enabled:
            raise SystemExit("the host's store has a collector, and this builder is another one")
        if not (store.enforce_sandbox and store.require_own_proc):
            raise SystemExit("a privileged builder must build in the sandbox alone, with a /proc of its own")
        print("collects nothing")
        return
    if store.gc_max_age is None or store.gc_target_usage is None or not store.gc_allow_execute:
        raise SystemExit("the builder's store keeps every path: the collector has no age, no target or no permission")
    print(f"collects at {settings.gc_high_watermark}, down to {store.gc_target_usage}")


main()
