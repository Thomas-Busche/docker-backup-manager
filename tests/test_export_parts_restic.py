"""Large volumes in "Komplett herunterladen": they go into the export in
parts while they are still being read (restic dump, chain, storage target),
so the download moves from the start, cancel works within seconds - also
while a slow restic is still unpacking - and at most one part sits on disk.

The restic tests use the real restic binary (skipped without it) behind a
wrapper that slows `restic dump` down like a slow NAS."""
import gzip
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import threading
import time
import uuid
from pathlib import Path

import pytest

HAS_RESTIC = shutil.which("restic") is not None


def _leftovers():
    from app.config import BACKUPS_DIR
    from app import export_import
    tmp = BACKUPS_DIR / ".tmp"
    found = [p.name for p in tmp.iterdir() if p.name.startswith(export_import._TEMP_PREFIXES)] if tmp.exists() else []
    return found + [p.name for p in export_import.exports_dir().iterdir()]


def _fake_full(name, image: bytes):
    from app.config import BACKUPS_DIR
    d = BACKUPS_DIR / name / "20260101T000000Z"
    (d / "volumes").mkdir(parents=True)
    (d / "container.json").write_text(json.dumps({"Name": "/" + name, "Mounts": []}))
    (d / "image.tar").write_bytes(image)
    (d / "volumes" / "data.tar.gz").write_bytes(os.urandom(3000))
    (d / "meta.json").write_text(json.dumps({"container_name": name, "volumes": ["data"],
                                             "created_at": "2026-01-01T00:00:00Z"}))
    return d


# ---------- splitting into parts and joining on import ----------

def _streamed(tmp_path, name, image: bytes) -> dict:
    """A backup whose data was streamed to a NAS (here: a local folder):
    only container.json/meta.json are local, image.tar is read from the
    target - as a stream, so it goes into the export in parts."""
    from app.config import BACKUPS_DIR
    d = BACKUPS_DIR / name / "20260101T000000Z"
    d.mkdir(parents=True)
    (d / "container.json").write_text("{}")
    (d / "meta.json").write_text(json.dumps({"container_name": name, "volumes": [], "streamed_target_id": 7}))
    nas = tmp_path / "nas"
    (nas / name / d.name).mkdir(parents=True)
    (nas / name / d.name / "image.tar").write_bytes(image)
    return {"record_path": str(d), "stream_target": ("local_path", json.dumps({"path": str(nas)}), 7)}


@pytest.mark.parametrize("encrypted", [False, True], ids=["plain", "encrypted"])
@pytest.mark.parametrize("size", [500, 1000, 2000, 3500], ids=["one-part", "exact-one", "exact-two", "four-parts"])
def test_large_files_are_split_and_joined_again(tmp_path, monkeypatch, size, encrypted):
    import base64
    from app import encryption, export_import
    from app.config import BACKUPS_DIR
    from app.database import SessionLocal, init_db
    if encrypted:
        monkeypatch.setenv("DBM_ENCRYPTION_KEY", base64.urlsafe_b64encode(os.urandom(32)).decode())
    monkeypatch.setattr(export_import, "PART_SIZE", 1000)
    init_db()
    name = f"parts-{uuid.uuid4().hex[:6]}"
    image = os.urandom(size)
    item = _streamed(tmp_path, name, image)
    out = tmp_path / "e.tar"
    manifest = export_import.build_export([item], out)
    key = f"{name}/20260101T000000Z"
    with tarfile.open(out) as tar:
        parts = [n for n in tar.getnames() if ".part" in n]
    expected_parts = {500: 0, 1000: 0, 2000: 2, 3500: 4}[size]
    assert len(parts) == expected_parts
    if expected_parts:
        assert manifest["split"] == {f"{key}/image.tar": expected_parts} and manifest["version"] == 2
        assert all(n.endswith(".enc") for n in parts) == encrypted
    else:
        assert "split" not in manifest and manifest["version"] == 1
    assert _leftovers() == []
    shutil.rmtree(BACKUPS_DIR / name)
    with SessionLocal() as db:
        export_import.import_export(out, db)
    dest = BACKUPS_DIR / key
    assert not [p for p in dest.rglob("*") if ".part" in p.name]
    if encrypted:
        assert not (dest / "image.tar").exists()
        plain = tmp_path / "img"
        encryption.decrypt_file(dest / "image.tar.enc", plain)
        assert plain.read_bytes() == image
    else:
        assert (dest / "image.tar").read_bytes() == image


