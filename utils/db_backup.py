"""Database backups to Cloudflare R2, and restores from them, in Python (no external dump tool).

A backup reads every table declared in utils/db_models.py inside one transaction (a consistent
snapshot) and writes the rows as gzipped JSON lines: a header line, then per table a
{"table": ...} line followed by one {"r": [...]} line per row, then an {"end": ...} line with
the row count. It is saved in BACKUP_DIR and uploaded to the private R2 bucket R2_BACKUP_BUCKET
under db/. The newest BACKUP_KEEP copies are kept in R2 and BACKUP_KEEP_LOCAL on disk.

A restore first reads the whole file (a damaged or cut-off backup fails before anything changes),
takes a fresh "pre_restore" backup so it can be undone, then empties and refills each table in
the backup in ONE transaction: it either all happens or none of it does. Columns the current
schema no longer has are skipped; newer columns get their defaults; tables the backup doesn't
have, and the audit log (KEEP_ON_RESTORE), are left as they are.

Command line (works while the website is down):
    python -m utils.db_backup backup
    python -m utils.db_backup list
    python -m utils.db_backup restore chobot-20261205-031500123-manual.jsonl.gz --yes
"""

from __future__ import annotations

import base64
import gzip
import json
import logging
import os
import re
import threading
import time
from datetime import date, datetime, time as dtime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterator

from sqlalchemy import delete, insert, select, text

from utils.config import Config
from utils.database import DEFAULT_SQLITE_PATH, get_backend, get_engine

logger = logging.getLogger("DbBackup")

FORMAT = "chobot-backup"
VERSION = 1
R2_PREFIX = "db/"
FILE_RE = re.compile(r"^[A-Za-z0-9_]+-\d{8}-\d{9}-[a-z_]+\.jsonl\.gz$")   # ...-YYYYMMDD-HHMMSSmmm-reason
CHUNK = 1000
# Backed up, but a restore leaves these as they are: the audit log must keep what happened
# between the backup and the restore, including the restore itself
KEEP_ON_RESTORE = {"dashboard_audit_events"}
_lock = threading.Lock()


class BackupError(RuntimeError):
    pass


# ---------------------------------------------------------------- locations

def backup_dir() -> Path:
    path = Path(Config.BACKUP_DIR or "backups")
    if not path.is_absolute():
        path = Path(os.path.dirname(DEFAULT_SQLITE_PATH)) / path
    path.mkdir(parents=True, exist_ok=True)
    return path


def valid_name(name: str) -> bool:
    return bool(FILE_RE.fullmatch(name or ""))


def _public_bucket() -> bool:
    """The backup bucket is the public maps bucket: a backup there could be downloaded by anyone."""
    bucket = (Config.R2_BACKUP_BUCKET or "").strip().lower()
    return bool(bucket) and bucket == (getattr(Config, "R2_BUCKET_NAME", "") or "").strip().lower()


def _bucket() -> str:
    """The private bucket backups go to, or "" (local only) when unset or public."""
    if _public_bucket():
        return ""
    return Config.R2_BACKUP_BUCKET


def _r2():
    """R2 client for the backup bucket, or None when backups are local only."""
    if not _bucket():
        return None
    from utils.r2 import get_r2_client
    return get_r2_client()


def _database_name() -> str:
    return Config.MYSQL_DATABASE if get_backend() == "mysql" else "chobot"


def _tables():
    """The app's tables, parents before children (foreign keys)."""
    from utils.db_models import Base
    return list(Base.metadata.sorted_tables)


# ---------------------------------------------------------------- values

def _encode(value: Any) -> Any:
    """JSON-safe value; types JSON lacks are tagged so a restore gets them back."""
    if isinstance(value, datetime):
        return {"$dt": value.isoformat()}
    if isinstance(value, date):
        return {"$d": value.isoformat()}
    if isinstance(value, dtime):
        return {"$tm": value.isoformat()}
    if isinstance(value, Decimal):
        return {"$dec": str(value)}
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"$b64": base64.b64encode(bytes(value)).decode("ascii")}
    return value


def _decode(value: Any) -> Any:
    if isinstance(value, dict) and len(value) == 1:
        (tag, raw), = value.items()
        if tag == "$dt":
            return datetime.fromisoformat(raw)
        if tag == "$d":
            return date.fromisoformat(raw)
        if tag == "$tm":
            return dtime.fromisoformat(raw)
        if tag == "$dec":
            return Decimal(raw)
        if tag == "$b64":
            return base64.b64decode(raw)
    return value


