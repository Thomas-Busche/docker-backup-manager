""""Komplett herunterladen": passed straight through to the browser, and
nothing left behind on this system - not after a cancel, not after a restart,
not after the download, and no data fetched from a storage target."""
import datetime
import json
import os
import shutil
import socket
import tarfile
import threading
import time
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tests.test_incremental_chain import _make_backup


def _fake_full(name, image_size=5000):
    from app.config import BACKUPS_DIR
    d = BACKUPS_DIR / name / "20260101T000000Z"
    (d / "volumes").mkdir(parents=True)
    (d / "container.json").write_text(json.dumps({"Name": "/" + name, "Mounts": []}))
    (d / "image.tar").write_bytes(os.urandom(image_size))
    (d / "volumes" / "data.tar.gz").write_bytes(os.urandom(3000))
    (d / "meta.json").write_text(json.dumps({"container_name": name, "volumes": ["data"],
                                             "created_at": "2026-01-01T00:00:00Z"}))
    return d


def _temp_leftovers():
    from app.config import BACKUPS_DIR
    from app import export_import
    tmp = BACKUPS_DIR / ".tmp"
    found = [p.name for p in tmp.iterdir() if p.name.startswith(export_import._TEMP_PREFIXES)] if tmp.exists() else []
    return found + [p.name for p in export_import.exports_dir().iterdir()]


def _record(db, path: Path, name: str):
    from app.models import BackupRecord
    r = BackupRecord(backup_type="container", name=name, path=str(path), status="ok", backup_level="full",
                     created_at=datetime.datetime(2026, 1, 1))
    db.add(r)
    db.commit()
    db.refresh(r)
    return r.id


def _login(tc, user):
    from app.reset_password import reset_password
    reset_password(user, "supersecret1")
    tc.post("/api/auth/login", json={"username": user, "password": "supersecret1"})


def _wait_job(tc, job_id, timeout=20):
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = next((j for j in tc.get("/api/jobs").json()["jobs"] if j["id"] == job_id), None)
        if job and job["status"] in ("success", "failed", "cancelled"):
            return job
        time.sleep(0.05)
    raise AssertionError("job did not finish")


# ---------- data from a storage target is only kept while the export runs ----------

def test_chain_members_fetched_from_target_do_not_stay(tmp_path):
    from app import export_import
    from app.config import BACKUPS_DIR
    from app.database import SessionLocal, init_db
    init_db()
    remote = tmp_path / "remote"
    full = _make_backup(remote, "20990101T000000Z", {"./a": (b"A0", 1), "./b": (b"B0", 1)})
    inc = _make_backup(remote, "20990102T000000Z", {"./a": (b"A1", 2), "./b": (b"B0", 1)}, parent=full)
    local_inc = BACKUPS_DIR / "app" / inc.name
    shutil.copytree(inc, local_inc)  # only the incremental is here, its full is on the "NAS"
    fetched = []

    def fetch(key, dest):
        fetched.append(key)
        shutil.copytree(remote / key, dest)

    out = tmp_path / "e.tar"
    try:
        export_import.build_export([{"record_path": str(local_inc), "fetch_missing": fetch}], out)
        assert fetched == ["app/20990101T000000Z"]
        assert not (BACKUPS_DIR / "app" / full.name).exists()
        assert _temp_leftovers() == []
        with tarfile.open(out) as tar:
            names = tar.getnames()
            assert names[-1] == "dbm-export.json"
            manifest = json.loads(tar.extractfile("dbm-export.json").read())
            assert manifest["files"][f"app/{inc.name}/image.tar"] == len(b"IMAGE-sha256:img1")
            data = tar.extractfile(f"app/{inc.name}/volumes/app_data.tar.gz").read()
        import gzip
        import io
        with tarfile.open(fileobj=io.BytesIO(gzip.decompress(data))) as vt:
            files = {ti.name: vt.extractfile(ti).read() for ti in vt if ti.isreg()}
        assert files == {"./a": b"A1", "./b": b"B0"}
        shutil.rmtree(local_inc)
        with SessionLocal() as db:
            created = export_import.import_export(out, db)
            assert created[0].backup_level == "full"
    finally:
        shutil.rmtree(BACKUPS_DIR / "app", ignore_errors=True)


