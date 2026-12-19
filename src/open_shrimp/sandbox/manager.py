"""Sandbox manager: global lifecycle, factory, and build logging.

The :class:`SandboxManager` protocol abstracts global sandbox concerns
(backend acquisition, instance naming, runtime cleanup, build logging)
away from the per-instance :class:`~open_shrimp.sandbox.base.Sandbox`
protocol.  Callers interact with a single manager instance threaded
through ``bot_data``; individual sandboxes are obtained via
:meth:`SandboxManager.create_sandbox`.

Use :func:`create_sandbox_managers` to instantiate the correct backends
for the current platform and configuration.
"""

from __future__ import annotations

import logging
import shutil
import tempfile
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from open_shrimp.config import Config, ContextConfig, is_sandboxed, sandbox_backend
from open_shrimp.paths import build_log_dir as _build_log_dir, data_dir as _data_dir
from open_shrimp.sandbox.base import Sandbox

if TYPE_CHECKING:
    from open_shrimp.sandbox.agent_runtime import AgentRuntime

logger = logging.getLogger(__name__)

# Graceful shutdown timeout before falling back to destroy.
_SHUTDOWN_TIMEOUT = 180


# ---------------------------------------------------------------------------
# Global build registry
# ---------------------------------------------------------------------------
# Authoritative source of truth for active builds.  Each
# ``register_build`` / ``unregister_build`` call updates this registry so
# that ``resolve_container_build`` can look up the owning manager without
# iterating managers and guessing based on shared file paths.

_build_registry: dict[str, tuple[Path, SandboxManager]] = {}
_build_registry_lock = threading.Lock()


def register_active_build(
    context_name: str, log_path: Path, manager: SandboxManager,
) -> None:
    """Record an active build in the global registry."""
    with _build_registry_lock:
        _build_registry[context_name] = (log_path, manager)


def unregister_active_build(context_name: str) -> None:
    """Remove a build from the global registry."""
    with _build_registry_lock:
        _build_registry.pop(context_name, None)


def lookup_active_build(
    context_name: str,
) -> tuple[Path, SandboxManager] | None:
    """Look up an active build by context name.

    Returns ``(log_path, manager)`` if the build is registered, else
    ``None``.
    """
    with _build_registry_lock:
        return _build_registry.get(context_name)


def destroy_contexts_background(
    context_names: set[str],
    managers: dict[str, SandboxManager],
    *,
    purge_history: set[str] = frozenset(),
) -> None:
    """Run ``destroy_context`` for each context on all managers in a daemon thread.

    ``destroy_context`` leaves :func:`~open_shrimp.paths.sandbox_state_dir`
    alone, so a removed context's transcripts and agent memory survive and a
    context re-added under the same name resumes them.  Names in
    *purge_history* (only those also in *context_names*) lose that dir too,
    after every manager has stopped the guest sharing it.
    """
    from open_shrimp.paths import sandbox_state_root

    def _run() -> None:
        for ctx_name in context_names:
            logger.info("Cleaning up sandbox resources for removed context '%s'", ctx_name)
            for mgr in managers.values():
                try:
                    mgr.destroy_context(ctx_name)
                except Exception:
                    logger.warning(
                        "Error cleaning up context '%s'", ctx_name,
                        exc_info=True,
                    )
        for ctx_name in context_names & purge_history:
            root = sandbox_state_root()
            path = root / ctx_name
            # A name that is not a single path component would reach
            # outside the root.
            if path.parent != root or ctx_name in ("", ".", ".."):
                logger.warning(
                    "Refusing to purge history for context %r", ctx_name,
                )
                continue
            logger.info("Purging history for removed context '%s'", ctx_name)
            shutil.rmtree(path, ignore_errors=True)

    threading.Thread(target=_run, daemon=True).start()


def _cached_sandbox_for(
    mgr: Any, context_name: str, context: ContextConfig,
    runtime: "AgentRuntime | None",
) -> Sandbox | None:
    """The cached sandbox for *context_name*, running *runtime* as well.

    The sandbox is handed *context*'s ``sandbox`` block first: it was built
    from the config loaded at the time, and a reload since (a new ``memory``,
    say) would otherwise never reach the guest until the process restarts.

    A sandbox already running *runtime* (or asked for no runtime at all) comes
    back otherwise untouched.  One running only a different runtime takes this
    one on too: the guest was laid out for every backend
    (:func:`_runtimes_for_layout`), so the caller's provision pass has only
    the newcomer's CLI left to install in the guest that is already there.
    """
    cached = mgr._sandbox_cache.get(context_name)
    if cached is None:
        return None
    assert context.sandbox is not None
    cached.reconfigure(context.sandbox)
    if runtime is None or runtime.name in cached.runtimes_in_use:
        return cached
    cached.add_runtime(runtime)
    logger.info(
        "Context '%s' on %s now runs %s in one guest",
        context_name, mgr._backend_label,
        ", ".join(sorted(cached.runtimes_in_use)),
    )
    return cached