def _line(obj: dict) -> bytes:
    return (json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


# ---------------------------------------------------------------- backup

def create_backup(reason: str = "manual") -> dict[str, Any]:
    """Write every table to BACKUP_DIR, upload the file to R2 and prune old copies."""
    reason = re.sub(r"[^a-z_]", "_", (reason or "manual").lower())[:24] or "manual"
    if reason != "pre_restore" and _job.get("state") == "running":
        raise BackupError("a restore is running")
    if not _lock.acquire(blocking=False):
        raise BackupError("another backup or restore is running")
    try:
        return _create_backup(reason)
    finally:
        _lock.release()


def _create_backup(reason: str) -> dict[str, Any]:
    while True:   # never reuse a name: a restore reads one file while writing its pre_restore one
        now = datetime.now(timezone.utc)
        stamp = now.strftime("%Y%m%d-%H%M%S") + f"{now.microsecond // 1000:03d}"
        name = f"{_database_name()}-{stamp}-{reason}.jsonl.gz"
        target = backup_dir() / name
        if not target.exists():
            break
        time.sleep(0.002)
    partial = target.with_name(target.name + ".part")
    counts: dict[str, int] = {}
    try:
        conn = get_engine().connect()
        if get_backend() == "mysql":
            # One snapshot for every table: rows written mid-backup can't leave it half old, half new
            conn = conn.execution_options(isolation_level="REPEATABLE READ")
        with conn, conn.begin(), gzip.open(partial, "wb", compresslevel=6) as out:
            version = None
            try:
                version = conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
            except Exception:
                pass
            out.write(_line({"format": FORMAT, "version": VERSION, "database": _database_name(),
                             "created_at": datetime.now(timezone.utc).isoformat(), "reason": reason,
                             "schema": version}))
            for table in _tables():
                columns = [c.name for c in table.columns]
                out.write(_line({"table": table.name, "columns": columns}))
                n = 0
                for row in conn.execute(select(table)).yield_per(CHUNK):
                    out.write(_line({"r": [_encode(v) for v in row]}))
                    n += 1
                counts[table.name] = n
            out.write(_line({"end": True, "rows": sum(counts.values()), "tables": len(counts)}))
    except Exception as exc:
        partial.unlink(missing_ok=True)
        raise BackupError(f"backup failed: {exc}") from exc
    partial.replace(target)

    size = target.stat().st_size
    result: dict[str, Any] = {
        "ok": True, "file": name, "size_bytes": size, "reason": reason, "rows": sum(counts.values()),
        "created_at": datetime.now(timezone.utc).isoformat(), "uploaded": False,
    }
    client = _r2()
    if client is not None:
        try:
            client.upload_file(str(target), _bucket(), R2_PREFIX + name,
                               ExtraArgs={"ContentType": "application/gzip"})
            result["uploaded"] = True
            _prune_remote(client)
        except Exception as exc:  # the local copy still exists; report, don't fail the backup
            logger.error("Backup %s saved locally but the R2 upload failed: %s", name, exc)
            result["upload_error"] = str(exc)[:300]
    else:
        result["upload_error"] = (
            "R2_BACKUP_BUCKET is the public maps bucket (R2_BUCKET_NAME), so the backup was not "
            "uploaded: kept on this machine only. Set it to a private bucket." if _public_bucket()
            else "R2_BACKUP_BUCKET is not set: kept on this machine only")
        if _public_bucket():
            logger.error("Backup %s not uploaded: R2_BACKUP_BUCKET is the public maps bucket", name)
    _prune_local()
    logger.info("Database backup %s (%d rows, %d bytes, %s)", name, result["rows"], size,
                "uploaded to R2" if result["uploaded"] else "local only")
    return result


def _remote_objects(client) -> list[dict]:
    objects, token = [], None
    while True:
        kwargs = {"Bucket": _bucket(), "Prefix": R2_PREFIX}
        if token:
            kwargs["ContinuationToken"] = token
        page = client.list_objects_v2(**kwargs)
        objects += [o for o in page.get("Contents", []) if valid_name(o["Key"][len(R2_PREFIX):])]
        if not page.get("IsTruncated"):
            return objects
        token = page.get("NextContinuationToken")


def _prune_remote(client) -> None:
    keep = max(int(Config.BACKUP_KEEP or 5), 1)
    objects = sorted(_remote_objects(client), key=lambda o: o["Key"], reverse=True)  # names sort by time
    for obj in objects[keep:]:
        client.delete_object(Bucket=_bucket(), Key=obj["Key"])


def _prune_local() -> None:
    keep = max(int(Config.BACKUP_KEEP_LOCAL or 5), 1)
    files = sorted((p for p in backup_dir().glob("*.jsonl.gz") if valid_name(p.name)),
                   key=lambda p: p.name, reverse=True)
    for path in files[keep:]:
        path.unlink(missing_ok=True)


# ---------------------------------------------------------------- list / fetch

def list_backups(limit: int = 50) -> dict[str, Any]:
    """Backups in R2 and on this machine, newest first."""
    entries: dict[str, dict] = {}
    for path in backup_dir().glob("*.jsonl.gz"):
        if valid_name(path.name):
            stat = path.stat()
            entries[path.name] = {"file": path.name, "size_bytes": stat.st_size, "local": True, "remote": False,
                                  "created_at": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat()}
    remote_error = None
    client = _r2()
    if client is not None:
        try:
            for obj in _remote_objects(client):
                name = obj["Key"][len(R2_PREFIX):]
                entry = entries.setdefault(name, {"file": name, "size_bytes": obj["Size"], "local": False,
                                                  "created_at": obj["LastModified"].isoformat()})
                entry["remote"] = True
        except Exception as exc:
            remote_error = str(exc)[:300]
    return {
        "backend": get_backend(),
        "bucket": _bucket() or None,
        "remote_error": remote_error,
        "entries": sorted(entries.values(), key=lambda e: e["file"], reverse=True)[:limit],
    }


def fetch_backup(name: str) -> Path:
    """Local path of a backup, downloading it from R2 when this machine doesn't have it."""
    if not valid_name(name):
        raise BackupError("invalid backup name")
    path = backup_dir() / name
    if path.exists():
        return path
    client = _r2()
    if client is None:
        raise BackupError("backup not found")
    partial = path.with_name(path.name + ".part")
    try:
        client.download_file(_bucket(), R2_PREFIX + name, str(partial))
    except Exception as exc:
        partial.unlink(missing_ok=True)
        raise BackupError(f"could not download {name} from R2: {exc}") from exc
    partial.replace(path)
    return path


def _read(path: Path) -> Iterator[dict]:
    with gzip.open(path, "rb") as fh:
        for raw in fh:
            yield json.loads(raw)


def inspect_backup(path: Path) -> dict[str, Any]:
    """Read the whole file and check it is a complete backup. Returns its header and row counts."""
    header, counts, current, end = None, {}, None, None
    try:
        for i, obj in enumerate(_read(path)):
            if i == 0:
                if obj.get("format") != FORMAT:
                    raise BackupError(f"{path.name} is not a ChoBot backup")
                if int(obj.get("version") or 0) > VERSION:
                    raise BackupError(f"{path.name} was written by a newer ChoBot (format {obj.get('version')})")
                header = obj
            elif "r" in obj:
                if current is None:
                    raise BackupError(f"{path.name} has rows before any table")
                counts[current] += 1
            elif "table" in obj:
                current = obj["table"]
                counts[current] = 0
            elif obj.get("end"):
                end = obj
    except (OSError, EOFError, ValueError) as exc:
        raise BackupError(f"{path.name} is damaged: {exc}") from exc
    if header is None or end is None or end.get("rows") != sum(counts.values()):
        raise BackupError(f"{path.name} is incomplete (the backup did not finish)")
    return {"header": header, "tables": counts, "rows": end["rows"]}


# ---------------------------------------------------------------- restore

def restore_backup(name: str) -> dict[str, Any]:
    """Replace the rows of every table in the backup with the backup's, in one transaction.
    Takes a pre_restore backup first."""
    path = fetch_backup(name)
    info = inspect_backup(path)
    safety = create_backup("pre_restore")   # raises if it can't: never restore without a way back
    if not _lock.acquire(blocking=False):
        raise BackupError("another backup or restore is running")
    try:
        skipped_columns = _restore(path)
    except BackupError:
        raise
    except Exception as exc:
        raise BackupError(f"restore failed, nothing was changed: {exc}") from exc
    finally:
        _lock.release()

    from utils.db_models import Base
    untouched = sorted((set(Base.metadata.tables) - set(info["tables"])) | KEEP_ON_RESTORE)
    logger.warning("Database restored from %s: %d rows (undo: %s)", name, info["rows"], safety["file"])
    return {"ok": True, "restored": name, "rows": info["rows"], "pre_restore_backup": safety["file"],
            "skipped_columns": skipped_columns, "tables_not_in_backup": untouched,
            "restart_recommended": True}


def _restore(path: Path) -> dict[str, list[str]]:
    tables = {t.name: t for t in _tables()}
    skipped: dict[str, list[str]] = {}
    mysql = get_backend() == "mysql"
    with get_engine().connect() as conn:
        if mysql:   # rows go back table by table; a child may come before its parent's rows exist
            conn.execute(text("SET FOREIGN_KEY_CHECKS = 0"))
            conn.commit()
        try:
            with conn.begin():
                _refill(conn, path, tables, skipped)
        finally:
            if mysql:   # a session setting: never hand the pooled connection back without it
                conn.execute(text("SET FOREIGN_KEY_CHECKS = 1"))
                conn.commit()
    return skipped


def _refill(conn, path: Path, tables: dict, skipped: dict[str, list[str]]) -> None:
    """Empty and refill each table the backup has (the caller's transaction)."""
    table, keep, batch = None, [], []
    for obj in _read(path):
        if "table" in obj:
            if table is not None and batch:
                conn.execute(insert(table), batch)
            batch = []
            table = tables.get(obj["table"])
            if table is None or table.name in KEEP_ON_RESTORE:
                if table is None:
                    skipped[obj["table"]] = ["(table no longer exists)"]
                table = None
                continue
            names = obj["columns"]
            keep = [(i, n) for i, n in enumerate(names) if n in table.c]
            gone = [n for n in names if n not in table.c]
            if gone:
                skipped[table.name] = gone
            conn.execute(delete(table))
        elif "r" in obj and table is not None:
            row = obj["r"]
            batch.append({n: _decode(row[i]) for i, n in keep})
            if len(batch) >= CHUNK:
                conn.execute(insert(table), batch)
                batch = []
    if table is not None and batch:
        conn.execute(insert(table), batch)


# ---------------------------------------------------------------- restore as a background job

# A restore takes minutes on production's data (about 4 for a million rows): longer than a
# request may run behind Cloudflare (100 s). The Ops page starts it here and polls restore_status().
_job: dict[str, Any] = {"state": "idle"}
_job_lock = threading.Lock()


def restore_status() -> dict[str, Any]:
    with _job_lock:
        job = dict(_job)
    if job.get("state") == "running":
        job["elapsed_seconds"] = int(time.time() - job["started_at"])
    return job


def start_restore(name: str, on_done=None) -> dict[str, Any]:
    """Start restore_backup(name) in a background thread; on_done(job) runs when it finishes.
    Raises BackupError when the name is invalid or a backup or restore is already running."""
    if not valid_name(name):
        raise BackupError("invalid backup name")
    with _job_lock:
        if _job.get("state") == "running" or _lock.locked():
            raise BackupError("another backup or restore is running")
        _job.clear()
        _job.update({"state": "running", "file": name, "started_at": time.time()})

    def run():
        try:
            result = restore_backup(name)
            update = {"state": "done", "result": result}
        except Exception as exc:
            logger.error("Restore of %s failed: %s", name, exc)
            update = {"state": "failed", "error": str(exc)[:1000]}
        with _job_lock:
            _job.update(update, finished_at=time.time())
            job = dict(_job)
        if on_done is not None:
            try:
                on_done(job)
            except Exception as exc:
                logger.warning("Restore finished, but its follow-up failed: %s", exc)

    threading.Thread(target=run, name="db-restore", daemon=True).start()
    return restore_status()


# ---------------------------------------------------------------- command line

def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="python -m utils.db_backup", description="ChoBot database backups")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("backup", help="back up the database now")
    sub.add_parser("list", help="list backups in R2 and on this machine")
    rest = sub.add_parser("restore", help="replace the database's rows with a backup's")
    rest.add_argument("file")
    rest.add_argument("--yes", action="store_true", help="skip the confirmation question")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        if args.cmd == "backup":
            print(json.dumps(create_backup("manual"), indent=2))
        elif args.cmd == "list":
            listing = list_backups(limit=200)
            for e in listing["entries"]:
                where = "+".join(w for w, on in (("r2", e.get("remote")), ("local", e.get("local"))) if on)
                print(f"{e['file']}  {e['size_bytes'] / 1024:8.0f} KB  {where}")
            if listing["remote_error"]:
                print("R2 error:", listing["remote_error"])
        else:
            if not args.yes:
                answer = input(f"Replace the rows of every table in {_database_name()} with {args.file}? "
                               f"Type the database name to continue: ")
                if answer.strip() != _database_name():
                    print("Cancelled.")
                    return 1
            print(json.dumps(restore_backup(args.file), indent=2))
    except BackupError as exc:
        print(f"Error: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
