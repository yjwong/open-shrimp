"""Which virtiofsd daemons a context's destroy is allowed to kill.

Destroying context ``foo`` once killed every daemon whose command line
contained ``vms/foo``, which includes the daemons serving a running
``foo-bar`` guest.  QEMU does not reconnect to a new virtiofsd, so that
guest's mounts hang and every later session start blocks on them.  These
tests run real processes named ``virtiofsd`` and check which survive.
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import pytest

from open_shrimp import paths
from open_shrimp.sandbox.manager import LibvirtSandboxManager


def _fake_virtiofsd(socket_path: Path) -> subprocess.Popen[bytes]:
    # argv[0] is what /proc/<pid>/cmdline reports, so the process passes
    # the ``endswith("virtiofsd")`` check while actually running Python.
    return subprocess.Popen(
        [
            "virtiofsd", "-c", "import time; time.sleep(60)",
            f"--socket-path={socket_path}",
        ],
        executable=sys.executable,
    )


def _wait_exit(proc: subprocess.Popen[bytes]) -> int | None:
    try:
        return proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        return None


@pytest.fixture
def manager(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> LibvirtSandboxManager:
    paths.init_paths()
    monkeypatch.setattr(paths, "_data_dir", tmp_path / "data")
    mgr = LibvirtSandboxManager()
    mgr._state_dir = tmp_path / "vms"
    return mgr


def test_destroy_spares_a_context_whose_name_extends_it(
    manager: LibvirtSandboxManager,
) -> None:
    target = _fake_virtiofsd(manager._state_dir / "foo" / "fs-1.sock")
    neighbour = _fake_virtiofsd(manager._state_dir / "foo-bar" / "fs-2.sock")
    try:
        manager.destroy_context("foo")

        assert _wait_exit(target) is not None
        time.sleep(0.2)
        assert neighbour.poll() is None
    finally:
        for proc in (target, neighbour):
            proc.kill()
            proc.wait()


def test_stop_all_kills_only_daemons_under_the_state_dir(
    manager: LibvirtSandboxManager, tmp_path: Path,
) -> None:
    ours = _fake_virtiofsd(manager._state_dir / "foo" / "fs-1.sock")
    # Same prefix string, different directory: ``vms-other`` is not under
    # ``vms``.
    foreign = _fake_virtiofsd(tmp_path / "vms-other" / "foo" / "fs-1.sock")
    try:
        manager._stop_all_virtiofsd()

        assert _wait_exit(ours) is not None
        time.sleep(0.2)
        assert foreign.poll() is None
    finally:
        for proc in (ours, foreign):
            proc.kill()
            proc.wait()
