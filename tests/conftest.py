"""Public edition: skip the one test that reads a withheld infra script."""

from pathlib import Path

import pytest


def pytest_collection_modifyitems(items):
    if (Path(__file__).resolve().parents[1] / "infra/bin/foundry-job").exists():
        return
    for item in items:
        if item.name == "test_wrapper_delegates_cycle_guard_but_keeps_eod_guard":
            item.add_marker(pytest.mark.skip(reason="infra/ is withheld from the public edition"))
