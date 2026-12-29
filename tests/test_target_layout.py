"""Tidy folder layout on storage targets ("Ablage aufräumen", app/target_layout.py):
key translation, the folder move (incl. cancel, error, resume and taking it
back), that every storage operation and restic find the data afterwards, and
the settings API."""
import json
import os
import shutil
import subprocess
import threading
import time
import uuid

import pytest

from app import job_tracker, restic_engine, storage_sync, target_layout as tl

HAS_RESTIC = shutil.which("restic") is not None


@pytest.fixture(autouse=True, scope="module")
def _db():
    from app.database import init_db
    init_db()


# ---------------------------------------------------------------- key mapping

@pytest.mark.parametrize("key, tidy", [
    ("nextcloud/20260101T030000Z", "Container/nextcloud/20260101T030000Z"),
    ("nextcloud/20260101T030000Z/volumes/v.tar.gz", "Container/nextcloud/20260101T030000Z/volumes/v.tar.gz"),
    ("nextcloud", "Container/nextcloud"),
    ("_landscapes/Immich/20260101T030000Z", "Gruppen/Immich/20260101T030000Z"),
    ("_landscapes", "Gruppen"),
    ("", ""),
    ("a\\b", "Container/a/b"),
])
def test_tidy_key(key, tidy):
    assert tl.tidy_key(key) == tidy


@pytest.mark.parametrize("parts, legacy", [
    (("Container", "nextcloud", "20260101T030000Z"), ("nextcloud", "20260101T030000Z")),
    (("Gruppen", "Immich", "20260101T030000Z", "x.json"), ("_landscapes", "Immich", "20260101T030000Z", "x.json")),
    (("nextcloud", "20260101T030000Z"), ("nextcloud", "20260101T030000Z")),
    (("_landscapes", "Immich", "20260101T030000Z"), ("_landscapes", "Immich", "20260101T030000Z")),
    # an old-layout container that is itself called "Container"
    (("Container", "20260101T030000Z", "meta.json"), ("Container", "20260101T030000Z", "meta.json")),
])
def test_from_target_parts(parts, legacy):
    assert tl.from_target_parts(parts) == legacy


def test_to_target_follows_config_layout(tmp_path):
    legacy = {"path": str(tmp_path / "a")}
    tidy = {"path": str(tmp_path / "b"), "layout": 2}
    assert tl.to_target(legacy, "app/20260101T030000Z") == "app/20260101T030000Z"
    assert tl.to_target(tidy, "app/20260101T030000Z") == "Container/app/20260101T030000Z"


def test_live_state_wins_over_a_stale_config_snapshot(tmp_path):
    """A background delete that read the target before the move must use the
    new layout afterwards."""
    cfg = {"path": str(tmp_path / "t")}
    snapshot = dict(cfg)
    tl.register(cfg)
    tl._set_live({**cfg, "layout": 2}, layout=2)
    assert tl.to_target(snapshot, "app/20260101T030000Z") == "Container/app/20260101T030000Z"


# ----------------------------------------------------------- helpers: a target

TS1, TS2 = "20261201T030000Z", "20261202T030000Z"


def _legacy_target(root):
    """An old-layout target: two containers (one with a restic repo stand-in),
    a group, a folder of the user's own and a loose file."""
    files = {
        f"nextcloud/{TS1}/meta.json": '{"n": 1}',
        f"nextcloud/{TS2}/meta.json": '{"n": 2}',
        "nextcloud/restic_repo/config": "repo",
        "nextcloud/restic_repo/data/00/pack": "x" * 100,
        f"db/{TS1}/meta.json": "{}",
        f"_landscapes/Nextcloud/{TS1}/meta.json": "{}",
        f"_landscapes/Nextcloud/{TS1}/nextcloud.json": "{}",
        "Fotos/urlaub.jpg": "jpg",
        "notiz.txt": "meine",
    }
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    return files


def _tree(root):
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())


def _tidy_names(files):
    out = []
    for rel in files:
        top = rel.split("/")[0]
        if top in ("Fotos", "notiz.txt"):
            out.append(rel)
        else:
            out.append(tl.tidy_key(rel))
    return sorted(out + [tl.README_NAME])


# ------------------------------------------------------------- the move itself

