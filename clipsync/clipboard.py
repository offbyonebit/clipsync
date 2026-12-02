"""Clipboard sync engine.

Two loops:

  OUT: watch the local clipboard for changes and write them to the shared file.
       On Linux/X11, clipboard owner changes are detected via the XFIXES
       extension so no SelectionRequests are ever sent to other apps between
       copies.  On Wayland or when XFIXES is unavailable the loop falls back
       to polling every CLIPBOARD_POLL_INTERVAL seconds.

  IN:  watch the shared file with watchdog. When it changes, read it
       and set the local clipboard.

The shared tracker (_last_synced) is the loop guard: a change is only
propagated in one direction if the content differs from the last value we
already synced, which prevents a write from causing a read from causing a
write ad infinitum.

Image support uses a separate file (clipboard.png) alongside the existing
clipboard.txt. Text and images are handled independently; whichever file
changes triggers the appropriate IN handler.
"""

from __future__ import annotations

import importlib.util
import io
import logging
import os
import queue
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import pyperclip
from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer
from watchdog.observers.api import BaseObserver

from . import config
from .crypto import decrypt, encrypt, is_encrypted
from .debug import _safe_hostname
from .history import ClipboardHistory

log = logging.getLogger(__name__)

# The OUT loop reads the system clipboard while the IN loop writes it, from two
# different threads. The native clipboard is a single shared object on every
# platform and is not thread-safe: on macOS, pyperclip's PyObjC backend (chosen
# over pbcopy/pbpaste whenever AppKit is importable, as it is in the bundled
# app) drives NSPasteboard directly, and a read racing a write segfaults inside
# -[_NSPasteboardOwnersCollection handleOwnershipChange]. Serialize every native
# clipboard touch through this lock.
_CLIPBOARD_LOCK = threading.RLock()

_HOSTNAME = _safe_hostname()


_PNG_HEADER = b"\x89PNG\r\n\x1a\n"


class EncryptedPayloadError(RuntimeError):
    """Refused to overwrite a ciphertext payload we cannot decrypt.

    Raised when the shared file holds a CSENC payload this process cannot
    read (no passphrase, wrong passphrase, or a payload version written by a
    newer build). Overwriting it would destroy the peer's data.
    """


# Sentinel pushed onto the XFixes queue by stop() to unblock the OUT loop.
_STOP_SENTINEL = object()

