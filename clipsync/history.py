"""Clipboard history management.

Tracks clipboard changes and stores them in a separate JSON file so users
can access previous clipboard entries without relying on the sync engine's
last-value mechanism. Thread-safe with atomic file operations.

When an encryption passphrase is set, the history file is encrypted at rest
using the same Fernet-based scheme as the clipboard sync file.
"""

from __future__ import annotations

import base64
import contextlib
import io
import json
import logging
import os
import threading
import time
from dataclasses import dataclass
from typing import Any

from PIL import Image

from . import config
from .crypto import decrypt, encrypt, is_encrypted

log = logging.getLogger(__name__)


@dataclass
class HistoryEntry:
    text: str
    timestamp: float
    source: str = "local"  # 'local' or 'remote'
    pinned: bool = False
    kind: str = "text"
    image_b64: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "timestamp": self.timestamp,
            "source": self.source,
            "pinned": self.pinned,
            "kind": self.kind,
            "image_b64": self.image_b64,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> HistoryEntry:
        return cls(
            text=data["text"],
            timestamp=float(data["timestamp"]),
            source=str(data.get("source", "local")),
            pinned=bool(data.get("pinned", False)),
            kind=str(data.get("kind", "text")),
            image_b64=str(data.get("image_b64", "")),
        )


