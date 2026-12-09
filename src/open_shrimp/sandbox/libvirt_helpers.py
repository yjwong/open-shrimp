"""Libvirt/QEMU helpers for VM-based sandbox isolation.

Provides domain XML generation, SSH key management, virtiofsd lifecycle,
cloud-init ISO creation, qcow2 overlay management, and the CLI wrapper
script for SSH-based Claude CLI execution inside KVM virtual machines.

Uses ``qemu:///session`` (rootless libvirt) — no root privileges required
after initial system package installation.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import socket
import stat
import subprocess
import tempfile
import textwrap
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from xml.etree import ElementTree as ET

from open_shrimp.config import SandboxConfig
from open_shrimp.paths import data_dir as _data_dir
from open_shrimp.sandbox.prefetch import (
    ProgressFn,
    exclusive,
    file_sha256,
    staging_path,
    stream_to_file,
    sweep_staging,
)
from open_shrimp.sandbox.skill_paths import (
    SANDBOX_HOME,
    SANDBOX_UID,
    SANDBOX_USER,
)

logger = logging.getLogger(__name__)

# What an operator has to install before this backend can run at all.  Written
# once because two places speak it — the manager, when the binding is missing
# at startup, and ``doctor``'s prerequisite check — and an operator who reads
# both must not be told two different things.
LIBVIRT_INSTALL_REMEDY = (
    "install it with: pip install libvirt-python  (and: sudo apt install "
    "libvirt-daemon qemu-system-x86)"
)


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

DEFAULT_BASE_IMAGE_URL = (
    "https://cloud-images.ubuntu.com/resolute/current/"
    "resolute-server-cloudimg-amd64.img"
)
#: Carries the release so a cache filled by an older release misses.  The
#: older file stays on disk: existing overlays name it as their backing file.
DEFAULT_BASE_IMAGE_NAME = "ubuntu-26.04-cloud.img"

#: Ubuntu publishes one ``sha256sum`` listing covering every artifact in the
#: image directory.  Derived from the image URL rather than written out again,
#: so the listing consulted is always the one beside the file fetched.
DEFAULT_BASE_IMAGE_SUMS_URL = (
    DEFAULT_BASE_IMAGE_URL.rsplit("/", 1)[0] + "/SHA256SUMS"
)

def _vm_state_dir() -> Path:
    return _data_dir() / "vms"


def _images_dir() -> Path:
    return _data_dir() / "images"


def base_image_path() -> Path:
    """Where the default cloud image is cached.

    Public because a caller pre-fetching it has to know whether it is already
    there and which filesystem it would land on.
    """
    return _images_dir() / DEFAULT_BASE_IMAGE_NAME


def managed_virtiofsd_path() -> Path:
    """Where the managed virtiofsd binary is downloaded to."""
    return _data_dir() / "bin" / "virtiofsd"


_DOMAIN_PREFIX = "openshrimp"


# ---------------------------------------------------------------------------
# Path helpers
# ---------------------------------------------------------------------------


def state_dir_for(context_name: str) -> Path:
    """Return the per-context state directory for VM artifacts."""
    return _vm_state_dir() / context_name


def domain_name(context_name: str, instance_prefix: str = _DOMAIN_PREFIX) -> str:
    """Return the libvirt domain name for a context."""
    return f"{instance_prefix}-{context_name}"


# ---------------------------------------------------------------------------
# virtiofsd discovery
# ---------------------------------------------------------------------------


_MIN_VIRTIOFSD_VERSION = (1, 11, 0)
"""Minimum virtiofsd version required.

v1.10.0 (shipped in Ubuntu Noble) has a vring notification deadlock:
after a transient ``process_queue_*()`` error, notifications are never
re-enabled, so the guest blocks forever.  Fixed in v1.11.0 (dbfe3c4).
"""

_MANAGED_VIRTIOFSD_BUILD = "openshrimp.1"
"""Build metadata expected on OpenShrimp-managed patched virtiofsd binaries."""


def _parse_virtiofsd_version(path: str) -> tuple[int, ...] | None:
    """Run ``virtiofsd --version`` and parse the version tuple."""
    try:
        result = subprocess.run(
            [path, "--version"], capture_output=True, text=True, timeout=5,
        )
        # Output: "virtiofsd 1.13.3" or "virtiofsd 1.13.3+openshrimp.1".
        match = re.search(
            r"\b(\d+)\.(\d+)\.(\d+)(?:[-+][^\s]+)?\b", result.stdout,
        )
        if match:
            return tuple(int(p) for p in match.groups())
    except Exception:
        pass
    return None


def _virtiofsd_has_managed_build(path: str) -> bool:
    """Return whether ``path`` is the OpenShrimp-patched managed build."""
    try:
        result = subprocess.run(
            [path, "--version"], capture_output=True, text=True, timeout=5,
        )
    except Exception:
        return False
    return _MANAGED_VIRTIOFSD_BUILD in result.stdout


def find_managed_virtiofsd() -> str | None:
    """Return the managed patched virtiofsd binary if present and usable.

    Public because it is exactly what ``ensure_virtiofsd`` accepts without
    downloading: a caller asking whether a fetch is still owed must ask the
    same question, and ``find_virtiofsd`` is wider — it also answers with a
    system binary that ``ensure_virtiofsd`` would replace.
    """
    managed = managed_virtiofsd_path()
    if not (managed.is_file() and os.access(str(managed), os.X_OK)):
        return None

    managed_path = str(managed)
    ver = _parse_virtiofsd_version(managed_path)
    if (
        ver is not None
        and ver >= _MIN_VIRTIOFSD_VERSION
        and _virtiofsd_has_managed_build(managed_path)
    ):
        return managed_path

    logger.warning(
        "Ignoring stale managed virtiofsd at %s; expected version >= %s "
        "with %s build metadata",
        managed,
        ".".join(str(v) for v in _MIN_VIRTIOFSD_VERSION),
        _MANAGED_VIRTIOFSD_BUILD,
    )
    return None


def _find_system_virtiofsd() -> str | None:
    """Return a system virtiofsd binary meeting the minimum version."""
    candidates: list[str] = []
    path = shutil.which("virtiofsd")
    if path:
        candidates.append(path)
    for system_path in (
        "/usr/libexec/virtiofsd",
        "/usr/lib/qemu/virtiofsd",
    ):
        if os.path.isfile(system_path) and os.access(system_path, os.X_OK):
            candidates.append(system_path)

    for candidate in candidates:
        ver = _parse_virtiofsd_version(candidate)
        if ver is not None and ver >= _MIN_VIRTIOFSD_VERSION:
            return candidate
    return None


def find_virtiofsd() -> str | None:
    """Locate the virtiofsd binary.

    Prefers the managed binary in ``~/.local/share/openshrimp/bin/`` when
    it carries OpenShrimp's patch marker, then falls back to ``$PATH`` and
    known system locations — but only if they meet the minimum version
    requirement.

    Returns:
        Absolute path to virtiofsd, or ``None`` if not found.
    """
    # 1. Managed binary (auto-downloaded, always preferred).
    managed = find_managed_virtiofsd()
    if managed is not None:
        return managed

    # 2. $PATH and known system locations — version-gated.
    system = _find_system_virtiofsd()
    if system is not None:
        return system

    # 3. If system versions are too old, return None so the caller can
    #    trigger an auto-download or show an error.
    return None


_VIRTIOFSD_DOWNLOAD_BASE = (
    "https://github.com/yjwong/open-shrimp/releases/latest/download"
)

_VIRTIOFSD_BINARY_MAP: dict[str, str] = {
    "x86_64": "virtiofsd-linux-x86_64",
    "aarch64": "virtiofsd-linux-aarch64",
}


#: Room for a slow link on the checksum listing, which is small.
_SUMS_TIMEOUT = 60


def _stream_download(
    url: str,
    dest: Path,
    *,
    progress: ProgressFn | None = None,
    verify: Callable[[Path], None] | None = None,
) -> None:
    """Fetch *url* to *dest* through a per-process temporary file.

    The body lands through a staging file and one ``os.replace``, so *dest*
    is either absent or complete — a truncated image left at the cached path
    would be adopted by every later run as if it were whole.  *verify* runs
    against the staging file before the rename, so an artifact that fails its
    checksum is a failed download rather than a cached corruption.

    Callers hold :func:`exclusive` over *dest* around this, which is what
    makes the sweep of abandoned staging files safe.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    sweep_staging(dest)
    tmp = staging_path(dest)
    try:
        stream_to_file(url, tmp, progress=progress)
        if verify is not None:
            verify(tmp)
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)


def _verify_sha256(path: Path, *, sums_url: str, filename: str) -> None:
    """Check *path* against the digest published for *filename* at *sums_url*.

    A listing that carries no line for the artifact is an error rather than
    an unverified install: the artifact and its digest are published
    together, so a missing line means the file fetched is not the one this
    code expects.

    This is trust-on-first-use over TLS.  It catches a truncated download and
    two fetchers interleaved into one file; it does not catch a release
    replaced at the source, which would carry a matching digest.
    """
    try:
        with urllib.request.urlopen(sums_url, timeout=_SUMS_TIMEOUT) as resp:
            listing = resp.read().decode("ascii", "replace")
    except (OSError, urllib.error.URLError) as exc:
        raise RuntimeError(
            f"Downloaded {filename} but could not fetch its checksum from "
            f"{sums_url}: {exc}"
        ) from exc

    expected = None
    for line in listing.splitlines():
        fields = line.split()
        # ``sha256sum`` writes "<hex>  <name>", and marks a binary-mode digest
        # with a "*" against the name.
        if len(fields) == 2 and fields[1].lstrip("*") == filename:
            expected = fields[0]
            break
    if expected is None:
        raise RuntimeError(
            f"Downloaded {filename} but {sums_url} publishes no checksum for "
            "it. The artifact is not the one this release expects; report it."
        )

    actual = file_sha256(path)
    if actual != expected:
        raise RuntimeError(
            f"Checksum mismatch on {filename}: expected {expected}, got "
            f"{actual}. The download is corrupt or the artifact was replaced "
            "mid-fetch; retry, and if it persists report it."
        )


