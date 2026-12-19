"""Persistent browser profile bootstrap and exclusive local access."""

import fcntl
import json
import logging
import os
import re
import socket
import stat
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def profile_lock(directory, *, filename=".scraper.lock"):
    directory.mkdir(parents=True, exist_ok=True)
    directory.chmod(0o700)
    fd = os.open(directory / filename, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError("Facebook profile is already in use") from error
        try:
            yield handle
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _singleton(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISLNK(info.st_mode):
        raise RuntimeError("Unexpected Chromium SingletonLock file")
    return os.readlink(path), info.st_ino, info.st_ctime_ns


def _storage_idle(directory):
    # POSIX locks on the shared volume are visible across Docker PID namespaces.
    for store in ("Local Storage/leveldb", "Session Storage", "Service Worker/Database"):
        try:
            with (directory / "Default" / store / "LOCK").open("rb") as handle:
                fcntl.lockf(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError:
            return False
    return True


def _stale_owner(directory, identity, marker):
    host, _, pid = identity[0].rpartition("-")
    if not host or not re.fullmatch(r"[1-9][0-9]{0,9}", pid) or int(pid) > 2147483647:
        return False
    if (directory / "SingletonSocket").exists():
        return False
    local = socket.gethostname()
    if host == local:
        try:
            os.kill(int(pid), 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        return False
    # Never infer a remote process is dead from a missing local PID or socket.
    marker.seek(0)
    return (
        all(re.fullmatch(r"[0-9a-f]{12}", value) for value in (host, local))
        and marker.read() == json.dumps(identity)
        and _storage_idle(directory)
    )


@contextmanager
def browser_profile_lock(directory):
    # Keep the legacy lock and share a second lock between both collectors.
    with profile_lock(directory), profile_lock(directory, filename=".facebook-browser.lock") as marker:
        path = directory / "SingletonLock"
        identity = _singleton(path)
        if identity is not None:
            if not _stale_owner(directory, identity, marker) or _singleton(path) != identity:
                raise RuntimeError("Facebook profile is already in use or ownership is uncertain")
            path.unlink()
            logging.getLogger(__name__).warning("Removed stale Chromium lock %s", identity[0])

        def remember_owner():
            current = _singleton(path)
            if current and current[0].rpartition("-")[0] == socket.gethostname():
                marker.seek(0)
                marker.truncate()
                marker.write(json.dumps(current))
                marker.flush()

        yield remember_owner


async def seed_profile(context, state_path: Path):
    state = json.loads(state_path.read_text())
    await context.add_cookies(state.get("cookies", []))
    origins = state.get("origins", [])
    if not origins:
        return
    page = await context.new_page()
    try:
        # Bootstrap each origin locally: no HTTP request or authentication action.
        await page.route("**/*", lambda route: route.fulfill(
            status=200, content_type="text/html", body="<html></html>",
        ))
        for item in origins:
            origin = item["origin"]
            if not origin.startswith(("https://", "http://")):
                continue
            await page.goto(origin, wait_until="domcontentloaded")
            await page.evaluate(
                "entries => { for (const e of entries) localStorage.setItem(e.name, e.value); }",
                item.get("localStorage", []),
            )
    finally:
        await page.close()
