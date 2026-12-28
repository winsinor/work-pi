import json
import os

import pytest

import config


def write(text):
    with open(config.CONFIG_FILE, "w") as f:
        f.write(text)


@pytest.mark.parametrize("bad", [
    {"display": None}, {"display": {"width": 0}}, {"display": {"width": "wide"}},
    {"weather": []}, {"commute": {"update_interval_s": None}}, {"wfh_keywords": "wfh"},
    {"setup_port": 0}, {"setup_port": None}, {"spotify": {"client_id": None}},
])
def test_bad_values_fall_back_to_defaults(bad):
    write(json.dumps(bad))
    cfg = config.load()
    for section in bad:
        assert cfg[section] == config.DEFAULTS[section]


def test_good_values_survive_next_to_bad_ones():
    write(json.dumps({"display": {"width": None, "height": "240"}, "custom": 1}))
    cfg = config.load()
    assert cfg["display"]["height"] == 240
    assert cfg["custom"] == 1


def test_typo_keeps_password_and_settings():
    good = config.load()
    good["addresses"].update(home="h", work="w")
    good["api_keys"]["tomtom"] = "k"
    good["auth"] = {"password_hash": "x", "salt": "y"}
    config.save(good)
    write('{"addresses": {"home": "h"},}')
    cfg = config.load()
    assert config.is_complete(cfg)
    assert cfg["auth"]["password_hash"] == "x"
    with open(config.CONFIG_FILE + ".broken") as f:
        assert f.read().endswith(",}")


def test_secrets_never_reach_the_log(capsys):
    write(json.dumps({"api_keys": "hunter2", "wifi": {"password": ["hunter2"]}}))
    config.load()
    out = capsys.readouterr().out
    assert "api_keys" in out and "hunter2" not in out


def test_config_files_are_private():
    config.save(config.load())
    for path in (config.CONFIG_FILE, config.LAST_GOOD_FILE):
        assert os.stat(path).st_mode & 0o077 == 0


def test_calendar_interval_floor():
    write(json.dumps({"calendar": {"update_interval_s": 5}}))
    assert config.load()["calendar"]["update_interval_s"] == 300