def _runtimes_for_layout(context_name: str) -> list["AgentRuntime"]:
    """Every backend's runtime for *context_name*, built for its shares alone.

    A guest's share plan is fixed when the guest is defined — one virtiofs
    device per host dir in the libvirt domain XML, one entry in a Lima
    instance's mount list, one 9p share on an HCS compute system.  A share
    that first appears when a context switches backend therefore costs a stop,
    a re-define and a cold boot, taking down whatever was running in the guest
    with it.  Laying every backend's shares out up front makes the plan the
    same whichever backend a context dispatches with, and stable across a
    restart that happens to dispatch the other way round.

    The price is per guest, not per switch: a context that never leaves one
    backend still carries the other's shares — for libvirt, one ``virtiofsd``
    process and a guest mount each, for the life of the VM.  Its CLI is not
    installed until :meth:`Sandbox.add_runtime` takes the runtime into use.

    ``model=None``: none of these is launched, and the one that is arrives
    through ``create_sandbox(runtime=...)`` carrying the context's own model.
    """
    from open_shrimp.backend.factory import get_backend_by_name, known_backends

    layout: list[AgentRuntime] = []
    for name in known_backends():
        try:
            layout.append(get_backend_by_name(name).make_runtime(
                context_name=context_name, model=None,
            ))
        except Exception:
            logger.warning(
                "Backend '%s' could not describe its sandbox shares for "
                "context '%s'; switching to it will re-define the guest",
                name, context_name, exc_info=True,
            )
    return layout


def _register_sandbox(
    mgr: Any, context_name: str, sandbox: Sandbox,
    runtime: "AgentRuntime | None",
) -> Sandbox:
    """Cache *sandbox* as *context_name*'s guest, running *runtime*.

    The guest is laid out for every backend, so taking the caller's runtime
    into use here is what separates "installs its CLI" from "has a share
    waiting for it".
    """
    if runtime is not None:
        sandbox.add_runtime(runtime)
    mgr._sandbox_cache[context_name] = sandbox
    return sandbox