def test_move_and_back_local(tmp_path):
    root = tmp_path / "nas"
    files = _legacy_target(root)
    cfg = {"path": str(root)}
    before = _tree(root)

    assert tl.detect_layout("local_path", cfg) == tl.LAYOUT_LEGACY
    assert tl.move_folders("local_path", cfg, tl.LAYOUT_TIDY) is True
    assert _tree(root) == _tidy_names(files)
    assert (root / "Fotos" / "urlaub.jpg").read_text() == "jpg"  # the user's own folder stays
    assert "Container/" in (root / tl.README_NAME).read_text()
    assert tl.detect_layout("local_path", cfg) == tl.LAYOUT_TIDY

    # Running it again changes nothing
    assert tl.move_folders("local_path", cfg, tl.LAYOUT_TIDY) is True
    assert _tree(root) == _tidy_names(files)

    assert tl.move_folders("local_path", cfg, tl.LAYOUT_LEGACY) is True
    assert _tree(root) == before


def test_cancel_stops_between_steps(tmp_path):
    root = tmp_path / "nas"
    _legacy_target(root)
    calls = []

    def cancel():
        calls.append(1)
        return len(calls) > 1  # after the first folder

    assert tl.move_folders("local_path", {"path": str(root)}, tl.LAYOUT_TIDY, should_cancel=cancel) is False
    # half moved: the first folder (_landscapes) is in Gruppen/, the rest still at the top
    assert (root / "Gruppen").exists() and (root / "nextcloud").exists() and not (root / "Container").exists()
    # ... and the reverse move puts it back completely
    tl.move_folders("local_path", {"path": str(root)}, tl.LAYOUT_LEGACY)
    assert not (root / "Container").exists()
    assert (root / "nextcloud" / "restic_repo" / "config").exists()


def test_merge_when_both_exist_and_conflict_stops(tmp_path):
    root = tmp_path / "nas"
    (root / "_landscapes" / "G" / TS1).mkdir(parents=True)
    (root / "_landscapes" / "G" / TS1 / "meta.json").write_text("{}")
    (root / "Gruppen" / "G" / TS2).mkdir(parents=True)
    (root / "Gruppen" / "G" / TS2 / "meta.json").write_text("{}")
    tl.move_folders("local_path", {"path": str(root)}, tl.LAYOUT_TIDY)
    assert sorted(p.name for p in (root / "Gruppen" / "G").iterdir()) == [TS1, TS2]
    assert not (root / "_landscapes").exists()

    (root / "_landscapes" / "G" / TS2).mkdir(parents=True)
    (root / "_landscapes" / "G" / TS2 / "meta.json").write_text('{"other": 1}')
    with pytest.raises(tl.ConflictError):
        tl.move_folders("local_path", {"path": str(root)}, tl.LAYOUT_TIDY)
    # nothing was overwritten
    assert (root / "Gruppen" / "G" / TS2 / "meta.json").read_text() == "{}"
    assert (root / "_landscapes" / "G" / TS2 / "meta.json").read_text() == '{"other": 1}'


# -------------------------------------------------- job, DB state, resume

def _db_target(cfg, ttype="local_path"):
    from app.database import SessionLocal
    from app.models import StorageTarget
    db = SessionLocal()
    try:
        t = StorageTarget(name=f"t-{uuid.uuid4().hex[:6]}", type=ttype, config_json=json.dumps(cfg), enabled=True)
        db.add(t)
        db.commit()
        db.refresh(t)
        return t.id, t.name
    finally:
        db.close()


def _db_config(tid):
    from app.database import SessionLocal
    from app.models import StorageTarget
    db = SessionLocal()
    try:
        return json.loads(db.query(StorageTarget).filter(StorageTarget.id == tid).first().config_json)
    finally:
        db.close()


def _wait_job(job_id, timeout=30):
    deadline = time.time() + timeout
    while time.time() < deadline:
        j = job_tracker.get_job(job_id)
        if j.status not in ("running", "cancelling"):
            return j
        time.sleep(0.05)
    raise AssertionError("job did not finish")


@pytest.fixture
def no_other_jobs(monkeypatch):
    monkeypatch.setattr(tl, "_active_jobs", lambda: [])


