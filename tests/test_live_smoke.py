"""Live provider smoke test. Skipped everywhere except a trusted host.

    OH_FACTORY_LIVE=1 OH_FACTORY_LIVE_CONFIG=/path/to/mixed.toml pytest -m live -rs
"""

import os

import pytest

from oh_factory.cli import main

pytestmark = pytest.mark.live

live = pytest.mark.skipif(
    os.environ.get("OH_FACTORY_LIVE") != "1" or not os.environ.get("OH_FACTORY_LIVE_CONFIG"),
    reason="live smoke needs OH_FACTORY_LIVE=1 and OH_FACTORY_LIVE_CONFIG (trusted host only)",
)


@live
def test_live_doctor_and_smoke(tmp_path):
    cfg = os.environ["OH_FACTORY_LIVE_CONFIG"]
    project = os.environ.get("OH_FACTORY_LIVE_PROJECT", "demo")
    assert main(["doctor", "-c", cfg, "--project", project]) == 0
    assert main(["smoke", "-c", cfg, "--project", project,
                 "--job-id", "live-smoke", "--task", "Reply with the single word: ready",
                 "--state-db", str(tmp_path / "live.db")]) == 0
