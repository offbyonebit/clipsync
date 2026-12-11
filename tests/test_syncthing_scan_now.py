"""A local copy asks Syncthing to scan the clip file at once.

Windows saves a replaced file as a delete plus a create, and Syncthing's
watcher holds deletes back for several seconds, so Windows -> other copies
could arrive 6-10 s late without this nudge.
"""

from __future__ import annotations

import pytest

from clipsync import config
from clipsync.clipboard import ClipboardSync
from clipsync.syncthing import SyncthingClient


@pytest.fixture(autouse=True)
def _isolate_history(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "HISTORY_FILE", tmp_path / "clipsync_history.json")


def _make_sync(tmp_path, on_published=None):
    sync_folder = tmp_path / "sync"
    sync_folder.mkdir(parents=True, exist_ok=True)
    settings = config.Settings(path=tmp_path / "settings.json")
    settings.set("sync_folder", str(sync_folder))
    return ClipboardSync(settings, on_published=on_published)


def test_local_copy_calls_on_published_with_the_file_name(tmp_path):
    published = []
    sync = _make_sync(tmp_path, on_published=published.append)

    sync._write_file("local text")
    sync._write_image_file(b"\x89PNG\r\n\x1a\nimage")

    assert published == [config.CLIPBOARD_FILENAME, config.CLIPBOARD_IMAGE_FILENAME]


def test_a_failing_callback_does_not_fail_the_copy(tmp_path):
    def boom(_name):
        raise RuntimeError("Syncthing is down")

    sync = _make_sync(tmp_path, on_published=boom)
    sync._write_file("still written")

    assert sync.clipboard_file.read_bytes() == b"still written"


def test_no_callback_is_fine(tmp_path):
    sync = _make_sync(tmp_path)
    sync._write_file("plain")
    assert sync.clipboard_file.read_bytes() == b"plain"


def test_scan_asks_syncthing_for_one_file(monkeypatch):
    calls = []

    class _Resp:
        def raise_for_status(self):
            pass

    client = SyncthingClient("key", base_url="http://127.0.0.1:8384")
    monkeypatch.setattr(client._session, "post", lambda url, **kw: calls.append((url, kw)) or _Resp())

    client.scan(config.CLIPBOARD_FILENAME)

    url, kw = calls[0]
    assert url == "http://127.0.0.1:8384/rest/db/scan"
    assert kw["params"] == {"folder": config.CLIPBOARD_FOLDER_ID, "sub": config.CLIPBOARD_FILENAME}