def test_job_moves_and_stores_layout(tmp_path, no_other_jobs):
    root = tmp_path / "nas"
    files = _legacy_target(root)
    cfg = {"path": str(root)}
    tl.register(cfg)
    tid, name = _db_target(cfg)
    job = _wait_job(tl.start_move(tid, "local_path", cfg, name, tl.LAYOUT_TIDY))
    assert job.status == "success", job.error
    stored = _db_config(tid)
    assert stored["layout"] == 2 and "layout_migration" not in stored
    assert tl.layout_of(cfg) == 2 and tl.busy_message(cfg) is None
    assert _tree(root) == _tidy_names(files)


def test_start_refused_while_a_job_runs(tmp_path):
    cfg = {"path": str(tmp_path / "nas")}
    tl.register(cfg)
    tid, name = _db_target(cfg)
    other = job_tracker.create_job("backup", "läuft")
    try:
        with pytest.raises(tl.TargetBusy):
            tl.start_move(tid, "local_path", cfg, name, tl.LAYOUT_TIDY)
        assert tl.busy_message(cfg) is None  # the block was taken back
        assert "layout_migration" not in _db_config(tid)
    finally:
        job_tracker.finish_job(other.id, ok=True)


def test_start_refused_while_a_remote_delete_runs(tmp_path, no_other_jobs):
    cfg = {"path": str(tmp_path / "nas")}
    tl.register(cfg)
    tid, name = _db_target(cfg)
    with tl.activity():
        with pytest.raises(tl.TargetBusy):
            tl.start_move(tid, "local_path", cfg, name, tl.LAYOUT_TIDY)


def test_cancel_puts_everything_back(tmp_path, no_other_jobs, monkeypatch):
    root = tmp_path / "nas"
    _legacy_target(root)
    before = _tree(root)
    cfg = {"path": str(root)}
    tl.register(cfg)
    tid, name = _db_target(cfg)

    real_move = tl._LocalMover.move
    gate = threading.Event()

    def slow_move(self, src, dst):
        real_move(self, src, dst)
        gate.wait(5)

    monkeypatch.setattr(tl._LocalMover, "move", slow_move)
    job_id = tl.start_move(tid, "local_path", cfg, name, tl.LAYOUT_TIDY)
    time.sleep(0.2)
    job_tracker.request_cancel(job_id)
    gate.set()
    job = _wait_job(job_id)
    assert job.status == "cancelled"
    assert _tree(root) == before
    assert _db_config(tid)["layout"] == 1
    assert tl.busy_message(cfg) is None


def test_error_blocks_target_then_resume_finishes(tmp_path, no_other_jobs, monkeypatch):
    root = tmp_path / "nas"
    files = _legacy_target(root)
    cfg = {"path": str(root)}
    tl.register(cfg)
    tid, name = _db_target(cfg)

    real_move = tl._LocalMover.move
    calls = []

    def failing_move(self, src, dst):
        calls.append(src)
        if len(calls) == 2:
            raise OSError("NAS weg")
        real_move(self, src, dst)

    monkeypatch.setattr(tl._LocalMover, "move", failing_move)
    job = _wait_job(tl.start_move(tid, "local_path", cfg, name, tl.LAYOUT_TIDY))
    assert job.status == "failed" and "NAS weg" in job.error
    stored = _db_config(tid)
    assert stored["layout_migration"]["state"] == "error"
    # Nothing may write into the half-moved target
    with pytest.raises(tl.TargetBusy):
        tl.to_target(cfg, "nextcloud/" + TS1)
    with pytest.raises(tl.TargetBusy):
        restic_engine.repo_url_and_env("local_path", cfg, "nextcloud")

    monkeypatch.setattr(tl._LocalMover, "move", real_move)
    job = _wait_job(tl.start_move(tid, "local_path", stored, name, tl.LAYOUT_TIDY))
    assert job.status == "success", job.error
    assert _tree(root) == _tidy_names(files)
    assert tl.to_target(cfg, "nextcloud/" + TS1) == f"Container/nextcloud/{TS1}"


