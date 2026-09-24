"""Order and time-zone scenarios for the suite, used by CI.

Loaded explicitly, never by default:

    PYTHONPATH=tests pytest -p scenario_plugin

TEST_ORDER=reverse | shuffle   reorder files, and the tests inside each file
TEST_SEED=<int>                seed for shuffle; printed in the header so a
                               failing order can be replayed exactly
TEST_TIME_ZONE=<zone>          run every test with Django's TIME_ZONE set to it

A test that only passes in file order is leaning on state another test left
behind. Shuffling finds those; the seed makes the failure reproducible.
"""

import os
import random

import pytest


def _order() -> str:
    return os.environ.get("TEST_ORDER", "")


def _seed() -> int:
    return int(os.environ.get("TEST_SEED", "1"))


def pytest_report_header(config):
    parts = []
    if _order():
        parts.append(f"order={_order()}" + (f" seed={_seed()}" if _order() == "shuffle" else ""))
    if os.environ.get("TEST_TIME_ZONE"):
        parts.append(f"time_zone={os.environ['TEST_TIME_ZONE']}")
    return f"scenario: {' '.join(parts)}" if parts else None


def pytest_collection_modifyitems(session, config, items):
    order = _order()
    if not order:
        return
    if order not in ("reverse", "shuffle"):
        raise pytest.UsageError(f"TEST_ORDER must be 'reverse' or 'shuffle', not {order!r}")
    by_file: dict[str, list] = {}
    for item in items:
        by_file.setdefault(item.nodeid.split("::")[0], []).append(item)
    files = list(by_file)
    if order == "reverse":
        files.reverse()
        for tests in by_file.values():
            tests.reverse()
    else:
        rng = random.Random(_seed())
        rng.shuffle(files)
        for tests in by_file.values():
            rng.shuffle(tests)
    items[:] = [test for name in files for test in by_file[name]]


@pytest.fixture(autouse=True)
def _scenario_time_zone():
    zone = os.environ.get("TEST_TIME_ZONE")
    if not zone:
        yield
        return
    from django.test import override_settings

    with override_settings(TIME_ZONE=zone):
        yield
