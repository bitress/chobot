"""An update restarts every ChoBot process running from the checkout, not only the one that ran it."""

import threading
import time

from utils import ota_update


def test_watcher_restarts_when_another_process_announces(tmp_path, monkeypatch):
    monkeypatch.setattr(ota_update, "RESTART_MARKER", tmp_path / ".restart_all")
    monkeypatch.setattr(ota_update, "RESTART_WATCH_SECONDS", 0.05)
    monkeypatch.setattr(ota_update, "_restart_requested", threading.Event())
    stopped = threading.Event()
    monkeypatch.setattr(ota_update, "_stop_hook", stopped.set)
    (tmp_path / ".restart_all").write_text("old")   # left over from an earlier restart: ignored

    ota_update.start_restart_watcher(threading.Event())
    assert not stopped.wait(0.3)

    time.sleep(0.05)   # a newer mtime than the one seen at startup
    ota_update.announce_restart()
    assert stopped.wait(2)
    assert ota_update.restart_was_requested()


def test_watcher_stops_with_the_process(tmp_path, monkeypatch):
    monkeypatch.setattr(ota_update, "RESTART_MARKER", tmp_path / ".restart_all")
    monkeypatch.setattr(ota_update, "RESTART_WATCH_SECONDS", 0.05)
    monkeypatch.setattr(ota_update, "_restart_requested", threading.Event())
    stopped = threading.Event()
    monkeypatch.setattr(ota_update, "_stop_hook", stopped.set)
    stop = threading.Event()
    ota_update.start_restart_watcher(stop)
    stop.set()
    time.sleep(0.2)
    ota_update.announce_restart()
    assert not stopped.wait(0.3)