def test_restart_resumes_a_running_move(tmp_path, monkeypatch):
    """The app stopped mid-move: the DB still says "running" and one folder
    is already in Container/. Startup finishes it."""
    root = tmp_path / "nas"
    files = _legacy_target(root)
    (root / "Container").mkdir()
    shutil.move(str(root / "db"), str(root / "Container" / "db"))
    cfg = {"path": str(root), "layout_migration": {"to": 2, "state": "running"}}
    tid, _ = _db_target(cfg)
    monkeypatch.setattr(tl, "_active_jobs", lambda: [job_tracker.create_job("backup", "egal")])  # ignored on resume

    tl.load_and_resume()
    deadline = time.time() + 30
    while _db_config(tid).get("layout") != 2 and time.time() < deadline:
        time.sleep(0.05)
    assert _db_config(tid)["layout"] == 2
    assert _tree(root) == _tidy_names(files)


def test_waiting_backup_continues_after_the_move(tmp_path):
    cfg = {"path": str(tmp_path / "nas")}
    tl.register(cfg)
    tl._set_live(cfg, busy=True)
    done = []
    t = threading.Thread(target=lambda: done.append(tl.to_target(cfg, "app/" + TS1)))
    t.start()
    time.sleep(0.3)
    assert not done  # waits
    tl._set_live(cfg, busy=False, layout=2)
    t.join(5)
    assert done == ["Container/app/" + TS1]


# --------------------------------- storage operations on a tidy target

def _local_backup(name, ts, files):
    from app.config import BACKUPS_DIR
    d = BACKUPS_DIR / name / ts
    for rel, data in files.items():
        p = d / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    return d


def test_storage_operations_use_the_tidy_layout(tmp_path):
    root = tmp_path / "nas"
    cfg = {"path": str(root), "layout": 2}
    cfg_json = json.dumps(cfg)
    name = f"app{uuid.uuid4().hex[:6]}"
    backup = _local_backup(name, TS1, {"meta.json": b"{}", "container.json": b"{}"})

    storage_sync.sync_to_target(backup, "local_path", cfg_json)
    assert (root / "Container" / name / TS1 / "meta.json").exists()
    storage_sync.stream_upload_to_target("local_path", cfg_json, f"{name}/{TS1}/volumes/v.tar", iter([b"abc"]))
    assert (root / "Container" / name / TS1 / "volumes" / "v.tar").read_bytes() == b"abc"
    out = tmp_path / "dl" / "v.tar"
    storage_sync.download_from_target("local_path", cfg_json, f"{name}/{TS1}/volumes/v.tar", out)
    assert out.read_bytes() == b"abc"

    found = storage_sync.list_backups_on_target("local_path", cfg_json)
    assert [(f["relative_key"], f["backup_type"]) for f in found] == [(f"{name}/{TS1}", "container")]

    full = tmp_path / "full"
    storage_sync.download_full_backup_from_target("local_path", cfg_json, f"{name}/{TS1}", full)
    assert (full / "meta.json").exists()

    storage_sync.delete_from_target("local_path", cfg_json, f"{name}/{TS1}")
    storage_sync.try_rmdir_on_target("local_path", cfg_json, name)
    assert not (root / "Container" / name).exists()


def test_catalog_import_finds_both_layouts(tmp_path):
    root = tmp_path / "nas"
    for rel in (f"old/{TS1}/meta.json", f"Container/new/{TS1}/meta.json",
                f"Gruppen/G/{TS1}/meta.json", f"_landscapes/H/{TS1}/meta.json"):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("{}")
    found = storage_sync.list_backups_on_target("local_path", json.dumps({"path": str(root)}))
    assert sorted(f["relative_key"] for f in found) == sorted([
        f"old/{TS1}", f"new/{TS1}", f"_landscapes/G/{TS1}", f"_landscapes/H/{TS1}"])


def test_restic_repo_location():
    legacy = {"path": "/nas"}
    tidy = {"path": "/nas", "layout": 2}
    assert restic_engine.repo_url_and_env("local_path", legacy, "app")[0] == "/nas/app/restic_repo"
    assert restic_engine.repo_url_and_env("local_path", tidy, "app")[0] == "/nas/Container/app/restic_repo"
    smb = {"server": "nas", "share": "backup", "base_path": "dbm", "username": "u", "password": "p", "layout": 2}
    url, _env, conf = restic_engine.repo_url_and_env("smb", smb, "app")
    try:
        assert url == "rclone:dbm_smb:backup/dbm/Container/app/restic_repo"
    finally:
        os.unlink(conf)