def test_big_plaintext_file_is_encrypted_in_parts_not_as_a_full_copy(tmp_path, monkeypatch):
    import base64
    from app import export_import
    monkeypatch.setenv("DBM_ENCRYPTION_KEY", base64.urlsafe_b64encode(os.urandom(32)).decode())
    monkeypatch.setattr(export_import, "PART_SIZE", 1000)
    name = f"bigplain-{uuid.uuid4().hex[:6]}"
    src = _fake_full(name, os.urandom(2500))
    manifest = export_import.build_export([{"record_path": str(src)}], tmp_path / "e.tar")
    assert manifest["split"][f"{name}/20260101T000000Z/image.tar"] == 3
    shutil.rmtree(src.parent)


def test_older_app_versions_refuse_split_exports_clearly(tmp_path, monkeypatch):
    from app import export_import
    from app.config import BACKUPS_DIR
    monkeypatch.setattr(export_import, "PART_SIZE", 1000)
    name = f"old-{uuid.uuid4().hex[:6]}"
    out = tmp_path / "e.tar"
    export_import.build_export([_streamed(tmp_path, name, os.urandom(5000))], out)
    shutil.rmtree(BACKUPS_DIR / name)
    monkeypatch.setattr(export_import, "FORMAT_VERSION", 1)  # what v1.8.5 and older understand
    with pytest.raises(RuntimeError, match="Unbekanntes Exportformat"):
        export_import.read_manifest(out)


def test_a_part_missing_on_import_is_reported(tmp_path, monkeypatch):
    from app import export_import
    from app.config import BACKUPS_DIR
    from app.database import SessionLocal, init_db
    init_db()
    monkeypatch.setattr(export_import, "PART_SIZE", 1000)
    name = f"miss-{uuid.uuid4().hex[:6]}"
    out = tmp_path / "e.tar"
    export_import.build_export([_streamed(tmp_path, name, os.urandom(5000))], out)
    shutil.rmtree(BACKUPS_DIR / name)
    bad = tmp_path / "bad.tar"
    with tarfile.open(out) as tin, tarfile.open(bad, "w") as tout:
        for m in tin.getmembers():
            if m.name.endswith(".part00002"):
                continue
            tout.addfile(m, tin.extractfile(m))
    with SessionLocal() as db, pytest.raises(RuntimeError, match="unvollständig"):
        export_import.import_export(bad, db)
    assert not (BACKUPS_DIR / name).exists()


def test_streamed_target_volume_is_read_as_a_stream(tmp_path, monkeypatch):
    """Plain stream to a NAS: the volume is read with open_from_target and
    goes into the export in parts - never downloaded as a whole file."""
    from app import export_import, storage_sync
    monkeypatch.setattr(export_import, "PART_SIZE", 1000)
    name = f"nas-{uuid.uuid4().hex[:6]}"
    from app.config import BACKUPS_DIR
    d = BACKUPS_DIR / name / "20260101T000000Z"
    d.mkdir(parents=True)
    (d / "container.json").write_text("{}")
    (d / "meta.json").write_text(json.dumps({"container_name": name, "volumes": ["data"], "streamed_target_id": 7}))
    nas = tmp_path / "nas"
    vol = os.urandom(4500)
    (nas / name / d.name / "volumes").mkdir(parents=True)
    (nas / name / d.name / "volumes" / "data.tar.gz").write_bytes(vol)
    (nas / name / d.name / "image.tar").write_bytes(b"img")
    monkeypatch.setattr(storage_sync, "download_from_target",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("no whole-file download")))
    out = tmp_path / "e.tar"
    manifest = export_import.build_export(
        [{"record_path": str(d), "stream_target": ("local_path", json.dumps({"path": str(nas)}), 7)}], out)
    assert manifest["split"] == {f"{name}/{d.name}/volumes/data.tar.gz": 5}
    shutil.rmtree(d.parent)


def test_chain_volume_goes_into_the_export_in_parts(tmp_path, monkeypatch):
    from app import export_import
    from app.config import BACKUPS_DIR
    from tests.test_incremental_chain import _make_backup
    monkeypatch.setattr(export_import, "PART_SIZE", 300)
    files = {f"./f{i}": (os.urandom(400), 1) for i in range(5)}
    full = _make_backup(BACKUPS_DIR, "20980101T000000Z", files)
    try:
        seen = []
        orig = export_import._TarSink.add

        def spy(self, arcname, path, *a, **k):
            seen.append((arcname, Path(path).stat().st_size))
            return orig(self, arcname, path, *a, **k)

        monkeypatch.setattr(export_import._TarSink, "add", spy)
        out = tmp_path / "e.tar"
        manifest = export_import.build_export([{"record_path": str(full)}], out)
        vol_parts = [s for a, s in seen if "app_data.tar.gz.part" in a]
        assert len(vol_parts) >= 2 and max(vol_parts) <= 300
        assert "app/20980101T000000Z/volumes/app_data.tar.gz" in manifest["split"]
    finally:
        shutil.rmtree(BACKUPS_DIR / "app", ignore_errors=True)


