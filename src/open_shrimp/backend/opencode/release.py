"""The opencode release this project installs, and how it is published.

The version is a constant rather than a probe of whichever opencode a machine
happens to carry.  Host and guest then agree by construction — a Windows host
running the HCS backend has no host opencode at all, and resolving from the
GitHub API instead meant two guests provisioned a day apart ran different
builds against one session database — and a bad upstream release cannot reach
a running instance.

The pinned tag makes each asset immutable; the checksum makes a retagged or
tampered one fail closed.  What this fetches runs with tool access inside the
user's project, which is why it is verified where cloudflared is not.

Six slugs, glibc only.  ``-musl`` would serve Alpine hosts, which nothing else
here supports, and ``-baseline`` would serve pre-AVX2 x86, which needs a
CPU-flags probe per platform for a 2013 cutoff.
"""

from __future__ import annotations

import platform
import shlex

#: The opencode release every host and every guest installs.
OPENCODE_VERSION = "1.19.6"

#: sha256 of each release asset, keyed by the platform slug in its name.
#: Regenerate with ``scripts/bump_opencode.py``; never edit by hand.
OPENCODE_CHECKSUMS: dict[str, str] = {
    "linux-x64": "47734e08968b30cc22a0bffb6d9feeed76ad4aa743213a12122040392d09a057",
    "linux-arm64": "5b68c1f4c5e75b4134e664cc8f36d634d64208d4fcfe5bcf3b48bab699c2dbac",
    "darwin-x64": "39aabb10005059f80f007a119a33405dcd46325300993eb6cbcc961c7243dd31",
    "darwin-arm64": "c0be3f34dde2fdcb31b25120f303c6ed5b69b828f16e5e0fbecff21a882adda1",
    "windows-x64": "fa31c9ec0bac7611ab12699ef8e2fc4c173fb95ac977b09b189b255b8f559bcc",
    "windows-arm64": "dc72cf0cc9d5b434607e83efc4d172b19020bbc749842681fa195a4c051a4deb",
}

_DOWNLOAD_BASE = "https://github.com/anomalyco/opencode/releases/download"

#: Where to send someone whose platform this cannot fetch for.
INSTALL_DOCS = "https://opencode.ai/docs/"

#: ``(system, machine)`` → slug, where the pair is what ``platform.system()``
#: and ``platform.machine()`` answer, and ``machine`` is ``uname -m`` on the
#: two Unixes.  Only spellings that occur are listed: Linux says ``x86_64``
#: and ``aarch64``, macOS says ``x86_64`` and ``arm64``, Windows says
#: ``AMD64`` and ``ARM64``.
_SLUGS = {
    ("Linux", "x86_64"): "linux-x64",
    ("Linux", "aarch64"): "linux-arm64",
    ("Darwin", "x86_64"): "darwin-x64",
    ("Darwin", "arm64"): "darwin-arm64",
    ("Windows", "AMD64"): "windows-x64",
    ("Windows", "ARM64"): "windows-arm64",
}


def host_slug() -> str | None:
    """The slug for this host, or ``None`` where opencode publishes no build."""
    return _SLUGS.get((platform.system(), platform.machine()))


def linux_guest_slug(machine: str) -> str | None:
    """The slug for a Linux guest reporting *machine* from ``uname -m``.

    Guests are always Linux, so this is the Linux rows of the same table
    rather than a second one that could disagree with it.
    """
    return _SLUGS.get(("Linux", machine.strip()))


def no_build_reason() -> str | None:
    """Why this host cannot have opencode, or ``None`` when it can.

    The single place the refusal is worded: startup validation, the doctor and
    the fetch all report the same unrecoverable state, and three spellings of
    it would read as three different problems.
    """
    if host_slug() is not None:
        return None
    return (
        f"no opencode build is published for {platform.system()} "
        f"{platform.machine()}"
    )


def opencode_asset_name(slug: str) -> str:
    """The release asset carrying the CLI for *slug*."""
    ext = "tar.gz" if slug.startswith("linux-") else "zip"
    return f"opencode-{slug}.{ext}"


def opencode_download_url(slug: str, version: str | None = None) -> str:
    """URL of the release asset for *slug*.

    ``None`` means the pin, read now rather than bound as a default argument —
    a default would freeze the value this module was imported with, which is
    exactly what a test repointing the pin needs to change.
    ``scripts/bump_opencode.py`` passes a version explicitly, to hash the
    release it is about to pin, and is the only caller that may.
    """
    return (
        f"{_DOWNLOAD_BASE}/v{version or OPENCODE_VERSION}/"
        f"{opencode_asset_name(slug)}"
    )


def opencode_checksum(slug: str) -> str:
    """The sha256 the asset for *slug* must hash to.

    A slug with no entry is a bug in the table rather than a user's problem,
    so it raises here instead of downgrading to an unverified download.
    """
    digest = OPENCODE_CHECKSUMS.get(slug)
    if not digest:
        raise RuntimeError(
            f"No sha256 recorded for opencode {OPENCODE_VERSION} {slug}; "
            f"regenerate the table with scripts/bump_opencode.py."
        )
    return digest


def version_token(line: str) -> str | None:
    """The version out of a ``--version`` line, or ``None`` when there is none.

    ``opencode --version`` prints the bare number, but a guest image may carry
    a build that pads it with a name or a parenthetical; the number is always
    the first token, sometimes with a ``v`` on it.
    """
    parts = line.strip().split()
    return parts[0].lstrip("v") if parts else None


def guest_install_script(slug: str, *, sudo: bool) -> str:
    """A shell command installing the pinned CLI into a Linux guest's PATH.

    One recipe for both in-guest installers.  They differ only in whether the
    shell is already root — the HCS chroot is, a Lima guest is not — so a
    second copy would exist to carry a three-character difference and would
    drift on the part that matters: ``sha256sum`` runs before ``tar``, so a
    tampered archive is never unpacked.

    Either downloader will do; the rootfs images carry one or the other, not
    reliably both, and both families carry ``sha256sum``.

    The archive unpacks into a ``mktemp -d`` dir because ``/tmp/opencode`` is
    the CLI's own scratch dir once it has run, and a binary extracted there
    collides with it.
    """
    url = shlex.quote(opencode_download_url(slug))
    run = "sudo " if sudo else ""
    return (
        "set -e; "
        'd=$(mktemp -d); '
        f'if command -v curl >/dev/null 2>&1; then curl -fsSL {url} -o "$d/opencode.tar.gz"; '
        f'else wget -q -O "$d/opencode.tar.gz" {url}; fi; '
        f'echo "{opencode_checksum(slug)}  $d/opencode.tar.gz" | sha256sum -c -; '
        'tar -xzf "$d/opencode.tar.gz" -C "$d"; '
        f'{run}install -m 755 "$d/opencode" /usr/local/bin/opencode; '
        'rm -f "$d/opencode.tar.gz" "$d/opencode"; rmdir "$d"'
    )