def test_backup_missing_locally_is_downloaded_only_temporarily(tmp_path, monkeypatch):
    from app import export_import, storage_sync
    from app.config import BACKUPS_DIR
    init_name = f"nas-{uuid.uuid4().hex[:6]}"
    src = _fake_full(init_name)
    remote = tmp_path / "nas"
    shutil.move(str(src.parent), str(remote / init_name))
    calls = []

    def download_full(target_type, config_json, key, dest):
        calls.append((key, dest))
        shutil.copytree(remote / key, dest)

    monkeypatch.setattr(storage_sync, "download_full_backup_from_target", download_full)
    out = tmp_path / "e.tar"
    export_import.build_export([{"record_path": str(src), "stream_target": ("smb", "{}", 1)}], out)
    assert calls and ".tmp" in calls[0][1].parts  # into the export work folder, not the backup folder
    assert not src.exists() and not src.parent.exists()
    assert _temp_leftovers() == []
    with tarfile.open(out) as tar:
        assert tar.extractfile(f"{init_name}/20260101T000000Z/image.tar").read() == \
            (remote / init_name / "20260101T000000Z" / "image.tar").read_bytes()


# ---------- cancel and broken downloads ----------

def test_cancelled_file_export_leaves_nothing(tmp_path):
    from app import export_import
    name = f"cxl-{uuid.uuid4().hex[:6]}"
    src = _fake_full(name, image_size=3_000_000)
    out = export_import.exports_dir() / "job-x.tar"
    calls = {"n": 0}

    def should_cancel():
        calls["n"] += 1
        return calls["n"] > 3  # stops in the middle of image.tar

    with pytest.raises(export_import.ExportCancelled):
        export_import.build_export([{"record_path": str(src)}], out, should_cancel=should_cancel)
    assert not out.exists()
    assert _temp_leftovers() == []
    shutil.rmtree(src.parent)


