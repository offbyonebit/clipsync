"""Copies a password manager marks secret must not sync or linger."""

from __future__ import annotations

import ctypes
import subprocess
import sys
import types
import xml.etree.ElementTree as ET

import pytest

from clipsync import clipboard, config, syncthing
from clipsync.clipboard import ClipboardSync
from clipsync.history import ClipboardHistory

PNG = b"\x89PNG\r\n\x1a\n" + b"img"


def _sync(tmp_path, monkeypatch, text: str | None = None, image: bytes | None = None) -> ClipboardSync:
    folder = tmp_path / "sync"
    folder.mkdir()
    settings = config.Settings(tmp_path / "settings.json")
    settings.set("sync_folder", str(folder))
    sync = ClipboardSync(settings)
    clip = {"text": text, "image": image}
    monkeypatch.setattr(sync, "_read_clipboard", lambda: clip["text"])
    monkeypatch.setattr(sync, "_read_clipboard_image", lambda: clip["image"])
    sync.clip = clip  # type: ignore[attr-defined]
    return sync


def _concealed(monkeypatch, value: bool) -> list[int]:
    calls: list[int] = []
    monkeypatch.setattr(clipboard, "_clipboard_is_concealed", lambda: calls.append(1) or value)
    return calls


def test_concealed_text_is_not_synced_or_kept(tmp_path, monkeypatch):
    sync = _sync(tmp_path, monkeypatch, text="hunter2")
    _concealed(monkeypatch, True)

    sync._out_tick()

    assert not sync.clipboard_file.exists()
    assert sync._last_synced is None
    assert sync._history.get_entries() == []


def test_concealed_copy_removes_earlier_history_entry(tmp_path, monkeypatch):
    sync = _sync(tmp_path, monkeypatch, text="hunter2")
    sync._history.add_entry("hunter2", "remote")
    sync._history.add_entry("keep me", "local")
    _concealed(monkeypatch, True)

    sync._out_tick()

    assert [e.text for e in sync._history.get_entries()] == ["keep me"]


def test_concealed_image_is_not_synced(tmp_path, monkeypatch):
    sync = _sync(tmp_path, monkeypatch, image=PNG)
    _concealed(monkeypatch, True)

    sync._out_tick()

    assert not sync.clipboard_image_file.exists()
    assert sync._last_synced is None


def test_concealed_check_runs_once_per_clip_and_normal_copies_still_sync(tmp_path, monkeypatch):
    sync = _sync(tmp_path, monkeypatch, text="hunter2")
    calls = _concealed(monkeypatch, True)
    sync._out_tick()
    sync._out_tick()
    assert len(calls) == 1

    _concealed(monkeypatch, False)
    sync.clip["text"] = "hello"  # type: ignore[attr-defined]
    sync._out_tick()
    assert sync.clipboard_file.read_text() == "hello"
    assert sync._last_concealed is None


def test_clear_of_just_synced_text_reaches_peers(tmp_path, monkeypatch):
    sync = _sync(tmp_path, monkeypatch, text="password")
    _concealed(monkeypatch, False)
    sync._out_tick()
    assert sync.clipboard_file.read_text() == "password"

    sync.clip["text"] = ""  # type: ignore[attr-defined]
    sync._out_tick()
    assert sync.clipboard_file.read_text() == ""
    assert sync._last_synced == ""
    assert [e.text for e in sync._history.get_entries()] == ["password"]

    # The peer applies the clear, and its own next tick does not echo it back.
    (tmp_path / "peer").mkdir()
    peer = _sync(tmp_path / "peer", monkeypatch, text="password")
    peer._last_synced = "password"
    peer._last_observed_clipboard = "password"
    written: list[str] = []
    monkeypatch.setattr(peer, "_write_clipboard", lambda value: written.append(value) or True)
    peer._stage_incoming("", "text")
    assert written == [""]
    peer.clip["text"] = ""  # type: ignore[attr-defined]
    monkeypatch.setattr(peer, "_write_file", lambda _text: pytest.fail("echoed the clear"))
    peer._out_tick()


@pytest.mark.parametrize("case", ["too_late", "after_concealed", "never_synced", "clipboard_changed"])
def test_empty_clipboard_is_not_synced_otherwise(tmp_path, monkeypatch, case):
    sync = _sync(tmp_path, monkeypatch, text="password")
    _concealed(monkeypatch, False)
    if case != "never_synced":
        sync._out_tick()
    if case == "too_late":
        sync._last_outbound_at = 1.0
    elif case == "after_concealed":
        _concealed(monkeypatch, True)
        sync.clip["text"] = "secret"  # type: ignore[attr-defined]
        sync._out_tick()
    elif case == "clipboard_changed":
        sync._last_observed_clipboard = "something else"
    published: list[str] = []
    monkeypatch.setattr(sync, "_write_file", published.append)

    sync.clip["text"] = ""  # type: ignore[attr-defined]
    sync._out_tick()

    assert published == []


def test_history_remove_text(tmp_path):
    history = ClipboardHistory()
    history.add_entry("a\r\nb")
    history.add_entry("c")
    assert history.remove_text("a\nb")
    assert not history.remove_text("missing")
    assert [e.text for e in history.get_entries()] == ["c"]


