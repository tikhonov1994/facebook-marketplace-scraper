import os
import socket
import subprocess
import sys

import pytest

from facebook_marketplace_scraper import profile


def test_dead_local_owner(tmp_path, monkeypatch):
    link = tmp_path / "SingletonLock"
    link.symlink_to("host-with-dashes-42")
    monkeypatch.setattr(socket, "gethostname", lambda: "host-with-dashes")

    def missing(pid, signal):
        assert (pid, signal) == (42, 0)
        raise ProcessLookupError

    monkeypatch.setattr(os, "kill", missing)
    with profile.browser_profile_lock(tmp_path):
        assert not link.is_symlink()
        with pytest.raises(RuntimeError, match="already in use"), profile.browser_profile_lock(tmp_path):
            pytest.fail("concurrent access")


@pytest.mark.parametrize("owner", [
    f"{socket.gethostname()}-{os.getpid()}", "unknown-42", "invalid", "bad-0", None,
])
def test_preserve_uncertain_owner(tmp_path, owner):
    link = tmp_path / "SingletonLock"
    if owner:
        link.symlink_to(owner)
    else:
        link.write_text("keep")
    with pytest.raises(RuntimeError), profile.browser_profile_lock(tmp_path):
        pytest.fail("unexpected unlock")
    assert os.readlink(link) == owner if owner else link.read_text() == "keep"


def test_recover_only_recorded_container_after_storage_released(tmp_path, monkeypatch):
    link = tmp_path / "SingletonLock"
    monkeypatch.setattr(socket, "gethostname", lambda: "48b3d20e4753")
    with profile.browser_profile_lock(tmp_path) as remember:
        link.symlink_to("48b3d20e4753-20887")
        remember()
    monkeypatch.setattr(socket, "gethostname", lambda: "d7d238946786")
    with pytest.raises(RuntimeError), profile.browser_profile_lock(tmp_path):
        pytest.fail("missing storage files")
    for store in ("Local Storage/leveldb", "Session Storage", "Service Worker/Database"):
        lock = tmp_path / "Default" / store / "LOCK"
        lock.parent.mkdir(parents=True)
        lock.touch()
    code = (
        "import fcntl,sys; f=open(sys.argv[1],'r+'); "
        "fcntl.lockf(f,fcntl.LOCK_EX); print('ready',flush=True); sys.stdin.read()"
    )
    with subprocess.Popen(
        [sys.executable, "-c", code, str(lock)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
    ) as child:
        assert child.stdout.readline().strip() == b"ready"
        with pytest.raises(RuntimeError), profile.browser_profile_lock(tmp_path):
            pytest.fail("active browser")
        assert link.is_symlink()
    with profile.browser_profile_lock(tmp_path):
        assert not link.is_symlink()
    link.symlink_to("48b3d20e4753-20888")
    with pytest.raises(RuntimeError), profile.browser_profile_lock(tmp_path):
        pytest.fail("different owner")
    assert link.is_symlink()