_INCOMING_RETRY_DELAYS = (0.25, 0.5, 1.0, 2.0, 4.0)
_INCOMING_RETRY_MAX_DELAY = 30.0
_LIKELY_SECRET_PATTERNS = (
    re.compile(r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----", re.IGNORECASE),
    re.compile(
        r"(?im)^\s*(?:password|passwd|pwd|secret|api[_-]?key|access[_-]?token|refresh[_-]?token)\s*[:=]\s*\S{6,}"
    ),
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{16,}", re.IGNORECASE),
    re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
)


def _incoming_retry_delay(attempts: int) -> float:
    """Back off clipboard writes without abandoning the newest remote value."""
    exponent = min(max(attempts - 1, 0), 10)
    return min(_INCOMING_RETRY_MAX_DELAY, 0.25 * (2**exponent))


def _looks_like_secret(text: str) -> bool:
    return any(pattern.search(text) for pattern in _LIKELY_SECRET_PATTERNS)


@dataclass
class _PendingIncoming:
    value: str | bytes
    kind: str
    generation: int
    attempts: int = 0
    next_attempt: float = 0.0


def _try_start_xfixes_watcher() -> queue.SimpleQueue[object] | None:
    """Start an X11 XFixes clipboard-owner watcher.

    Returns a SimpleQueue that receives a True value each time the CLIPBOARD
    selection owner changes (i.e. someone copies something).  Returns None if
    the XFixes extension is unavailable or the display cannot be opened
    (Wayland, headless, missing python-xlib, etc.).

    Using XFixes means the OUT loop is woken only on actual clipboard changes
    rather than polling with xclip every 0.5 s.  Polling sends X11
    SelectionRequests to the clipboard owner (typically a browser) on every
    tick; browsers service these on their main thread, which caused paste
    freezes.  With XFixes, clipsync never sends a SelectionRequest unless the
    user has actually copied something.
    """
    try:
        from Xlib import display
        from Xlib.protocol import rq
    except ImportError:
        return None

    # Probe: resolve extension opcode/event numbers once; pass them into the
    # watcher thread so it can skip a redundant query_extension round-trip.
    try:
        _d = display.Display()
        _ext = _d.query_extension("XFIXES")
        _opcode = _ext.major_opcode
        _first_event = _ext.first_event
        _d.close()
        if not _ext.present:
            return None
    except Exception:
        return None

    # Inline minimal XFixes protocol definitions -- python-xlib 0.15 doesn't
    # ship an xfixes module, so we define only what we need here.
    class _QueryVersion(rq.ReplyRequest):
        _request = rq.Struct(
            rq.Card8("opcode"),
            rq.Opcode(0),
            rq.RequestLength(),
            rq.Card32("client_major"),
            rq.Card32("client_minor"),
        )
        _reply = rq.Struct(
            rq.ReplyCode(),
            rq.Pad(1),
            rq.Card16("sequence_number"),
            rq.Card32("length"),
            rq.Card32("major_version"),
            rq.Card32("minor_version"),
            rq.Pad(16),
        )

    class _SelectSelectionInput(rq.Request):
        _request = rq.Struct(
            rq.Card8("opcode"),
            rq.Opcode(2),
            rq.RequestLength(),
            rq.Window("window"),
            rq.Card32("selection"),
            rq.Card32("event_mask"),
        )

    class _SelectionNotify(rq.Event):
        _code = _first_event
        _fields = rq.Struct(
            rq.Card8("type"),
            rq.Card8("subtype"),
            rq.Card16("sequence_number"),
            rq.Window("window"),
            rq.Card32("selection"),
            rq.Card32("owner"),
            rq.Card32("selection_timestamp"),
            rq.Card32("timestamp"),
        )

    notify_q: queue.SimpleQueue[object] = queue.SimpleQueue()

    def _watch() -> None:
        try:
            d = display.Display()
            d.display.extension_major_opcodes["XFIXES"] = _opcode
            d.display.add_extension_event(_first_event, _SelectionNotify)
            _QueryVersion(
                display=d.display,
                opcode=_opcode,
                client_major=5,
                client_minor=0,
            )
            d.sync()
            root = d.screen().root
            clipboard_atom = d.intern_atom("CLIPBOARD")
            _SelectSelectionInput(
                display=d.display,
                opcode=_opcode,
                window=root,
                selection=clipboard_atom,
                event_mask=1,  # SelectionSetOwnerMask
            )
            d.flush()
            log.debug("XFixes clipboard watcher active (event_base=%d)", _first_event)
            while True:
                e = d.next_event()
                if e.type == _first_event:
                    notify_q.put(True)
        except Exception:
            log.debug("XFixes watcher stopped", exc_info=True)

    t = threading.Thread(target=_watch, name="clipsync-xfixes", daemon=True)
    t.start()
    return notify_q


def _try_start_xlib_clipboard_owner() -> _XlibClipboardOwner | None:
    """Try to create an in-process X11 clipboard owner using python-xlib.

    Returns None on Wayland, missing python-xlib, or any startup error.

    Compared to spawning xclip subprocesses, this approach:
    - Has zero startup latency (no process fork/exec)
    - Has no ownership-transition gap (we own the selection immediately)
    - Responds to SelectionRequests in microseconds (single round trip)
    """
    if importlib.util.find_spec("Xlib") is None:
        return None
    try:
        return _XlibClipboardOwner()
    except Exception:
        log.debug("xlib clipboard owner init failed", exc_info=True)
        return None


class _XlibClipboardOwner:
    """In-process X11 CLIPBOARD selection owner.

    Owns the CLIPBOARD selection and serves SelectionRequests entirely
    within the clipsync process.  A select()-based event loop handles both
    X11 events and a self-pipe used by the IN thread to signal new content.
    """

    def __init__(self) -> None:
        from Xlib import X, Xatom, display

        self._X = X
        self._d = display.Display()
        root = self._d.screen().root
        self._win = root.create_window(0, 0, 1, 1, 0, 0)
        self._CLIPBOARD = self._d.intern_atom("CLIPBOARD")
        self._UTF8 = self._d.intern_atom("UTF8_STRING")
        self._COMPOUND_TEXT = self._d.intern_atom("COMPOUND_TEXT")
        self._TARGETS = self._d.intern_atom("TARGETS")
        self._XA_ATOM = Xatom.ATOM  # type for lists of atoms (= 4)
        self._XA_STRING = Xatom.STRING  # plain ASCII/Latin-1 string type (= 31)

        self._content: str | None = None
        self._content_lock = threading.Lock()

        # Self-pipe: writing a byte wakes the event loop.
        self._pipe_r, self._pipe_w = os.pipe()

        self._thread = threading.Thread(target=self._event_loop, name="clipsync-xlib-owner", daemon=True)
        self._thread.start()

    def set(self, text: str) -> None:
        """Store `text` and signal the event loop to take CLIPBOARD ownership."""
        with self._content_lock:
            self._content = text
        os.write(self._pipe_w, b"\x01")

    def close(self) -> None:
        """Signal the event loop to exit and release clipboard ownership."""
        try:
            os.write(self._pipe_w, b"\xff")
        except OSError:
            pass

    def _event_loop(self) -> None:
        import select

        X = self._X
        x_fd = self._d.fileno()

        try:
            while True:
                rlist, _, _ = select.select([x_fd, self._pipe_r], [], [], 10.0)

                if self._pipe_r in rlist:
                    data = os.read(self._pipe_r, 4096)
                    if b"\xff" in data:
                        break  # close signal
                    with self._content_lock:
                        content = self._content
                    if content is not None:
                        self._win.set_selection_owner(self._CLIPBOARD, X.CurrentTime)
                        self._d.flush()
                        log.debug(
                            "xlib clipboard: took CLIPBOARD ownership (%d chars)",
                            len(content),
                        )

                while self._d.pending_events():
                    try:
                        event = self._d.next_event()
                        self._handle_event(event)
                    except Exception:
                        log.debug("xlib clipboard: error processing event", exc_info=True)
        except Exception:
            log.debug("xlib clipboard event loop stopped", exc_info=True)
        finally:
            try:
                self._d.close()
            except Exception:
                pass
            try:
                os.close(self._pipe_r)
                os.close(self._pipe_w)
            except OSError:
                pass

    def _handle_event(self, event) -> None:
        X = self._X
        if event.type == X.SelectionRequest:
            self._serve_request(event)
        elif event.type == X.SelectionClear:
            with self._content_lock:
                self._content = None
            log.debug("xlib clipboard: lost CLIPBOARD ownership (SelectionClear)")

    def _serve_request(self, req) -> None:
        from Xlib.protocol.event import SelectionNotify

        X = self._X
        with self._content_lock:
            content = self._content

        target = req.target
        # Prefer req.property; fall back to req.target when property is None.
        prop = req.property if req.property != X.NONE else req.target

        def reply(p: int) -> None:
            notify = SelectionNotify(
                time=req.time,
                requestor=req.requestor,
                selection=req.selection,
                target=target,
                property=p,
            )
            req.requestor.send_event(notify)
            self._d.flush()

        try:
            if target == self._TARGETS:
                atoms = [self._TARGETS, self._UTF8, self._XA_STRING, self._COMPOUND_TEXT]
                req.requestor.change_property(prop, self._XA_ATOM, 32, atoms)
                reply(prop)
            elif target in (self._UTF8, self._XA_STRING, self._COMPOUND_TEXT):
                if content is None:
                    reply(X.NONE)
                    return
                data = content.encode("utf-8")
                atom_type = self._UTF8 if target == self._UTF8 else self._XA_STRING
                req.requestor.change_property(prop, atom_type, 8, data)
                reply(prop)
            else:
                reply(X.NONE)
        except Exception:
            log.debug("xlib clipboard: error serving SelectionRequest", exc_info=True)
            try:
                reply(X.NONE)
            except Exception:
                pass


def _truncate_for_log(value: object, limit: int = 40) -> str:
    """repr *value* for a log line, truncating long payloads.

    bytes needs this as much as str does: _last_synced holds the whole
    clipboard, so once an image is synced it is megabytes of PNG. The
    previous guard only tested str, so every heartbeat repr()'d the full
    image into the log and churned the rotating handler.
    """
    if isinstance(value, str | bytes) and len(value) > limit:
        return repr(value[:limit]) + "..."
    return repr(value)


def _normalize_newlines(s: str) -> str:
    """Collapse CRLF/CR to LF so Windows's clipboard normalization does not
    look like a real change to the OUT loop after a remote update."""
    return s.replace("\r\n", "\n").replace("\r", "\n")


def _relative_age(timestamp: float) -> str:
    seconds = max(0, int(time.time() - timestamp))
    if seconds < 60:
        return "just now"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes}m ago"
    hours = minutes // 60
    if hours < 24:
        return f"{hours}h ago"
    return f"{hours // 24}d ago"