# ---------- restic on a slow target ----------

SLOW_RESTIC = r'''#!{python}
import os, subprocess, sys, time
args = sys.argv[1:]
real = {real!r}
if "dump" not in args:
    os.execv(real, [real] + args)
time.sleep(float(os.environ.get("SLOW_START", "0")))
rate = float(os.environ.get("SLOW_RATE", "4000000"))
p = subprocess.Popen([real] + args, stdout=subprocess.PIPE)
out = sys.stdout.buffer
open(os.environ["SLOW_PIDFILE"], "w").write(str(p.pid))
while True:
    b = p.stdout.read(256 * 1024)
    if not b:
        break
    out.write(b)
    out.flush()
    time.sleep(len(b) / rate)
sys.exit(p.wait())
'''


@pytest.fixture()
def restic_backup(tmp_path, monkeypatch):
    """A restic-streamed backup of one container: a volume of ~24 MB
    (incompressible) in a local restic repo, restic slowed down to ~4 MB/s."""
    if not HAS_RESTIC:
        pytest.skip("restic not installed")
    from app import restic_engine
    from app.config import BACKUPS_DIR
    name = f"rst-{uuid.uuid4().hex[:6]}"
    nas = tmp_path / "nas"
    cfg = {"path": str(nas)}
    repo, env, _ = restic_engine.repo_url_and_env("local_path", cfg, name)
    password = "pw-" + uuid.uuid4().hex
    full_env = {**os.environ, **env, "RESTIC_PASSWORD": password}
    subprocess.run(["restic", "-r", repo, "init"], env=full_env, check=True, capture_output=True)
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w") as tf:
        payload = os.urandom(24 * 1024 * 1024)
        ti = tarfile.TarInfo("./big")
        ti.size = len(payload)
        tf.addfile(ti, io.BytesIO(payload))
    raw = data.getvalue()
    out = subprocess.run(["restic", "-r", repo, "backup", "--stdin", "--stdin-filename", "data.tar", "--json"],
                         input=raw, env=full_env, check=True, capture_output=True)
    snap = [json.loads(l) for l in out.stdout.decode().splitlines() if '"snapshot_id"' in l][-1]["snapshot_id"]
    d = BACKUPS_DIR / name / "20260101T000000Z"
    d.mkdir(parents=True)
    (d / "container.json").write_text("{}")
    (d / "image.tar").write_bytes(b"img")
    (d / "meta.json").write_text(json.dumps({
        "container_name": name, "volumes": ["data"], "streamed_target_id": 9, "backup_engine": "restic",
        "restic_password": password, "restic_snapshot_ids": {"data": snap}}))
    wrapper = tmp_path / "slow-restic"
    wrapper.write_text(SLOW_RESTIC.format(python=sys.executable, real=shutil.which("restic")))
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setattr(restic_engine, "RESTIC_BIN", str(wrapper))
    monkeypatch.setenv("SLOW_PIDFILE", str(tmp_path / "restic.pid"))
    yield {"dir": d, "raw": raw, "target": ("local_path", json.dumps(cfg), 9), "pidfile": tmp_path / "restic.pid"}
    shutil.rmtree(d.parent, ignore_errors=True)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:  # zombie = finished
        return Path(f"/proc/{pid}/stat").read_text().split()[2] != "Z"
    except OSError:
        return False


class _Recorder:
    """write() target that notes when data arrived and how much temp disk
    the export used at that moment."""

    def __init__(self):
        self.buf = io.BytesIO()
        self.first_at = None
        self.max_tmp = 0

    def write(self, b):
        from app.config import BACKUPS_DIR
        if self.first_at is None and len(b):
            self.first_at = time.monotonic()
        used = sum(p.stat().st_size for p in (BACKUPS_DIR / ".tmp").rglob("*") if p.is_file())
        self.max_tmp = max(self.max_tmp, used)
        self.buf.write(b)
        return len(b)

    def flush(self):
        pass


