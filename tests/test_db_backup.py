"""Database backups to R2 and restores (utils/db_backup.py), on MariaDB. R2 is an in-memory fake."""

import gzip
import json
import shutil
from datetime import datetime, timezone

import pytest
from sqlalchemy import func, insert, select

from conftest import raw
from utils import db_backup, settings_store
from utils.config import Config
from utils.database import connect_db
from utils.db_models import IslandEventLog, IslandVisit, Setting


class FakeR2:
    def __init__(self):
        self.objects: dict[str, bytes] = {}
        self.fail_uploads = False

    def upload_file(self, path, bucket, key, ExtraArgs=None):
        if self.fail_uploads:
            raise ConnectionError("R2 unreachable")
        self.objects[key] = open(path, "rb").read()

    def download_file(self, bucket, key, path):
        if key not in self.objects:
            raise FileNotFoundError(key)
        open(path, "wb").write(self.objects[key])

    def list_objects_v2(self, Bucket, Prefix, ContinuationToken=None):
        return {"Contents": [{"Key": k, "Size": len(v), "LastModified": datetime.now(timezone.utc)}
                             for k, v in sorted(self.objects.items()) if k.startswith(Prefix)]}

    def delete_object(self, Bucket, Key):
        self.objects.pop(Key, None)


@pytest.fixture()
def r2(tmp_path, monkeypatch):
    fake = FakeR2()
    monkeypatch.setattr(Config, "BACKUP_DIR", str(tmp_path / "backups"), raising=False)
    monkeypatch.setattr(Config, "R2_BACKUP_BUCKET", "chobot-backups", raising=False)
    monkeypatch.setattr(db_backup, "_r2", lambda: fake)
    return fake


def _seed():
    with connect_db() as conn:
        settings_store.put(conn, "motd", "hello ✨")
        conn.run(insert(IslandVisit), [{"ign": f"p{i}", "origin_island": "o", "destination": "kilig",
                                        "authorized": 1, "timestamp": 1000 + i} for i in range(2500)])
        conn.run(insert(IslandEventLog).values(event_id=7, island_name="kilig", event_type="arrival",
                                               message="m", timestamp=datetime(2026, 12, 1, 8, 30, 5)))


def _state():
    with connect_db() as conn:
        return (settings_store.get(conn, "motd"),
                conn.run(select(func.count()).select_from(IslandVisit)).scalar(),
                conn.run(select(IslandEventLog.timestamp)).scalar())


def test_backup_and_restore_round_trip(r2):
    _seed()
    before = _state()
    made = db_backup.create_backup("manual")
    assert made["ok"] and made["uploaded"] and made["rows"] >= 2502
    assert set(r2.objects) == {"db/" + made["file"]}

    with connect_db() as conn:   # things change after the backup
        settings_store.put(conn, "motd", "changed")
        settings_store.put(conn, "new_key", "x")
        conn.run(IslandVisit.__table__.delete().where(IslandVisit.id > 10))
    assert _state() != before

    (db_backup.backup_dir() / made["file"]).unlink()   # only R2 has it now
    result = db_backup.restore_backup(made["file"])
    assert result["ok"] and result["rows"] == made["rows"]
    assert _state() == before
    with connect_db() as conn:
        assert settings_store.get(conn, "new_key") is None

    # The restore can itself be undone
    undo = result["pre_restore_backup"]
    assert "db/" + undo in r2.objects
    db_backup.restore_backup(undo)
    with connect_db() as conn:
        assert settings_store.get(conn, "motd") == "changed"