@pytest.mark.skipif(not HAS_RESTIC, reason="restic not installed")
def test_restic_repo_survives_the_move_and_forget_uses_the_new_place(tmp_path, monkeypatch):
    """Real restic: back up into an old-layout target, move the folders,
    read the snapshot from the new place, and delete it with the URL that the
    backup stored (which still points to the old place)."""
    root = tmp_path / "nas"
    cfg = {"path": str(root)}
    tl.register(cfg)
    password = "pw-layout-test"
    monkeypatch.setattr(restic_engine, "get_password", lambda: password)

    old_url, env, _ = restic_engine.repo_url_and_env("local_path", cfg, "app")
    restic_engine.init_repo_if_needed(old_url, env, password)
    data = os.urandom(300_000)
    sid, _n = restic_engine.backup_volume_from_stream(iter([data]), old_url, env, password, "app/vol")
    (root / "app" / TS1).mkdir()

    tl.move_folders("local_path", cfg, tl.LAYOUT_TIDY)
    tl._set_live(cfg, layout=2)
    new_url, env, _ = restic_engine.repo_url_and_env("local_path", cfg, "app")
    assert new_url == str(root / "Container" / "app" / "restic_repo")
    out = tmp_path / "out.tar"
    restic_engine.dump_snapshot_to_file(new_url, env, password, sid, out)
    assert out.read_bytes() == data

    # meta.json of the backup still has the old URL
    bdir = tmp_path / "local" / "app" / TS1
    bdir.mkdir(parents=True)
    (bdir / "meta.json").write_text(json.dumps({
        "backup_engine": "restic", "restic_repo_url": old_url, "container_name": "app",
        "restic_snapshot_ids": {"vol": sid}}))
    restic_engine.maybe_forget_restic(bdir, ("local_path", json.dumps(cfg), 1))
    # the last snapshot is gone, so the repo folder was removed at its new place
    assert not (root / "Container" / "app" / "restic_repo").exists()


@pytest.mark.skipif(not HAS_RESTIC, reason="restic not installed")
def test_backups_pass_the_pack_size_to_restic(tmp_path, monkeypatch):
    """12 MiB of random data: one pack with restic's default of 16 MiB,
    at least three with a pack size of 4 MiB."""
    monkeypatch.setattr(restic_engine, "PACK_SIZE_MIB", 4)
    repo = str(tmp_path / "repo")
    restic_engine.init_repo_if_needed(repo, {}, "pw")
    restic_engine.backup_volume_from_stream(iter([os.urandom(12 * 1024 * 1024)]), repo, {}, "pw", "t")
    packs = [p for p in (tmp_path / "repo" / "data").rglob("*") if p.is_file()]
    assert len(packs) >= 3


def test_default_pack_size_is_64_mib():
    assert restic_engine.PACK_SIZE_MIB == 64


# ----------------------------------------------------------- SMB and rclone

class _FakeSmb:
    """smbclient stand-in on a local folder (\\\\server\\share\\... -> root/...)."""

    def __init__(self, root):
        self.root = root
        fake = self

        class _P:
            @staticmethod
            def exists(p):
                return fake._l(p).exists()

            @staticmethod
            def isdir(p):
                return fake._l(p).is_dir()
        self.path = _P

    def _l(self, p):
        parts = p.lstrip("\\").split("\\")[2:]  # drop server and share
        return self.root.joinpath(*parts)

    def register_session(self, *a, **k):
        pass

    def scandir(self, p):
        return list(os.scandir(self._l(p)))

    def makedirs(self, p, exist_ok=False):
        self._l(p).mkdir(parents=True, exist_ok=exist_ok)

    def rename(self, a, b):
        if self._l(b).exists():
            raise FileExistsError(b)
        os.rename(self._l(a), self._l(b))

    def rmdir(self, p):
        self._l(p).rmdir()

    def remove(self, p):
        self._l(p).unlink()

    def open_file(self, p, mode="r", **kw):
        return open(self._l(p), mode, encoding=kw.get("encoding"))