def _read_image_from_system_clipboard() -> bytes | None:
    """Return PNG bytes from the system clipboard, or None if no image is present."""
    if sys.platform in ("win32", "darwin"):
        try:
            from PIL import Image, ImageGrab

            img = ImageGrab.grabclipboard()
            if not isinstance(img, Image.Image):
                return None
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            return buf.getvalue()
        except Exception:
            return None
    # Linux: check TARGETS first so we never send an image/png SelectionRequest
    # to the clipboard owner when only text is present.  Without this guard,
    # xclip would request image data even when the clipboard holds text.
    # Try each available command in turn; xclip failing (e.g. on a text-only
    # Wayland clipboard) must not prevent wl-paste from running.
    for targets_cmd in (
        ["xclip", "-selection", "clipboard", "-t", "TARGETS", "-o"],
        ["wl-paste", "--list-types"],
    ):
        try:
            res = subprocess.run(targets_cmd, capture_output=True, timeout=1)
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            continue
        if res.returncode == 0 and b"image/png" in res.stdout:
            break
    else:
        return None
    # Some xclip versions return text content with exit 0 even when asked for
    # image/png and no image is on the clipboard.  Guard with a PNG magic-byte
    # check so we never mistake text bytes for image data.
    for cmd in (
        ["xclip", "-selection", "clipboard", "-t", "image/png", "-o"],
        ["wl-paste", "--type", "image/png"],
    ):
        try:
            result = subprocess.run(cmd, capture_output=True, timeout=3)
            if result.returncode == 0 and result.stdout and result.stdout[:8] == _PNG_HEADER:
                return result.stdout
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            continue
    return None


def _write_image_to_system_clipboard(png_bytes: bytes) -> bool:
    """Write PNG bytes to the system clipboard. Returns True on success."""
    if sys.platform == "darwin":
        try:
            from AppKit import NSImage, NSPasteboard
            from Foundation import NSData

            ns_data = NSData.dataWithBytes_length_(png_bytes, len(png_bytes))
            ns_image = NSImage.alloc().initWithData_(ns_data)
            pb = NSPasteboard.generalPasteboard()
            pb.clearContents()
            pb.writeObjects_([ns_image])
            return True
        except Exception:
            return False
    if sys.platform == "win32":
        try:
            import ctypes

            from PIL import Image

            img = Image.open(io.BytesIO(png_bytes)).convert("RGB")
            bmp_buf = io.BytesIO()
            img.save(bmp_buf, format="BMP")
            dib = bmp_buf.getvalue()[14:]  # strip 14-byte BMP file header
            GMEM_MOVEABLE, CF_DIB = 0x0002, 8
            h = ctypes.windll.kernel32.GlobalAlloc(GMEM_MOVEABLE, len(dib))
            if not h:
                return False
            p = ctypes.windll.kernel32.GlobalLock(h)
            ctypes.memmove(p, dib, len(dib))
            ctypes.windll.kernel32.GlobalUnlock(h)
            if not ctypes.windll.user32.OpenClipboard(None):
                return False
            ctypes.windll.user32.EmptyClipboard()
            ctypes.windll.user32.SetClipboardData(CF_DIB, h)
            ctypes.windll.user32.CloseClipboard()
            return True
        except Exception:
            return False
    # Linux: try xclip then wl-copy
    for cmd in (
        ["xclip", "-selection", "clipboard", "-t", "image/png"],
        ["wl-copy", "--type", "image/png"],
    ):
        try:
            result = subprocess.run(cmd, input=png_bytes, capture_output=True, timeout=3)
            if result.returncode == 0:
                return True
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            continue
    return False


# Clipboard formats password managers set to say "don't record this copy".
# See nspasteboard.org, KDE Klipper and Windows clipboard history docs.
_WIN_EXCLUDE_FORMAT = "ExcludeClipboardContentFromMonitorProcessing"
_WIN_FLAG_FORMATS = ("CanIncludeInClipboardHistory", "CanUploadToCloudClipboard")
_MAC_CONCEALED_TYPES = ("org.nspasteboard.ConcealedType", "org.nspasteboard.TransientType")
_KDE_SECRET_HINT = "x-kde-passwordManagerHint"

# A clear of the last synced text is mirrored to peers only this soon after
# it synced, so a password manager's auto-clear (10 s to 5 min) reaches the
# other devices without every later empty clipboard wiping theirs.
_CLEAR_SYNC_WINDOW = 300.0


def _windows_clipboard_is_concealed(user32=None, kernel32=None) -> bool:
    import ctypes
    from ctypes import wintypes

    if user32 is None or kernel32 is None:
        user32 = ctypes.WinDLL("user32", use_last_error=True)  # type: ignore[attr-defined]
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    user32.RegisterClipboardFormatW.argtypes = [wintypes.LPCWSTR]
    user32.RegisterClipboardFormatW.restype = wintypes.UINT
    user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
    user32.IsClipboardFormatAvailable.restype = wintypes.BOOL
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.GetClipboardData.argtypes = [wintypes.UINT]
    user32.GetClipboardData.restype = wintypes.HANDLE
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wintypes.BOOL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = wintypes.LPVOID
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype = wintypes.BOOL

    if user32.IsClipboardFormatAvailable(user32.RegisterClipboardFormatW(_WIN_EXCLUDE_FORMAT)):
        return True
    flags = [user32.RegisterClipboardFormatW(name) for name in _WIN_FLAG_FORMATS]
    flags = [fmt for fmt in flags if user32.IsClipboardFormatAvailable(fmt)]
    if not flags or not user32.OpenClipboard(None):
        return False
    try:
        for fmt in flags:
            handle = user32.GetClipboardData(fmt)
            pointer = kernel32.GlobalLock(handle) if handle else None
            if not pointer:
                continue
            try:
                # Each flag holds a DWORD; 0 means "keep this out".
                if ctypes.c_uint32.from_address(pointer).value == 0:
                    return True
            finally:
                kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()
    return False


def _linux_clipboard_is_concealed() -> bool:
    for targets_cmd, hint_cmd in (
        (
            ["xclip", "-selection", "clipboard", "-t", "TARGETS", "-o"],
            ["xclip", "-selection", "clipboard", "-t", _KDE_SECRET_HINT, "-o"],
        ),
        (["wl-paste", "--list-types"], ["wl-paste", "--no-newline", "--type", _KDE_SECRET_HINT]),
    ):
        try:
            targets = subprocess.run(targets_cmd, capture_output=True, timeout=1)
            if targets.returncode != 0 or _KDE_SECRET_HINT.encode() not in targets.stdout:
                continue
            hint = subprocess.run(hint_cmd, capture_output=True, timeout=1)
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            continue
        if hint.returncode == 0 and hint.stdout.strip() == b"secret":
            return True
    return False


def _clipboard_is_concealed() -> bool:
    """True when a password manager marked the current clipboard as secret."""
    try:
        if sys.platform == "win32":
            return _windows_clipboard_is_concealed()
        if sys.platform == "darwin":
            from AppKit import NSPasteboard

            types = NSPasteboard.generalPasteboard().types() or ()
            return any(kind in types for kind in _MAC_CONCEALED_TYPES)
        return _linux_clipboard_is_concealed()
    except Exception:
        log.debug("Concealed clipboard check failed", exc_info=True)
        return False