@runtime_checkable
class SandboxManager(Protocol):
    """Manages global sandbox lifecycle and acts as a factory for sandboxes."""

    # -- Instance naming ------------------------------------------------------

    def set_instance_prefix(self, instance_name: str | None) -> None:
        """Configure instance-specific naming for multi-instance deployments."""
        ...

    @property
    def instance_prefix(self) -> str:
        """The current instance prefix (e.g. ``"openshrimp"`` or
        ``"openshrimp-mybot"``)."""
        ...

    # -- Global lifecycle -----------------------------------------------------

    def start_backend(self) -> None:
        """Acquire whatever the backend needs before any sandbox is created.

        Runs once at startup, off the event loop — the bodies block (a
        ``qemu:///session`` connect, a ``limactl`` download).  A backend with
        nothing to acquire leaves it empty.
        """
        ...

    def stop_backend(self) -> None:
        """Release what :meth:`start_backend` acquired."""
        ...

    def stop_all(self) -> None:
        """Stop and remove all managed sandbox runtimes."""
        ...

    # -- Invalidation ----------------------------------------------------------

    def invalidate_sandbox(self, context_name: str) -> None:
        """Evict the cached sandbox for *context_name*.

        Stops the guest and removes it from the cache so
        the next ``create_sandbox`` call builds a fresh instance with
        updated configuration (e.g. new additional directories).
        """
        ...

    def get_active_sandbox(self, context_name: str) -> Sandbox | None:
        """Return the cached sandbox for *context_name*, or ``None``.

        Does not create a new sandbox.  Used by callers that want to
        interact with a sandbox only if it is already running (e.g.
        cleaning up runtime port forwards on ``/clear``).
        """
        ...

    def destroy_context(self, context_name: str) -> None:
        """Permanently destroy all resources for a context.

        Stops the runtime (if running), removes persistent state
        (disk images, cloud-init ISOs, state directories), and
        cleans up any backend-specific resources (libvirt domain
        definitions, Lima instances, HCS compute systems).

        Unlike ``invalidate_sandbox`` which only evicts from cache
        and stops the runtime, this method deletes everything.
        Idempotent — safe to call multiple times.
        """
        ...

    def cleanup_orphans(self, active_contexts: set[str]) -> None:
        """Remove resources for contexts not in *active_contexts*.

        Scans the state directory for context subdirectories and
        destroys any that are not in the active set.  Logs each
        orphan found and cleaned.
        """
        ...

    # -- Factory --------------------------------------------------------------

    def create_sandbox(
        self, context_name: str, context: ContextConfig,
        *, runtime: "AgentRuntime | None" = None,
    ) -> Sandbox:
        """Return a cached or new per-context :class:`Sandbox` instance.

        The same instance is returned for the same *context_name* across
        multiple calls.  The sandbox's lifecycle is independent of
        individual sessions.

        *runtime* is the :class:`AgentRuntime` this call needs hosted.  Its
        :attr:`AgentRuntime.image_bundle` names the guest layout; its
        :attr:`AgentRuntime.launch` (for a :class:`ServedEndpoint`) provides
        the extra host-synced home mounts and the served guest port.  ``None``
        selects the wrapped-CLI default.

        A cached sandbox already hosting *runtime* comes back untouched.  One
        hosting a different runtime takes this one on as well, and the
        caller's provision pass mounts its shares and installs its CLI.
        """
        ...

    # -- Build logging --------------------------------------------------------

    def register_build(self, context_name: str) -> Path:
        """Register an active build, return the log file path."""
        ...

    def unregister_build(self, context_name: str) -> None:
        """Mark a build as no longer active."""
        ...

    def is_build_active(self, context_name: str) -> bool:
        """Check whether a build is currently active."""
        ...

    @property
    def build_log_dir(self) -> Path:
        """Directory containing build log files."""
        ...

    @property
    def state_dir(self) -> Path:
        """Base directory for per-context sandbox state."""
        ...

    def context_state_dir(self, context_name: str) -> Path:
        """Per-context host state directory, the same one this backend's
        :class:`Sandbox` writes its guest artifacts under.

        :meth:`destroy_context` deletes it, so agent homes live elsewhere
        (:func:`~open_shrimp.paths.sandbox_state_dir`).
        """
        ...


# ---------------------------------------------------------------------------
# Lima implementation
# ---------------------------------------------------------------------------


