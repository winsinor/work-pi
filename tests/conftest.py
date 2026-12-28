import copy
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402


@pytest.fixture(autouse=True)
def isolated_config(tmp_path, monkeypatch):
    """Never read or write the real config.json."""
    monkeypatch.setattr(config, "CONFIG_FILE", str(tmp_path / "config.json"))
    monkeypatch.setattr(config, "LAST_GOOD_FILE", str(tmp_path / "config.last-good.json"))
    monkeypatch.delenv("DISPLAY_ROTATION", raising=False)
    config._reported.clear()


@pytest.fixture
def cfg():
    c = copy.deepcopy(config.DEFAULTS)
    c["location"].update(lat=40.0, lon=-74.0, timezone="America/New_York")
    c["addresses"].update(home="1 A St", work="2 B St")
    c["api_keys"]["tomtom"] = "k"
    c["calendar"]["ics_url"] = "https://example.com/c.ics"
    return c
