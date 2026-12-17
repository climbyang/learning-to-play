import sqlite3
import zipfile
from datetime import datetime, timezone

import pytest

from ltp.backup import create_backup
from ltp.store import Store

NOW = datetime(2026, 11, 18, 3, 30, tzinfo=timezone.utc)


@pytest.fixture
def data(tmp_path):
    store = Store(tmp_path / "ltp.db")
    store.set_kv("colour", "blue")  # stays in the WAL while the store is open
    extra = tmp_path / "bank_extra"
    (extra / "maths").mkdir(parents=True)
    (extra / "maths" / "a.json").write_text('{"q": "é"}', encoding="utf-8")
    return tmp_path, store


def test_backup_holds_live_database_and_generated_questions(data, tmp_path):
    root, _store = data
    path = create_backup(root / "ltp.db", root / "bank_extra", root / "backups", NOW)
    assert path.name == "ltp_20261118T033000Z.zip"
    out = tmp_path / "restored"
    with zipfile.ZipFile(path) as z:
        z.extractall(out)
    con = sqlite3.connect(out / "ltp.db")
    try:
        assert con.execute("SELECT value FROM kv WHERE key='colour'").fetchone() == ("blue",)
    finally:
        con.close()
    assert (out / "bank_extra/maths/a.json").read_text(encoding="utf-8") == '{"q": "é"}'
    assert [p.name for p in (root / "backups").iterdir()] == [path.name]  # no leftovers


def test_backup_works_without_generated_questions(data):
    root, _store = data
    path = create_backup(root / "ltp.db", root / "missing", root / "backups", NOW)
    with zipfile.ZipFile(path) as z:
        assert z.namelist() == ["ltp.db"]


def test_backup_prunes_only_its_own_oldest_files(data):
    root, _store = data
    dest = root / "backups"
    dest.mkdir()
    for name in ("ltp_20261101T000000Z.zip", "ltp_20261102T000000Z.zip", "ltp_manual.zip", "other.db"):
        (dest / name).write_bytes(b"x")
    create_backup(root / "ltp.db", root / "bank_extra", dest, NOW, keep=2)
    assert sorted(p.name for p in dest.iterdir()) == [
        "ltp_20261102T000000Z.zip", "ltp_20261118T033000Z.zip", "ltp_manual.zip", "other.db"]


def test_missing_database_is_an_error_and_prunes_nothing(tmp_path):
    dest = tmp_path / "backups"
    dest.mkdir()
    (dest / "ltp_20261101T000000Z.zip").write_bytes(b"x")
    with pytest.raises(FileNotFoundError):
        create_backup(tmp_path / "none.db", tmp_path / "bank_extra", dest, NOW, keep=1)
    assert [p.name for p in dest.iterdir()] == ["ltp_20261101T000000Z.zip"]
    assert not (tmp_path / "none.db").exists()


def test_backup_retries_when_a_question_file_moves_meanwhile(data, monkeypatch):
    root, _store = data
    old, new = root / "bank_extra/maths/a.json", root / "bank_extra/maths/b.json"
    real_write = zipfile.ZipFile.write

    def write(self, filename, *args, **kw):
        if filename == old and old.exists():
            old.rename(new)  # the daemon publishes the batch right now
        return real_write(self, filename, *args, **kw)

    monkeypatch.setattr(zipfile.ZipFile, "write", write)
    path = create_backup(root / "ltp.db", root / "bank_extra", root / "backups", NOW)
    with zipfile.ZipFile(path) as z:
        assert z.namelist() == ["ltp.db", "bank_extra/maths/b.json"]
