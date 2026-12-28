"""Updates may add to a layout someone edited, but never change what they set."""
import json
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def merge(tmp_path, repo, installed):
    ours, theirs = tmp_path / "repo.json", tmp_path / "installed.json"
    ours.write_text(json.dumps(repo))
    theirs.write_text(json.dumps(installed))
    subprocess.run([sys.executable, os.path.join(ROOT, "merge_layout.py"), str(ours), str(theirs)], check=True)
    return json.loads(theirs.read_text())


def test_adds_only_what_is_missing(tmp_path):
    repo = {"pages": {"a": {"enabled": True}, "b": {"enabled": True}},
            "line_positions": {"a": [{"y": 1}, {"y": 2}, {"y": 3}], "b": [{"y": 9}]}}
    mine = {"canvas": {"width": 320}, "pages": {"a": {"enabled": False}},
            "line_positions": {"a": [{"y": 50}, {}]}}
    assert merge(tmp_path, repo, mine) == {
        "canvas": {"width": 320},
        "pages": {"a": {"enabled": False}, "b": {"enabled": True}},
        "line_positions": {"a": [{"y": 50}, {}, {"y": 3}], "b": [{"y": 9}]}}


def test_calendar_location_line_goes_before_the_then_line(tmp_path):
    repo = {"line_positions": {"calendar": [{"y": n} for n in range(5)]}}
    mine = {"line_positions": {"calendar": [{"y": n} for n in (10, 11, 12, 14)]}}
    merged = merge(tmp_path, repo, mine)
    assert [p["y"] for p in merged["line_positions"]["calendar"]] == [10, 11, 12, 3, 14]
    assert merge(tmp_path, repo, merged) == merged


def test_shipped_layout_is_already_complete(tmp_path):
    with open(os.path.join(ROOT, "work_layout.json")) as f:
        layout = json.load(f)
    assert merge(tmp_path, layout, layout) == layout