class ClipboardSync:
    """Bidirectional clipboard/file sync with a shared last-value guard."""

    def __init__(self, settings: config.Settings) -> None:
        self._settings = settings
        self._stop = threading.Event()
        self._poll_thread: threading.Thread | None = None
        self._in_thread: threading.Thread | None = None
        self._in_queue: queue.SimpleQueue[str] = queue.SimpleQueue()
        self._observer: BaseObserver | None = None
        self._last_synced: str | bytes | None = None
        self._lock = threading.Lock()
        self._last_read_error: str | None = None
        self._last_payload_error: str | None = None
        self._last_write_error: str | None = None
        self._last_decrypt_error: str | None = None
        self._xfixes_queue: queue.SimpleQueue[object] | None = None
        self._clipboard_owner: _XlibClipboardOwner | None = None
        self._history = ClipboardHistory(settings)
        # Text and images share one native clipboard. A single generation and
        # pending delivery prevent an older retry of either type from
        # overwriting a newer local or remote value.
        self._generation = 0
        self._pending_incoming: _PendingIncoming | None = None
        self._last_observed_clipboard: str | bytes | None = None
        self._last_outbound_at: float | None = None
        self._last_inbound_at: float | None = None
        self._outbound_pending = False
        self._replication_status = "Syncthing starting"
        # Last clip a password manager marked secret; never synced or kept.
        self._last_concealed: str | bytes | None = None

    @property
    def clipboard_file(self) -> Path:
        folder = Path(self._settings.get("sync_folder") or config.SYNC_FOLDER)
        return folder / config.CLIPBOARD_FILENAME

    @property
    def clipboard_image_file(self) -> Path:
        folder = Path(self._settings.get("sync_folder") or config.SYNC_FOLDER)
        return folder / config.CLIPBOARD_IMAGE_FILENAME

    def start(self) -> None:
        self._stop.clear()
        self._history.start()
        self._seed_from_file()
        if sys.platform not in ("win32", "darwin"):
            _no_xfixes = os.environ.get("CLIPSYNC_NO_XFIXES")
            _no_xlib = os.environ.get("CLIPSYNC_NO_XLIB")
            self._xfixes_queue = _try_start_xfixes_watcher() if not _no_xfixes else None
            if self._xfixes_queue is None:
                log.debug(
                    "XFixes unavailable%s; falling back to clipboard polling",
                    " (CLIPSYNC_NO_XFIXES set)" if _no_xfixes else "",
                )
            if not _no_xlib:
                self._clipboard_owner = _try_start_xlib_clipboard_owner()
            if self._clipboard_owner is None:
                log.debug("xlib clipboard owner unavailable; using pyperclip for writes")
            else:
                log.info("xlib in-process clipboard owner active")
        self._poll_thread = threading.Thread(target=self._out_loop, name="clipsync-out", daemon=True)
        self._poll_thread.start()
        self._in_thread = threading.Thread(target=self._in_loop, name="clipsync-in", daemon=True)
        self._in_thread.start()
        self._start_watcher()
        log.info("Clipboard sync started (host=%s)", _HOSTNAME)

    def stop(self) -> None:
        self._stop.set()
        self._history.stop()
        if self._observer is not None:
            try:
                self._observer.stop()
                self._observer.join(timeout=3)
            except Exception:
                log.exception("Error stopping file observer")
            self._observer = None
        # Unblock _in_loop which may be waiting on the queue
        self._in_queue.put("")
        # Unblock _out_loop if it is waiting on the XFixes queue
        if self._xfixes_queue is not None:
            self._xfixes_queue.put(_STOP_SENTINEL)
        # Release clipboard ownership held by in-process owner.
        if self._clipboard_owner is not None:
            self._clipboard_owner.close()
            self._clipboard_owner = None
        if self._in_thread and self._in_thread.is_alive():
            self._in_thread.join(timeout=3)
        if self._poll_thread and self._poll_thread.is_alive():
            self._poll_thread.join(timeout=3)
        log.info("Clipboard sync stopped")

    def clear_history(self) -> None:
        """Drop all stored clipboard history entries (called from UI events).

        Exposed as a public method so callers don't need to reach into
        the private _history attribute.
        """
        self._history.clear()

    def set_history_pinned(self, timestamp: float, pinned: bool) -> bool:
        return self._history.set_pinned(timestamp, pinned)

    def refresh_settings(self) -> None:
        self._history.refresh_settings()

    def send_current(self) -> None:
        """Publish the current clipboard even when manual-send mode is enabled."""
        if self._is_paused():
            self._last_write_error = "Sync is paused; resume before sending"
            return
        self._out_tick(force=True)

    def set_replication_status(self, status: str) -> None:
        with self._lock:
            self._replication_status = status

    def status_snapshot(self) -> dict[str, object]:
        with self._lock:
            error = (
                self._last_decrypt_error or self._last_write_error or self._last_payload_error or self._last_read_error
            )
            pending = self._pending_incoming
            return {
                "paused": self._is_paused(),
                "paused_until": self._settings.get("paused_until", 0.0),
                "manual_send": bool(self._settings.get("manual_send", False)),
                "outbound_pending": self._outbound_pending,
                "last_outbound_at": self._last_outbound_at,
                "last_inbound_at": self._last_inbound_at,
                "incoming_pending": pending is not None,
                "incoming_kind": None if pending is None else pending.kind,
                "incoming_attempts": 0 if pending is None else pending.attempts,
                "workers": {
                    "outbound": self._poll_thread is not None and self._poll_thread.is_alive(),
                    "inbound": self._in_thread is not None and self._in_thread.is_alive(),
                    "file_watcher": self._observer is not None and self._observer.is_alive(),
                },
                "replication": self._replication_status,
                "error": error,
            }

    def status_text(self) -> str:
        status = self.status_snapshot()
        if status["paused"]:
            paused_until = status["paused_until"]
            try:
                remaining = (
                    max(0, int(float(paused_until) - time.time())) if isinstance(paused_until, str | int | float) else 0
                )
            except (TypeError, ValueError):
                remaining = 0
            if remaining:
                return f"Status: paused for {max(1, (remaining + 59) // 60)}m"
            return "Status: paused"
        workers = status["workers"]
        worker_names = {"outbound": "sender", "inbound": "receiver", "file_watcher": "file watcher"}
        stopped = (
            [worker_names.get(str(name), str(name)) for name, running in workers.items() if not running]
            if isinstance(workers, dict)
            else []
        )
        if stopped:
            return f"Status: clipboard {' and '.join(stopped)} stopped"
        if status["incoming_pending"]:
            action = "retrying" if status["incoming_attempts"] else "applying"
            return f"Status: {action} incoming {status['incoming_kind']} clipboard"
        if status["error"]:
            return f"Status: {status['error']}"
        if status["outbound_pending"]:
            return "Status: publishing clipboard locally"
        suffix = " · manual send" if status["manual_send"] else ""
        outbound = status["last_outbound_at"]
        inbound = status["last_inbound_at"]
        activity_parts = []
        if isinstance(outbound, (int, float)):
            activity_parts.append(f"sent {_relative_age(outbound)}")
        if isinstance(inbound, (int, float)):
            activity_parts.append(f"received {_relative_age(inbound)}")
        activity = " · " + " · ".join(activity_parts) if activity_parts else ""
        return f"Status: {status['replication']}{activity}{suffix}"

    def retry_incoming_now(self) -> bool:
        """Retry a staged incoming clipboard value immediately from the tray."""
        with self._lock:
            if self._is_paused():
                return False
            pending = self._pending_incoming
            if pending is None:
                return False
            pending.next_attempt = time.monotonic()
        self._attempt_pending_incoming()
        return True

    def _passphrase(self) -> str:
        val = self._settings.get("encryption_passphrase") or ""
        return val if isinstance(val, str) else ""

    def _read_file(self) -> str | None:
        """Return the plaintext content of the shared file, transparently
        decrypting if it's a CSENC payload. None means the file is missing,
        unreadable, or encrypted with a passphrase we don't have."""
        path = self.clipboard_file
        try:
            if not path.exists():
                return None
            max_bytes = self._max_text_bytes()
            if path.stat().st_size > (max_bytes * 2) + 4096:
                self._last_payload_error = f"Incoming text exceeds the {max_bytes} byte limit"
                return None
            data = path.read_bytes()
        except OSError as exc:
            log.debug("File read failed: %s", exc)
            return None
        if is_encrypted(data):
            passphrase = self._passphrase()
            if not passphrase:
                err = "encrypted payload but no passphrase configured"
                if err != self._last_decrypt_error:
                    log.warning("Cannot read clipboard: %s", err)
                    self._last_decrypt_error = err
                return None
            decrypted = decrypt(data, passphrase)
            if decrypted is None:
                err = "decrypt failed (passphrase mismatch?)"
                if err != self._last_decrypt_error:
                    log.warning("Cannot read clipboard: %s", err)
                    self._last_decrypt_error = err
                return None
            if self._last_decrypt_error is not None:
                log.info("Decrypt recovered")
                self._last_decrypt_error = None
            try:
                if len(decrypted) > self._max_text_bytes():
                    self._last_payload_error = f"Incoming text exceeds the {self._max_text_bytes()} byte limit"
                    return None
                self._last_payload_error = None
                return _normalize_newlines(decrypted.decode("utf-8"))
            except UnicodeDecodeError:
                log.warning("Decrypted clipboard data is not valid UTF-8; ignoring")
                return None
        try:
            if len(data) > self._max_text_bytes():
                self._last_payload_error = f"Incoming text exceeds the {self._max_text_bytes()} byte limit"
                return None
            self._last_payload_error = None
            return _normalize_newlines(data.decode("utf-8"))
        except UnicodeDecodeError:
            log.warning("Clipboard file is not valid UTF-8 and not encrypted; ignoring")
            return None

    def _refuse_if_unreadable_ciphertext(self, path: Path) -> None:
        """Raise EncryptedPayloadError if *path* holds a CSENC payload that this
        process cannot decrypt. Overwriting it would destroy a peer's data."""
        if not path.exists():
            return
        try:
            data = path.read_bytes()
        except OSError:
            return
        if not is_encrypted(data):
            return
        passphrase = self._passphrase()
        if not passphrase:
            raise EncryptedPayloadError(path)
        if decrypt(data, passphrase) is None:
            raise EncryptedPayloadError(path)

    def _atomic_write(self, path: Path, payload: bytes) -> None:
        """Write *payload* to *path* atomically and clean up any temp file.

        Uses a uniquely-named temp file so concurrent writers cannot collide,
        and unlinks the temp file on failure so partial writes do not litter
        the sync folder.
        """
        import secrets

        tmp = path.with_name(f"{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
        try:
            tmp.write_bytes(payload)
            for attempt in range(10):
                try:
                    tmp.replace(path)
                    config.set_file_permissions(path)
                    return
                except PermissionError:
                    if attempt == 9:
                        raise
                    time.sleep(0.1)
        finally:
            tmp.unlink(missing_ok=True)

    def _write_file(self, text: str) -> None:
        """Atomic write of the shared file, encrypting if a passphrase is set."""
        path = self.clipboard_file
        self._refuse_if_unreadable_ciphertext(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        passphrase = self._passphrase()
        encoded = text.encode("utf-8")
        payload = encrypt(encoded, passphrase) if passphrase else encoded
        self._atomic_write(path, payload)

    def _read_image_file(self) -> bytes | None:
        """Return PNG bytes from the shared image file, decrypting if needed."""
        path = self.clipboard_image_file
        try:
            if not path.exists():
                return None
            max_bytes = self._max_image_bytes()
            if path.stat().st_size > (max_bytes * 2) + 4096:
                self._last_payload_error = f"Incoming image exceeds the {max_bytes} byte limit"
                return None
            data = path.read_bytes()
        except OSError as exc:
            log.debug("Image file read failed: %s", exc)
            return None
        if is_encrypted(data):
            passphrase = self._passphrase()
            if not passphrase:
                err = "encrypted payload but no passphrase configured"
                if err != self._last_decrypt_error:
                    log.warning("Cannot read clipboard image: %s", err)
                    self._last_decrypt_error = err
                return None
            decrypted = decrypt(data, passphrase)
            if decrypted is None:
                err = "decrypt failed (passphrase mismatch?)"
                if err != self._last_decrypt_error:
                    log.warning("Cannot read clipboard image: %s", err)
                    self._last_decrypt_error = err
                return None
            if self._last_decrypt_error is not None:
                log.info("Decrypt recovered")
                self._last_decrypt_error = None
            data = decrypted
        if not data.startswith(_PNG_HEADER):
            log.debug("IN [%s]: clipboard.png contains non-PNG data (%d bytes); skipping", _HOSTNAME, len(data))
            return None
        if len(data) > self._max_image_bytes():
            self._last_payload_error = f"Incoming image exceeds the {self._max_image_bytes()} byte limit"
            return None
        self._last_payload_error = None
        return data

    def _write_image_file(self, png_bytes: bytes) -> None:
        """Atomic write of the shared image file, encrypting if a passphrase is set."""
        path = self.clipboard_image_file
        self._refuse_if_unreadable_ciphertext(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        passphrase = self._passphrase()
        payload = encrypt(png_bytes, passphrase) if passphrase else png_bytes
        self._atomic_write(path, payload)

    def _seed_from_file(self) -> None:
        """Prime _last_synced from disk so we don't re-emit stale content on startup.
        Uses the more-recently-modified file when both exist."""
        try:
            text_path = self.clipboard_file
            img_path = self.clipboard_image_file
            try:
                text_mtime = text_path.stat().st_mtime if text_path.exists() else 0.0
                img_mtime = img_path.stat().st_mtime if img_path.exists() else 0.0
            except OSError:
                text_mtime = img_mtime = 0.0

            if img_mtime > text_mtime:
                image = self._read_image_file()
                if image is not None:
                    with self._lock:
                        self._last_synced = image
                    return
                self._warn_if_locked_ciphertext(img_path)
            content = self._read_file()
            if content is not None:
                with self._lock:
                    self._last_synced = content
            else:
                self._warn_if_locked_ciphertext(text_path)
        except Exception:
            log.warning("Could not read existing clipboard file")

    def _warn_if_locked_ciphertext(self, path: Path) -> None:
        """Log once if *path* holds a CSENC payload we cannot read.

        Outbound sync to this file is refused while that is true (see
        _refuse_if_unreadable_ciphertext), so say so plainly rather than
        failing silently.
        """
        try:
            if not path.exists() or not is_encrypted(path.read_bytes()):
                return
        except OSError:
            return
        log.warning(
            "%s holds an encrypted payload this build cannot decrypt; outbound sync "
            "for it is paused until a matching passphrase is configured",
            path.name,
        )

    def _is_paused(self) -> bool:
        paused_until = self._settings.get("paused_until", 0.0)
        try:
            temporarily_paused = float(paused_until) > time.time()
        except (TypeError, ValueError):
            temporarily_paused = False
        return bool(self._settings.get("sync_paused")) or temporarily_paused

    def _max_text_bytes(self) -> int:
        try:
            return max(1024, int(self._settings.get("max_text_bytes", 1024 * 1024)))
        except (TypeError, ValueError):
            return 1024 * 1024

    def _max_image_bytes(self) -> int:
        try:
            return max(1024, int(self._settings.get("max_image_bytes", 5 * 1024 * 1024)))
        except (TypeError, ValueError):
            return 5 * 1024 * 1024

    def _read_clipboard(self) -> str | None:
        try:
            with _CLIPBOARD_LOCK:
                value = pyperclip.paste()
        except Exception as exc:
            msg = f"{type(exc).__name__}: {exc}"
            if msg != self._last_read_error:
                log.warning("Clipboard read failed: %s", msg)
                self._last_read_error = msg
            return None
        if self._last_read_error is not None:
            log.info("Clipboard read recovered")
            self._last_read_error = None
        if not isinstance(value, str):
            return None
        return _normalize_newlines(value)

    def _write_clipboard(self, value: str) -> bool:
        try:
            with _CLIPBOARD_LOCK:
                if self._clipboard_owner is not None:
                    try:
                        self._clipboard_owner.set(value)
                        log.debug("xlib clipboard set (%d chars)", len(value))
                        if self._last_write_error is not None:
                            log.info("Clipboard write recovered")
                            self._last_write_error = None
                        return True
                    except Exception as exc:
                        msg = f"xlib owner: {type(exc).__name__}: {exc}"
                        if msg != self._last_write_error:
                            log.warning("Clipboard write failed (%s); falling back to pyperclip", msg)
                            self._last_write_error = msg
                pyperclip.copy(value)
            log.debug("clipboard write (pyperclip) (%d chars)", len(value))
        except Exception as exc:
            msg = f"{type(exc).__name__}: {exc}"
            if msg != self._last_write_error:
                log.warning("Clipboard write failed: %s", msg)
                self._last_write_error = msg
            return False
        if self._last_write_error is not None:
            log.info("Clipboard write recovered")
            self._last_write_error = None
        return True

    def _read_clipboard_image(self) -> bytes | None:
        try:
            with _CLIPBOARD_LOCK:
                return _read_image_from_system_clipboard()
        except Exception as exc:
            log.debug("Image clipboard read failed: %s", exc)
            return None

    def _write_clipboard_image(self, png_bytes: bytes) -> bool:
        try:
            with _CLIPBOARD_LOCK:
                written = _write_image_to_system_clipboard(png_bytes)
        except Exception as exc:
            self._last_write_error = f"Could not apply incoming image: {type(exc).__name__}: {exc}"
            log.warning("Image clipboard write failed: %s", exc)
            return False
        if not written:
            self._last_write_error = "Could not apply incoming image to the system clipboard"
            return False
        self._last_write_error = None
        return True

    def _out_loop(self) -> None:
        _last_heartbeat = time.monotonic()
        _HEARTBEAT_INTERVAL = 6.0
        was_paused = self._is_paused()

        # Initial tick captures whatever is on the clipboard at startup.
        try:
            if not self._is_paused():
                self._out_tick()
        except Exception:
            log.exception("Error in OUT loop (initial tick)")

        while not self._stop.is_set():
            was_paused = self._refresh_pause_state(was_paused)
            if self._xfixes_queue is not None:
                # Event-driven path: block until clipboard owner changes (or stop).
                try:
                    val = self._xfixes_queue.get(timeout=_HEARTBEAT_INTERVAL)
                    if val is _STOP_SENTINEL:
                        break
                except queue.Empty:
                    pass  # heartbeat timeout -- fall through to log only
                else:
                    # Brief pause before reading: the XFixes event fires the
                    # instant the user copies, so if they immediately paste in
                    # the same browser window, our xclip read would compete
                    # with the browser serving its own paste on the same thread.
                    # 300 ms is imperceptible for sync but covers the typical
                    # copy→paste gesture before we send any SelectionRequest.
                    if self._stop.wait(0.3):
                        break
                    # Clipboard actually changed: read and sync.
                    if not self._stop.is_set() and not self._is_paused():
                        # Drain any events that arrived during the debounce.
                        while True:
                            try:
                                self._xfixes_queue.get_nowait()
                            except queue.Empty:
                                break
                        try:
                            self._out_tick()
                        except Exception:
                            log.exception("Error in OUT loop")
            else:
                # Polling fallback (Wayland / no XFixes).
                if self._stop.wait(config.CLIPBOARD_POLL_INTERVAL):
                    break
                if not self._is_paused():
                    try:
                        self._out_tick()
                    except Exception:
                        log.exception("Error in OUT loop")

            now = time.monotonic()
            if now - _last_heartbeat >= _HEARTBEAT_INTERVAL:
                _last_heartbeat = now
                with self._lock:
                    last = self._last_synced
                if isinstance(last, bytes):
                    desc = f"<image {len(last)} bytes>"
                elif isinstance(last, str):
                    desc = f"<text {len(last)} chars>"
                else:
                    desc = "<none>"
                log.debug(
                    "HEARTBEAT (host=%s): last_synced=%s, paused=%s",
                    _HOSTNAME,
                    desc,
                    self._is_paused(),
                )

    def _out_tick(self, force: bool = False) -> None:
        if self._settings.get("manual_send", False) and not force:
            return
        with self._lock:
            observed_generation = self._generation

        # Images take priority: if the clipboard has an image, sync it.
        image = self._read_clipboard_image()
        if image is not None:
            if len(image) > self._max_image_bytes():
                self._last_write_error = f"Image exceeds the {self._max_image_bytes()} byte limit"
                return
            if image != self._last_synced and self._skip_concealed(image):
                return
            with self._lock:
                if observed_generation != self._generation:
                    return
                if image == self._last_synced:
                    self._last_observed_clipboard = image
                    return
                if self._pending_incoming is not None and image == self._last_observed_clipboard:
                    return
                previous_last_synced = self._last_synced
                self._generation += 1
                publish_generation = self._generation
                self._pending_incoming = None
                self._last_observed_clipboard = image
                self._last_synced = image
            try:
                with self._lock:
                    self._outbound_pending = True
                self._write_image_file(image)
                with self._lock:
                    self._outbound_pending = False
                    self._last_outbound_at = time.time()
                    self._last_write_error = None
                    self._replication_status = "Waiting for Syncthing"
                log.info("OUT [%s]: %d bytes image written", _HOSTNAME, len(image))
                self._history.add_image(image, "local")
            except EncryptedPayloadError:
                with self._lock:
                    self._outbound_pending = False
                    if self._generation == publish_generation and self._last_synced == image:
                        self._last_synced = previous_last_synced
                reason = "Refusing to overwrite encrypted clipboard image file (cannot decrypt)"
                if reason != self._last_decrypt_error:
                    log.warning("OUT [%s]: %s", _HOSTNAME, reason)
                    self._last_decrypt_error = reason
            except OSError as exc:
                # Roll back too: _last_synced is the "already sent" guard, so
                # leaving it set after a failed write means every later tick
                # sees this image as synced and it is never retried.
                with self._lock:
                    self._outbound_pending = False
                    self._last_write_error = f"Could not publish clipboard image: {exc}"
                    if self._generation == publish_generation and self._last_synced == image:
                        self._last_synced = previous_last_synced
                log.exception("OUT [%s]: Failed to write image file", _HOSTNAME)
            return

        current = self._read_clipboard()
        if current is None or (current == "" and not self._is_clear_of_last_sync()):
            return
        if current != self._last_synced and self._skip_concealed(current):
            return
        if self._settings.get("filter_likely_secrets", False) and _looks_like_secret(current):
            self._last_write_error = "Text that looks like a secret was blocked by the privacy filter"
            return
        if len(current.encode("utf-8")) > self._max_text_bytes():
            self._last_write_error = f"Text exceeds the {self._max_text_bytes()} byte limit"
            return
        with self._lock:
            if observed_generation != self._generation:
                return
            if current == self._last_synced:
                self._last_observed_clipboard = current
                return
            if self._pending_incoming is not None and current == self._last_observed_clipboard:
                return
            previous_last_synced = self._last_synced
            self._generation += 1
            publish_generation = self._generation
            self._pending_incoming = None
            self._last_observed_clipboard = current
            self._last_synced = current
        try:
            with self._lock:
                self._outbound_pending = True
            self._write_file(current)
            with self._lock:
                self._outbound_pending = False
                self._last_outbound_at = time.time()
                self._last_write_error = None
                self._replication_status = "Waiting for Syncthing"
            log.info("OUT [%s]: %d chars written", _HOSTNAME, len(current))
            self._history.add_entry(current, "local")
        except EncryptedPayloadError:
            with self._lock:
                self._outbound_pending = False
                if self._generation == publish_generation and self._last_synced == current:
                    self._last_synced = previous_last_synced
            reason = "Refusing to overwrite encrypted clipboard file (cannot decrypt)"
            if reason != self._last_decrypt_error:
                log.warning("OUT [%s]: %s", _HOSTNAME, reason)
                self._last_decrypt_error = reason
        except OSError as exc:
            with self._lock:
                self._outbound_pending = False
                self._last_write_error = f"Could not publish clipboard text: {exc}"
                if self._generation == publish_generation and self._last_synced == current:
                    self._last_synced = previous_last_synced
            log.exception("OUT [%s]: Failed to write clipboard file", _HOSTNAME)

    def _skip_concealed(self, value: str | bytes) -> bool:
        """Keep clips a password manager marked secret off the wire and out of history."""
        if value != self._last_concealed:
            with _CLIPBOARD_LOCK:
                concealed = _clipboard_is_concealed()
            if not concealed:
                self._last_concealed = None
                return False
            self._last_concealed = value
            log.info("OUT [%s]: skipped a clip marked secret by a password manager", _HOSTNAME)
            if isinstance(value, str):
                self._history.remove_text(value)
        return True

    def _is_clear_of_last_sync(self) -> bool:
        """True when the clipboard was just emptied while holding the last synced text."""
        with self._lock:
            last = self._last_synced
            synced_at = max(self._last_outbound_at or 0.0, self._last_inbound_at or 0.0)
            return (
                isinstance(last, str)
                and last != ""
                and self._last_concealed is None
                and self._pending_incoming is None
                and self._last_observed_clipboard == last
                and time.time() - synced_at <= _CLEAR_SYNC_WINDOW
            )

    def _in_loop(self) -> None:
        """Drain _in_queue and apply remote file changes to the local clipboard.

        Watchdog dispatches events on its own internal thread (backed by a
        thread pool on Windows). Doing clipboard I/O there blocks the pool and
        causes pool-exhaustion errors. This loop runs on a thread we own so
        watchdog events are always handled off the pool in bounded time.
        """
        while True:
            with self._lock:
                pending = self._pending_incoming
                retry_timeout = None if pending is None else max(0.0, pending.next_attempt - time.monotonic())
            timeout = 0.5 if retry_timeout is None else min(0.5, retry_timeout)
            try:
                path = self._in_queue.get(timeout=timeout)
            except queue.Empty:
                if self._stop.is_set():
                    break
            else:
                if not path:  # sentinel posted by stop()
                    break
                if self._stop.is_set():
                    break
                if not self._is_paused():
                    try:
                        self._on_file_changed(path)
                    except Exception:
                        log.exception("Error in IN loop")
            if not self._is_paused():
                self._attempt_pending_incoming()

    def _start_watcher(self) -> None:
        handler = _ClipboardFileHandler(self)
        observer = Observer()
        folder = self.clipboard_file.parent
        folder.mkdir(parents=True, exist_ok=True)
        observer.schedule(handler, str(folder), recursive=False)
        observer.start()
        self._observer = observer

    def _on_file_changed(self, path: str) -> None:
        if self._is_paused():
            return
        try:
            changed = Path(path).resolve()
        except OSError:
            return
        if changed == self.clipboard_image_file.resolve():
            self._on_image_file_changed()
        else:
            self._on_text_file_changed()

    def _on_text_file_changed(self) -> None:
        content = self._read_file()
        if content is None:
            return
        if self._settings.get("filter_likely_secrets", False) and _looks_like_secret(content):
            message = "Incoming text was blocked by the likely-secret filter"
            if self._last_payload_error != message:
                log.warning("IN [%s]: incoming text blocked by privacy filter", _HOSTNAME)
            self._last_payload_error = message
            return
        self._stage_incoming(content, "text")

    def _on_image_file_changed(self) -> None:
        image = self._read_image_file()
        if image is None:
            return
        self._stage_incoming(image, "image")

    def _stage_incoming(self, value: str | bytes, kind: str) -> None:
        with self._lock:
            if value == self._last_synced:
                log.debug("IN [%s]: %s file changed but content is already synced", _HOSTNAME, kind)
                return
            if self._pending_incoming is not None and self._pending_incoming.value == value:
                return
            self._generation += 1
            self._pending_incoming = _PendingIncoming(
                value=value,
                kind=kind,
                generation=self._generation,
                next_attempt=time.monotonic(),
            )
        self._attempt_pending_incoming()

    def _attempt_pending_incoming(self) -> None:
        """Apply the newest remote value, retrying failures without stale writes."""
        now = time.monotonic()
        with self._lock:
            pending = self._pending_incoming
            if pending is None or pending.next_attempt > now or pending.generation != self._generation:
                return
            # Keep the logical guard locked across the native write and commit.
            # OUT takes a generation snapshot before reading, so any read that
            # overlaps this operation is discarded after the generation bump.
            if pending.kind == "image":
                ok = isinstance(pending.value, bytes) and self._write_clipboard_image(pending.value)
            else:
                ok = isinstance(pending.value, str) and self._write_clipboard(pending.value)
            if pending is not self._pending_incoming or pending.generation != self._generation:
                return
            pending.attempts += 1
            if ok:
                self._generation += 1
                self._last_synced = pending.value
                self._last_observed_clipboard = pending.value
                self._last_inbound_at = time.time()
                self._last_concealed = None
                self._last_write_error = None
                self._pending_incoming = None
                committed = pending
            else:
                pending.next_attempt = now + _incoming_retry_delay(pending.attempts)
                if pending.attempts == len(_INCOMING_RETRY_DELAYS) + 1:
                    self._last_write_error = (
                        f"Could not apply incoming {pending.kind} to the system clipboard; retrying"
                    )
                    log.warning(
                        "IN [%s]: %s clipboard write still failing after %d attempts; retrying with bounded backoff",
                        _HOSTNAME,
                        pending.kind,
                        pending.attempts,
                    )
                return
        if committed.kind == "text" and isinstance(committed.value, str):
            self._history.add_entry(committed.value, "remote")
            log.info("IN [%s]: %d chars applied to clipboard", _HOSTNAME, len(committed.value))
        elif isinstance(committed.value, bytes):
            self._history.add_image(committed.value, "remote")
            log.info("IN [%s]: %d bytes image applied to clipboard", _HOSTNAME, len(committed.value))

    def reconcile_latest(self) -> None:
        """After resume, apply only the newest clipboard file by mtime."""
        candidates: list[tuple[int, str]] = []
        for kind, path in (("text", self.clipboard_file), ("image", self.clipboard_image_file)):
            try:
                candidates.append((path.stat().st_mtime_ns, kind))
            except OSError:
                continue
        if not candidates:
            return
        _mtime, kind = max(candidates, key=lambda item: (item[0], item[1] == "image"))
        if kind == "image":
            self._on_image_file_changed()
        else:
            self._on_text_file_changed()

    def _refresh_pause_state(self, was_paused: bool) -> bool:
        """Reconcile changes that arrived while a timed or manual pause was active."""
        paused = self._is_paused()
        if was_paused and not paused:
            self.reconcile_latest()
        return paused


class _ClipboardFileHandler(FileSystemEventHandler):
    """Dispatch watchdog events for the clipboard files to ClipboardSync."""

    def __init__(self, sync: ClipboardSync) -> None:
        super().__init__()
        self._sync = sync
        # Per-path deadlines. A single shared deadline let a clipboard.txt and
        # a clipboard.png update arriving within the debounce window suppress
        # each other, so only one of the two was ever applied.
        self._debounce_until: dict[str, float] = {}
        # Fast name-based pre-filter to avoid Path.resolve() on every event.
        # Syncthing generates many temp-file events; most are irrelevant.
        self._target_names = {config.CLIPBOARD_FILENAME, config.CLIPBOARD_IMAGE_FILENAME}
        # Cache resolved targets once so _matches doesn't re-resolve per event.
        self._resolved_text = sync.clipboard_file.resolve()
        self._resolved_image = sync.clipboard_image_file.resolve()
        self._debounce_lock = threading.Lock()
        self._trailing_timers: dict[str, threading.Timer] = {}
        self._latest_path: dict[str, str] = {}

    def _matches(self, path: str) -> bool:
        if Path(path).name not in self._target_names:
            return False
        try:
            resolved = Path(path).resolve()
            return resolved == self._resolved_text or resolved == self._resolved_image
        except OSError:
            return False

    def _dispatch(self, path: str) -> None:
        if not self._matches(path):
            return
        now = time.monotonic()
        key = str(Path(path).name)
        with self._debounce_lock:
            deadline = self._debounce_until.get(key, 0.0)
            if now < deadline:
                self._latest_path[key] = path
                if key not in self._trailing_timers:
                    timer = threading.Timer(deadline - now, self._dispatch_trailing, args=(key,))
                    timer.daemon = True
                    self._trailing_timers[key] = timer
                    timer.start()
                return
            self._debounce_until[key] = now + 0.1
        # Non-blocking: hand off to _in_loop so the watchdog thread pool
        # is never held by clipboard I/O (avoids pool exhaustion on Windows).
        self._sync._in_queue.put(path)

    def _dispatch_trailing(self, key: str) -> None:
        with self._debounce_lock:
            path = self._latest_path.pop(key, None)
            self._trailing_timers.pop(key, None)
        if path is not None:
            self._sync._in_queue.put(path)

    def _path_str(self, path: str | bytes) -> str:
        """Decode watchdog paths safely; surrogateescape preserves non-UTF-8 bytes."""
        if isinstance(path, str):
            return path
        return path.decode("utf-8", errors="surrogateescape")

    def on_modified(self, event: FileSystemEvent) -> None:
        if event.is_directory:
            return
        self._dispatch(self._path_str(event.src_path))

    def on_created(self, event: FileSystemEvent) -> None:
        if event.is_directory:
            return
        self._dispatch(self._path_str(event.src_path))

    def on_moved(self, event: FileSystemEvent) -> None:
        if event.is_directory:
            return
        dest = getattr(event, "dest_path", "")
        if dest:
            self._dispatch(self._path_str(dest))