def test_a_damaged_or_cut_off_backup_changes_nothing(r2):
    _seed()
    made = db_backup.create_backup("manual")
    path = db_backup.backup_dir() / made["file"]
    lines = gzip.open(path, "rb").read().splitlines(keepends=True)
    with gzip.open(path, "wb") as fh:   # as if the upload or disk cut it short
        fh.writelines(lines[: len(lines) // 2])
    with connect_db() as conn:
        settings_store.put(conn, "motd", "current")

    with pytest.raises(db_backup.BackupError, match="incomplete"):
        db_backup.restore_backup(made["file"])
    with connect_db() as conn:
        assert settings_store.get(conn, "motd") == "current"
    assert not any("pre_restore" in k for k in r2.objects)   # refused before doing anything


def test_an_older_backup_restores_into_the_current_schema(r2, tmp_path):
    _seed()
    made = db_backup.create_backup("manual")
    path = db_backup.backup_dir() / made["file"]
    # Rewrite it as an older release would have: settings then had a column it no longer has
    rows = [json.loads(line) for line in gzip.open(path, "rb")]
    for i, obj in enumerate(rows):
        if obj.get("table") == "settings":
            obj["columns"] = obj["columns"] + ["retired_column"]
            j = i + 1
            while "r" in rows[j]:
                rows[j]["r"] = rows[j]["r"] + ["old value"]
                j += 1
    with gzip.open(path, "wb") as fh:
        fh.writelines((json.dumps(o) + "\n").encode() for o in rows)

    result = db_backup.restore_backup(made["file"])
    assert result["skipped_columns"] == {"settings": ["retired_column"]}
    with connect_db() as conn:
        assert settings_store.get(conn, "motd") == "hello ✨"


def test_a_failed_restore_rolls_everything_back(r2, monkeypatch):
    _seed()
    made = db_backup.create_backup("manual")
    with connect_db() as conn:
        settings_store.put(conn, "motd", "current")
        conn.run(IslandVisit.__table__.delete())

    real_insert = db_backup.insert
    def failing_insert(table):
        if table.name == "island_visits":
            raise RuntimeError("disk full")
        return real_insert(table)
    monkeypatch.setattr(db_backup, "insert", failing_insert)

    with pytest.raises(db_backup.BackupError, match="nothing was changed"):
        db_backup.restore_backup(made["file"])
    with connect_db() as conn:
        assert settings_store.get(conn, "motd") == "current"   # settings came before visits: rolled back
        assert conn.run(select(func.count()).select_from(IslandVisit)).scalar() == 0
    assert raw("SELECT @@FOREIGN_KEY_CHECKS")[0][0] == 1


def test_old_copies_are_pruned_and_an_upload_failure_keeps_the_local_copy(r2, monkeypatch):
    monkeypatch.setattr(Config, "BACKUP_KEEP", 2, raising=False)
    monkeypatch.setattr(Config, "BACKUP_KEEP_LOCAL", 1, raising=False)
    current = {"at": None}

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return current["at"]
    monkeypatch.setattr(db_backup, "datetime", Clock)
    for day in (1, 2, 3):
        current["at"] = datetime(2026, 12, day, tzinfo=timezone.utc)
        db_backup.create_backup("scheduled")
    assert sorted(r2.objects) == [f"db/{Config.MYSQL_DATABASE}-2026120{d}-000000000-scheduled.jsonl.gz" for d in (2, 3)]
    assert len(list(db_backup.backup_dir().glob("*.jsonl.gz"))) == 1

    monkeypatch.setattr(db_backup, "datetime", datetime)
    r2.fail_uploads = True
    made = db_backup.create_backup("manual")
    assert made["ok"] and not made["uploaded"] and "unreachable" in made["upload_error"]
    listing = db_backup.list_backups()
    entry = next(e for e in listing["entries"] if e["file"] == made["file"])
    assert entry["local"] and not entry["remote"]


def test_names_are_checked():
    for bad in ("../x.jsonl.gz", "chobot.db", "chobot-20261201-000000000-manual.sql.gz", ""):
        assert not db_backup.valid_name(bad)
    assert db_backup.valid_name("chobot-20261201-000000123-pre_restore.jsonl.gz")


def test_a_backup_missing_here_is_fetched_from_r2(r2):
    made = db_backup.create_backup("manual")
    shutil.rmtree(db_backup.backup_dir())
    assert db_backup.fetch_backup(made["file"]).exists()   # fetched back from R2


def test_restore_runs_in_the_background_and_refuses_company(r2, monkeypatch):
    import threading
    _seed()
    made = db_backup.create_backup("manual")
    release = threading.Event()
    real = db_backup.restore_backup
    monkeypatch.setattr(db_backup, "restore_backup", lambda name: (release.wait(10), real(name))[1])
    finished = []

    job = db_backup.start_restore(made["file"], on_done=finished.append)
    assert job["state"] == "running" and job["file"] == made["file"]
    with pytest.raises(db_backup.BackupError, match="running"):
        db_backup.start_restore(made["file"])
    with pytest.raises(db_backup.BackupError, match="restore is running"):
        db_backup.create_backup("manual")
    release.set()
    for _ in range(400):
        if finished:
            break
        threading.Event().wait(0.05)
    assert finished and finished[0]["state"] == "done"
    assert db_backup.restore_status()["state"] == "done"

    with pytest.raises(db_backup.BackupError, match="invalid"):
        db_backup.start_restore("../evil.jsonl.gz")