class LimaSandboxManager:
    """Lima-backed :class:`SandboxManager` for macOS VM isolation.

    Uses Lima (Apple Virtualization.framework via the VZ driver) for full
    VM isolation.  The ``limactl`` binary is auto-downloaded on first use.

    ``LimaSandbox`` writes the union of every registered runtime's shares into
    the instance YAML, so both agents have a home in one VM.  Lima fixes the
    mount set when the VM boots, so registering the second runtime costs a
    rewrite of the instance config and a restart — not the delete and rebuild
    a fresh instance would be.
    """

    _backend_label = "Lima"

    def __init__(self) -> None:
        self._instance_prefix = "openshrimp"
        self._limactl_path: str | None = None
        self._sandbox_cache: dict[str, Sandbox] = {}

        self._active_builds: dict[str, Path] = {}
        self._active_builds_lock = threading.Lock()

        self._build_log_dir = _build_log_dir()
        # The dir ``lima_helpers.state_dir_for`` hands each LimaSandbox, not a
        # manager-private one: the agent homes and the task-output dirs the
        # terminal mini app reads live under it.
        self._state_dir = _data_dir() / "lima-state"

    # -- Instance naming ------------------------------------------------------

    def set_instance_prefix(self, instance_name: str | None) -> None:
        if instance_name:
            self._instance_prefix = f"openshrimp-{instance_name}"
        else:
            self._instance_prefix = "openshrimp"

    @property
    def instance_prefix(self) -> str:
        return self._instance_prefix

    # -- Global lifecycle -----------------------------------------------------

    def start_backend(self) -> None:
        """Ensure limactl binary is available (auto-download if needed)."""
        from open_shrimp.sandbox.lima_helpers import ensure_limactl_sync

        self._limactl_path = ensure_limactl_sync()

    def stop_backend(self) -> None:
        pass

    def stop_all(self) -> None:
        """Stop all OpenShrimp-managed Lima instances."""
        if self._limactl_path is None:
            self._sandbox_cache.clear()
            return

        from open_shrimp.sandbox.lima_helpers import (
            limactl_list_json,
            limactl_stop,
            _lima_env,
        )

        prefix = self._instance_prefix + "-"
        for inst in limactl_list_json(self._limactl_path):
            name = inst.get("name", "")
            if not name.startswith(prefix):
                continue
            if inst.get("status") == "Running":
                limactl_stop(self._limactl_path, name)
                logger.info("Stopped Lima instance %s", name)

        self._sandbox_cache.clear()

    # -- Invalidation ----------------------------------------------------------

    def invalidate_sandbox(self, context_name: str) -> None:
        cached = self._sandbox_cache.pop(context_name, None)
        if cached is not None:
            try:
                cached.stop()
            except Exception:
                logger.debug("Error stopping Lima sandbox %s", context_name, exc_info=True)
            logger.info("Invalidated Lima sandbox for context '%s'", context_name)

    def get_active_sandbox(self, context_name: str) -> Sandbox | None:
        return self._sandbox_cache.get(context_name)

    def destroy_context(self, context_name: str) -> None:
        self.invalidate_sandbox(context_name)

        # Delete the Lima instance via limactl (handles stop + delete).
        if self._limactl_path is not None:
            from open_shrimp.sandbox.lima_helpers import (
                instance_name as _instance_name,
                limactl_delete,
            )
            inst_name = _instance_name(context_name, self._instance_prefix)
            try:
                limactl_delete(self._limactl_path, inst_name)
                logger.info("Deleted Lima instance %s", inst_name)
            except Exception:
                logger.debug(
                    "Failed to delete Lima instance %s", inst_name,
                    exc_info=True,
                )

        shutil.rmtree(self._state_dir / context_name, ignore_errors=True)

        self.unregister_build(context_name)
        logger.info("Destroyed Lima resources for context '%s'", context_name)

    def cleanup_orphans(self, active_contexts: set[str]) -> None:
        seen: set[str] = set()

        if self._state_dir.exists():
            for child in self._state_dir.iterdir():
                if child.is_dir() and child.name not in active_contexts:
                    seen.add(child.name)

        for orphan in seen:
            logger.info("Orphan Lima context found: %s", orphan)
            self.destroy_context(orphan)

    # -- Factory --------------------------------------------------------------

    def create_sandbox(
        self, context_name: str, context: ContextConfig,
        *, runtime: "AgentRuntime | None" = None,
    ) -> Sandbox:
        cached = _cached_sandbox_for(self, context_name, context, runtime)
        if cached is not None:
            return cached

        if self._limactl_path is None:
            raise RuntimeError(
                "Lima not available — either start_backend() was not called "
                "or limactl could not be downloaded. Install with: "
                "brew install lima"
            )
        assert context.sandbox is not None

        from open_shrimp.sandbox.lima import LimaSandbox

        # The runtime is forwarded whole: its bundle carries the in-guest
        # installer and the task-tmp layout, and a served-endpoint launch's
        # extra home/data dirs are host-synced into the guest.
        sandbox = LimaSandbox(
            context_name=context_name,
            config=context.sandbox,
            project_dir=context.directory,
            limactl_path=self._limactl_path,
            additional_directories=context.additional_directories or None,
            instance_prefix=self._instance_prefix,
            computer_use=context.sandbox.computer_use,
            guest_os=context.sandbox.guest_os,
            runtimes=_runtimes_for_layout(context_name),
        )
        return _register_sandbox(self, context_name, sandbox, runtime)

    # -- Build logging --------------------------------------------------------

    def register_build(self, context_name: str) -> Path:
        self._build_log_dir.mkdir(parents=True, exist_ok=True)
        log_path = self._build_log_dir / f"{context_name}.log"
        log_path.write_bytes(b"")
        with self._active_builds_lock:
            self._active_builds[context_name] = log_path
        register_active_build(context_name, log_path, self)
        logger.info(
            "Registered build log for context '%s': %s",
            context_name, log_path,
        )
        return log_path

    def unregister_build(self, context_name: str) -> None:
        with self._active_builds_lock:
            self._active_builds.pop(context_name, None)
        unregister_active_build(context_name)
        logger.info("Unregistered build for context '%s'", context_name)

        log_path = self._build_log_dir / f"{context_name}.log"

        def _cleanup() -> None:
            try:
                log_path.unlink(missing_ok=True)
            except Exception:
                pass

        timer = threading.Timer(3600, _cleanup)
        timer.daemon = True
        timer.start()

    def is_build_active(self, context_name: str) -> bool:
        with self._active_builds_lock:
            return context_name in self._active_builds

    @property
    def build_log_dir(self) -> Path:
        return self._build_log_dir

    @property
    def state_dir(self) -> Path:
        return self._state_dir

    def context_state_dir(self, context_name: str) -> Path:
        return self._state_dir / context_name


