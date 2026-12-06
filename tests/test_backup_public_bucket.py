"""A backup holds members' emails and IPs: never upload it to the public maps bucket."""

from utils import db_backup
from utils.config import Config


def test_backup_never_goes_to_the_public_maps_bucket(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "BACKUP_DIR", str(tmp_path / "backups"), raising=False)
    monkeypatch.setattr(Config, "R2_BUCKET_NAME", "chopaeng", raising=False)
    monkeypatch.setattr(Config, "R2_BACKUP_BUCKET", "Chopaeng", raising=False)
    uploads = []
    monkeypatch.setattr("utils.r2.get_r2_client", lambda: uploads.append("client") or None)

    made = db_backup.create_backup("manual")

    assert made["ok"] and not made["uploaded"]
    assert "public maps bucket" in made["upload_error"]
    assert uploads == []                      # no R2 client was even created
    assert (db_backup.backup_dir() / made["file"]).exists()


def test_private_bucket_is_used(monkeypatch):
    monkeypatch.setattr(Config, "R2_BUCKET_NAME", "chopaeng", raising=False)
    monkeypatch.setattr(Config, "R2_BACKUP_BUCKET", "chobot-backups", raising=False)
    assert db_backup._bucket() == "chobot-backups"
