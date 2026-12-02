"""Syncthing lifecycle and REST API wrapper.

Handles: downloading the correct binary from GitHub releases on first run,
generating a home directory with cert/key/config.xml, patching config.xml
to expose a private REST API on 127.0.0.1:8385, running syncthing as a
managed subprocess with automatic restart, and exposing a small typed
client over the pieces of the REST API that the app cares about.

The Syncthing REST API lives on the GUI port, so we do not truly "disable"
the GUI. We bind it to loopback, set a random API key, and never open a
browser. The end user never sees a web UI.
"""

from __future__ import annotations

import io
import logging
import platform
import shutil
import stat
import subprocess
import tarfile
import tempfile
import threading
import time
import uuid
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any
from urllib.error import URLError
from urllib.request import Request, urlopen

import requests

from . import config
from ._release_key import SYNCTHING_RELEASE_FINGERPRINT, SYNCTHING_RELEASE_KEY
from ._syncthing_hashes import SYNCTHING_PINNED_SHA256

log = logging.getLogger(__name__)

_DOWNLOAD_TIMEOUT = 120
_API_TIMEOUT = 10
_STARTUP_PING_TIMEOUT = 3  # short per-attempt timeout during startup probing
_STARTUP_WAIT = 60  # initial scan on Windows with slow storage can exceed 30s
_RESTART_DELAY = 10
_RESTART_DELAY_MAX = 300


class SyncthingError(RuntimeError):
    """Raised for any unrecoverable Syncthing failure surfaced to callers."""


def _next_restart_delay(current: int) -> int:
    """Return the next bounded delay after an unsuccessful restart."""
    return min(current * 2, _RESTART_DELAY_MAX)


def _platform_archive_info() -> tuple[str, str, str]:
    """Return (os_name, arch, extension) for the syncthing release asset."""
    system = platform.system()
    machine = platform.machine().lower()
    arch_map = {
        "x86_64": "amd64",
        "amd64": "amd64",
        "arm64": "arm64",
        "aarch64": "arm64",
        "armv7l": "arm",
        "i386": "386",
        "i686": "386",
    }
    arch = arch_map.get(machine)
    if arch is None:
        raise SyncthingError(f"Unsupported CPU architecture: {machine}")
    if system == "Windows":
        return "windows", arch, "zip"
    if system == "Darwin":
        return "macos", arch, "zip"
    if system == "Linux":
        return "linux", arch, "tar.gz"
    raise SyncthingError(f"Unsupported platform: {system}")


def _release_asset_url(version: str) -> str:
    os_name, arch, ext = _platform_archive_info()
    v = version if version.startswith("v") else f"v{version}"
    stem = f"syncthing-{os_name}-{arch}-{v}"
    return f"https://github.com/syncthing/syncthing/releases/download/{v}/{stem}.{ext}"


def _asc_url(version: str) -> str:
    v = version if version.startswith("v") else f"v{version}"
    return f"https://github.com/syncthing/syncthing/releases/download/{v}/sha256sum.txt.asc"