def test_truncated_or_damaged_export_is_rejected(tmp_path):
    from app import export_import
    from app.database import SessionLocal, init_db
    init_db()
    name = f"trunc-{uuid.uuid4().hex[:6]}"
    src = _fake_full(name, image_size=200_000)
    out = tmp_path / "full.tar"
    export_import.build_export([{"record_path": str(src)}], out)
    shutil.rmtree(src.parent)
    data = out.read_bytes()

    cut = tmp_path / "cut.tar"
    cut.write_bytes(data[: len(data) // 2])  # download broke off: no manifest at the end
    with pytest.raises(Exception, match="nicht vollständig|unvollständig|Keine Exportdatei"):
        export_import.read_manifest(cut)

    # manifest says image.tar has 200000 bytes, the file has fewer
    bad = tmp_path / "bad.tar"
    with tarfile.open(out) as tin, tarfile.open(bad, "w") as tout:
        for m in tin.getmembers():
            f = tin.extractfile(m)
            payload = f.read() if f else b""
            if m.name.endswith("image.tar"):
                payload = payload[:1000]
                m.size = len(payload)
            import io
            tout.addfile(m, io.BytesIO(payload))
    with SessionLocal() as db, pytest.raises(RuntimeError, match="unvollständig oder beschädigt"):
        export_import.import_export(bad, db)


# ---------- the API: direct download and "prepare as a file" ----------

def test_direct_download_streams_a_valid_export_and_stores_nothing(tmp_path):
    from app import export_import
    from app.database import SessionLocal, init_db
    from app.main import app
    init_db()
    name = f"direct-{uuid.uuid4().hex[:6]}"
    src = _fake_full(name, image_size=3_000_000)
    with SessionLocal() as db:
        rid = _record(db, src, name)
    with TestClient(app) as tc:
        _login(tc, "direct-user")
        res = tc.post(f"/api/backups/{rid}/export?direct=1").json()
        assert _temp_leftovers() == []  # nothing happens before the browser asks
        r = tc.get(res["download_url"])
        assert r.status_code == 200 and "dbm-export.tar" in r.headers["content-disposition"]
        job = _wait_job(tc, res["job_id"])
        assert job["status"] == "success"
        # one-shot: the link does not work a second time
        assert tc.get(res["download_url"]).status_code == 404
    out = tmp_path / "dl.tar"
    out.write_bytes(r.content)
    assert export_import.read_manifest(out)["members"][0]["key"] == f"{name}/20260101T000000Z"
    with tarfile.open(out) as tar:
        assert tar.extractfile(f"{name}/20260101T000000Z/image.tar").read() == (src / "image.tar").read_bytes()
    assert _temp_leftovers() == []
    shutil.rmtree(src.parent)


def test_prepared_file_is_removed_after_download_and_cancel_works(tmp_path):
    from app.database import SessionLocal, init_db
    from app.main import app
    from app import export_import
    init_db()
    name = f"file-{uuid.uuid4().hex[:6]}"
    src = _fake_full(name)
    with SessionLocal() as db:
        rid = _record(db, src, name)
    with TestClient(app) as tc:
        _login(tc, "file-export-user")
        job_id = tc.post(f"/api/backups/{rid}/export").json()["job_id"]
        job = _wait_job(tc, job_id)
        assert job["status"] == "success" and job["download_url"]
        assert (export_import.exports_dir() / f"{job_id}.tar").exists()
        r = tc.get(job["download_url"])
        assert r.status_code == 200 and len(r.content) > 8000
        assert not (export_import.exports_dir() / f"{job_id}.tar").exists()
        assert not (export_import.exports_dir() / f"{job_id}.name").exists()
    shutil.rmtree(src.parent)


def test_cancel_button_stops_a_file_export(monkeypatch):
    import app.routers.backups as backups_router
    from app import export_import, job_tracker
    name = f"btn-{uuid.uuid4().hex[:6]}"
    src = _fake_full(name)
    job = job_tracker.create_job("export", "Export x", total_steps=1)
    job_tracker.request_cancel(job.id)
    backups_router._run_export_job(job.id, [{"record_path": str(src)}], None, "x", "x.tar")
    assert job_tracker.get_job(job.id).status == "cancelled"
    assert _temp_leftovers() == []
    shutil.rmtree(src.parent)


def test_direct_download_cleans_up_when_the_browser_goes_away(tmp_path):
    """Real HTTP server: the client reads a little and hangs up. The export
    must stop and remove its temp files instead of waiting forever."""
    import httpx
    import uvicorn
    from app import job_tracker
    from app.database import SessionLocal, init_db
    from app.main import app
    init_db()
    name = f"gone-{uuid.uuid4().hex[:6]}"
    src = _fake_full(name, image_size=40_000_000)  # much more than the in-memory buffer
    with SessionLocal() as db:
        rid = _record(db, src, name)
    from app.reset_password import reset_password
    reset_password("gone-user", "supersecret1")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    try:
        while not server.started:
            time.sleep(0.05)
        base = f"http://127.0.0.1:{port}"
        with httpx.Client(base_url=base, timeout=30) as c:
            c.post("/api/auth/login", json={"username": "gone-user", "password": "supersecret1"})
            res = c.post(f"/api/backups/{rid}/export?direct=1").json()
            with c.stream("GET", res["download_url"]) as r:
                assert r.status_code == 200
                next(r.iter_bytes())
            # connection closed after the first chunk
        deadline = time.time() + 20
        while time.time() < deadline:
            j = job_tracker.get_job(res["job_id"])
            if j.status != "running" and _temp_leftovers() == []:
                break
            time.sleep(0.1)
        assert job_tracker.get_job(res["job_id"]).status == "cancelled"
        assert _temp_leftovers() == []
    finally:
        server.should_exit = True
        t.join(10)
        shutil.rmtree(src.parent)


# ---------- restart and 24 h ----------

def test_startup_removes_leftovers_of_interrupted_exports():
    from app import export_import
    from app.config import BACKUPS_DIR
    tmp = BACKUPS_DIR / ".tmp"
    tmp.mkdir(exist_ok=True)
    (tmp / "dbm-export-abc").mkdir()
    (tmp / "dbm-export-abc" / "image.tar").write_bytes(b"x" * 1000)
    (tmp / "dbm-chain-xyz").write_bytes(b"x")
    keep = tmp / "something-else"
    keep.mkdir(exist_ok=True)
    (export_import.exports_dir() / "j1.partial").write_bytes(b"x")
    (export_import.exports_dir() / "j2.tar").write_bytes(b"x")
    (export_import.exports_dir() / "j2.name").write_text("x")
    found = export_import.find_startup_leftovers()
    assert export_import.remove_paths(found) == 5
    assert _temp_leftovers() == [] and keep.exists()
    keep.rmdir()


def test_old_export_files_expire_without_a_new_export():
    from app import export_import, scheduler
    d = export_import.exports_dir()
    old = time.time() - export_import.EXPORT_TTL_SECONDS - 60
    for n in ("a.tar", "a.name", "b.partial"):
        (d / n).write_bytes(b"x")
        os.utime(d / n, (old, old))
    (d / "fresh.tar").write_bytes(b"x")
    scheduler._cleanup_old_exports()
    assert sorted(p.name for p in d.iterdir()) == ["fresh.tar"]
    (d / "fresh.tar").unlink()