# ---------------------------------------------------------------------------
# Libvirt implementation
# ---------------------------------------------------------------------------


class LibvirtSandboxManager:
    """Libvirt/QEMU-backed :class:`SandboxManager` implementation.

    Manages VM lifecycle via ``qemu:///session`` (rootless libvirt).
    One persistent ``libvirt.virConnect`` connection for the process lifetime.

    ``LibvirtSandbox._shared_dirs_and_overrides`` unions every registered
    runtime's shares, so both agents have a home in one domain.  Registering
    the second one grows the domain's virtiofs tag set, which the drift check
    pays for with one restart; nothing persists the hosted set, so a process
    that starts against an already-running domain pays it again.
    """

    _backend_label = "libvirt"

    def __init__(self) -> None:
        self._instance_prefix = "openshrimp"
        self._conn: "libvirt.virConnect | None" = None  # type: ignore[name-defined]
        self._sandbox_cache: dict[str, Sandbox] = {}

        self._active_builds: dict[str, Path] = {}
        self._active_builds_lock = threading.Lock()

        self._build_log_dir = _build_log_dir()
        self._state_dir = _data_dir() / "vms"

    # -- Instance naming ------------------------------------------------------

    def set_instance_prefix(self, instance_name: str | None) -> None:
        if instance_name:
            self._instance_prefix = f"openshrimp-{instance_name}"
        else:
            self._instance_prefix = "openshrimp"

    @property
    def instance_prefix(self) -> str:
        return self._instance_prefix

    # -- Global lifecycle -----------------------------------------------------

    def start_backend(self) -> None:
        """Open a persistent connection to ``qemu:///session``.

        Also ensures a suitable virtiofsd binary is available,
        downloading one from GitHub releases if the system version
        is missing or too old.

        Nothing outlives a crash: libvirt session domains die with the user
        session, and domain names are tracked for cleanup.
        """
        # Ensure virtiofsd is available (auto-download if needed).
        from open_shrimp.sandbox.libvirt_helpers import ensure_virtiofsd

        try:
            ensure_virtiofsd()
        except Exception:
            logger.warning(
                "virtiofsd not available — VMs will fall back to 9p "
                "filesystem sharing (slower)",
                exc_info=True,
            )

        try:
            import libvirt
        except ImportError as e:
            # The remedy rides on the exception, not only in the log: a caller
            # rendering ``str(exc)`` would otherwise get "No module named
            # 'libvirt'", which names the symptom and no way out of it.
            from open_shrimp.sandbox.libvirt_helpers import (
                LIBVIRT_INSTALL_REMEDY,
            )

            raise ImportError(
                f"libvirt-python not installed — {LIBVIRT_INSTALL_REMEDY}"
            ) from e

        try:
            import libvirtaio
            import asyncio

            # Register libvirt events on the asyncio event loop if one is
            # running.  This is non-blocking; individual API calls are fast
            # local socket RPCs (~sub-10ms) so true async/await isn't needed.
            try:
                loop = asyncio.get_running_loop()
                libvirtaio.virEventRegisterAsyncIOImpl(loop)
            except RuntimeError:
                # No running event loop — skip async registration.
                pass
        except ImportError:
            pass

        self._conn = libvirt.open("qemu:///session")
        if self._conn is None:
            raise RuntimeError("Failed to connect to qemu:///session")
        logger.info("Connected to qemu:///session")

    def stop_backend(self) -> None:
        """Close the libvirt connection."""
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None
            logger.info("Closed qemu:///session connection")

    def stop_all(self) -> None:
        """Gracefully shutdown all openshrimp-* domains (with destroy fallback)."""
        if self._conn is None:
            return

        import libvirt
        import time

        prefix = self._instance_prefix + "-"
        try:
            domains = self._conn.listAllDomains()
        except libvirt.libvirtError:
            return

        # Send ACPI shutdown to all active domains first.
        pending: list[tuple[object, str]] = []
        for domain in domains:
            name = domain.name()
            if not name.startswith(prefix):
                continue

            if not domain.isActive():
                continue

            try:
                domain.shutdown()
                logger.info("Sent ACPI shutdown to %s", name)
                pending.append((domain, name))
            except libvirt.libvirtError:
                try:
                    domain.destroy()
                except libvirt.libvirtError:
                    pass
                logger.info("Force-destroyed %s", name)

        # Wait for all domains to shut down in parallel.
        deadline = time.monotonic() + _SHUTDOWN_TIMEOUT
        while pending and time.monotonic() < deadline:
            still_alive: list[tuple[object, str]] = []
            for domain, name in pending:
                try:
                    if domain.isActive():
                        still_alive.append((domain, name))
                    else:
                        logger.info("Domain %s shut down", name)
                except libvirt.libvirtError:
                    logger.info("Domain %s shut down", name)
            pending = still_alive
            if pending:
                time.sleep(0.5)

        # Force-destroy any remaining domains.
        for domain, name in pending:
            try:
                domain.destroy()
                logger.warning("Force-destroyed %s after timeout", name)
            except libvirt.libvirtError:
                pass

        self._sandbox_cache.clear()

        # Kill any orphaned virtiofsd processes whose sockets live under
        # our state directory.
        self._stop_all_virtiofsd()

    def _stop_all_virtiofsd(self) -> None:
        """Kill virtiofsd processes with socket paths under our state dir."""
        self._stop_virtiofsd_for(self._state_dir)

    def _stop_virtiofsd_for(self, state_dir: Path) -> None:
        """Kill virtiofsd processes whose ``--socket-path`` is under *state_dir*.

        The match is by path component: a substring match on ``vms/foo``
        would also kill the daemons serving a running ``vms/foo-bar``
        guest, whose virtiofs mounts then hang until it is restarted —
        QEMU does not reconnect to a new virtiofsd.

        Walks ``/proc`` directly instead of shelling out to ``pgrep``.
        """
        import os
        import signal

        proc = Path("/proc")
        for entry in proc.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                cmdline = (entry / "cmdline").read_bytes()
            except (OSError, PermissionError):
                continue
            # /proc/<pid>/cmdline uses \0 as separator.
            parts = cmdline.decode(errors="replace").split("\0")
            if not parts or not parts[0].endswith("virtiofsd"):
                continue
            if not any(
                arg.startswith("--socket-path=")
                and Path(arg.removeprefix("--socket-path=")).is_relative_to(state_dir)
                for arg in parts
            ):
                continue
            try:
                pid = int(entry.name)
                os.kill(pid, signal.SIGTERM)
                logger.info("Sent SIGTERM to orphaned virtiofsd (pid=%d)", pid)
            except (ProcessLookupError, PermissionError):
                pass

    # -- Invalidation ----------------------------------------------------------

    def invalidate_sandbox(self, context_name: str) -> None:
        cached = self._sandbox_cache.pop(context_name, None)
        if cached is not None:
            try:
                cached.stop()
            except Exception:
                logger.debug("Error stopping libvirt sandbox %s", context_name, exc_info=True)
            logger.info("Invalidated libvirt sandbox for context '%s'", context_name)

    def get_active_sandbox(self, context_name: str) -> Sandbox | None:
        return self._sandbox_cache.get(context_name)

    def destroy_context(self, context_name: str) -> None:
        self.invalidate_sandbox(context_name)

        # Destroy + undefine the libvirt domain.
        if self._conn is not None:
            try:
                import libvirt
            except ImportError:
                pass
            else:
                from open_shrimp.sandbox.libvirt_helpers import domain_name
                dom_name = domain_name(context_name, self._instance_prefix)
                try:
                    dom = self._conn.lookupByName(dom_name)
                    if dom.isActive():
                        dom.destroy()
                    dom.undefine()
                    logger.info("Undefined libvirt domain %s", dom_name)
                except libvirt.libvirtError:
                    logger.debug("Domain %s not found or already gone", dom_name)

        state_path = self._state_dir / context_name
        self._stop_virtiofsd_for(state_path)
        shutil.rmtree(state_path, ignore_errors=True)

        self.unregister_build(context_name)
        logger.info("Destroyed libvirt resources for context '%s'", context_name)

    def cleanup_orphans(self, active_contexts: set[str]) -> None:
        if not self._state_dir.exists():
            return
        for child in self._state_dir.iterdir():
            if child.is_dir() and child.name not in active_contexts:
                logger.info("Orphan libvirt context found: %s", child.name)
                self.destroy_context(child.name)

    # -- Factory --------------------------------------------------------------

    def create_sandbox(
        self, context_name: str, context: ContextConfig,
        *, runtime: "AgentRuntime | None" = None,
    ) -> Sandbox:
        cached = _cached_sandbox_for(self, context_name, context, runtime)
        if cached is not None:
            return cached

        if self._conn is None:
            raise RuntimeError(
                "Libvirt connection not available — either start_backend() was "
                "not called or libvirt-python is not installed. Install with: "
                "pip install libvirt-python"
            )
        assert context.sandbox is not None

        from open_shrimp.sandbox.libvirt import LibvirtSandbox

        # The runtime is forwarded whole: its bundle carries the in-guest
        # installer and the task-tmp layout, and a served-endpoint launch's
        # extra home/data dirs are host-synced into the guest.
        sandbox = LibvirtSandbox(
            context_name=context_name,
            config=context.sandbox,
            project_dir=context.directory,
            conn=self._conn,
            additional_directories=context.additional_directories or None,
            instance_prefix=self._instance_prefix,
            computer_use=context.sandbox.computer_use,
            virgl=context.sandbox.virgl,
            phone_use=context.sandbox.phone_use,
            runtimes=_runtimes_for_layout(context_name),
        )
        return _register_sandbox(self, context_name, sandbox, runtime)

    # -- Build logging --------------------------------------------------------

    def register_build(self, context_name: str) -> Path:
        self._build_log_dir.mkdir(parents=True, exist_ok=True)
        log_path = self._build_log_dir / f"{context_name}.log"
        log_path.write_bytes(b"")
        with self._active_builds_lock:
            self._active_builds[context_name] = log_path
        register_active_build(context_name, log_path, self)
        logger.info(
            "Registered build log for context '%s': %s",
            context_name, log_path,
        )
        return log_path

    def unregister_build(self, context_name: str) -> None:
        with self._active_builds_lock:
            self._active_builds.pop(context_name, None)
        unregister_active_build(context_name)
        logger.info("Unregistered build for context '%s'", context_name)

        log_path = self._build_log_dir / f"{context_name}.log"

        def _cleanup() -> None:
            try:
                log_path.unlink(missing_ok=True)
            except Exception:
                pass

        timer = threading.Timer(3600, _cleanup)
        timer.daemon = True
        timer.start()

    def is_build_active(self, context_name: str) -> bool:
        with self._active_builds_lock:
            return context_name in self._active_builds

    @property
    def build_log_dir(self) -> Path:
        return self._build_log_dir

    @property
    def state_dir(self) -> Path:
        return self._state_dir

    def context_state_dir(self, context_name: str) -> Path:
        return self._state_dir / context_name