def _parse_sha256sums(data: bytes) -> dict[str, str]:
    """Parse the ``<hash>  <filename>`` lines out of a sha256sum.txt.asc body.

    The file is a PGP-signed cleartext message; we keep only the hash
    lines and skip the armor header / signature blocks. Returns a dict
    mapping archive filename (e.g. ``syncthing-linux-amd64-v2.0.16.tar.gz``)
    to its lowercase hex SHA-256.
    """
    out: dict[str, str] = {}
    for raw_line in data.decode("ascii", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("-----") or line.startswith("Hash:"):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        digest, name = parts
        name = name.strip().lstrip("*")
        digest = digest.lower()
        if len(digest) == 64 and all(c in "0123456789abcdef" for c in digest):
            out[name] = digest
    return out


def _gpg_verify(gpg_bin: str, signed_asc: bytes, home: str) -> str:
    """Run ``gpg --verify`` on *signed_asc* in a throwaway *home* and return
    the ``--status-fd`` text. Imports the embedded release key first.

    Split out so tests can stub the gpg invocation with canned status-fd
    output without spawning a process.
    """
    with tempfile.NamedTemporaryFile(suffix=".asc", delete=False) as asc_f:
        asc_f.write(signed_asc)
        asc_path = asc_f.name
    try:
        # Import the embedded trust anchor into the isolated keyring. We never
        # touch the user's real keyring or fetch anything from a keyserver.
        subprocess.run(
            [gpg_bin, "--batch", "--homedir", home, "--import"],
            input=SYNCTHING_RELEASE_KEY.encode("utf-8"),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=30,
            check=False,
        )
        # We only need stdout, which carries the --status-fd machine-readable
        # lines (pure ASCII). gpg's human-readable stderr is locale-dependent
        # and may contain non-UTF-8 bytes, so discard it rather than decode it.
        result = subprocess.run(
            [gpg_bin, "--batch", "--homedir", home, "--status-fd", "1", "--verify", asc_path],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=30,
            check=False,
        )
        return (result.stdout or b"").decode("ascii", errors="replace")
    finally:
        try:
            Path(asc_path).unlink()
        except OSError:
            pass


def _verify_release_signature(signed_asc: bytes) -> None:
    """Verify the PGP signature on Syncthing's ``sha256sum.txt.asc``.

    Acceptance requires a ``VALIDSIG`` status line whose key fingerprint
    equals the pinned Syncthing release fingerprint. We key off the
    machine-readable ``--status-fd`` output (locale-independent and stable
    across gpg versions), never off human-readable text like "Good
    signature".

    Policy:
      * gpg present + a VALIDSIG signed by the pinned key -> accept.
      * gpg present + no such VALIDSIG (bad sig, wrong key, unparseable)
        -> raise SyncthingError and refuse to extract. We do NOT silently
        downgrade to hash-only when a verifier is available: an attacker
        who can forge a malformed .asc to force a fallback is exactly the
        threat this closes.
      * gpg absent -> raise SyncthingError. A network-fetched hash cannot
        vouch for itself; falling back to hash-only when gpg is missing
        would make the signature check cosmetic. Stock Windows and macOS
        users stay safe because the default version uses hashes pinned in
        source (no network fetch, no gpg needed). Only explicitly requested
        non-pinned versions require a live signature verification.

    Note: Syncthing's .asc is double-signed (current key + a legacy key).
    gpg emits NO_PUBKEY/ERRSIG for the legacy key we don't ship, which
    makes the process exit non-zero even when the current key's signature
    is valid. We therefore ignore the exit code entirely and rely solely
    on the presence of a matching VALIDSIG line.
    """
    gpg_bin = shutil.which("gpg") or shutil.which("gpg2")
    if not gpg_bin:
        raise SyncthingError(
            "gpg is not available on PATH, so the Syncthing release signature "
            "cannot be verified. Install gpg (GnuPG) to use a non-pinned "
            "Syncthing version, or use the default pinned version which does "
            "not require a runtime signature check."
        )
    with tempfile.TemporaryDirectory() as home:
        Path(home).chmod(0o700)
        status = _gpg_verify(gpg_bin, signed_asc, home)
    pinned = SYNCTHING_RELEASE_FINGERPRINT.upper()
    for line in status.splitlines():
        # Line shape: "[GNUPG:] VALIDSIG <fingerprint> <created> <timestamp> ..."
        if line.startswith("[GNUPG:] VALIDSIG "):
            fields = line.split()
            # fields[0] == "[GNUPG:]", fields[1] == "VALIDSIG", fields[2] == fingerprint
            if len(fields) >= 3 and fields[2].upper() == pinned:
                log.info(
                    "Syncthing sha256sum.txt.asc signature verified (key %s)",
                    pinned,
                )
                return
    raise SyncthingError(
        "Syncthing sha256sum.txt.asc signature is invalid or was not signed by "
        f"the pinned release key ({pinned}). Refusing to extract. This may "
        "indicate a tampered download or a Syncthing release-key rotation; "
        "re-run, and if it persists this may need a clipsync update."
    )


def _fetch_official_sha256sums(version: str) -> dict[str, str]:
    """Fetch Syncthing's published sha256sum.txt.asc for *version* and
    return its parsed ``<hash>  <filename>`` mapping.

    The signature is verified first (see :func:`_verify_release_signature`);
    on a signature failure this raises SyncthingError rather than
    returning hashes, so a tampered sums file can never reach the hash
    comparison.

    A fetch failure also raises. We are about to execute the archive we
    downloaded, so "could not check" has to be fatal: an attacker able to
    drop or poison this one request would otherwise get an unverified
    binary run, which is precisely the threat the hash check exists to
    close. Availability is the cost, and it is the correct trade here.
    """
    try:
        data = _download(_asc_url(version))
    except URLError as exc:
        raise SyncthingError(
            f"Failed to fetch Syncthing sha256sum.txt.asc: {exc}. Refusing to "
            "extract an unverified Syncthing binary. Check your network and retry."
        ) from exc
    _verify_release_signature(data)
    return _parse_sha256sums(data)


def _archive_filename(version: str) -> str:
    """Return the release asset filename for this platform and version."""
    os_name, arch, ext = _platform_archive_info()
    v = version if version.startswith("v") else f"v{version}"
    return f"syncthing-{os_name}-{arch}-{v}.{ext}"


def _expected_archive_hash(archive_name: str, version: str) -> str:
    """Return the trusted SHA-256 for *archive_name*.

    Prefers the manifest pinned in the source tree. Those hashes come from a
    sha256sum.txt.asc whose PGP signature was verified against the pinned
    release key at release-prep time, by
    ``tools/refresh_syncthing_hashes.py``.

    Pinning matters because the runtime signature check needs gpg on PATH,
    and stock Windows and macOS do not ship it, so for most users that check
    degraded to hash-only and the hash arrived from the same origin as the
    download it was meant to vouch for. A pinned manifest moves the trust
    anchor into reviewed source and takes the network out of the decision.

    The live fetch remains only as a fallback for a version we have not
    pinned, which normally means an explicitly requested non-default one.
    """
    v = version if version.startswith("v") else f"v{version}"
    pinned = SYNCTHING_PINNED_SHA256.get(v, {}).get(archive_name)
    if pinned is not None:
        log.debug("Using pinned hash for %s", archive_name)
        return pinned

    log.warning(
        "No pinned hash for %s; falling back to fetching sha256sum.txt.asc. "
        "Run tools/refresh_syncthing_hashes.py to pin this version.",
        archive_name,
    )
    expected = _fetch_official_sha256sums(version).get(archive_name)
    if expected is None:
        raise SyncthingError(
            f"No hash for {archive_name} in sha256sum.txt.asc. Refusing to extract an unverified Syncthing binary."
        )
    return expected


def _verify_archive_hash(data: bytes, version: str) -> None:
    """Raise SyncthingError unless *data* (the downloaded archive bytes)
    matches the trusted SHA-256 for this platform's release archive.

    Every failure path is fatal. The archive is about to be extracted and
    executed, so an unverifiable download must never be trusted; a missing
    hash is indistinguishable from one an attacker stripped.
    """
    archive_name = _archive_filename(version)
    expected = _expected_archive_hash(archive_name, version)

    import hashlib

    actual = hashlib.sha256(data).hexdigest()
    if actual != expected:
        raise SyncthingError(
            f"Syncthing archive hash mismatch for {archive_name}: "
            f"expected {expected}, got {actual}. Refusing to extract."
        )
    log.info("Syncthing archive hash verified for %s", archive_name)


def _download(url: str) -> bytes:
    log.info("Downloading %s", url)
    req = Request(url, headers={"User-Agent": "ClipSync/1.0"})
    with urlopen(req, timeout=_DOWNLOAD_TIMEOUT) as resp:
        return resp.read()


def _extract_binary(data: bytes, ext: str, dest_dir: Path) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    target_name = config.platform_binary_name()
    target = dest_dir / target_name

    if ext == "zip":
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            members = [m for m in zf.namelist() if m.endswith(f"/{target_name}") or m.endswith(target_name)]
            if not members:
                raise SyncthingError("Syncthing binary not found in archive")
            # The release archive also ships helper files (e.g.
            # etc/firewall-ufw/syncthing) that share the binary's basename.
            # The real binary sits directly under the top-level release dir,
            # so prefer the shallowest matching path.
            members.sort(key=lambda m: m.count("/"))
            with zf.open(members[0]) as src, target.open("wb") as dst:
                shutil.copyfileobj(src, dst)
    else:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tf:
            tar_members = [
                m for m in tf.getmembers() if m.name.endswith(f"/{target_name}") or m.name.endswith(target_name)
            ]
            if not tar_members:
                raise SyncthingError("Syncthing binary not found in archive")
            tar_members.sort(key=lambda m: m.name.count("/"))
            extracted = tf.extractfile(tar_members[0])
            if extracted is None:
                raise SyncthingError("Failed to extract syncthing binary")
            with target.open("wb") as dst:
                shutil.copyfileobj(extracted, dst)

    if platform.system() != "Windows":
        target.chmod(target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return target


def _binary_version(binary: Path) -> str:
    """Return the version string reported by the binary, e.g. 'v1.27.10'."""
    try:
        result = subprocess.run(
            [str(binary), "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        for part in (result.stdout or "").split():
            if part.startswith("v") and part[1:2].isdigit():
                return part
    except Exception:
        pass
    return ""


def _file_sha256(path: Path) -> str:
    import hashlib

    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _binary_digest_path() -> Path:
    return config.SYNCTHING_BIN_DIR / "syncthing.sha256"


def _record_binary_digest(binary: Path, version: str) -> None:
    """Pin the hash of a binary we just extracted from a verified archive."""
    want = version if version.startswith("v") else f"v{version}"
    path = _binary_digest_path()
    try:
        path.write_text(f"{want} {_file_sha256(binary)}\n", encoding="utf-8")
        config.set_file_permissions(path)
    except OSError:
        log.warning("Could not record Syncthing binary digest at %s", path)


def _binary_digest_matches(binary: Path, version: str) -> bool:
    """True if *binary* still hashes to what we recorded at install time.

    This is deliberately weaker than it looks, and the limit is worth being
    explicit about: the digest file lives beside the binary, so anyone who
    can overwrite one can overwrite the other. What it does buy is detection
    of the cases that actually happen -- Syncthing self-upgrading over its
    own binary, a partial or corrupted extraction, and any tampering that
    does not also know to rewrite the digest. Checking `--version` alone
    buys none of that, since a replaced binary can simply print the string
    we want to see.
    """
    want = version if version.startswith("v") else f"v{version}"
    try:
        recorded = _binary_digest_path().read_text(encoding="utf-8").split()
    except OSError:
        return False
    if len(recorded) != 2 or recorded[0] != want:
        return False
    try:
        return recorded[1] == _file_sha256(binary)
    except OSError:
        return False


def ensure_binary(version: str = config.SYNCTHING_VERSION) -> Path:
    """Return the path to a working Syncthing binary at exactly *version*.

    Re-downloads if the binary is missing, empty, was self-upgraded to a
    different version (Syncthing replaces its own binary on upgrade, which
    would otherwise silently drift from the pinned version), or no longer
    matches the digest recorded when we installed it.

    An offline start with a good binary stays working: the digest check is
    local, so no network is touched on the happy path. An offline start with
    a bad binary fails, which is intended -- running an unverifiable
    Syncthing is worse than not starting.
    """
    binary = config.syncthing_binary_path()
    want = version if version.startswith("v") else f"v{version}"
    if binary.exists() and binary.stat().st_size > 0:
        on_disk = _binary_version(binary)
        if on_disk == want:
            if _binary_digest_matches(binary, version):
                return binary
            log.warning(
                "Syncthing binary at %s reports %s but does not match the digest recorded at install; re-downloading",
                binary,
                on_disk,
            )
        else:
            log.info(
                "Syncthing binary is %s but pinned version is %s; re-downloading",
                on_disk,
                want,
            )
    _, _, ext = _platform_archive_info()
    url = _release_asset_url(version)
    try:
        data = _download(url)
    except URLError as exc:
        raise SyncthingError(f"Failed to download Syncthing: {exc}") from exc
    _verify_archive_hash(data, version)
    extracted = _extract_binary(data, ext, config.SYNCTHING_BIN_DIR)
    _record_binary_digest(extracted, version)
    log.info("Installed syncthing binary at %s", extracted)
    return extracted


def _run_capture(args: list[str], timeout: int = 30) -> str:
    result = subprocess.run(
        args,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    return (result.stdout or "") + (result.stderr or "")


def _generate_home(binary: Path, home: Path) -> None:
    """Run `syncthing generate --home=<home>` to produce cert/key/config."""
    home.mkdir(parents=True, exist_ok=True)
    if (home / "config.xml").exists():
        return
    log.info("Generating Syncthing home at %s", home)
    output = _run_capture([str(binary), "generate", f"--home={home}", "--no-default-folder"])
    if not (home / "config.xml").exists():
        raise SyncthingError(f"syncthing generate did not produce config.xml: {output}")


_LUHN_BASE32 = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"


def _luhn32(s: str) -> str:
    """Compute Syncthing's Luhn mod-32 check character over a base32 string."""
    factor = 1
    total = 0
    n = 32
    for ch in s:
        codepoint = _LUHN_BASE32.index(ch)
        addend = factor * codepoint
        factor = 3 - factor
        addend = (addend // n) + (addend % n)
        total += addend
    check = (n - (total % n)) % n
    return _LUHN_BASE32[check]


def _device_id_from_cert(cert_pem_path: Path) -> str:
    """Compute the Syncthing device ID from a PEM-encoded certificate.

    The device ID is the SHA-256 of the DER-encoded cert, base32 encoded
    (no padding), split into four 13-char chunks each followed by a Luhn
    mod-32 check character, then chunked with hyphens every 7 chars.
    This matches Syncthing's own DeviceID.String() exactly, so it always
    returns the self device (unlike config.xml which after pairing holds
    multiple <device> entries with no reliable self marker).
    """
    import base64
    import hashlib

    from cryptography import x509
    from cryptography.hazmat.primitives.serialization import Encoding

    cert = x509.load_pem_x509_certificate(cert_pem_path.read_bytes())
    der = cert.public_bytes(Encoding.DER)
    digest = hashlib.sha256(der).digest()
    b32 = base64.b32encode(digest).decode("ascii").rstrip("=")
    # 256 bits -> 52 base32 chars. Split into 4 x 13, append Luhn check on each.
    if len(b32) != 52:
        raise SyncthingError(f"Unexpected base32 length {len(b32)} for device id")
    chunks = [b32[i : i + 13] for i in range(0, 52, 13)]
    with_checks = "".join(c + _luhn32(c) for c in chunks)  # 56 chars
    return "-".join(with_checks[i : i + 7] for i in range(0, 56, 7))


def _read_device_id(binary: Path, home: Path) -> str:
    """Return our own device ID, derived from cert.pem like Syncthing does.

    Syncthing's device ID is the SHA-256 of its certificate, Luhn-
    checksummed and hyphen-chunked. Deriving from the cert is the only
    reliable way: config.xml after pairing holds multiple <device>
    entries with no distinguishable self marker, and --device-id isn't
    supported across all Syncthing versions.
    """
    cert_path = home / "cert.pem"
    if cert_path.exists():
        try:
            return _device_id_from_cert(cert_path)
        except Exception:
            log.exception("Failed to derive device ID from cert.pem, falling back to config.xml")

    # Fallback for anyone without cert.pem (shouldn't happen post-generate).
    config_path = home / "config.xml"
    tree = ET.parse(config_path)
    root = tree.getroot()
    for device in root.findall("device"):
        did = device.get("id", "")
        if did and "-" in did and len(did) >= 50:
            return did
    raise SyncthingError("Could not determine device ID")


def _xml_set(element: ET.Element, tag: str, text: str) -> ET.Element:
    child = element.find(tag)
    if child is None:
        child = ET.SubElement(element, tag)
    child.text = text
    return child


def _patch_config(home: Path, api_key: str, folder_path: Path, device_id: str) -> None:
    """Rewrite config.xml to reflect our desired GUI port, API key, folder."""
    config_path = home / "config.xml"
    tree = ET.parse(config_path)
    root = tree.getroot()

    gui = root.find("gui")
    if gui is None:
        gui = ET.SubElement(root, "gui")
    gui.set("enabled", "true")
    gui.set("tls", "false")
    _xml_set(gui, "address", f"{config.SYNCTHING_API_HOST}:{config.SYNCTHING_API_PORT}")
    _xml_set(gui, "apikey", api_key)
    _xml_set(gui, "theme", "default")

    # Preserve the folder's existing device-share list across restarts.
    # Without this, pairing.share_folder_with_device() only re-adds peers
    # in response to *new* pending-device events — already-paired peers
    # silently drop out of the share list on every restart, leaving
    # Syncthing connected at the device level but detached at the folder
    # level (completion=0, remoteState=unknown).
    import copy as _copy

    preserved_device_elements: list[ET.Element] = []
    existing_folder = next(
        (f for f in root.findall("folder") if f.get("id") == config.CLIPBOARD_FOLDER_ID),
        None,
    )
    if existing_folder is not None:
        preserved_device_elements = [_copy.deepcopy(d) for d in existing_folder.findall("device")]

    for folder in list(root.findall("folder")):
        root.remove(folder)

    folder = ET.SubElement(root, "folder")
    folder.set("id", config.CLIPBOARD_FOLDER_ID)
    folder.set("label", "ClipSync")
    folder.set("path", str(folder_path))
    folder.set("type", "sendreceive")
    folder.set("rescanIntervalS", "10")
    folder.set("fsWatcherEnabled", "true")
    folder.set("fsWatcherDelayS", "1")
    folder.set("ignorePerms", "false")
    folder.set("autoNormalize", "true")
    # Keep no conflict copies: each one is a stale clip left in plaintext.
    _xml_set(folder, "maxConflicts", "0")

    seen_ids: set[str] = set()
    for dev_el in preserved_device_elements:
        did = dev_el.get("id", "")
        if not did or did in seen_ids:
            continue
        folder.append(dev_el)
        seen_ids.add(did)
    if device_id not in seen_ids:
        fdev = ET.SubElement(folder, "device")
        fdev.set("id", device_id)
        fdev.set("introducedBy", "")
        seen_ids.add(device_id)
    peers_preserved = len(seen_ids) - 1
    if peers_preserved:
        log.info("Preserved %d folder peer(s) across restart", peers_preserved)

    options = root.find("options")
    if options is None:
        options = ET.SubElement(root, "options")
    _xml_set(options, "startBrowser", "false")
    _xml_set(options, "urAccepted", "-1")
    _xml_set(options, "crashReportingEnabled", "false")

    tree.write(config_path, encoding="utf-8", xml_declaration=True)


def _remove_clipboard_conflicts(folder_path: Path) -> int:
    """Delete leftover clipboard.sync-conflict-* copies from older versions."""
    removed = 0
    for stem in {Path(config.CLIPBOARD_FILENAME).stem, Path(config.CLIPBOARD_IMAGE_FILENAME).stem}:
        for path in folder_path.glob(f"{stem}.sync-conflict-*"):
            try:
                path.unlink()
                removed += 1
            except OSError as exc:
                log.warning("Could not delete clipboard conflict copy %s: %s", path.name, exc)
    if removed:
        log.info("Deleted %d old clipboard conflict copies", removed)
    return removed


def prepare_home(binary: Path, settings: config.Settings) -> str:
    """Ensure a ready-to-use Syncthing home. Returns our device ID."""
    config.ensure_directories()
    _generate_home(binary, config.SYNCTHING_HOME)
    device_id = _read_device_id(binary, config.SYNCTHING_HOME)
    api_key = settings.get("api_key") or uuid.uuid4().hex
    settings.set("api_key", api_key)
    folder_path = Path(settings.get("sync_folder") or config.SYNC_FOLDER)
    folder_path.mkdir(parents=True, exist_ok=True)
    _patch_config(config.SYNCTHING_HOME, api_key, folder_path, device_id)
    _remove_clipboard_conflicts(folder_path)
    return device_id


def _find_orphan_syncthing_pids(binary_path: Path) -> list[int]:
    """Return PIDs of syncthing processes running from our managed binary.

    Match by executable path, not just name: a user may have an unrelated
    Syncthing install on the same machine that we must not touch.
    """
    target = str(binary_path).lower() if platform.system() == "Windows" else str(binary_path)
    creationflags = 0
    if platform.system() == "Windows":
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    if platform.system() == "Windows":
        ps_script = (
            "Get-CimInstance Win32_Process -Filter \"Name='syncthing.exe'\" | "
            'ForEach-Object { "$($_.ProcessId)|$($_.ExecutablePath)" }'
        )
        try:
            result = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_script],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
                creationflags=creationflags,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            return []
        pids: list[int] = []
        for line in (result.stdout or "").splitlines():
            pid_part, sep, exe_part = line.strip().partition("|")
            if not sep or not pid_part.isdigit():
                continue
            if exe_part.strip().lower() == target:
                pids.append(int(pid_part))
        return pids

    try:
        result = subprocess.run(
            ["ps", "-eo", "pid=,comm=,command="],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return []
    pids = []
    for line in (result.stdout or "").splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) < 3 or parts[1] != "syncthing":
            continue
        pid_str, _, command = parts
        first_token = command.split(None, 1)[0]
        if first_token == target and pid_str.isdigit():
            pids.append(int(pid_str))
    return pids


def _kill_pid(pid: int) -> None:
    if platform.system() == "Windows":
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.run(
            ["taskkill", "/F", "/PID", str(pid)],
            capture_output=True,
            timeout=5,
            check=False,
            creationflags=creationflags,
        )
        return
    import os
    import signal as _signal

    try:
        os.kill(pid, _signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.1)
    try:
        os.kill(pid, _signal.SIGKILL)  # type: ignore[attr-defined]
    except (ProcessLookupError, PermissionError):
        pass


def kill_orphaned_syncthings() -> int:
    """Terminate leftover syncthings from a previous, ungracefully-killed run.

    If the Python parent is force-killed (OS kill, crash, logoff during a
    hang), its Syncthing child is not cascaded the signal. It keeps
    holding the database lock and GUI port, and every future clipsync
    startup then spawn-and-dies in a 10s loop forever. Sweeping these on
    start makes the service self-healing.
    """
    binary = config.syncthing_binary_path()
    if not binary.exists():
        return 0
    try:
        pids = _find_orphan_syncthing_pids(binary)
    except Exception:
        log.debug("Orphan scan failed", exc_info=True)
        return 0
    killed = 0
    for pid in pids:
        try:
            _kill_pid(pid)
            killed += 1
            log.info("Terminated orphaned syncthing process (pid=%s)", pid)
        except Exception:
            log.warning("Could not terminate orphan syncthing pid=%s", pid, exc_info=True)
    if killed:
        # Windows needs a few seconds to release Syncthing's LevelDB lock file
        # after the process exits; 1s was not enough on slow storage.
        time.sleep(3.0)
    return killed


class SyncthingClient:
    """Thin wrapper over the Syncthing REST API used by the app."""

    def __init__(self, api_key: str, base_url: str = config.SYNCTHING_API_URL) -> None:
        self._base = base_url.rstrip("/")
        self._session = requests.Session()
        self._session.headers["X-API-Key"] = api_key
        self._cached_device_id: str | None = None

    def _url(self, path: str) -> str:
        return f"{self._base}{path}"

    def _get(self, path: str) -> Any:
        resp = self._session.get(self._url(path), timeout=_API_TIMEOUT)
        resp.raise_for_status()
        if resp.content:
            return resp.json()
        return None

    def _post(self, path: str, payload: Any = None) -> Any:
        resp = self._session.post(self._url(path), json=payload, timeout=_API_TIMEOUT)
        resp.raise_for_status()
        if resp.content:
            try:
                return resp.json()
            except ValueError:
                return resp.text
        return None

    def _put(self, path: str, payload: Any) -> Any:
        resp = self._session.put(self._url(path), json=payload, timeout=_API_TIMEOUT)
        resp.raise_for_status()
        if resp.content:
            try:
                return resp.json()
            except ValueError:
                return resp.text
        return None

    def ping(self, timeout: float = _API_TIMEOUT) -> bool:
        try:
            self._session.get(self._url("/rest/system/ping"), timeout=timeout)
            return True
        except requests.RequestException:
            return False

    def wait_until_ready(self, timeout: float = _STARTUP_WAIT) -> bool:
        """Poll until Syncthing responds to ping or the deadline passes.

        Uses _STARTUP_PING_TIMEOUT (3s) per attempt instead of _API_TIMEOUT
        (10s). With 10s/attempt and a 30s window we only got 2-3 tries;
        now we get ~17 in 60s, which survives the initial DB scan on slow
        Windows storage.
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.ping(timeout=_STARTUP_PING_TIMEOUT):
                return True
            time.sleep(0.5)
        return False

    def get_device_id(self) -> str:
        if self._cached_device_id is None:
            status = self._get("/rest/system/status")
            self._cached_device_id = status["myID"]
        return self._cached_device_id

    def get_config(self) -> dict[str, Any]:
        return self._get("/rest/config")

    def get_devices(self) -> list[dict[str, Any]]:
        return self._get("/rest/config/devices") or []

    def get_folders(self) -> list[dict[str, Any]]:
        return self._get("/rest/config/folders") or []

    def get_pending_devices(self) -> dict[str, dict[str, Any]]:
        try:
            data = self._get("/rest/cluster/pending/devices")
        except requests.HTTPError:
            return {}
        return data or {}

    def get_discovered_devices(self) -> dict[str, list[str]]:
        """Devices seen via local broadcast + global discovery, keyed by ID."""
        try:
            data = self._get("/rest/system/discovery")
        except requests.RequestException:
            return {}
        if not isinstance(data, dict):
            return {}
        return {k: list(v.get("addresses") or []) if isinstance(v, dict) else list(v or []) for k, v in data.items()}

    def get_connections(self) -> dict[str, Any]:
        return self._get("/rest/system/connections") or {}

    def get_folder_status(self, folder_id: str = config.CLIPBOARD_FOLDER_ID) -> dict[str, Any]:
        return self._get(f"/rest/db/status?folder={folder_id}") or {}

    def get_device_completion(self, device_id: str, folder_id: str = config.CLIPBOARD_FOLDER_ID) -> dict[str, Any]:
        return self._get(f"/rest/db/completion?device={device_id}&folder={folder_id}") or {}

    def add_device(self, device_id: str, name: str = "") -> None:
        """Idempotently add a remote device to our config."""
        devices = self.get_devices()
        if any(d.get("deviceID") == device_id for d in devices):
            return
        payload = {
            "deviceID": device_id,
            "name": name or device_id[:7],
            "addresses": ["dynamic"],
            "compression": "metadata",
            "introducer": False,
            "paused": False,
            "autoAcceptFolders": True,
        }
        self._post("/rest/config/devices", payload)

    def share_folder_with_device(self, device_id: str, folder_id: str = config.CLIPBOARD_FOLDER_ID) -> None:
        folders = self.get_folders()
        target = next((f for f in folders if f.get("id") == folder_id), None)
        if target is None:
            raise SyncthingError(f"Folder {folder_id!r} not found in config")
        folder_devices = target.get("devices") or []
        if any(d.get("deviceID") == device_id for d in folder_devices):
            return
        folder_devices.append({"deviceID": device_id, "introducedBy": ""})
        target["devices"] = folder_devices
        self._put(f"/rest/config/folders/{folder_id}", target)

    def rename_device(self, device_id: str, new_name: str) -> None:
        """Update the display name of a configured device."""
        devices = self.get_devices()
        target = next((d for d in devices if d.get("deviceID") == device_id), None)
        if target is None:
            raise SyncthingError(f"Device {device_id!r} not in config")
        target["name"] = new_name
        self._put(f"/rest/config/devices/{device_id}", target)

    def remove_device(self, device_id: str) -> None:
        try:
            self._session.delete(self._url(f"/rest/config/devices/{device_id}"), timeout=_API_TIMEOUT)
        except requests.RequestException as exc:
            log.warning("Failed to remove device %s: %s", device_id, exc)

    def set_folder_paused(self, paused: bool, folder_id: str = config.CLIPBOARD_FOLDER_ID) -> None:
        folders = self.get_folders()
        target = next((f for f in folders if f.get("id") == folder_id), None)
        if target is None:
            return
        if bool(target.get("paused")) == paused:
            return
        target["paused"] = paused
        self._put(f"/rest/config/folders/{folder_id}", target)

    def connected_devices(self) -> list[dict[str, Any]]:
        """Return a list of {deviceID, name, connected, address} for paired devices."""
        devices = self.get_devices()
        my_id = self.get_device_id()
        try:
            connections = self.get_connections().get("connections") or {}
        except requests.RequestException:
            # Connection status is best-effort; don't fail the whole call.
            connections = {}
        out: list[dict[str, Any]] = []
        for d in devices:
            did = d.get("deviceID")
            if not did or did == my_id:
                continue
            conn = connections.get(did) or {}
            completion: float | None = None
            if conn.get("connected"):
                try:
                    completion = float(self.get_device_completion(did).get("completion", 0.0))
                except (requests.RequestException, TypeError, ValueError):
                    completion = None
            out.append(
                {
                    "deviceID": did,
                    "name": d.get("name") or did[:7],
                    "connected": bool(conn.get("connected")),
                    "address": conn.get("address", ""),
                    "completion": completion,
                }
            )
        return out


class SyncthingService:
    """Owns the syncthing subprocess, restarts it if it exits unexpectedly."""

    def __init__(self, settings: config.Settings) -> None:
        self._settings = settings
        self._binary: Path | None = None
        self._proc: subprocess.Popen[str] | None = None
        self._device_id: str = ""
        self._stop = threading.Event()
        self._monitor: threading.Thread | None = None
        self._lock = threading.Lock()
        self.client: SyncthingClient | None = None

    @property
    def device_id(self) -> str:
        return self._device_id

    def start(self) -> None:
        config.ensure_directories()
        self._binary = ensure_binary()
        kill_orphaned_syncthings()
        self._device_id = prepare_home(self._binary, self._settings)
        self.client = SyncthingClient(self._settings.get("api_key"))
        self._spawn()
        if not self.client.wait_until_ready():
            raise SyncthingError("Syncthing did not become ready in time")
        log.info("Syncthing ready (device %s)", self._device_id)
        self._stop.clear()
        self._monitor = threading.Thread(target=self._watch, name="syncthing-monitor", daemon=True)
        self._monitor.start()

    def _spawn(self) -> None:
        if self._binary is None:
            raise RuntimeError("Cannot spawn Syncthing: binary path not set")
        with self._lock:
            old = self._proc
            if old is not None and old.poll() is None:
                log.info("Terminating existing Syncthing process (pid=%s)", old.pid)
                try:
                    old.terminate()
                    try:
                        old.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        old.kill()
                        old.wait(timeout=3)
                except ProcessLookupError:
                    pass
                except Exception:
                    log.warning("Error terminating previous Syncthing", exc_info=True)

            args = [
                str(self._binary),
                "serve",
                f"--home={config.SYNCTHING_HOME}",
                "--no-browser",
                "--no-restart",
                "--no-upgrade",
            ]
            log.info("Spawning: %s", " ".join(args))
            creationflags = 0
            if platform.system() == "Windows":
                creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            self._proc = subprocess.Popen(
                args,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                bufsize=1,
                encoding="utf-8",
                errors="replace",
                creationflags=creationflags,
            )
            proc = self._proc
        threading.Thread(
            target=self._pump_output,
            args=(proc,),
            name="syncthing-output",
            daemon=True,
        ).start()

    def _pump_output(self, proc: subprocess.Popen) -> None:
        """Forward syncthing's stdout+stderr to our logger line by line.

        Without this the subprocess exits with just `code 1` in our log,
        which is useless for diagnosing startup failures (DB locked, port
        bound, bad config, etc.). The reader must keep draining the pipe
        or syncthing will eventually block on write.

        Output is demoted to DEBUG to keep clipsync's own INFO stream
        readable; syncthing is verbose and its lines are not level-tagged.
        The monitor thread still logs the exit code at ERROR when the
        process actually dies, so real failures remain visible.
        """
        stream = proc.stdout
        if stream is None:
            return
        try:
            for line in iter(stream.readline, ""):
                line = line.rstrip()
                if line:
                    log.debug("syncthing: %s", line)
        except Exception:
            log.debug("Syncthing output pump error", exc_info=True)
        finally:
            try:
                stream.close()
            except Exception:
                pass

    def _watch(self) -> None:
        restart_delay = _RESTART_DELAY
        while not self._stop.is_set():
            with self._lock:
                proc = self._proc
            if proc is None:
                break
            rc = proc.poll()
            if rc is None:
                time.sleep(1.0)
                continue
            if self._stop.is_set():
                break
            log.error("Syncthing exited with code %s, restarting in %ss", rc, restart_delay)
            if self._stop.wait(restart_delay):
                break
            try:
                self._spawn()
                if self.client is not None and not self.client.wait_until_ready():
                    raise SyncthingError("Syncthing did not become ready after restart")
                restart_delay = _RESTART_DELAY
            except Exception:
                log.exception("Failed to restart Syncthing")
                restart_delay = _next_restart_delay(restart_delay)

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            proc = self._proc
            self._proc = None
        if proc and proc.poll() is None:
            log.info("Stopping Syncthing")
            try:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
            except Exception:
                log.exception("Error stopping Syncthing")
        if self._monitor and self._monitor.is_alive():
            self._monitor.join(timeout=3)