def _download_virtiofsd(*, progress: ProgressFn | None = None) -> str:
    """Download the virtiofsd binary for this platform.

    Synchronous — called from ``start_backend()`` which runs before any
    async code.

    Returns:
        Absolute path to the downloaded binary.

    Raises:
        RuntimeError: If the platform is unsupported or download fails.
    """
    import platform as _platform

    machine = _platform.machine()
    binary_name = _VIRTIOFSD_BINARY_MAP.get(machine)
    if binary_name is None:
        min_version = ".".join(str(v) for v in _MIN_VIRTIOFSD_VERSION)
        raise RuntimeError(
            f"No pre-built virtiofsd for {_platform.system()} {machine}. "
            f"Please install virtiofsd >= {min_version} manually."
        )

    target = managed_virtiofsd_path()
    url = f"{_VIRTIOFSD_DOWNLOAD_BASE}/{binary_name}"

    logger.info("Downloading virtiofsd from %s ...", url)
    _stream_download(
        url,
        target,
        progress=progress,
        verify=lambda staged: _verify_sha256(
            staged, sums_url=f"{url}.sha256", filename=binary_name,
        ),
    )

    target.chmod(target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    logger.info("virtiofsd %s downloaded to %s", binary_name, target)
    return str(target)


def ensure_virtiofsd(*, progress: ProgressFn | None = None) -> str:
    """Find or download virtiofsd, returning the binary path.

    Called during libvirt sandbox manager startup to guarantee a
    working virtiofsd is available before any VM is started.

    *progress* is called per chunk while a download is in flight; a binary
    already in place reports nothing.

    Returns:
        Absolute path to a virtiofsd binary meeting the minimum version.

    Raises:
        RuntimeError: If virtiofsd cannot be found or downloaded.
    """
    managed = find_managed_virtiofsd()
    if managed is not None:
        return managed

    logger.warning(
        "No patched OpenShrimp virtiofsd >= %s found — downloading from "
        "GitHub releases...",
        ".".join(str(v) for v in _MIN_VIRTIOFSD_VERSION),
    )
    try:
        with exclusive(
            managed_virtiofsd_path(),
            on_wait=lambda: logger.info(
                "Another download of virtiofsd is already running — waiting "
                "for it.",
            ),
        ):
            # Re-checked under the lock: a fetcher we blocked on may have
            # landed the binary while we waited.
            managed = find_managed_virtiofsd()
            if managed is not None:
                return managed
            return _download_virtiofsd(progress=progress)
    except Exception:
        system = _find_system_virtiofsd()
        if system is not None:
            logger.warning(
                "Falling back to system virtiofsd at %s; paths on mount "
                "points containing spaces may fail without the OpenShrimp "
                "patch",
                system,
            )
            return system
        raise


# ---------------------------------------------------------------------------
# SSH key management
# ---------------------------------------------------------------------------


def ensure_ssh_key(sdir: Path) -> tuple[Path, Path]:
    """Generate an SSH key pair if one doesn't exist.

    Returns:
        (private_key_path, public_key_path)
    """
    sdir.mkdir(parents=True, mode=0o700, exist_ok=True)
    # Ensure the directory permissions are correct even if it already existed.
    sdir.chmod(0o700)

    private = sdir / "ssh_key"
    public = sdir / "ssh_key.pub"

    if private.exists() and public.exists():
        return private, public

    subprocess.run(
        ["ssh-keygen", "-t", "ed25519", "-f", str(private), "-N", ""],
        check=True,
        capture_output=True,
    )
    # Ensure restrictive permissions.
    private.chmod(0o600)
    logger.info("Generated SSH key pair at %s", private)
    return private, public


# ---------------------------------------------------------------------------
# Free port allocation
# ---------------------------------------------------------------------------


def find_free_port() -> int:
    """Find a free TCP port on localhost."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# ---------------------------------------------------------------------------
# Cloud-init ISO
# ---------------------------------------------------------------------------


def _phone_use_write_files() -> str:
    """Return the ``write_files`` fragment for a phone-use (Waydroid) guest.

    Already dedented to the 2-space indentation of a ``write_files:`` list.
    Covers the binder module config plus the PulseAudio, Waydroid session,
    and full-UI systemd units.
    """
    return (
        # binder kernel module for Waydroid's LXC container.  Ubuntu ships
        # it in linux-modules-extra (installed in runcmd); load it at boot
        # with the three device nodes Waydroid expects.
        "  # Waydroid binder module (loaded at boot).\n"
        "  - path: /etc/modules-load.d/waydroid.conf\n"
        "    content: |\n"
        "      binder_linux\n"
        "  - path: /etc/modprobe.d/waydroid.conf\n"
        "    content: |\n"
        "      options binder_linux devices=binder,hwbinder,vndbinder\n"
        # Waydroid's per-session LXC config bind-mounts the user pulse
        # socket non-optionally; without an audio server at
        # /run/user/<uid>/pulse/native the container refuses to start.
        # A headless PulseAudio daemon just provides the socket.
        "  # PulseAudio socket for Waydroid's LXC bind-mount.\n"
        "  - path: /etc/systemd/system/waydroid-pulseaudio.service\n"
        "    content: |\n"
        "      [Unit]\n"
        "      Description=Headless PulseAudio for Waydroid\n"
        f"      Requires=user-runtime-dir@{SANDBOX_UID}.service\n"
        f"      After=user-runtime-dir@{SANDBOX_UID}.service\n"
        "      [Service]\n"
        f"      User={SANDBOX_USER}\n"
        f"      Environment=XDG_RUNTIME_DIR=/run/user/{SANDBOX_UID}\n"
        "      ExecStart=/usr/bin/pulseaudio --daemonize=no --exit-idle-time=-1\n"
        "      Restart=on-failure\n"
        "      [Install]\n"
        "      WantedBy=multi-user.target\n"
        # The session brings up the Android UI; kept separate from
        # wayland-compositor.service so a plain computer-use context is
        # unaffected.  Restart=on-failure lets it come up on its own once
        # provision_workspace has run `waydroid init` (images downloaded).
        "  # Waydroid session (Android UI on the labwc Wayland display).\n"
        "  - path: /etc/systemd/system/waydroid-session.service\n"
        "    content: |\n"
        "      [Unit]\n"
        "      Description=Waydroid session\n"
        "      After=wayland-compositor.service waydroid-pulseaudio.service waydroid-container.service\n"
        "      Wants=waydroid-container.service\n"
        "      [Service]\n"
        f"      User={SANDBOX_USER}\n"
        f"      Environment=XDG_RUNTIME_DIR=/run/user/{SANDBOX_UID}\n"
        "      Environment=WAYLAND_DISPLAY=wayland-0\n"
        "      ExecStart=/usr/bin/waydroid session start\n"
        "      Restart=on-failure\n"
        "      RestartSec=5\n"
        "      [Install]\n"
        "      WantedBy=multi-user.target\n"
        "  # Waydroid full-UI window (rendered into labwc for VNC viewing).\n"
        "  - path: /etc/systemd/system/waydroid-show-full-ui.service\n"
        "    content: |\n"
        "      [Unit]\n"
        "      Description=Waydroid full UI window\n"
        "      After=waydroid-session.service\n"
        "      Requires=waydroid-session.service\n"
        "      [Service]\n"
        f"      User={SANDBOX_USER}\n"
        f"      Environment=XDG_RUNTIME_DIR=/run/user/{SANDBOX_UID}\n"
        "      Environment=WAYLAND_DISPLAY=wayland-0\n"
        "      ExecStart=/usr/bin/waydroid show-full-ui\n"
        "      Restart=on-failure\n"
        "      RestartSec=5\n"
        "      [Install]\n"
        "      WantedBy=multi-user.target\n"
    )


def _phone_use_runcmd() -> str:
    """Return the ``runcmd`` fragment for a phone-use (Waydroid) guest.

    Installs binder (from linux-modules-extra), the Waydroid apt repo +
    packages, and enables the session services.  Session/show-full-ui only
    succeed once ``provision_workspace`` has run ``waydroid init`` (images
    present); their ``Restart=on-failure`` brings them up automatically.
    """
    return (
        "  - apt-get install -y -qq curl ca-certificates > /dev/null 2>&1\n"
        # binder ships in linux-modules on 26.04 kernels, which the cloud
        # image already carries; a 24.04 base_image keeps it in
        # linux-modules-extra, a package 26.04 kernels no longer build.
        "  - modinfo binder_linux > /dev/null 2>&1 || apt-get install -y -qq linux-modules-extra-$(uname -r) > /dev/null 2>&1\n"
        "  - modprobe binder_linux devices=binder,hwbinder,vndbinder || true\n"
        # Add the Waydroid apt repo + signing key, then install Waydroid
        # and its runtime deps (pulseaudio provides the LXC pulse socket).
        "  - curl -s https://repo.waydro.id | bash\n"
        "  - apt-get update -qq\n"
        "  - apt-get install -y -qq waydroid lxc python3 dnsmasq-base iptables pulseaudio > /dev/null 2>&1\n"
        "  - systemctl enable --now waydroid-pulseaudio.service\n"
        "  - systemctl enable waydroid-container.service || true\n"
        "  - systemctl enable --now waydroid-session.service || true\n"
        "  - systemctl enable --now waydroid-show-full-ui.service || true\n"
    )


def _phone_use_labwc_window_rules() -> str:
    """Return the labwc ``<windowRules>`` fragment for a phone-use guest.

    Maximizes the Waydroid ``show-full-ui`` window (app_id "Waydroid") so the
    Android UI fills the desktop for VNC viewing instead of floating small.
    Already indented for injection inside the computer-use ``rc.xml`` body.
    """
    return (
        "        <windowRules>\n"
        '          <windowRule identifier="Waydroid">\n'
        '            <action name="Maximize" />\n'
        "          </windowRule>\n"
        "        </windowRules>\n"
    )


def _build_cloud_init_user_data(
    public_key: str,
    *,
    provision_script: str | None = None,
    computer_use: bool = False,
    phone_use: bool = False,
    persistent_paths: list[str] | None = None,
) -> str:
    """Build the cloud-init user-data YAML string.

    Extracted so :func:`cloud_init_fingerprint` can hash the same content
    that :func:`generate_cloud_init_iso` writes, ensuring any template
    change triggers a VM rebuild.
    """
    # Build write_files entries.
    write_files = textwrap.dedent("""\
        write_files:
          # AcceptEnv for API key forwarding via SSH.
          - path: /etc/ssh/sshd_config.d/openshrimp.conf
            content: |
              AcceptEnv ANTHROPIC_API_KEY
    """)

    phone_window_rules = _phone_use_labwc_window_rules() if phone_use else ""

    if computer_use:
        # Items appended here are already dedented — use exact indentation
        # (2-space indent for YAML list items under write_files:).
        write_files += (
            "  # labwc Wayland compositor on virtio-gpu DRM (computer-use).\n"
            "  - path: /etc/systemd/system/wayland-compositor.service\n"
            "    content: |\n"
            "      [Unit]\n"
            "      Description=labwc Wayland compositor on DRM\n"
            # user-runtime-dir@1000 owns /run/user/1000 as a tmpfs and
            # unmounts it when its refcount drops to zero, taking the
            # Wayland socket with it. Binding to it (plus lingering the
            # sandbox user, below) keeps the runtime dir pinned for the
            # compositor's entire lifetime.
            f"      Requires=seatd.service user-runtime-dir@{SANDBOX_UID}.service\n"
            f"      After=seatd.service user-runtime-dir@{SANDBOX_UID}.service\n"
            "      [Service]\n"
            f"      User={SANDBOX_USER}\n"
            "      SupplementaryGroups=video render input\n"
            "      Environment=WLR_BACKENDS=drm,libinput\n"
            # wlroots 0.19 GL-renders the cursor onto the virtio-gpu
            # cursor plane, and QEMU's virgl path reads that buffer back
            # upside down with hotspot (0,0): VNC clients paint the arrow
            # tip ~60px below the real pointer. Compositing the cursor
            # into the framebuffer sidesteps the cursor plane entirely.
            "      Environment=WLR_NO_HARDWARE_CURSORS=1\n"
            f"      Environment=XDG_RUNTIME_DIR=/run/user/{SANDBOX_UID}\n"
            "      Environment=WAYLAND_DISPLAY=wayland-0\n"
            "      ExecStart=/usr/bin/labwc\n"
            "      Restart=on-failure\n"
            "      [Install]\n"
            "      WantedBy=multi-user.target\n"
            "  # Minimal labwc config for computer-use.\n"
            "  # Deferred so the sandbox user exists when the file is written.\n"
            f"  - path: {SANDBOX_HOME}/.config/labwc/rc.xml\n"
            f"    owner: {SANDBOX_USER}:{SANDBOX_USER}\n"
            "    defer: true\n"
            "    content: |\n"
            '      <?xml version="1.0"?>\n'
            "      <labwc_config>\n"
            "        <theme><name></name><cornerRadius>0</cornerRadius></theme>\n"
            '        <keyboard><default /><keybind key="A-F4"><action name="Close" /></keybind></keyboard>\n'
            "        <mouse><default /></mouse>\n"
            f"{phone_window_rules}"
            "      </labwc_config>\n"
            "  # Chrome autostart (opens after compositor is up).\n"
            f"  - path: {SANDBOX_HOME}/.config/labwc/autostart\n"
            f"    owner: {SANDBOX_USER}:{SANDBOX_USER}\n"
            "    defer: true\n"
            "    permissions: '0755'\n"
            "    content: |\n"
            "      #!/bin/sh\n"
            "      # Start Chrome with Wayland native rendering on virtio-gpu.\n"
            "      google-chrome --ozone-platform=wayland \\\n"
            f"        --user-data-dir={SANDBOX_HOME}/.config/google-chrome-debug \\\n"
            "        --remote-debugging-port=9222 \\\n"
            "        --disable-background-networking \\\n"
            "        --disable-default-apps \\\n"
            "        --no-first-run \\\n"
            "        --window-size=1280,800 &\n"
            "      # Start a foot terminal.\n"
            "      foot &\n"
        )

    if phone_use:
        write_files += _phone_use_write_files()

    # Persistent volume mount units (write_files + bootcmd).
    # These must be set up before runcmd so the provision script (e.g.
    # Docker install) writes into the persistent volume, not the overlay.
    bootcmd = ""
    if persistent_paths:
        for idx, guest_path in enumerate(persistent_paths):
            dev = f"/dev/{_persistent_dev_name(idx)}"
            label = _persistent_vol_label(guest_path)
            esc = subprocess.run(
                ["systemd-escape", "--path", guest_path],
                capture_output=True, text=True, check=True,
            )
            unit_name = esc.stdout.strip() + ".mount"
            unit_content = (
                f"[Unit]\n"
                f"Description=Persistent volume {guest_path}\n"
                f"DefaultDependencies=no\n"
                f"After=local-fs.target\n"
                f"[Mount]\n"
                f"What=LABEL={label}\n"
                f"Where={guest_path}\n"
                f"Type=ext4\n"
                f"Options=discard\n"
                f"[Install]\n"
                f"WantedBy=multi-user.target\n"
            )
            # Write the systemd mount unit file via write_files.
            write_files += f"  - path: /etc/systemd/system/{unit_name}\n"
            write_files += f"    content: |\n"
            for line in unit_content.splitlines():
                write_files += f"      {line}\n"

        # bootcmd runs before runcmd, on every boot.  Format unformatted
        # disks and start mount units so the provision script (runcmd)
        # writes into the persistent volume.
        bootcmd = "bootcmd:\n"
        for idx, guest_path in enumerate(persistent_paths):
            dev = f"/dev/{_persistent_dev_name(idx)}"
            label = _persistent_vol_label(guest_path)
            esc = subprocess.run(
                ["systemd-escape", "--path", guest_path],
                capture_output=True, text=True, check=True,
            )
            unit_name = esc.stdout.strip() + ".mount"
            # Format only if no filesystem exists yet (first boot).
            bootcmd += (
                f"  - |\n"
                f"    fs=$(blkid -o value -s TYPE {dev} 2>/dev/null || true)\n"
                f"    if [ \"$fs\" != \"ext4\" ]; then\n"
                f"      mkfs.ext4 -L {label} {dev}\n"
                f"    fi\n"
                f"    mkdir -p {guest_path}\n"
                f"    systemctl daemon-reload\n"
                f"    systemctl enable --now {unit_name}\n"
            )

    # Build runcmd entries.
    # Ubuntu mounts /tmp as a tmpfs sized at half of RAM.  The guest has no
    # swap, so whatever an agent leaves in /tmp (clones, build output) can
    # never be paged out, and a full /tmp OOM-kills processes across the guest
    # instead of failing the one write.  Masking keeps /tmp on the overlay
    # from the next boot on; the lazy unmount moves this boot over too, and
    # is safe here because ensure_mounts only puts shares under /tmp after
    # cloud-init has finished.
    runcmd = textwrap.dedent("""\
        runcmd:
          - systemctl mask tmp.mount
          - umount -l /tmp
          - systemctl enable --now fstrim.timer
    """)

    if computer_use:
        runcmd += (
            "  - apt-get update -qq\n"
            "  - |\n"
            "    # Install Google Chrome (deb, not snap).\n"
            "    wget -q -O /tmp/google-chrome.deb 'https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb'\n"
            "    apt-get install -y -qq /tmp/google-chrome.deb > /dev/null 2>&1\n"
            "    rm /tmp/google-chrome.deb\n"
            "  - apt-get install -y -qq labwc foot seatd grim wl-clipboard fonts-noto fonts-noto-color-emoji fonts-liberation > /dev/null 2>&1\n"
            # Node.js for npx (Playwright MCP is fetched on demand).
            "  - curl -fsSL https://deb.nodesource.com/setup_24.x | bash -\n"
            "  - apt-get install -y -qq nodejs > /dev/null 2>&1\n"
            f"  - usermod -aG video,render,input {SANDBOX_USER}\n"
            # Linger so user-runtime-dir@<uid>.service starts at boot
            # without an SSH login and survives session churn, keeping
            # /run/user/<uid> (and the Wayland socket) pinned.
            f"  - loginctl enable-linger {SANDBOX_USER}\n"
            "  - systemctl enable --now seatd.service\n"
            "  - systemctl enable --now wayland-compositor.service\n"
        )

    if phone_use:
        runcmd += _phone_use_runcmd()

    user_data = textwrap.dedent(f"""\
        #cloud-config
        users:
          - name: {SANDBOX_USER}
            shell: /bin/bash
            sudo: ALL=(ALL) NOPASSWD:ALL
            ssh_authorized_keys:
              - {public_key}
    """) + write_files + bootcmd + runcmd

    if provision_script:
        user_data += f"  - |\n"
        for line in provision_script.splitlines():
            user_data += f"    {line}\n"

    return user_data


def generate_cloud_init_iso(
    sdir: Path,
    public_key: str,
    *,
    provision_script: str | None = None,
    computer_use: bool = False,
    phone_use: bool = False,
    persistent_paths: list[str] | None = None,
) -> Path:
    """Generate a cloud-init ``cloud-init.iso`` with SSH key + user setup.

    Filesystem mounts are **not** handled here — they are managed
    dynamically via SSH in :func:`ensure_mounts`, so that config changes
    (adding/removing ``additional_directories``) take effect without
    rebuilding the VM overlay.

    When *computer_use* is True, adds a systemd service that starts the
    labwc Wayland compositor on the virtio-gpu DRM device, plus installs
    required GUI packages (labwc, foot terminal, Google Chrome).

    Args:
        sdir: State directory for this context.
        public_key: SSH public key contents.
        provision_script: Optional shell script to run on first boot.
        computer_use: Enable GUI compositor setup.

    Returns:
        Path to the generated ISO.
    """
    iso_path = sdir / "cloud-init.iso"

    user_data = _build_cloud_init_user_data(
        public_key,
        provision_script=provision_script,
        computer_use=computer_use,
        phone_use=phone_use,
        persistent_paths=persistent_paths,
    )

    meta_data = textwrap.dedent(f"""\
        instance-id: openshrimp-{sdir.name}
        local-hostname: openshrimp-{sdir.name}
    """)

    # Write temp files and generate ISO.
    user_data_path_f = sdir / "user-data"
    meta_data_path_f = sdir / "meta-data"
    user_data_path_f.write_text(user_data, encoding="utf-8")
    meta_data_path_f.write_text(meta_data, encoding="utf-8")

    subprocess.run(
        [
            "cloud-localds", str(iso_path),
            str(user_data_path_f), str(meta_data_path_f),
        ],
        check=True,
        capture_output=True,
    )
    logger.info("Generated cloud-init ISO at %s", iso_path)
    return iso_path


def _mkdir_mount_point(mount_path: str) -> str:
    """Shell snippet (terminated by ``" && "``) that creates ``mount_path``.

    For paths under the sandbox user's home, create them as the user (no
    ``sudo``) so every intermediate dir is user-owned. Otherwise ``mkdir -p``
    would create missing ancestors (e.g. ``~/.local``, ``~/.local/share``) as
    root, leaving the user unable to create sibling dirs like ``~/.local/state``
    — which breaks opencode/Bun, whose XDG_STATE_HOME lives there.

    Paths outside the home (host project dirs, ``/tmp/...``) aren't writable by
    the user, so they still need ``sudo mkdir`` + ``chown``.
    """
    q = shlex.quote(mount_path)
    home = PurePosixPath(SANDBOX_HOME)
    p = PurePosixPath(mount_path)
    if p != home and home in p.parents:
        return f"mkdir -p {q} && "
    return f"sudo mkdir -p {q} && sudo chown {SANDBOX_USER}:{SANDBOX_USER} {q} && "


def ensure_mounts(
    ssh_port: int,
    ssh_key: Path,
    shared_dirs: list[str],
    fs_type: str = "virtiofs",
    mount_overrides: dict[str, list[str]] | None = None,
    readonly_dirs: set[str] | None = None,
) -> None:
    """Ensure shared directories are mounted inside the VM via SSH.

    Idempotent — creates mount points and systemd mount units only when
    missing, and starts them.  Also unmounts and removes units for
    directories that are no longer in the desired set.

    This runs after SSH is up, on every sandbox start, so config changes
    (adding/removing ``additional_directories``) take effect without
    rebuilding the VM.

    Args:
        ssh_port: Host port forwarded to guest SSH.
        ssh_key: Path to the SSH private key.
        shared_dirs: Host directories that should be mounted at their
            original paths inside the VM.
        fs_type: ``"virtiofs"`` or ``"9p"``.
        mount_overrides: Optional map of host directory to the guest paths it
            is mounted at, instead of at its own path.  Several paths give one
            host directory several mount units — which is how the single host
            task-output dir reaches ``/tmp/claude-<uid>`` and
            ``/tmp/openshrimp-<uid>`` at once.  The virtiofs/9p tag (``What=``)
            comes from the host path so it matches the domain XML, so those
            units share one tag.
    """
    ssh_opts = _ssh_common_opts(ssh_key, ssh_port)

    def _ssh_run(cmd: str) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            ["ssh", *ssh_opts, f"{SANDBOX_USER}@localhost", "--", cmd],
            capture_output=True,
        )

    # Every (host dir, guest path) to mount: a host dir with no override mounts
    # at its own path, one with several gets one unit per path, all sharing the
    # tag derived from the host dir.
    _overrides = mount_overrides or {}
    _readonly = readonly_dirs or set()
    plan = [
        (host_dir, guest_path)
        for host_dir in shared_dirs
        for guest_path in _overrides.get(host_dir, [host_dir])
    ]

    # Unit names come from systemd-escape, since paths with dashes need \x2d
    # escaping (a simple str.replace("/", "-") is wrong).  One call for every
    # path: it escapes each argument and prints one line each, and rejects being
    # called with none.
    unit_names: list[str] = []
    if plan:
        esc = subprocess.run(
            ["systemd-escape", "--path", *(guest for _host, guest in plan)],
            capture_output=True, text=True, check=True,
        )
        unit_names = [f"{stem}.mount" for stem in esc.stdout.split()]
        assert len(unit_names) == len(plan), "systemd-escape dropped a path"

    desired: dict[str, tuple[str, str]] = {}  # unit_name -> (mount_path, unit_content)
    for unit_name, (host_dir, guest_path) in zip(unit_names, plan):
        tag = _fs_tag_for_dir(host_dir)

        opts: list[str] = []
        if fs_type == "9p":
            opts.extend(["trans=virtio", "version=9p2000.L"])
        if host_dir in _readonly:
            opts.append("ro")
        options_line = f"Options={','.join(opts)}" if opts else ""

        unit_content = textwrap.dedent(f"""\
            [Unit]
            Description=Mount {host_dir} via {fs_type}
            DefaultDependencies=no
            After=local-fs.target
            [Mount]
            What={tag}
            Where={guest_path}
            Type={fs_type}
            {options_line}
            [Install]
            WantedBy=multi-user.target
        """).strip() + "\n"

        desired[unit_name] = (guest_path, unit_content)

    # Discover existing openshrimp-managed mount units in the VM.
    # We identify ours by the "Description=Mount ... via virtiofs/9p" pattern.
    result = _ssh_run(
        "grep -rl 'Description=Mount .* via' /etc/systemd/system/*.mount 2>/dev/null "
        "| xargs -r -n1 -d '\\n' basename"
    )
    existing_units = set(result.stdout.decode().split()) if result.returncode == 0 else set()

    # Remove stale units (no longer in config).
    stale_units = existing_units - set(desired.keys())
    for unit_name in stale_units:
        logger.info("Removing stale mount unit %s from VM", unit_name)
        _ssh_run(
            f"sudo systemctl stop {shlex.quote(unit_name)} 2>/dev/null; "
            f"sudo systemctl disable {shlex.quote(unit_name)} 2>/dev/null; "
            f"sudo rm -f /etc/systemd/system/{shlex.quote(unit_name)}"
        )

    # Create/update desired units and ensure they're mounted.
    for unit_name, (mount_path, unit_content) in desired.items():
        unit_file = f"/etc/systemd/system/{unit_name}"

        # Check if unit already exists with correct content.
        check = _ssh_run(f"cat {shlex.quote(unit_file)} 2>/dev/null")
        if check.returncode == 0 and check.stdout.decode() == unit_content:
            # Unit exists and is correct — just ensure it's mounted.
            _ssh_run(f"mountpoint -q {shlex.quote(mount_path)} || sudo systemctl start {shlex.quote(unit_name)}")
            continue

        # Write new/updated unit.  Use printf '%s' (not echo) to avoid
        # appending a trailing newline — otherwise the file won't match
        # unit_content on the next idempotency check, causing every call
        # to rewrite the unit and run systemctl enable --now (which can
        # hang when multiple callers race on the same mount unit).
        escaped_content = shlex.quote(unit_content)
        _ssh_run(
            f"{_mkdir_mount_point(mount_path)}"
            f"printf '%s' {escaped_content} | sudo tee {shlex.quote(unit_file)} > /dev/null && "
            f"sudo systemctl daemon-reload && "
            f"sudo systemctl enable --now {shlex.quote(unit_name)}"
        )
        logger.info("Configured mount unit %s -> %s in VM", unit_name, mount_path)

    if stale_units:
        _ssh_run("sudo systemctl daemon-reload")


def ensure_persistent_mounts(
    ssh_port: int,
    ssh_key: Path,
    persistent_paths: list[str],
) -> None:
    """Format (if needed) and mount persistent volume disks inside the VM.

    Each path in *persistent_paths* corresponds to a virtio block device
    in order: ``/dev/vdb``, ``/dev/vdc``, etc.  Uses filesystem labels
    in mount units so device ordering changes don't cause data mismatches.

    Detection: uses ``blkid`` to check if the device has a filesystem.
    If not, formats it with ``mkfs.ext4`` and sets a deterministic label.
    """
    ssh_opts = _ssh_common_opts(ssh_key, ssh_port)

    def _ssh_run(cmd: str) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            ["ssh", *ssh_opts, f"{SANDBOX_USER}@localhost", "--", cmd],
            capture_output=True,
        )

    for idx, guest_path in enumerate(persistent_paths):
        dev = f"/dev/{_persistent_dev_name(idx)}"
        label = _persistent_vol_label(guest_path)

        # 1. Check if device needs formatting.
        check = _ssh_run(f"sudo blkid -o value -s TYPE {shlex.quote(dev)}")
        fs_type = check.stdout.decode().strip()

        if fs_type != "ext4":
            logger.info(
                "Formatting %s as ext4 (label=%s) for persistent volume %s",
                dev, label, guest_path,
            )
            result = _ssh_run(
                f"sudo mkfs.ext4 -L {shlex.quote(label)} {shlex.quote(dev)}"
            )
            if result.returncode != 0:
                raise RuntimeError(
                    f"Failed to format {dev} for {guest_path}: "
                    f"{result.stderr.decode().strip()}"
                )

        # 2. Create systemd mount unit using LABEL= for robustness.
        esc = subprocess.run(
            ["systemd-escape", "--path", guest_path],
            capture_output=True, text=True, check=True,
        )
        unit_name = esc.stdout.strip() + ".mount"
        unit_file = f"/etc/systemd/system/{unit_name}"

        unit_content = textwrap.dedent(f"""\
            [Unit]
            Description=Persistent volume {guest_path}
            DefaultDependencies=no
            After=local-fs.target
            [Mount]
            What=LABEL={label}
            Where={guest_path}
            Type=ext4
            Options=discard
            [Install]
            WantedBy=multi-user.target
        """).strip() + "\n"

        # Check if unit already exists with correct content.
        check = _ssh_run(f"cat {shlex.quote(unit_file)} 2>/dev/null")
        if check.returncode == 0 and check.stdout.decode() == unit_content:
            # Unit exists and is correct — just ensure it's mounted.
            _ssh_run(
                f"mountpoint -q {shlex.quote(guest_path)} || "
                f"sudo systemctl start {shlex.quote(unit_name)}"
            )
            continue

        # Write new/updated unit.
        escaped_content = shlex.quote(unit_content)
        _ssh_run(
            f"sudo mkdir -p {shlex.quote(guest_path)} && "
            f"sudo chown {SANDBOX_USER}:{SANDBOX_USER} {shlex.quote(guest_path)} && "
            f"printf '%s' {escaped_content} | sudo tee {shlex.quote(unit_file)} > /dev/null && "
            f"sudo systemctl daemon-reload && "
            f"sudo systemctl enable --now {shlex.quote(unit_name)}"
        )
        logger.info(
            "Mounted persistent volume LABEL=%s -> %s in VM", label, guest_path,
        )


def extract_fs_tags_from_xml(domain_xml: str) -> set[str]:
    """Extract the set of filesystem ``<target dir=...>`` tags from domain XML.

    Used to detect when the desired shared directories have changed and the
    domain needs to be re-defined.
    """
    root = ET.fromstring(domain_xml)
    tags: set[str] = set()
    for fs in root.iter("filesystem"):
        target = fs.find("target")
        if target is not None:
            dir_attr = target.get("dir")
            if dir_attr:
                tags.add(dir_attr)
    return tags


def extract_persistent_disks_from_xml(domain_xml: str) -> set[str]:
    """Extract virtio block device names (vdb, vdc, …) from domain XML.

    Only returns devices other than vda (the overlay).  Used to detect
    when persistent volume configuration has changed and the domain
    needs to be re-defined.
    """
    root = ET.fromstring(domain_xml)
    devs: set[str] = set()
    for disk in root.iter("disk"):
        target = disk.find("target")
        if target is not None:
            dev = target.get("dev", "")
            bus = target.get("bus", "")
            if bus == "virtio" and dev != "vda":
                devs.add(dev)
    return devs


_MEMORY_UNIT_MIB = {
    "b": 1 / 1024**2, "bytes": 1 / 1024**2,
    "k": 1 / 1024, "kib": 1 / 1024,
    "m": 1, "mib": 1,
    "g": 1024, "gib": 1024,
}


def extract_sizing_from_xml(domain_xml: str) -> tuple[int, int]:
    """Return ``(memory_mib, vcpus)`` from domain XML.

    libvirt reports ``<memory>`` in KiB whatever unit the domain was defined
    with, so the unit attribute is honoured rather than assumed.
    """
    root = ET.fromstring(domain_xml)
    memory = root.find("memory")
    vcpu = root.find("vcpu")
    memory_mib = 0
    if memory is not None and memory.text:
        unit = memory.get("unit", "KiB").lower()
        memory_mib = int(int(memory.text) * _MEMORY_UNIT_MIB.get(unit, 1 / 1024))
    vcpus = int(vcpu.text) if vcpu is not None and vcpu.text else 0
    return memory_mib, vcpus


def extract_cpu_topology_from_xml(
    domain_xml: str,
) -> tuple[int, int, int, int] | None:
    """Return ``(sockets, dies, cores, threads)`` from ``<cpu><topology>``.

    ``None`` when the domain declares no topology, which QEMU turns into one
    single-core socket per vCPU.
    """
    root = ET.fromstring(domain_xml)
    topology = root.find("cpu/topology")
    if topology is None:
        return None
    return (
        int(topology.get("sockets", "0")),
        int(topology.get("dies", "1")),
        int(topology.get("cores", "0")),
        int(topology.get("threads", "0")),
    )


# ---------------------------------------------------------------------------
# Base image management
# ---------------------------------------------------------------------------


def ensure_base_image(
    base_image: str | None,
    *,
    log_file: Path | None = None,
    progress: ProgressFn | None = None,
) -> Path:
    """Ensure the base cloud image is available locally.

    Args:
        base_image: Path to a custom base image, or ``None`` to download
            the default Ubuntu 26.04 cloud image.
        log_file: Optional log file for download progress.
        progress: Optional per-chunk callback taking the bytes transferred
            and the image's ``Content-Length``, or ``None`` where the server
            sent none.  An operator's own *base_image* never calls it —
            there is nothing to fetch.

    Returns:
        Path to the base image on disk.
    """
    if base_image:
        path = Path(base_image)
        if not path.exists():
            raise FileNotFoundError(
                f"Base image not found: {base_image}"
            )
        return path

    # Default: download Ubuntu 26.04 cloud image if not cached.
    image_path = base_image_path()
    if image_path.exists():
        return image_path

    with exclusive(
        image_path,
        on_wait=lambda: _log(
            log_file,
            "Another download of this asset is already running — waiting "
            "for it.",
        ),
    ) as waited:
        # Re-checked under the lock: a fetcher we blocked on may have landed
        # the image while we waited, leaving nothing to fetch.
        if image_path.exists():
            _log(
                log_file,
                "The other download finished; the base cloud image is ready."
                if waited
                else "Base cloud image downloaded.",
            )
            return image_path

        logger.info("Downloading base cloud image to %s ...", image_path)
        _log(log_file, f"Downloading base cloud image: {DEFAULT_BASE_IMAGE_URL}")

        _stream_download(
            DEFAULT_BASE_IMAGE_URL,
            image_path,
            progress=progress,
            verify=lambda staged: _verify_sha256(
                staged,
                sums_url=DEFAULT_BASE_IMAGE_SUMS_URL,
                filename=DEFAULT_BASE_IMAGE_URL.rsplit("/", 1)[-1],
            ),
        )

        _log(log_file, "Base cloud image downloaded.")
        logger.info("Downloaded base image to %s", image_path)
    return image_path


# ---------------------------------------------------------------------------
# qcow2 overlay management
# ---------------------------------------------------------------------------


def _persistent_dev_name(idx: int) -> str:
    """Return the virtio block device name for a persistent volume index.

    Index 0 -> ``vdb``, 1 -> ``vdc``, etc.  (``vda`` is the overlay.)
    """
    return f"vd{chr(ord('b') + idx)}"


def _persistent_vol_filename(guest_path: str) -> str:
    """Return a qcow2 filename for a persistent volume guest path.

    Sanitizes the path: strips leading slash, replaces '/' with '_',
    prefixes with 'pv-'.  Example: '/var/lib/docker' -> 'pv-var_lib_docker.qcow2'
    """
    sanitized = guest_path.strip("/").replace("/", "_")
    return f"pv-{sanitized}.qcow2"


def _persistent_vol_label(guest_path: str) -> str:
    """Return an ext4 filesystem label for a persistent volume.

    Labels are max 16 chars for ext4.  Use a short hash to stay within
    the limit while remaining deterministic.
    """
    h = hashlib.sha256(guest_path.encode()).hexdigest()[:8]
    return f"pv-{h}"


def create_persistent_volume(sdir: Path, guest_path: str, size_gb: int = 100) -> Path:
    """Create a sparse qcow2 disk for a persistent volume.

    Idempotent — returns the existing file if already present.
    The qcow2 is thin-provisioned: the virtual size is *size_gb* but
    actual host disk usage starts near zero and grows on write.
    """
    filename = _persistent_vol_filename(guest_path)
    qcow2_path = sdir / filename
    if qcow2_path.exists():
        return qcow2_path

    sdir.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "qemu-img", "create", "-f", "qcow2",
            str(qcow2_path), f"{size_gb}G",
        ],
        check=True,
        capture_output=True,
    )
    logger.info(
        "Created persistent volume %s (%dG sparse) for %s",
        qcow2_path, size_gb, guest_path,
    )
    return qcow2_path


def create_overlay(sdir: Path, base_image: Path, disk_size_gb: int) -> Path:
    """Create a qcow2 CoW overlay backed by the base image.

    Idempotent — returns the existing overlay if already present.

    Returns:
        Path to the overlay qcow2 file.
    """
    overlay = sdir / "overlay.qcow2"
    if overlay.exists():
        return overlay

    sdir.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "qemu-img", "create", "-f", "qcow2",
            "-b", str(base_image.resolve()), "-F", "qcow2",
            str(overlay), f"{disk_size_gb}G",
        ],
        check=True,
        capture_output=True,
    )
    logger.info("Created qcow2 overlay at %s (backed by %s)", overlay, base_image)
    return overlay


def qcow2_virtual_size(path: Path) -> int:
    """The virtual size of the qcow2 at *path*, in bytes.

    ``-U`` skips QEMU's image lock, so this answers for an overlay a running
    domain holds open.
    """
    result = subprocess.run(
        ["qemu-img", "info", "-U", "--output=json", str(path)],
        check=True,
        capture_output=True,
        text=True,
    )
    return int(json.loads(result.stdout)["virtual-size"])


def resize_qcow2(path: Path, size_bytes: int) -> None:
    """Grow the qcow2 at *path* to *size_bytes*.  The image must not be open
    in a running domain; :meth:`virDomain.blockResize` covers that case."""
    subprocess.run(
        ["qemu-img", "resize", str(path), str(size_bytes)],
        check=True,
        capture_output=True,
    )


def grow_guest_root_fs(ssh_port: int, ssh_key: Path) -> None:
    """Extend the guest's root partition and filesystem onto a grown disk.

    Runs cloud-init's own ``growpart`` and ``resizefs`` modules, the ones it
    already runs on every boot, so whatever partition layout and filesystem
    the base image uses is handled the way first boot handled it.

    Raises :class:`RuntimeError` naming the module that failed.
    """
    ssh_opts = _ssh_common_opts(ssh_key, ssh_port)
    for module in ("growpart", "resizefs"):
        result = subprocess.run(
            [
                "ssh", *ssh_opts, f"{SANDBOX_USER}@localhost", "--",
                f"sudo cloud-init single --name {module} --frequency always",
            ],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"cloud-init {module} failed: "
                f"{(result.stderr or result.stdout).strip()}"
            )


# ---------------------------------------------------------------------------
# Domain XML generation
# ---------------------------------------------------------------------------


def _fs_tag_for_dir(directory: str) -> str:
    """Return a virtiofs/9p tag for a host directory.

    The tag is used as the ``What=`` in the guest systemd mount unit and
    as the ``dir`` attribute in the domain XML ``<target>`` element.
    We use a deterministic short hash to avoid path-length issues with
    virtiofs tags (max ~36 chars in older QEMU).
    """
    h = hashlib.sha256(directory.encode()).hexdigest()[:12]
    return f"fs-{h}"


def generate_domain_xml(
    dom_name: str,
    *,
    overlay_path: Path,
    cloud_init_iso: Path,
    serial_log: Path,
    ssh_port: int,
    memory_mb: int,
    vcpus: int,
    shared_dirs: list[tuple[str, Path | None]] | None = None,
    use_virtiofs: bool = False,
    computer_use: bool = False,
    virgl: bool = False,
    persistent_volumes: list[tuple[str, Path]] | None = None,
) -> str:
    """Generate libvirt domain XML for a VM sandbox.

    Uses the ``qemu:commandline`` namespace for SLIRP port forwarding
    (libvirt's native ``<interface type='user'>`` doesn't support
    ``hostfwd`` without passt, which is broken on Ubuntu 24.04).

    Args:
        dom_name: Libvirt domain name.
        overlay_path: Path to qcow2 overlay disk.
        cloud_init_iso: Path to cloud-init ISO.
        serial_log: Path for serial console output.
        ssh_port: Host port to forward to guest SSH.
        memory_mb: Memory ceiling in MB.
        vcpus: Number of virtual CPUs.
        shared_dirs: List of ``(host_directory, virtiofs_socket | None)``
            tuples.  In virtiofs mode each entry has a socket path; in 9p
            mode the socket is ``None``.
        use_virtiofs: Whether virtiofs is available.
        computer_use: Enable GUI support — adds VNC display (auto-port),
            virtio-gpu video model, and virtio-keyboard/mouse input devices.
        virgl: Enable VirGL 3D GPU acceleration.  Adds an ``egl-headless``
            graphics device for the GL context and ``accel3d="yes"`` on the
            virtio-gpu model.  Requires a host GPU with a DRM render node.
        persistent_volumes: List of ``(guest_path, qcow2_path)`` tuples.
            Each gets a virtio block device (vdb, vdc, …) with
            ``discard="unmap"`` for automatic space reclamation.

    Returns:
        Domain XML string.
    """
    if shared_dirs is None:
        shared_dirs = []

    qemu_ns = "http://libvirt.org/schemas/domain/qemu/1.0"

    domain = ET.Element("domain", type="kvm")
    domain.set("xmlns:qemu", qemu_ns)

    ET.SubElement(domain, "name").text = dom_name
    ET.SubElement(domain, "memory", unit="MiB").text = str(memory_mb)
    ET.SubElement(domain, "vcpu").text = str(vcpus)

    # CPU: pass through host CPU model for full feature support.
    # Without this, QEMU defaults to a minimal CPU (qemu64) that lacks
    # modern extensions, causing V8/Bun to use inefficient memory paths
    # and OOM on small VMs.
    cpu = ET.SubElement(domain, "cpu", mode="host-passthrough")
    # One socket of N cores: without <topology> QEMU presents N single-core
    # sockets, so the guest scheduler gives each vCPU a private LLC and its
    # wakeup idle-CPU search spans one CPU.  threads=1 because the vCPUs are
    # unpinned and do not sit on real SMT siblings.
    ET.SubElement(
        cpu, "topology", sockets="1", dies="1", cores=str(vcpus), threads="1",
    )

    # OS boot config.
    os_elem = ET.SubElement(domain, "os")
    os_type = ET.SubElement(os_elem, "type", arch="x86_64", machine="q35")
    os_type.text = "hvm"
    ET.SubElement(os_elem, "boot", dev="hd")

    # Features: ACPI for graceful shutdown.
    features = ET.SubElement(domain, "features")
    ET.SubElement(features, "acpi")

    # Memory backing (required for virtiofs, also works with balloon).
    if use_virtiofs and shared_dirs:
        mem_backing = ET.SubElement(domain, "memoryBacking")
        ET.SubElement(mem_backing, "source", type="memfd")
        ET.SubElement(mem_backing, "access", mode="shared")

    # Devices.
    devices = ET.SubElement(domain, "devices")

    # Emulator.
    ET.SubElement(devices, "emulator").text = "/usr/bin/qemu-system-x86_64"

    # Main disk (qcow2 overlay with discard support).
    disk = ET.SubElement(devices, "disk", type="file", device="disk")
    ET.SubElement(disk, "driver", name="qemu", type="qcow2", discard="unmap")
    ET.SubElement(disk, "source", file=str(overlay_path.resolve()))
    ET.SubElement(disk, "target", dev="vda", bus="virtio")

    # Cloud-init ISO.
    cdrom = ET.SubElement(devices, "disk", type="file", device="cdrom")
    ET.SubElement(cdrom, "driver", name="qemu", type="raw")
    ET.SubElement(cdrom, "source", file=str(cloud_init_iso.resolve()))
    ET.SubElement(cdrom, "target", dev="sda", bus="sata")
    ET.SubElement(cdrom, "readonly")

    # Persistent volume disks (vdb, vdc, …).
    if persistent_volumes:
        for idx, (_guest_path, pv_qcow2) in enumerate(persistent_volumes):
            dev_name = _persistent_dev_name(idx)
            pdisk = ET.SubElement(devices, "disk", type="file", device="disk")
            ET.SubElement(pdisk, "driver", name="qemu", type="qcow2", discard="unmap")
            ET.SubElement(pdisk, "source", file=str(pv_qcow2.resolve()))
            ET.SubElement(pdisk, "target", dev=dev_name, bus="virtio")

    # Primary serial console on PTY (enables `virsh console`).
    # The <log> element tees ttyS0 output to a file so we can stream
    # boot progress to the terminal mini app without changing guest config.
    serial0 = ET.SubElement(devices, "serial", type="pty")
    ET.SubElement(serial0, "target", port="0")
    ET.SubElement(serial0, "log", file=str(serial_log.resolve()), append="off")

    console = ET.SubElement(devices, "console", type="pty")
    ET.SubElement(console, "target", type="serial", port="0")

    # Virtio-balloon with free-page-reporting.
    ET.SubElement(
        devices, "memballoon",
        model="virtio",
        freePageReporting="on",
        autodeflate="on",
    )

    # Filesystem passthrough — one entry per shared directory.
    for host_dir, virtiofs_sock in shared_dirs:
        tag = _fs_tag_for_dir(host_dir)
        if use_virtiofs and virtiofs_sock is not None:
            fs = ET.SubElement(devices, "filesystem", type="mount")
            ET.SubElement(fs, "driver", type="virtiofs")
            ET.SubElement(fs, "source", socket=str(virtiofs_sock.resolve()))
            ET.SubElement(fs, "target", dir=tag)
        else:
            fs = ET.SubElement(
                devices, "filesystem",
                type="mount", accessmode="mapped",
            )
            ET.SubElement(fs, "source", dir=host_dir)
            ET.SubElement(fs, "target", dir=tag)

    # Computer-use: VNC display + virtio-gpu + input devices.
    if computer_use:
        # VNC graphics — QEMU auto-assigns a port in the 5900+ range.
        ET.SubElement(
            devices, "graphics",
            type="vnc", port="-1", autoport="yes", listen="127.0.0.1",
        )
        if virgl:
            # egl-headless provides the GL context that VirGL needs;
            # VNC picks up the rendered framebuffer for remote display.
            egl = ET.SubElement(devices, "graphics", type="egl-headless")
            ET.SubElement(egl, "gl", rendernode="/dev/dri/renderD128")
        # virtio-gpu gives 1280x800 natively (built-in kernel driver).
        video = ET.SubElement(devices, "video")
        model_attrs: dict[str, str] = {"type": "virtio"}
        if virgl:
            model_attrs["heads"] = "1"
        model = ET.SubElement(video, "model", **model_attrs)
        if virgl:
            ET.SubElement(model, "acceleration", accel3d="yes")
        # Virtio keyboard + tablet (absolute pointer) for QMP input.
        ET.SubElement(devices, "input", type="keyboard", bus="virtio")
        ET.SubElement(devices, "input", type="tablet", bus="virtio")

    # QEMU commandline args for SLIRP networking with SSH port forward.
    qemu_cmdline = ET.SubElement(domain, f"{{{qemu_ns}}}commandline")
    ET.SubElement(qemu_cmdline, f"{{{qemu_ns}}}arg").set(
        "value", "-netdev"
    )
    ET.SubElement(qemu_cmdline, f"{{{qemu_ns}}}arg").set(
        "value", f"user,id=mynet0,hostfwd=tcp::{ssh_port}-:22"
    )
    ET.SubElement(qemu_cmdline, f"{{{qemu_ns}}}arg").set(
        "value", "-device"
    )
    ET.SubElement(qemu_cmdline, f"{{{qemu_ns}}}arg").set(
        "value", "virtio-net-pci,netdev=mynet0,addr=0x5"
    )

    ET.indent(domain, space="  ")
    return ET.tostring(domain, encoding="unicode", xml_declaration=False)


# ---------------------------------------------------------------------------
# virtiofsd lifecycle
# ---------------------------------------------------------------------------


def start_virtiofsd(
    socket_path: Path,
    shared_dir: str,
    *,
    readonly: bool = False,
) -> subprocess.Popen[bytes]:
    """Start a virtiofsd process for filesystem passthrough.

    The process must be started before the VM and stopped after it.

    Args:
        socket_path: Path for the virtiofsd Unix socket.
        shared_dir: Host directory to share.
        readonly: Refuse writes from the guest at the virtiofsd layer.

    Returns:
        The virtiofsd :class:`subprocess.Popen` handle.
    """
    virtiofsd_bin = find_virtiofsd()
    if not virtiofsd_bin:
        raise FileNotFoundError(
            "virtiofsd not found or version too old (need >= "
            f"{'.'.join(str(v) for v in _MIN_VIRTIOFSD_VERSION)}) — "
            "run ensure_virtiofsd() first or install manually"
        )

    # Remove stale socket.
    socket_path.unlink(missing_ok=True)

    argv = [
        virtiofsd_bin,
        f"--socket-path={socket_path}",
        f"--shared-dir={shared_dir}",
        "--sandbox=none",
    ]
    if readonly:
        argv.append("--readonly")

    proc = subprocess.Popen(
        argv,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    logger.info(
        "Started virtiofsd (pid=%d) socket=%s shared=%s",
        proc.pid, socket_path, shared_dir,
    )
    return proc


# ---------------------------------------------------------------------------
# SSH connectivity
# ---------------------------------------------------------------------------


def wait_for_ssh(
    ssh_port: int,
    ssh_key: Path,
    *,
    timeout: int = 60,
    user: str = SANDBOX_USER,
) -> bool:
    """Wait for SSH to become available on the VM.

    Args:
        ssh_port: Host port forwarded to guest SSH.
        ssh_key: Path to the SSH private key.
        timeout: Maximum seconds to wait.
        user: SSH username.

    Returns:
        ``True`` if SSH is reachable, ``False`` if timed out.
    """
    import time

    ssh_opts = _ssh_common_opts(ssh_key, ssh_port)

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = subprocess.run(
            [
                "ssh", *ssh_opts,
                "-o", "ConnectTimeout=1",
                f"{user}@localhost", "true",
            ],
            capture_output=True,
        )
        if result.returncode == 0:
            return True
        time.sleep(1)

    return False


def wait_for_cloud_init(
    ssh_port: int,
    ssh_key: Path,
    *,
    timeout: int = 600,
    user: str = SANDBOX_USER,
) -> bool:
    """Wait for cloud-init to finish inside the VM.

    Runs ``cloud-init status --wait`` via SSH, which blocks until
    cloud-init reaches a terminal state (done or error).

    Args:
        ssh_port: Host port forwarded to guest SSH.
        ssh_key: Path to the SSH private key.
        timeout: Maximum seconds to wait.
        user: SSH username.

    Returns:
        ``True`` if cloud-init completed, ``False`` if timed out.
    """
    ssh_opts = _ssh_common_opts(ssh_key, ssh_port)

    result = subprocess.run(
        [
            "ssh", *ssh_opts,
            "-o", f"ConnectTimeout={timeout}",
            f"{user}@localhost",
            "cloud-init", "status", "--wait",
        ],
        capture_output=True,
        timeout=timeout + 10,
    )
    if result.returncode == 0:
        logger.info("cloud-init finished (port %d)", ssh_port)
        return True

    stderr = result.stderr.decode(errors="replace").strip()
    logger.warning(
        "cloud-init wait returned %d on port %d: %s",
        result.returncode, ssh_port, stderr,
    )
    # Return code 2 means cloud-init finished with errors/recoverable —
    # still consider it "done" so the VM is usable.
    return result.returncode == 2


def ssh_check_alive(
    ssh_port: int,
    ssh_key: Path,
    *,
    user: str = SANDBOX_USER,
) -> bool:
    """Quick check if SSH is reachable."""
    ssh_opts = _ssh_common_opts(ssh_key, ssh_port)
    result = subprocess.run(
        [
            "ssh", *ssh_opts,
            "-o", "ConnectTimeout=2",
            f"{user}@localhost", "true",
        ],
        # ssh forwards its stdin to the remote command, so an inherited one
        # loses whatever it buffers — the first keystrokes of `sandbox shell`.
        stdin=subprocess.DEVNULL,
        capture_output=True,
    )
    return result.returncode == 0


def _ssh_common_opts(ssh_key: Path, ssh_port: int) -> list[str]:
    """Return common SSH options."""
    return [
        "-i", str(ssh_key),
        "-p", str(ssh_port),
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        "-o", "LogLevel=ERROR",
    ]


def _scp_common_opts(ssh_key: Path, ssh_port: int) -> list[str]:
    """Return common SCP options (scp uses ``-P`` for port; ssh uses ``-p``)."""
    return [
        "-i", str(ssh_key),
        "-P", str(ssh_port),
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        "-o", "LogLevel=ERROR",
    ]


_host_digests: dict[tuple[str, int, int], str] = {}


def _host_binary_digest(host_binary_path: str) -> str:
    """SHA-256 of *host_binary_path*, memoised on ``(path, mtime, size)``.

    Every sandbox start compares each hosted runtime's CLI against the guest's
    copy, and these binaries run to hundreds of megabytes, so re-reading them
    per start costs whole seconds on the path a user is waiting on.  Keying on
    mtime and size means a rebuilt or re-pinned binary still re-hashes.
    """
    st = os.stat(host_binary_path)
    key = (host_binary_path, st.st_mtime_ns, st.st_size)
    cached = _host_digests.get(key)
    if cached is not None:
        return cached

    hasher = hashlib.sha256()
    with open(host_binary_path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            hasher.update(chunk)
    digest = hasher.hexdigest()
    _host_digests[key] = digest
    return digest


def install_cli_via_ssh(
    binary_name: str,
    host_binary_path: str,
    *,
    ssh_key: Path,
    ssh_port: int,
    ssh_user: str,
) -> None:
    """Install *binary_name* into ``/usr/local/bin`` of a libvirt VM.

    Compares the guest's ``/usr/local/bin/<name>`` against the host binary
    by SHA-256 so a host-side upgrade propagates into existing VMs on the
    next sandbox start.  A binary the operator provided elsewhere on
    ``PATH`` is respected and never overwritten.  Installs by SCPing
    *host_binary_path* into ``/tmp``, then ``sudo mv`` + chmod.
    """
    import logging
    _logger = logging.getLogger(__name__)

    ssh_opts = _ssh_common_opts(ssh_key, ssh_port)
    scp_opts = _scp_common_opts(ssh_key, ssh_port)
    remote = f"{ssh_user}@localhost"
    final_path = f"/usr/local/bin/{binary_name}"

    local_hash = _host_binary_digest(host_binary_path)

    result = subprocess.run(
        ["ssh", *ssh_opts, remote, "sha256sum", final_path],
        capture_output=True,
        text=True,
    )
    if result.returncode == 0:
        remote_hash = result.stdout.split()[0] if result.stdout.split() else ""
        if remote_hash == local_hash:
            return
        _logger.info(
            "%s in VM (ssh port %d) differs from host binary; reinstalling",
            binary_name, ssh_port,
        )
    else:
        # Not at /usr/local/bin — an operator-provided binary elsewhere on
        # PATH (base image or provision script) is theirs to manage.
        which = subprocess.run(
            ["ssh", *ssh_opts, remote, "which", binary_name],
            capture_output=True,
        )
        if which.returncode == 0:
            return

    _logger.info(
        "Installing %s into VM (ssh port %d)...", binary_name, ssh_port,
    )
    # A fixed /tmp/<name> staging path collides with the CLI's own scratch
    # dir (opencode keeps /tmp/opencode): scp then lands inside that dir and
    # mv moves the whole dir to final_path.  mktemp gives a fresh file, and
    # mv -T refuses to move into a directory already sitting at final_path.
    tmp_path = subprocess.run(
        ["ssh", *ssh_opts, remote, "mktemp", f"/tmp/{binary_name}.XXXXXX"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    subprocess.run(
        ["scp", *scp_opts, host_binary_path, f"{remote}:{tmp_path}"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "ssh", *ssh_opts, remote, "--",
            f"sudo mv -T {tmp_path} {final_path} && sudo chmod 755 {final_path}",
        ],
        check=True,
        capture_output=True,
    )
    _logger.info("%s installed in VM (ssh port %d)", binary_name, ssh_port)


# ---------------------------------------------------------------------------
# CLI wrapper script
# ---------------------------------------------------------------------------


def build_cli_wrapper(
    context_name: str,
    sdir: Path,
    ssh_port: int,
    project_dir: str,
    instance_prefix: str = _DOMAIN_PREFIX,
    *,
    argv0: str,
) -> str:
    """Generate a bash wrapper script that SSHs into the VM to run an agent CLI.

    The wrapper:
    - Checks if the VM's SSH is reachable
    - Self-heals by starting the domain if needed
    - Forwards ``ANTHROPIC_API_KEY`` via ``SendEnv``
    - Enables SSH agent forwarding for git operations

    Args:
        context_name: Context name (used for domain name and temp file naming).
        sdir: State directory for this context.
        ssh_port: Host port forwarded to guest SSH.
        project_dir: Host project directory path.  The VM mounts this at
            the same path, so ``cd`` targets the real host path.
        instance_prefix: Libvirt domain name prefix.
        argv0: The agent CLI's own name on the guest ``PATH``
            (``AgentRuntime``'s image bundle says which).

    Host-side credentials reach the guest through the runtime's
    ``provision_credentials`` hook, which ``provision_workspace`` runs into
    that runtime's shared agent home before every dispatch.

    Returns:
        Absolute path to the generated wrapper script.
    """
    dom_name = domain_name(context_name, instance_prefix)
    ssh_key = sdir / "ssh_key"

    # Git identity — read from host and export in the remote shell.
    git_env_parts: list[str] = []
    for git_key, env_vars in [
        ("user.name", ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME")),
        ("user.email", ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL")),
    ]:
        try:
            value = subprocess.check_output(
                ["git", "config", "--global", git_key],
                text=True,
            ).strip()
            if value:
                for env_var in env_vars:
                    git_env_parts.append(
                        f"export {env_var}={shlex.quote(value)}"
                    )
        except (subprocess.CalledProcessError, FileNotFoundError):
            pass

    git_env_export = ""
    if git_env_parts:
        git_env_export = " && " + " && ".join(git_env_parts)

    script = textwrap.dedent(f"""\
        #!/bin/bash
        set -euo pipefail

        VM_SSH_PORT={ssh_port}
        SSH_KEY={shlex.quote(str(ssh_key))}
        VM_USER={shlex.quote(SANDBOX_USER)}
        DOMAIN_NAME={shlex.quote(dom_name)}

        SSH_OPTS=(
            -i "$SSH_KEY"
            -p "$VM_SSH_PORT"
            -o StrictHostKeyChecking=no
            -o UserKnownHostsFile=/dev/null
            -o LogLevel=ERROR
        )

        # Check if VM is running; restart if needed.
        # All pre-flight commands must redirect stdin from /dev/null to
        # avoid consuming the SDK's JSON stream on our stdin.
        if ! ssh "${{SSH_OPTS[@]}}" -o ConnectTimeout=2 \\
             "$VM_USER@localhost" true </dev/null 2>/dev/null; then
            virsh -c qemu:///session start "$DOMAIN_NAME" </dev/null 2>/dev/null || true
            for i in $(seq 1 30); do
                ssh "${{SSH_OPTS[@]}}" -o ConnectTimeout=1 \\
                    "$VM_USER@localhost" true </dev/null 2>/dev/null && break
                sleep 1
            done
        fi

    """) + textwrap.dedent(f"""\

        # Forward ANTHROPIC_API_KEY, enable agent forwarding for git, exec the CLI.
        # Build a properly quoted remote command string.  SSH concatenates
        # remote args into a single string and passes it to ``$SHELL -c``,
        # so we must shell-escape each argument for the remote shell.
        # Source /etc/profile so the remote shell picks up the full PATH
        # (needed for npx / Playwright MCP).  SSH non-login shells get a
        # minimal PATH that may not include /usr/bin.
        REMOTE_CMD=". /etc/profile{git_env_export} && cd {shlex.quote(project_dir)} && {shlex.quote(argv0)}"
        for arg in "$@"; do
            REMOTE_CMD+=" $(printf '%q' "$arg")"
        done

        exec ssh "${{SSH_OPTS[@]}}" \\
            -o SendEnv=ANTHROPIC_API_KEY \\
            -o ForwardAgent=yes \\
            "$VM_USER@localhost" \\
            -- "$REMOTE_CMD"
    """)

    wrapper_path = Path(tempfile.mktemp(
        prefix=f"openshrimp-libvirt-{context_name}-",
        suffix=".sh",
    ))
    wrapper_path.write_text(script, encoding="utf-8")
    wrapper_path.chmod(stat.S_IRWXU)
    logger.info("Generated CLI wrapper at %s", wrapper_path)
    return str(wrapper_path)


# ---------------------------------------------------------------------------
# Port persistence
# ---------------------------------------------------------------------------


def cloud_init_fingerprint(
    config: SandboxConfig, computer_use: bool, phone_use: bool = False,
) -> str:
    """Compute a SHA-256 fingerprint of the cloud-init user-data content.

    Cloud-init only runs on first boot, so if any of the template content
    changes the VM overlay must be rebuilt from scratch.  We hash the
    actual rendered user-data (with a placeholder SSH key) so that any
    change — including edits to systemd units, package lists, etc. —
    triggers a rebuild automatically.
    """
    # Use a placeholder key so the fingerprint is stable across SSH key
    # regeneration (the key doesn't affect cloud-init behavior).
    user_data = _build_cloud_init_user_data(
        "FINGERPRINT_PLACEHOLDER_KEY",
        provision_script=config.provision,
        computer_use=computer_use,
        phone_use=phone_use,
        persistent_paths=config.persistent_paths or None,
    )
    return hashlib.sha256(user_data.encode()).hexdigest()


def save_cloud_init_fingerprint(sdir: Path, fingerprint: str) -> None:
    """Persist the cloud-init fingerprint for drift detection."""
    (sdir / "cloud-init.sha256").write_text(fingerprint, encoding="utf-8")


def load_cloud_init_fingerprint(sdir: Path) -> str | None:
    """Load the saved cloud-init fingerprint, or ``None`` if absent."""
    fp_file = sdir / "cloud-init.sha256"
    if fp_file.exists():
        return fp_file.read_text(encoding="utf-8").strip()
    return None


def save_ssh_port(sdir: Path, port: int) -> None:
    """Persist the SSH port for a context."""
    (sdir / "ssh_port").write_text(str(port), encoding="utf-8")


def load_ssh_port(sdir: Path) -> int | None:
    """Load the persisted SSH port, or ``None``."""
    port_file = sdir / "ssh_port"
    if port_file.exists():
        try:
            return int(port_file.read_text(encoding="utf-8").strip())
        except ValueError:
            return None
    return None


# ---------------------------------------------------------------------------
# VNC port discovery
# ---------------------------------------------------------------------------


def extract_vnc_port_from_xml(domain_xml: str) -> int | None:
    """Extract the auto-assigned VNC port from live domain XML.

    Parses ``<graphics type="vnc" port="NNNN" ...>`` from the domain's
    XML description.  Returns ``None`` if no VNC graphics device is
    configured or the port hasn't been assigned yet (port="-1").
    """
    root = ET.fromstring(domain_xml)
    for graphics in root.iter("graphics"):
        if graphics.get("type") == "vnc":
            port_str = graphics.get("port")
            if port_str and port_str != "-1":
                try:
                    return int(port_str)
                except ValueError:
                    pass
    return None


# ---------------------------------------------------------------------------
# QMP input injection
# ---------------------------------------------------------------------------

# All QMP input events target ``device="video0"`` (the virtio-vga).
# Without an explicit device, QEMU routes events to implicit PS/2
# input devices that the guest Wayland compositor (labwc) ignores.


def _check_qmp_response(resp: str, context: str) -> None:
    """Log a warning if a QMP response contains an error."""
    import json
    try:
        parsed = json.loads(resp)
    except (json.JSONDecodeError, TypeError):
        return
    if "error" in parsed:
        logger.warning(
            "QMP error during %s: %s",
            context, parsed["error"].get("desc", parsed["error"]),
        )


def qmp_send_mouse_event(
    conn: "libvirt.virConnect",  # type: ignore[name-defined]
    domain_name: str,
    x: int,
    y: int,
    *,
    button: str = "left",
    click: bool = True,
) -> None:
    """Send a mouse move + optional click via QMP ``input-send-event``.

    Uses absolute coordinates on the virtio-tablet device.  QMP absolute
    coordinates range from 0–32767; the caller provides screen coordinates
    (e.g. 0–1279 for x, 0–799 for y) which are scaled accordingly.

    Events are sent to the ``video0`` device (virtio-vga) so they reach
    the guest compositor.  Without an explicit device, QEMU routes events
    to implicit PS/2 devices that the Wayland compositor ignores.

    Args:
        conn: Active libvirt connection.
        domain_name: Libvirt domain name.
        x: Screen X coordinate.
        y: Screen Y coordinate.
        button: ``"left"``, ``"right"``, or ``"middle"``.
        click: If True, send button press+release after moving.
    """
    import json

    try:
        import libvirt_qemu  # type: ignore[import-untyped]
    except ImportError as exc:
        raise RuntimeError(
            "libvirt_qemu not available — install libvirt-python "
            "with QMP support"
        ) from exc

    import libvirt
    domain = conn.lookupByName(domain_name)

    # Scale screen coordinates to QMP absolute range (0–32767).
    abs_x = int(x * 32767 / 1279) if x > 0 else 0
    abs_y = int(y * 32767 / 799) if y > 0 else 0

    # Move pointer.
    move_cmd = json.dumps({
        "execute": "input-send-event",
        "arguments": {
            "device": "video0",
            "events": [
                {"type": "abs", "data": {"axis": "x", "value": abs_x}},
                {"type": "abs", "data": {"axis": "y", "value": abs_y}},
            ],
        },
    })
    resp = libvirt_qemu.qemuMonitorCommand(
        domain, move_cmd, libvirt_qemu.VIR_DOMAIN_QEMU_MONITOR_COMMAND_DEFAULT,
    )
    _check_qmp_response(resp, "mouse move")

    if click:
        # QMP InputButton enum values: "left", "right", "middle".
        # Press.
        press_cmd = json.dumps({
            "execute": "input-send-event",
            "arguments": {
                "device": "video0",
                "events": [
                    {"type": "btn", "data": {"button": button, "down": True}},
                ],
            },
        })
        resp = libvirt_qemu.qemuMonitorCommand(
            domain, press_cmd,
            libvirt_qemu.VIR_DOMAIN_QEMU_MONITOR_COMMAND_DEFAULT,
        )
        _check_qmp_response(resp, f"mouse {button} press")

        # Release.
        release_cmd = json.dumps({
            "execute": "input-send-event",
            "arguments": {
                "device": "video0",
                "events": [
                    {"type": "btn", "data": {"button": button, "down": False}},
                ],
            },
        })
        resp = libvirt_qemu.qemuMonitorCommand(
            domain, release_cmd,
            libvirt_qemu.VIR_DOMAIN_QEMU_MONITOR_COMMAND_DEFAULT,
        )
        _check_qmp_response(resp, f"mouse {button} release")


def qmp_send_key_event(
    conn: "libvirt.virConnect",  # type: ignore[name-defined]
    domain_name: str,
    qcode: str,
    *,
    down: bool | None = None,
) -> None:
    """Send a single key press/release via QMP ``input-send-event``.

    Args:
        conn: Active libvirt connection.
        domain_name: Libvirt domain name.
        qcode: QCode key name (e.g. ``"ret"``, ``"tab"``, ``"a"``).
        down: If ``None`` (default), sends press then release.
            If ``True``/``False``, sends only the specified event.
    """
    import json

    try:
        import libvirt_qemu  # type: ignore[import-untyped]
    except ImportError as exc:
        raise RuntimeError(
            "libvirt_qemu not available — install libvirt-python "
            "with QMP support"
        ) from exc

    import libvirt
    domain = conn.lookupByName(domain_name)

    def _send(is_down: bool) -> None:
        cmd = json.dumps({
            "execute": "input-send-event",
            "arguments": {
                "device": "video0",
                "events": [
                    {"type": "key", "data": {"key": {"type": "qcode", "data": qcode}, "down": is_down}},
                ],
            },
        })
        resp = libvirt_qemu.qemuMonitorCommand(
            domain, cmd,
            libvirt_qemu.VIR_DOMAIN_QEMU_MONITOR_COMMAND_DEFAULT,
        )
        _check_qmp_response(resp, f"key {qcode} {'down' if is_down else 'up'}")

    if down is None:
        _send(True)
        _send(False)
    else:
        _send(down)


def qmp_send_scroll_event(
    conn: "libvirt.virConnect",  # type: ignore[name-defined]
    domain_name: str,
    x: int,
    y: int,
    direction: str,
    amount: int = 3,
) -> None:
    """Send a scroll event via QMP: move pointer then send button events.

    Scroll wheel buttons: ``wheel-up`` (4), ``wheel-down`` (5).

    Args:
        conn: Active libvirt connection.
        domain_name: Libvirt domain name.
        x: Screen X coordinate.
        y: Screen Y coordinate.
        direction: ``"up"``, ``"down"``, ``"left"``, or ``"right"``.
        amount: Number of scroll steps.
    """
    import json

    try:
        import libvirt_qemu  # type: ignore[import-untyped]
    except ImportError as exc:
        raise RuntimeError(
            "libvirt_qemu not available — install libvirt-python "
            "with QMP support"
        ) from exc

    import libvirt
    domain = conn.lookupByName(domain_name)

    # Move pointer first.
    abs_x = int(x * 32767 / 1279) if x > 0 else 0
    abs_y = int(y * 32767 / 799) if y > 0 else 0

    move_cmd = json.dumps({
        "execute": "input-send-event",
        "arguments": {
            "device": "video0",
            "events": [
                {"type": "abs", "data": {"axis": "x", "value": abs_x}},
                {"type": "abs", "data": {"axis": "y", "value": abs_y}},
            ],
        },
    })
    resp = libvirt_qemu.qemuMonitorCommand(
        domain, move_cmd,
        libvirt_qemu.VIR_DOMAIN_QEMU_MONITOR_COMMAND_DEFAULT,
    )
    _check_qmp_response(resp, "scroll move")

    # QMP InputButton enum values for scroll.
    btn_name_map = {
        "up": "wheel-up",
        "down": "wheel-down",
        "left": "wheel-left",   # May not be supported by all guests.
        "right": "wheel-right",
    }
    btn_name = btn_name_map.get(direction, "wheel-down")

    # Send N scroll steps as press+release pairs.
    for _ in range(amount):
        for is_down in (True, False):
            cmd = json.dumps({
                "execute": "input-send-event",
                "arguments": {
                    "device": "video0",
                    "events": [
                        {"type": "btn", "data": {"button": btn_name, "down": is_down}},
                    ],
                },
            })
            resp = libvirt_qemu.qemuMonitorCommand(
                domain, cmd,
                libvirt_qemu.VIR_DOMAIN_QEMU_MONITOR_COMMAND_DEFAULT,
            )
            _check_qmp_response(resp, f"scroll {direction}")


def qmp_type_text(
    conn: "libvirt.virConnect",  # type: ignore[name-defined]
    domain_name: str,
    text: str,
) -> None:
    """Type a string by sending QMP key events for each character.

    Handles lowercase/uppercase ASCII, digits, and common symbols.
    Special characters are mapped to their shifted QCode equivalents.
    """
    # Map characters to (qcode, needs_shift).
    _CHAR_TO_QCODE: dict[str, tuple[str, bool]] = {}
    for c in "abcdefghijklmnopqrstuvwxyz":
        _CHAR_TO_QCODE[c] = (c, False)
        _CHAR_TO_QCODE[c.upper()] = (c, True)
    for i, c in enumerate("1234567890"):
        _CHAR_TO_QCODE[c] = (c, False)
    _CHAR_TO_QCODE[" "] = ("spc", False)
    _CHAR_TO_QCODE["\n"] = ("ret", False)
    _CHAR_TO_QCODE["\t"] = ("tab", False)
    # Shifted digit-row symbols.
    for sym, qc in [
        ("!", "1"), ("@", "2"), ("#", "3"), ("$", "4"), ("%", "5"),
        ("^", "6"), ("&", "7"), ("*", "8"), ("(", "9"), (")", "0"),
    ]:
        _CHAR_TO_QCODE[sym] = (qc, True)
    # Common punctuation.
    for sym, qc, shifted in [
        ("-", "minus", False), ("_", "minus", True),
        ("=", "equal", False), ("+", "equal", True),
        ("[", "bracket_left", False), ("{", "bracket_left", True),
        ("]", "bracket_right", False), ("}", "bracket_right", True),
        (";", "semicolon", False), (":", "semicolon", True),
        ("'", "apostrophe", False), ('"', "apostrophe", True),
        (",", "comma", False), ("<", "comma", True),
        (".", "dot", False), (">", "dot", True),
        ("/", "slash", False), ("?", "slash", True),
        ("\\", "backslash", False), ("|", "backslash", True),
        ("`", "grave_accent", False), ("~", "grave_accent", True),
    ]:
        _CHAR_TO_QCODE[sym] = (qc, shifted)

    for ch in text:
        entry = _CHAR_TO_QCODE.get(ch)
        if entry is None:
            # Skip unknown characters.
            logger.debug("qmp_type_text: skipping unknown char %r", ch)
            continue
        qcode, needs_shift = entry
        if needs_shift:
            qmp_send_key_event(conn, domain_name, "shift", down=True)
        qmp_send_key_event(conn, domain_name, qcode)
        if needs_shift:
            qmp_send_key_event(conn, domain_name, "shift", down=False)


# QCode name mapping for common special keys and modifiers.
NAMED_KEY_TO_QCODE: dict[str, str] = {
    "return": "ret",
    "enter": "ret",
    "tab": "tab",
    "escape": "esc",
    "backspace": "backspace",
    "space": "spc",
    "delete": "delete",
    "insert": "insert",
    "home": "home",
    "end": "end",
    "pageup": "pgup",
    "pagedown": "pgdn",
    "up": "up",
    "down": "down",
    "left": "left",
    "right": "right",
    "f1": "f1", "f2": "f2", "f3": "f3", "f4": "f4",
    "f5": "f5", "f6": "f6", "f7": "f7", "f8": "f8",
    "f9": "f9", "f10": "f10", "f11": "f11", "f12": "f12",
    # Modifiers.
    "ctrl": "ctrl",
    "alt": "alt",
    "shift": "shift",
    "super": "meta_l",
}


def qmp_send_key_combo(
    conn: "libvirt.virConnect",  # type: ignore[name-defined]
    domain_name: str,
    key_str: str,
) -> None:
    """Send a key or key combination (e.g. ``"ctrl+a"``, ``"Return"``).

    Parses modifier+key combos separated by ``+``.  Named keys are
    mapped to QCode via :data:`NAMED_KEY_TO_QCODE`.  Single ASCII
    characters are used as-is.
    """
    parts = key_str.split("+")

    if len(parts) == 1:
        # Single key.
        key = parts[0]
        qcode = NAMED_KEY_TO_QCODE.get(key.lower())
        if qcode:
            qmp_send_key_event(conn, domain_name, qcode)
        elif len(key) == 1:
            # Single printable character — type it.
            qmp_type_text(conn, domain_name, key)
        else:
            # Try as literal qcode.
            qmp_send_key_event(conn, domain_name, key.lower())
    else:
        # Modifier combo: press modifiers, press key, release all.
        modifiers = parts[:-1]
        key = parts[-1]

        mod_qcodes = [
            NAMED_KEY_TO_QCODE.get(m.lower(), m.lower())
            for m in modifiers
        ]
        key_qcode = NAMED_KEY_TO_QCODE.get(key.lower())
        if key_qcode is None:
            key_qcode = key.lower() if len(key) == 1 else key.lower()

        # Press modifiers.
        for mq in mod_qcodes:
            qmp_send_key_event(conn, domain_name, mq, down=True)
        # Press and release the main key.
        qmp_send_key_event(conn, domain_name, key_qcode)
        # Release modifiers (reverse order).
        for mq in reversed(mod_qcodes):
            qmp_send_key_event(conn, domain_name, mq, down=False)


# ---------------------------------------------------------------------------
# Logging helper
# ---------------------------------------------------------------------------


def _log(log_file: Path | None, message: str) -> None:
    """Append a message to the build log file (if provided)."""
    if log_file:
        with open(log_file, "a", encoding="utf-8") as f:
            f.write(message + "\n")
