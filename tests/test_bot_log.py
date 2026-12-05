"""bot.log on the dashboard's Logs page: utils.bot_log.read_log and /dashboard/api/bot-log."""

import pytest
from flask import Flask

from utils import bot_log
from utils.config import Config

OWNER = {"user_id": "712983261684432897", "username": "bitress", "is_admin": True}


def line(level, msg, name="Main", t="2026-12-06 10:00:00,123"):
    return f"{t} - {level} - {name} - {msg}\n"


@pytest.fixture()
def log(tmp_path):
    path = tmp_path / "bot.log"
    path.write_text(line("INFO", "starting") + line("WARNING", "slow", "FlaskAPI"), encoding="utf-8")
    return path


def append(path, text):
    with open(path, "a", encoding="utf-8", newline="") as f:
        f.write(text)


def test_entries_are_parsed_and_tracebacks_stay_with_their_entry(log):
    append(log, line("ERROR", "boom") + "Traceback (most recent call last):\n  File \"x.py\", line 1\nValueError: x\n")
    out = bot_log.read_log(log)
    assert [(e["level"], e["source"]) for e in out["entries"]] == [("INFO", "Main"), ("WARNING", "FlaskAPI"), ("ERROR", "Main")]
    assert out["entries"][2]["message"].splitlines() == ["boom", "Traceback (most recent call last):",
                                                         '  File "x.py", line 1', "ValueError: x"]
    assert out["entries"][0]["time"] == "2026-12-06 10:00:00,123"


def test_polling_returns_only_new_complete_lines(log):
    first = bot_log.read_log(log)
    assert bot_log.read_log(log, after=first["next_offset"], file_id=first["file"])["entries"] == []

    append(log, line("INFO", "one") + "2026-12-06 10:00:01,000 - INFO - Main - half writ")
    second = bot_log.read_log(log, after=first["next_offset"], file_id=first["file"])
    assert not second["reset"] and [e["message"] for e in second["entries"]] == ["one"]

    append(log, "ten\n")
    third = bot_log.read_log(log, after=second["next_offset"], file_id=second["file"])
    assert [e["message"] for e in third["entries"]] == ["half written"]


def test_a_rotated_or_shrunk_file_starts_over(log):
    first = bot_log.read_log(log)
    log.write_text(line("INFO", "fresh"), encoding="utf-8")
    out = bot_log.read_log(log, after=first["next_offset"], file_id=first["file"])
    assert out["reset"] and [e["message"] for e in out["entries"]] == ["fresh"]


def test_level_and_search_filters(log):
    append(log, line("ERROR", "db down", "Dashboard") + line("DEBUG", "noise"))
    assert [e["message"] for e in bot_log.read_log(log, level="warning")["entries"]] == ["slow", "db down"]
    assert [e["message"] for e in bot_log.read_log(log, query="DASHBOARD")["entries"]] == ["db down"]
    assert [e["message"] for e in bot_log.read_log(log, lines=1)["entries"]] == ["noise"]


def test_the_tail_of_a_big_file_starts_at_an_entry(tmp_path, monkeypatch):
    monkeypatch.setattr(bot_log, "TAIL_BYTES", 200)
    path = tmp_path / "bot.log"
    path.write_text("".join(line("INFO", f"m{i}" + "x" * 20) for i in range(50)), encoding="utf-8")
    out = bot_log.read_log(path)
    assert out["truncated"] and all(e["time"] for e in out["entries"])
    assert out["entries"][-1]["message"].startswith("m49")


def test_missing_file(tmp_path):
    out = bot_log.read_log(tmp_path / "nope.log")
    assert out["exists"] is False and out["entries"] == []


@pytest.mark.parametrize("raw,leak", [
    ("Authorization: Bearer abcdef1234567890xyz", "abcdef1234567890xyz"),
    ("login with token=s3cr3tvalue99 ok", "s3cr3tvalue99"),
    ('{"password": "hunter2hunter2"}', "hunter2hunter2"),
    ("mysql+pymysql://chobot:pa55word@127.0.0.1/chobot", "pa55word"),
    ("bot token MTIzNDU2Nzg5MDEyMzQ1Njc4OTAxMjM0.GaBcDe.abcdefghijklmnopqrstuvwxyz0123456", "abcdefghijklmnopqrstuvwxyz0123456"),
    ("https://discord.com/api/webhooks/123/AbCdEf-secret_part", "AbCdEf-secret_part"),
    ("twitch oauth:abcdefghij0123456789xyz", "abcdefghij0123456789xyz"),
])
def test_secrets_are_masked(log, raw, leak):
    append(log, line("INFO", raw))
    msg = bot_log.read_log(log)["entries"][-1]["message"]
    assert leak not in msg and "redacted" in msg


def test_rotation_keeps_logging(tmp_path):
    handler = bot_log.file_handler(tmp_path / "logs" / "bot.log", max_mb=1, backups=2)
    handler.maxBytes = 100
    import logging
    rec = logging.LogRecord("Main", logging.INFO, __file__, 1, "x" * 80, None, None)
    for _ in range(5):
        handler.emit(rec)
    handler.close()
    assert sorted(p.name for p in (tmp_path / "logs").iterdir()) == ["bot.log", "bot.log.1", "bot.log.2"]


@pytest.fixture()
def client(log, monkeypatch):
    from api import dashboard as dash
    monkeypatch.setattr(Config, "LOG_FILE", str(log), raising=False)
    monkeypatch.setattr(dash, "_dashboard_bearer_user", lambda: OWNER)
    app = Flask(__name__)
    app.secret_key = "test"
    app.register_blueprint(dash.dashboard, url_prefix="/dashboard")
    return app.test_client()


def test_endpoint_tails_then_polls(client, log):
    r = client.get("/dashboard/api/bot-log?lines=10")
    body = r.get_json()
    assert r.status_code == 200 and r.headers["Cache-Control"] == "no-store"
    assert body["name"] == "bot.log" and [e["message"] for e in body["entries"]] == ["starting", "slow"]
    append(log, line("ERROR", "new"))
    nxt = client.get(f"/dashboard/api/bot-log?after={body['next_offset']}&file={body['file']}").get_json()
    assert [e["message"] for e in nxt["entries"]] == ["new"]