# ---------------------------------------------------------------------------
# HCS implementation (Windows)
# ---------------------------------------------------------------------------


class HcsSandboxManager:
    """Host Compute Service–backed :class:`SandboxManager` for native Windows.

    One HCS compute system per context, cached by ``context_name``.  The
    per-instance :class:`~open_shrimp.sandbox.hcs.HcsSandbox` refuses to
    construct off Windows, so importing this manager elsewhere is harmless.

    The 9p share list is a union over the registered runtimes, one home share
    each.  It still goes into ``create_compute_system`` at boot, so a runtime
    that joins a live guest costs the reboot ``ensure_running`` takes when it
    finds the guest missing a share the plan wants — not the rebuild that
    reinstalls both CLIs into a fresh rootfs.
    """

    _backend_label = "HCS"

    def __init__(self) -> None:
        self._instance_prefix = "openshrimp"
        self._sandbox_cache: dict[str, Sandbox] = {}

        self._active_builds: dict[str, Path] = {}
        self._active_builds_lock = threading.Lock()

        self._build_log_dir = _build_log_dir()
        self._state_dir = _data_dir() / "hcs"

    # -- Instance naming ------------------------------------------------------

    def set_instance_prefix(self, instance_name: str | None) -> None:
        if instance_name:
            self._instance_prefix = f"openshrimp-{instance_name}"
        else:
            self._instance_prefix = "openshrimp"

    @property
    def instance_prefix(self) -> str:
        return self._instance_prefix

    # -- Global lifecycle -----------------------------------------------------

    def start_backend(self) -> None:
        """Nothing to acquire — HCS compute systems are enumerable by Owner
        and terminated explicitly."""

    def stop_backend(self) -> None:
        pass

    def stop_all(self) -> None:
        for sandbox in list(self._sandbox_cache.values()):
            try:
                sandbox.stop()
            except Exception:
                logger.debug("Error stopping HCS sandbox", exc_info=True)
        self._sandbox_cache.clear()

    # -- Invalidation ----------------------------------------------------------

    def invalidate_sandbox(self, context_name: str) -> None:
        cached = self._sandbox_cache.pop(context_name, None)
        if cached is not None:
            try:
                cached.stop()
            except Exception:
                logger.debug("Error stopping HCS sandbox %s", context_name, exc_info=True)
            logger.info("Invalidated HCS sandbox for context '%s'", context_name)

    def get_active_sandbox(self, context_name: str) -> Sandbox | None:
        return self._sandbox_cache.get(context_name)

    def destroy_context(self, context_name: str) -> None:
        cached = self._sandbox_cache.get(context_name)
        if cached is not None and hasattr(cached, "destroy"):
            try:
                cached.destroy()
            except Exception:
                logger.debug("Error destroying HCS sandbox %s", context_name, exc_info=True)
        self.invalidate_sandbox(context_name)

        shutil.rmtree(self._state_dir / context_name, ignore_errors=True)
        self.unregister_build(context_name)
        logger.info("Destroyed HCS resources for context '%s'", context_name)

    def cleanup_orphans(self, active_contexts: set[str]) -> None:
        if not self._state_dir.exists():
            return
        for child in self._state_dir.iterdir():
            if child.is_dir() and child.name not in active_contexts:
                logger.info("Orphan HCS context found: %s", child.name)
                self.destroy_context(child.name)

    # -- Factory --------------------------------------------------------------

    def create_sandbox(
        self, context_name: str, context: ContextConfig,
        *, runtime: "AgentRuntime | None" = None,
    ) -> Sandbox:
        cached = _cached_sandbox_for(self, context_name, context, runtime)
        if cached is not None:
            return cached

        assert context.sandbox is not None

        from open_shrimp.sandbox.hcs import HcsSandbox

        sandbox = HcsSandbox(
            context_name=context_name,
            config=context.sandbox,
            project_dir=context.directory,
            state_dir=self._state_dir / context_name,
            additional_directories=context.additional_directories or None,
            instance_prefix=self._instance_prefix,
            runtimes=_runtimes_for_layout(context_name),
        )
        return _register_sandbox(self, context_name, sandbox, runtime)

    # -- Build logging --------------------------------------------------------

    def register_build(self, context_name: str) -> Path:
        self._build_log_dir.mkdir(parents=True, exist_ok=True)
        log_path = self._build_log_dir / f"{context_name}.log"
        log_path.write_bytes(b"")
        with self._active_builds_lock:
            self._active_builds[context_name] = log_path
        register_active_build(context_name, log_path, self)
        logger.info(
            "Registered build log for context '%s': %s", context_name, log_path,
        )
        return log_path

    def unregister_build(self, context_name: str) -> None:
        with self._active_builds_lock:
            self._active_builds.pop(context_name, None)
        unregister_active_build(context_name)
        logger.info("Unregistered build for context '%s'", context_name)

        log_path = self._build_log_dir / f"{context_name}.log"

        def _cleanup() -> None:
            try:
                log_path.unlink(missing_ok=True)
            except Exception:
                pass

        timer = threading.Timer(3600, _cleanup)
        timer.daemon = True
        timer.start()

    def is_build_active(self, context_name: str) -> bool:
        with self._active_builds_lock:
            return context_name in self._active_builds

    @property
    def build_log_dir(self) -> Path:
        return self._build_log_dir

    @property
    def state_dir(self) -> Path:
        return self._state_dir

    def context_state_dir(self, context_name: str) -> Path:
        return self._state_dir / context_name


# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------


def referenced_backends(config: Config) -> set[str]:
    """Return the backend names referenced by sandboxed contexts in *config*.

    The plural of :func:`~open_shrimp.config.sandbox_backend`, and built from
    it: which managers get built and which prerequisites get checked must not
    be able to disagree about what backend a context is on.
    """
    return {
        sandbox_backend(ctx)
        for ctx in config.contexts.values()
        if is_sandboxed(ctx)
    }


_MANAGER_FACTORIES: dict[str, type[SandboxManager]] = {
    "libvirt": LibvirtSandboxManager,
    "lima": LimaSandboxManager,
    "hcs": HcsSandboxManager,
}


def create_sandbox_manager(backend: str) -> SandboxManager:
    """Instantiate a single :class:`SandboxManager` for *backend*."""
    try:
        return _MANAGER_FACTORIES[backend]()
    except KeyError:
        raise ValueError(f"Unknown sandbox backend: {backend!r}") from None


def create_sandbox_managers(config: Config) -> dict[str, SandboxManager]:
    """Instantiate one :class:`SandboxManager` per backend used in the config.

    One manager per backend that at least one context actually references; a
    config with no sandboxed context gets none.

    Returns:
        A dict mapping backend name to its :class:`SandboxManager` instance.
    """
    return {
        backend: create_sandbox_manager(backend)
        for backend in _MANAGER_FACTORIES
        if backend in referenced_backends(config)
    }
