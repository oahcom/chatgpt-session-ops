import os
from pathlib import Path
from unittest import mock

from tools import verify_deploy


def _spec(path):
    return {
        "path": str(path),
        "schema_version": 1,
        "required_columns": {},
    }


def test_database_symlink_stops_before_is_file_or_sqlite_open(tmp_path):
    target = tmp_path / "external.sqlite3"
    target.write_bytes(b"external database bytes")
    database = tmp_path / "state.sqlite3"
    database.symlink_to(target)
    issues = []

    with mock.patch.object(Path, "is_file", side_effect=AssertionError("is_file followed a DB symlink")), mock.patch(
        "tools.verify_deploy.sqlite3.connect",
        side_effect=AssertionError("SQLite must not open a DB symlink"),
    ):
        result = verify_deploy.verify_database(_spec(database), issues)

    assert result["schema_contract_ok"] is False
    assert any(issue["code"] == "DB_ARTIFACT_TYPE" and issue["path"] == str(database) for issue in issues)
    assert target.read_bytes() == b"external database bytes"


def test_each_sidecar_symlink_stops_before_is_file_or_sqlite_open(tmp_path):
    database = tmp_path / "state.sqlite3"
    database.write_bytes(b"not opened")
    for suffix in ("-wal", "-shm", "-journal"):
        target = tmp_path / ("external" + suffix)
        target.write_bytes(b"external sidecar bytes")
        sidecar = Path(str(database) + suffix)
        sidecar.symlink_to(target)
        issues = []
        with mock.patch.object(Path, "is_file", side_effect=AssertionError("is_file must not run")), mock.patch(
            "tools.verify_deploy.sqlite3.connect",
            side_effect=AssertionError("SQLite must not open a DB with an invalid sidecar"),
        ):
            result = verify_deploy.verify_database(_spec(database), issues)
        assert result["schema_contract_ok"] is False
        assert any(
            issue["code"] == "DB_ARTIFACT_TYPE" and issue["path"] == str(sidecar)
            for issue in issues
        )
        assert target.read_bytes() == b"external sidecar bytes"
        sidecar.unlink()


def test_normal_database_and_regular_sidecars_reach_read_only_sqlite_validation(tmp_path):
    import sqlite3

    database = tmp_path / "state.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE sample (id INTEGER)")
    os.chmod(database, 0o600)
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(str(database) + suffix)
        sidecar.write_bytes(b"")
        os.chmod(sidecar, 0o600)
    issues = []
    result = verify_deploy.verify_database(
        {**_spec(database), "required_columns": {"sample": ["id"]}},
        issues,
    )
    assert result["schema_contract_ok"] is True
    assert not any(issue["code"] == "DB_ARTIFACT_TYPE" for issue in issues)


def test_sidecar_lstat_oserror_records_error_without_short_circuiting_schema(tmp_path):
    import sqlite3

    os.chmod(tmp_path, 0o700)
    db = tmp_path / "state.sqlite3"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE sample (id INTEGER)")
    os.chmod(db, 0o600)
    wal, orig = Path(str(db) + "-wal"), Path.lstat
    issues = []
    with mock.patch.object(Path, "lstat", lambda s: (_ for _ in ()).throw(PermissionError("wal denied")) if s == wal else orig(s)):
        res = verify_deploy.verify_database({**_spec(db), "required_columns": {"sample": ["id"]}}, issues)
    assert res["schema_contract_ok"] is True
    assert any(i["code"] == "DB_ARTIFACT_ERROR" and i["path"] == str(wal) for i in issues)
    assert not any(i["code"] == "DB_ARTIFACT_TYPE" for i in issues)


def test_sqlite_query_error_closes_connection_and_reports_schema_error(tmp_path):
    import sqlite3

    os.chmod(tmp_path, 0o700)
    db = tmp_path / "state.sqlite3"
    db.write_bytes(b"not a valid sqlite database file")
    os.chmod(db, 0o600)
    real_connect, closed = sqlite3.connect, []

    class _Proxy:
        def __init__(self, inner): self._inner = inner
        def execute(self, *a, **kw): return self._inner.execute(*a, **kw)
        def close(self):
            closed.append(True)
            return self._inner.close()

    issues = []
    with mock.patch("tools.verify_deploy.sqlite3.connect", side_effect=lambda *a, **kw: _Proxy(real_connect(*a, **kw))):
        res = verify_deploy.verify_database({**_spec(db), "required_columns": {"sample": ["id"]}}, issues)
    assert res["schema_contract_ok"] is False
    assert any(i["code"] == "DB_SCHEMA_ERROR" and i["path"] == str(db) for i in issues)
    assert len(closed) == 1