class ClipboardHistory:
    """Thread-safe clipboard history manager.

    Persists entries to a JSON file with atomic writes. Deduplication
    prevents duplicate entries from rapid polling cycles. Old entries are
    pruned automatically based on the user's auto-clear setting.
    """

    def __init__(self, settings: config.Settings | None = None) -> None:
        self._path = config.HISTORY_FILE
        self._lock = threading.RLock()
        self._entries: list[HistoryEntry] = []
        self._settings = settings
        # Parsed defensively: a malformed value in settings.json used to raise
        # straight out of __init__, and ClipboardHistory is built during
        # startup, so the whole app died before the tray appeared. A bad value
        # should cost the default, not the application.
        self._max_items: int = _coerce_int(None if settings is None else settings.get("history_max_items", 50), 50)
        self._enabled: bool = _coerce_bool(None if settings is None else settings.get("history_enabled", True), True)
        # Set when the on-disk file holds data we could not read and could not
        # move aside. Persisting would destroy it, so we stay in memory only.
        self._readonly: bool = False
        self._stop = threading.Event()
        self._cleanup_thread: threading.Thread | None = None
        self._load()

    def _passphrase(self) -> str:
        if self._settings is None:
            return ""
        val = self._settings.get("encryption_passphrase") or ""
        return val if isinstance(val, str) else ""

    def _auto_clear_minutes(self) -> int:
        if self._settings is None:
            return 0
        # 0 means "never auto-clear", so an unparseable value must fall back to
        # 0 rather than silently keeping sensitive entries forever under the
        # user's belief that they expire. A stringified "30" is accepted.
        return _coerce_int(self._settings.get("history_auto_clear_minutes"), 0)

    def _prune_old(self) -> bool:
        minutes = self._auto_clear_minutes()
        if minutes <= 0:
            return False
        cutoff = time.time() - (minutes * 60)
        previous = len(self._entries)
        # Pins improve retrieval, but do not override the user's privacy
        # retention window. Pinned sensitive content expires on the same timer.
        self._entries = [e for e in self._entries if e.timestamp > cutoff]
        return len(self._entries) != previous

    def _quarantine_unreadable(self, reason: str) -> None:
        """Move an undecryptable history file aside instead of overwriting it.

        Without this, an unreadable file was simply left in place with an
        empty in-memory list, and the very next add_entry() persisted that
        list straight over it — silently destroying every stored entry. The
        sync file is protected from exactly this by
        ClipboardSync._refuse_if_unreadable_ciphertext; the history file was
        not. Renaming keeps the ciphertext recoverable if the passphrase
        turns up, while letting history keep working from now on.
        """
        stamp = time.strftime("%Y%m%d-%H%M%S")
        backup = self._path.with_name(f"{self._path.stem}.unreadable-{stamp}{self._path.suffix}")
        try:
            self._path.replace(backup)
        except OSError as exc:
            # Could not move it aside, so we must not overwrite it either.
            self._readonly = True
            log.error(
                "Clipboard history is unreadable (%s) and could not be moved aside (%s); "
                "history will not be written this session so the existing file is preserved",
                reason,
                exc,
            )
            return
        log.warning(
            "Clipboard history could not be read (%s). The old file was kept as %s "
            "and a fresh history started. If you recover the passphrase, that file "
            "can still be decrypted.",
            reason,
            backup.name,
        )

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            raw = self._path.read_bytes()
        except OSError as exc:
            # Unread, so its contents are unknown: refuse to overwrite it.
            self._readonly = True
            log.warning("Failed to read clipboard history: %s", exc)
            return

        if is_encrypted(raw):
            passphrase = self._passphrase()
            if not passphrase:
                self._quarantine_unreadable("encrypted but no passphrase is configured")
                return
            decrypted = decrypt(raw, passphrase)
            if decrypted is None:
                self._quarantine_unreadable("passphrase mismatch, or written by a newer build")
                return
            try:
                data = json.loads(decrypted.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                log.warning("Failed to parse decrypted clipboard history: %s", exc)
                return
        else:
            try:
                data = json.loads(raw.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                log.warning("Failed to load clipboard history: %s", exc)
                return

        try:
            entries = [HistoryEntry.from_dict(e) for e in data.get("entries", [])]
            entries.sort(key=lambda e: e.timestamp)
            with self._lock:
                self._entries = entries[-self._max_items :] if len(entries) > self._max_items else entries
                if self._prune_old():
                    self._persist_locked()
        except (KeyError, ValueError) as exc:
            log.warning("Failed to load clipboard history: %s", exc)

    def _persist_locked(self) -> None:
        """Persist history to disk. Caller MUST already hold ``self._lock``."""
        if not self._enabled and len(self._entries) == 0:
            return
        if self._readonly:
            # The file holds data we could not read; overwriting it would
            # destroy it. Keep this session's entries in memory only.
            return
        tmp = self._path.with_name(f"{self._path.name}.{os.getpid()}.tmp")
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps({"entries": [e.to_dict() for e in self._entries]}, indent=2).encode("utf-8")
            passphrase = self._passphrase()
            if passphrase:
                payload = encrypt(payload, passphrase)
            tmp.write_bytes(payload)
            # Tighten before the rename, not after: this file holds clipboard
            # text. Chmod'ing the final name afterwards leaves a window where
            # it is readable by other local users under its real name.
            config.set_file_permissions(tmp)
            tmp.replace(self._path)
        except OSError as exc:
            log.warning("Failed to persist clipboard history: %s", exc)
        finally:
            if tmp.exists():
                with contextlib.suppress(OSError):
                    tmp.unlink(missing_ok=True)

    def add_entry(self, text: str, source: str = "local") -> None:
        if not self._enabled or not text:
            return
        with self._lock:
            if self._entries:
                last = self._entries[-1]
                if _normalize(last.text) == _normalize(text):
                    return
            self._entries.append(HistoryEntry(text=text, timestamp=time.time(), source=source))
            while len(self._entries) > self._max_items:
                self._entries.pop(0)
            self._prune_old()
            self._persist_locked()

    def add_image(self, png_bytes: bytes, source: str = "local") -> None:
        """Store a bounded PNG thumbnail, encrypted with the history payload."""
        if not self._enabled or not png_bytes:
            return
        try:
            with Image.open(io.BytesIO(png_bytes)) as image:
                image.thumbnail((320, 240))
                output = io.BytesIO()
                image.convert("RGBA").save(output, format="PNG", optimize=True)
                thumbnail = output.getvalue()
        except (OSError, ValueError):
            log.warning("Could not create clipboard image history thumbnail")
            return
        if len(thumbnail) > 512 * 1024:
            log.warning("Clipboard image history thumbnail exceeded 512 KiB; skipping")
            return
        entry = HistoryEntry(
            text="",
            timestamp=time.time(),
            source=source,
            kind="image",
            image_b64=base64.b64encode(thumbnail).decode("ascii"),
        )
        with self._lock:
            self._entries.append(entry)
            # Keep at most ten thumbnails even if text history allows more.
            images = [candidate for candidate in self._entries if candidate.kind == "image"]
            for old in images[:-10]:
                self._entries.remove(old)
            while len(self._entries) > self._max_items:
                self._entries.pop(0)
            self._prune_old()
            self._persist_locked()

    def remove_text(self, text: str) -> bool:
        """Drop every text entry matching *text* (e.g. a password copied earlier)."""
        with self._lock:
            kept = [e for e in self._entries if e.kind != "text" or _normalize(e.text) != _normalize(text)]
            if len(kept) == len(self._entries):
                return False
            self._entries = kept
            self._persist_locked()
            return True

    def start(self) -> None:
        if self._cleanup_thread is not None and self._cleanup_thread.is_alive():
            return
        self._stop.clear()
        self._cleanup_thread = threading.Thread(target=self._cleanup_loop, name="clipsync-history", daemon=True)
        self._cleanup_thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._cleanup_thread is not None and self._cleanup_thread.is_alive():
            self._cleanup_thread.join(timeout=2)
        self._cleanup_thread = None

    def _cleanup_loop(self) -> None:
        while not self._stop.wait(30):
            self.expire_now()

    def expire_now(self) -> bool:
        """Remove expired entries from memory and disk immediately."""
        with self._lock:
            changed = self._prune_old()
            if changed:
                self._persist_locked()
            return changed

    def get_entries(self) -> list[HistoryEntry]:
        with self._lock:
            if self._prune_old():
                self._persist_locked()
            return list(self._entries)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._persist_locked()

    def get_max_items(self) -> int:
        return self._max_items

    def set_max_items(self, value: int) -> None:
        if value > 0 and value != self._max_items:
            with self._lock:
                self._max_items = value
                while len(self._entries) > self._max_items:
                    self._entries.pop(0)
                self._persist_locked()

    def is_enabled(self) -> bool:
        return self._enabled

    def set_enabled(self, value: bool) -> None:
        self._enabled = value

    def refresh_settings(self) -> None:
        if self._settings is None:
            return
        with self._lock:
            self._enabled = _coerce_bool(self._settings.get("history_enabled", True), True)
            self._max_items = _coerce_int(self._settings.get("history_max_items", 50), 50)
            while len(self._entries) > self._max_items:
                self._entries.pop(0)
            self._prune_old()
            self._persist_locked()

    def set_pinned(self, timestamp: float, pinned: bool) -> bool:
        with self._lock:
            for entry in self._entries:
                if entry.timestamp == timestamp:
                    entry.pinned = pinned
                    self._persist_locked()
                    return True
        return False

    def count(self) -> int:
        with self._lock:
            return len(self._entries)


def _coerce_int(value: object, default: int) -> int:
    """Best-effort int, falling back to *default* rather than raising.

    Accepts the numeric strings a hand-edited settings.json can easily end up
    holding ("50"), and refuses values that are not positive.
    """
    if isinstance(value, bool):  # bool is an int subclass; not a count
        return default
    if isinstance(value, int):
        return value if value > 0 else default
    if isinstance(value, str):
        try:
            parsed = int(value.strip())
        except ValueError:
            return default
        return parsed if parsed > 0 else default
    return default


def _coerce_bool(value: object, default: bool) -> bool:
    """Best-effort bool. ``bool("false")`` is True, which is exactly the trap
    a JSON-stringified setting falls into, so strings are matched explicitly.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"true", "1", "yes", "on"}:
            return True
        if lowered in {"false", "0", "no", "off", ""}:
            return False
        return default
    if isinstance(value, int):
        return bool(value)
    return default


def _normalize(s: str) -> str:
    return s.replace("\r\n", "\n").replace("\r", "\n") if isinstance(s, str) else ""