def test_slow_restic_volume_moves_from_the_start_and_needs_little_disk(restic_backup, monkeypatch):
    from app import export_import
    monkeypatch.setattr(export_import, "PART_SIZE", 2 * 1024 * 1024)
    rec = _Recorder()
    t0 = time.monotonic()
    progress = []
    manifest = export_import.write_export([{"record_path": str(restic_backup["dir"]),
                                            "stream_target": restic_backup["target"]}], rec,
                                          on_bytes=progress.append)
    total = time.monotonic() - t0
    assert total > 4  # ~24 MB at ~4 MB/s
    assert rec.first_at - t0 < total / 3  # data flows long before restic is done
    assert rec.max_tmp <= 2 * 2 * 1024 * 1024 + 1024 * 1024  # never the whole volume
    assert sum(progress) >= len(restic_backup["raw"]) // 2
    key = f"{restic_backup['dir'].parent.name}/{restic_backup['dir'].name}"
    n = manifest["split"][f"{key}/volumes/data.tar.gz"]
    with tarfile.open(fileobj=io.BytesIO(rec.buf.getvalue())) as tar:
        gz = b"".join(tar.extractfile(f"{key}/volumes/data.tar.gz.part{i:05d}").read() for i in range(1, n + 1))
    assert gzip.decompress(gz) == restic_backup["raw"]
    assert _leftovers() == []


@pytest.mark.parametrize("slow_start", [0, 30], ids=["while-dumping", "restic-not-answering-yet"])
def test_cancel_stops_a_slow_restic_within_seconds(restic_backup, monkeypatch, slow_start):
    from app import export_import
    monkeypatch.setenv("SLOW_START", str(slow_start))
    flag = threading.Event()
    result = {}

    def run():
        try:
            export_import.build_export([{"record_path": str(restic_backup["dir"]),
                                         "stream_target": restic_backup["target"]}],
                                       export_import.exports_dir() / "c.tar", should_cancel=flag.is_set)
        except BaseException as exc:  # noqa: BLE001
            result["exc"] = exc

    t = threading.Thread(target=run)
    t.start()
    time.sleep(2.5)
    assert t.is_alive()
    flag.set()
    t0 = time.monotonic()
    t.join(15)
    assert not t.is_alive(), "export did not stop"
    assert time.monotonic() - t0 < 5
    assert isinstance(result.get("exc"), export_import.ExportCancelled)
    if restic_backup["pidfile"].exists():
        pid = int(restic_backup["pidfile"].read_text())
        deadline = time.time() + 5
        while _alive(pid) and time.time() < deadline:
            time.sleep(0.1)
        assert not _alive(pid), "restic still running"
    assert _leftovers() == []


def test_direct_download_of_slow_restic_backup_over_http(restic_backup, monkeypatch):
    """Like in the browser: the first bytes arrive within a few seconds, the
    job window shows the processed bytes, and "Abbrechen" ends the download
    and restic within seconds."""
    import datetime
    import socket

    import httpx
    import uvicorn

    from app import export_import, job_tracker
    from app.database import SessionLocal, init_db
    from app.main import app
    from app.models import BackupRecord, StorageTarget
    from app.reset_password import reset_password
    import app.routers.backups as backups_router
    monkeypatch.setattr(export_import, "PART_SIZE", 2 * 1024 * 1024)
    monkeypatch.setattr(backups_router.storage_sync, "resolve_stream_target", lambda db, tid: restic_backup["target"])
    init_db()
    d = restic_backup["dir"]
    with SessionLocal() as db:
        r = BackupRecord(backup_type="container", name=d.parent.name, path=str(d), status="ok", backup_level="full",
                         streamed_target_id=9, created_at=datetime.datetime(2026, 1, 1))
        db.add(r)
        db.commit()
        rid = r.id
    reset_password("slow-user", "supersecret1")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    try:
        while not server.started:
            time.sleep(0.05)
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=30) as c:
            c.post("/api/auth/login", json={"username": "slow-user", "password": "supersecret1"})
            res = c.post(f"/api/backups/{rid}/export?direct=1").json()
            t0 = time.monotonic()
            got = 0
            with pytest.raises(httpx.HTTPError):
                with c.stream("GET", res["download_url"]) as resp:
                    assert resp.status_code == 200
                    for chunk in resp.iter_bytes():
                        if not got:
                            first = time.monotonic() - t0
                        got += len(chunk)
                        if got > 3 * 1024 * 1024 and not job_tracker.get_job(res["job_id"]).cancel_requested:
                            job = c.get("/api/jobs").json()["jobs"]
                            assert next(j for j in job if j["id"] == res["job_id"])["bytes_done"] > 0
                            assert c.post(f"/api/jobs/{res['job_id']}/cancel").status_code == 200
                            cancelled_at = time.monotonic()
            # the download breaks off (not a "finished" truncated file) within seconds
            assert time.monotonic() - cancelled_at < 5
        assert first < 3
        deadline = time.time() + 10
        while job_tracker.get_job(res["job_id"]).status != "cancelled" and time.time() < deadline:
            time.sleep(0.1)
        assert job_tracker.get_job(res["job_id"]).status == "cancelled"
        while _leftovers() and time.time() < deadline:
            time.sleep(0.1)
        assert _leftovers() == []
    finally:
        server.should_exit = True
        t.join(10)
