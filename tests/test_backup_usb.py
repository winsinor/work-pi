"""backup-usb, run for real against a fake USB drive (lsblk and systemctl are stubs)."""
from __future__ import annotations

import os
import subprocess
import tarfile
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "backup-usb"

LSBLK = r"""#!/bin/bash
case "$*" in
  *NAME,TRAN*) echo "/dev/mmcblk0 mmc"; [ -z "$NO_USB" ] && echo "/dev/sda usb" ;;
  *FSTYPE*)    echo 'NAME="/dev/sda" FSTYPE="" SIZE="8G" LABEL=""'
               echo 'NAME="/dev/sda1" FSTYPE="vfat" SIZE="8G" LABEL="MY STICK"'
               [ -n "$TWO" ] && echo 'NAME="/dev/sda2" FSTYPE="ext4" SIZE="1G" LABEL=""' ;;
  *)           [ -n "$SYSTEM_DISK" ] && echo / ; echo "${DRIVE// /\\x20}" ;;
esac
exit 0
"""


@pytest.fixture
def pi(tmp_path):
    stubs, install, drive = tmp_path / "bin", tmp_path / "dash", tmp_path / "my stick"
    for d in (stubs, install / "custom_images", install / "__pycache__", drive):
        d.mkdir(parents=True)
    log = tmp_path / "systemctl.log"
    for name, body in {"lsblk": LSBLK, "id": "#!/bin/sh\necho 0\n", "sync": "#!/bin/sh\n",
                       "systemctl": f'#!/bin/sh\necho "$@" >> {log}\n'}.items():
        (stubs / name).write_text(body)
        (stubs / name).chmod(0o755)
    (install / "config.json").write_text("original")
    (install / "custom_images" / "a b.png").write_text("image")
    (install / "__pycache__" / "x.pyc").write_text("junk")
    (drive / "holiday.jpg").write_text("mine")

    def run(*args, answer="", **env):
        return subprocess.run(
            ["bash", str(SCRIPT), *args], input=answer, capture_output=True, text=True,
            env={**os.environ, "PATH": f"{stubs}:{os.environ['PATH']}",
                 "INSTALL_DIR": str(install), "DRIVE": str(drive), **env})

    run.install, run.drive, run.log = install, drive, log
    run.backups = lambda: sorted((drive / "work-pi-backups").glob("*"))
    return run


@pytest.fixture(autouse=True)
def readable_system_files(monkeypatch, tmp_path):
    """The machine running the tests may have system files only root can read."""
    if os.geteuid() != 0:
        text = SCRIPT.read_text().replace('if [ -e "$f" ]', 'if [ -r "$f" ] && [ -f "$f" ]')
        copy = tmp_path / "backup-usb"
        copy.write_text(text)
        monkeypatch.setitem(globals(), "SCRIPT", copy)


def test_backup_then_restore(pi):
    done = pi()
    assert done.returncode == 0, done.stderr
    [backup] = pi.backups()
    with tarfile.open(backup) as tar:
        names = tar.getnames()
    assert any(n.endswith("dash/config.json") for n in names)
    assert not any("__pycache__" in n for n in names)
    assert (pi.drive / "holiday.jpg").read_text() == "mine"

    (pi.install / "config.json").write_text("changed")
    (pi.install / "custom_images" / "a b.png").unlink()
    (pi.install / "work_display.py").write_text("newer code")
    done = pi("--restore", answer="y\n")
    assert done.returncode == 0, done.stderr
    assert (pi.install / "config.json").read_text() == "original"
    assert (pi.install / "custom_images" / "a b.png").read_text() == "image"
    assert (pi.install / "work_display.py").read_text() == "newer code"
    assert pi.log.read_text().split("\n")[:2] == ["stop work-dashboard", "start work-dashboard"]


def test_restore_changes_nothing_unless_confirmed(pi):
    pi()
    (pi.install / "config.json").write_text("changed")
    assert pi("--restore", answer="\n").returncode != 0
    assert (pi.install / "config.json").read_text() == "changed"
    assert not pi.log.exists()


def test_damaged_backup_is_refused(pi):
    pi()
    [backup] = pi.backups()
    backup.write_bytes(backup.read_bytes()[:-40])
    (pi.install / "config.json").write_text("changed")
    done = pi("--restore", answer="y\n")
    assert done.returncode != 0 and "damaged" in done.stderr
    assert (pi.install / "config.json").read_text() == "changed"


@pytest.mark.parametrize("env, message", [
    ({"NO_USB": "1"}, "no usable USB drive"),
    ({"SYSTEM_DISK": "1"}, "no usable USB drive"),
    ({"TWO": "1"}, "say which one"),
])
def test_refuses_to_guess_the_drive(pi, env, message):
    done = pi(**env)
    assert done.returncode != 0 and message in done.stderr
    assert not pi.backups()


def test_drive_can_be_named(pi):
    assert pi("/dev/sda1", TWO="1").returncode == 0
    assert "isn't a usable" in pi("/dev/mmcblk0p2").stderr


def test_failed_backup_leaves_no_partial_file(pi):
    tar = Path(pi.log.parent / "bin" / "tar")
    tar.write_text("#!/bin/sh\necho half\nexit 2\n")
    tar.chmod(0o755)
    assert pi().returncode != 0
    assert not pi.backups()