def test_smb_move_uses_renames(tmp_path, monkeypatch):
    import sys
    root = tmp_path / "share"
    files = _legacy_target(root)
    fake = _FakeSmb(root)
    monkeypatch.setitem(sys.modules, "smbclient", fake)
    cfg = {"server": "nas", "share": "backup", "username": "u", "password": "p"}
    assert tl.move_folders("smb", cfg, tl.LAYOUT_TIDY)
    assert _tree(root) == _tidy_names(files)


@pytest.mark.skipif(not shutil.which("rclone"), reason="rclone not installed")
def test_rclone_move_and_resume(tmp_path, monkeypatch):
    root = tmp_path / "remote"
    files = _legacy_target(root)
    conf = tmp_path / "rclone.conf"
    conf.write_text("[loc]\ntype = local\n")
    monkeypatch.setattr(storage_sync, "RCLONE_CONFIG_PATH", str(conf))
    monkeypatch.chdir(tmp_path)  # the remote path is relative ("loc:remote")
    cfg = {"remote": "loc", "remote_path": "remote"}
    # a cut-off move left half a folder at the destination
    (root / "Container" / "nextcloud" / TS1).mkdir(parents=True)
    shutil.move(str(root / "nextcloud" / TS1 / "meta.json"), str(root / "Container" / "nextcloud" / TS1 / "meta.json"))
    assert tl.move_folders("rclone", cfg, tl.LAYOUT_TIDY)
    assert _tree(root) == _tidy_names(files)
    assert tl.move_folders("rclone", cfg, tl.LAYOUT_LEGACY)
    assert sorted(_tree(root)) == sorted(files)


# --------------------------------------------------------------- settings API

def _client(user):
    from fastapi.testclient import TestClient
    from app.main import app
    from app.reset_password import reset_password
    reset_password(user, "supersecret1")
    client = TestClient(app)
    client.__enter__()
    client.post("/api/auth/login", json={"username": user, "password": "supersecret1"})
    return client


def test_api_new_target_layout_and_move(tmp_path, no_other_jobs):
    client = _client("layout-api-user")
    try:
        empty = tmp_path / "empty"
        r = client.post("/api/settings/storage-targets",
                        json={"name": "leer", "type": "local_path", "config": {"path": str(empty), "layout": 1},
                              "enabled": True})
        assert r.status_code == 200
        new_id = r.json()["id"]
        assert _db_config(new_id)["layout"] == 2

        old = tmp_path / "old"
        files = _legacy_target(old)
        r = client.post("/api/settings/storage-targets",
                        json={"name": "alt", "type": "local_path", "config": {"path": str(old)}, "enabled": True})
        old_id = r.json()["id"]
        assert _db_config(old_id)["layout"] == 1

        # Saving the form again (it has no layout field) keeps the layout
        client.put(f"/api/settings/storage-targets/{new_id}",
                   json={"name": "leer", "type": "local_path", "config": {"path": str(empty)}, "enabled": True})
        assert _db_config(new_id)["layout"] == 2

        info = {t["id"]: t["layout"] for t in client.get("/api/settings/storage-targets").json()["targets"]}
        assert info[old_id]["layout"] == 1 and info[old_id]["can_move"] is True

        r = client.post(f"/api/settings/storage-targets/{old_id}/layout", json={"to": 2})
        assert r.status_code == 200, r.text
        assert _wait_job(r.json()["job_id"]).status == "success"
        assert _tree(old) == _tidy_names(files)
        r = client.post(f"/api/settings/storage-targets/{old_id}/layout", json={"to": 2})
        assert r.status_code == 400  # already tidy
    finally:
        client.__exit__(None, None, None)


def test_api_catalog_import_fixes_a_wrong_layout_setting(tmp_path):
    client = _client("layout-api-user2")
    try:
        root = tmp_path / "nas"
        (root / "Container" / "app" / TS1).mkdir(parents=True)
        (root / "Container" / "app" / TS1 / "meta.json").write_text("{}")
        tid, _ = _db_target({"path": str(root)})  # e.g. an old config export: says old layout
        r = client.post(f"/api/settings/storage-targets/{tid}/import-catalog")
        assert r.status_code == 200 and r.json()["found"] == 1
        assert _db_config(tid)["layout"] == 2
    finally:
        client.__exit__(None, None, None)