class _Fn:
    def __init__(self, impl):
        self.impl = impl

    def __call__(self, *args):
        return self.impl(*args)


class _FakeWin:
    """Just enough of user32/kernel32 for the concealed-clipboard check."""

    def __init__(self, formats: dict[str, int | None]):
        self.ids = {name: i + 100 for i, name in enumerate(formats)}
        self.present = {self.ids[name] for name, value in formats.items()}
        self.values = {self.ids[n]: ctypes.c_uint32(v) for n, v in formats.items() if v is not None}
        self.opened = 0
        self.RegisterClipboardFormatW = _Fn(lambda name: self.ids.get(name, 1))
        self.IsClipboardFormatAvailable = _Fn(lambda fmt: fmt in self.present)
        self.OpenClipboard = _Fn(self._open)
        self.CloseClipboard = _Fn(self._close)
        self.GetClipboardData = _Fn(lambda fmt: fmt if fmt in self.values else None)
        self.GlobalLock = _Fn(lambda handle: ctypes.addressof(self.values[handle]))
        self.GlobalUnlock = _Fn(lambda _handle: True)

    def _open(self, _hwnd):
        self.opened += 1
        return True

    def _close(self):
        self.opened -= 1
        return True


@pytest.mark.parametrize(
    ("formats", "expected"),
    [
        ({"ExcludeClipboardContentFromMonitorProcessing": None}, True),
        ({"CanIncludeInClipboardHistory": 0}, True),
        ({"CanUploadToCloudClipboard": 0}, True),
        ({"CanIncludeInClipboardHistory": 1, "CanUploadToCloudClipboard": 1}, False),
        ({}, False),
    ],
)
def test_windows_concealed_formats(formats, expected):
    fake = _FakeWin(formats)
    assert clipboard._windows_clipboard_is_concealed(fake, fake) is expected
    assert fake.opened == 0
    # Return and argument types are always declared, so 64-bit handles survive.
    assert fake.GlobalLock.restype is not None  # type: ignore[attr-defined]
    assert fake.GetClipboardData.restype is not None  # type: ignore[attr-defined]


def test_macos_concealed_types(monkeypatch):
    pasteboard_types: list[str] = ["public.utf8-plain-text", "org.nspasteboard.ConcealedType"]
    board = types.SimpleNamespace(types=lambda: pasteboard_types)
    appkit = types.ModuleType("AppKit")
    appkit.NSPasteboard = types.SimpleNamespace(generalPasteboard=lambda: board)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "AppKit", appkit)
    monkeypatch.setattr(clipboard.sys, "platform", "darwin")

    assert clipboard._clipboard_is_concealed()
    pasteboard_types[1] = "org.nspasteboard.TransientType"
    assert clipboard._clipboard_is_concealed()
    pasteboard_types.pop()
    assert not clipboard._clipboard_is_concealed()


@pytest.mark.parametrize(
    ("targets", "hint", "expected"),
    [
        (b"TARGETS\nUTF8_STRING\nx-kde-passwordManagerHint\n", b"secret", True),
        (b"TARGETS\nUTF8_STRING\nx-kde-passwordManagerHint\n", b"", False),
        (b"TARGETS\nUTF8_STRING\n", b"secret", False),
    ],
)
def test_linux_kde_password_hint(monkeypatch, targets, hint, expected):
    def fake_run(cmd, **_kwargs):
        out = targets if ("TARGETS" in cmd or "--list-types" in cmd) else hint
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr=b"")

    monkeypatch.setattr(clipboard.subprocess, "run", fake_run)
    monkeypatch.setattr(clipboard.sys, "platform", "linux")
    assert clipboard._clipboard_is_concealed() is expected


def test_concealed_check_failure_is_not_fatal(monkeypatch):
    def boom(*_args, **_kwargs):
        raise RuntimeError("no clipboard")

    monkeypatch.setattr(clipboard, "_linux_clipboard_is_concealed", boom)
    monkeypatch.setattr(clipboard.sys, "platform", "linux")
    assert clipboard._clipboard_is_concealed() is False


def test_syncthing_keeps_no_conflict_copies(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.xml").write_text("<configuration><gui/></configuration>")
    syncthing._patch_config(home, "key", tmp_path / "sync", "DEVICE")

    folder = ET.parse(home / "config.xml").getroot().find("folder")
    assert folder is not None
    assert folder.findtext("maxConflicts") == "0"


def test_old_clipboard_conflict_copies_are_deleted(tmp_path):
    folder = tmp_path / "sync"
    folder.mkdir()
    for name in (
        "clipboard.sync-conflict-20261201-101010-ABCDEFG.txt",
        "clipboard.sync-conflict-20261201-101010-ABCDEFG.png",
        "clipboard.txt",
        "report.sync-conflict-20261201-101010-ABCDEFG.pdf",
    ):
        (folder / name).write_text("x")

    assert syncthing._remove_clipboard_conflicts(folder) == 2
    assert sorted(p.name for p in folder.iterdir()) == [
        "clipboard.txt",
        "report.sync-conflict-20261201-101010-ABCDEFG.pdf",
    ]
