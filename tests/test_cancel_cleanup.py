"""A cancelled backup leaves nothing behind: no folder in the backup
directory, no catalog entry, no snapshots or locks on the restic target, and
the job disappears from the job list shortly after the cancel."""
import json
import os
import subprocess
import time
import uuid
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from app import backup_engine, job_tracker, restic_engine
from app.backup_engine import BackupResult

needs_restic = pytest.mark.skipif(not restic_engine.is_available(), reason="restic not installed")


def _containers(monkeypatch, *names):
    cs = []
    for n in names:
        c = MagicMock(name=n)
        c.name = n
        cs.append(c)
    monkeypatch.setattr(backup_engine, "list_landscape_containers",
                        lambda project_filter=None, name_contains=None, exclude_names=None: cs)


def test_cancelled_group_backup_removes_finished_members_and_group_folder(tmp_path: Path, monkeypatch):
    _containers(monkeypatch, "app-a", "app-b")

    def fake_backup_container(name, dest_root, **kw):
        d = dest_root / name / "20260101T000000Z"
        if name == "app-a":
            (d / "volumes").mkdir(parents=True)
            (d / "meta.json").write_text("{}")
            (d / "volumes" / "data.tar.gz").write_bytes(b"x" * 100)
            return BackupResult(ok=True, name=name, path=d, size_bytes=100, containers=[name])
        return BackupResult(ok=False, name=name, path=d, error="Backup abgebrochen", cancelled=True)

    monkeypatch.setattr(backup_engine, "backup_container", fake_backup_container)
    logs = []
    result = backup_engine.backup_landscape(dest_root=tmp_path, label="Nextcloud", on_log=logs.append)

    assert result.cancelled is True and result.ok is False
    assert result.member_results == []  # nothing for the catalog
    # backup directory is completely clean again
    assert list(tmp_path.iterdir()) == []
    assert any("entfernt" in line.lower() for line in logs)


def test_cancel_before_first_member_leaves_no_group_folder(tmp_path: Path, monkeypatch):
    _containers(monkeypatch, "app-a")
    monkeypatch.setattr(backup_engine, "backup_container", lambda *a, **k: pytest.fail("must not start"))
    result = backup_engine.backup_landscape(dest_root=tmp_path, label="NPM", should_cancel=lambda: True)
    assert result.cancelled is True
    assert list(tmp_path.iterdir()) == []


def test_cancel_keeps_older_backups_of_the_same_group(tmp_path: Path, monkeypatch):
    old = tmp_path / "_landscapes" / "Nextcloud" / "20250101T000000Z"
    old.mkdir(parents=True)
    (old / "meta.json").write_text("{}")
    old_member = tmp_path / "app-a" / "20250101T000000Z"
    old_member.mkdir(parents=True)
    _containers(monkeypatch, "app-a")

    def fake_backup_container(name, dest_root, **kw):
        return BackupResult(ok=False, name=name, path=dest_root / name / "x", cancelled=True)

    monkeypatch.setattr(backup_engine, "backup_container", fake_backup_container)
    backup_engine.backup_landscape(dest_root=tmp_path, label="Nextcloud")
    assert old.exists() and old_member.exists()
    assert [p.name for p in old.parent.iterdir()] == ["20250101T000000Z"]


def test_cancelled_result_creates_no_catalog_entry():
    from app import backup_records
    from app.database import SessionLocal, init_db
    from app.models import BackupRecord

    init_db()
    name = f"cancel-{uuid.uuid4().hex[:6]}"
    result = BackupResult(ok=False, name=name, path=Path("/nowhere"), error="Backup abgebrochen",
                          cancelled=True)
    with SessionLocal() as db:
        assert backup_records.persist_result(db, result, "landscape", []) is None
        assert backup_records.persist_result(db, result, "container", []) is None
        assert db.query(BackupRecord).filter(BackupRecord.name == name).count() == 0


def test_cancelled_job_disappears_from_the_job_list(monkeypatch):
    job = job_tracker.create_job("backup", "Nextcloud")
    failed = job_tracker.create_job("backup", "Immich")
    job_tracker.request_cancel(job.id)
    job_tracker.cancel_job(job.id)
    job_tracker.finish_job(failed.id, ok=False, error="boom")
    ids = {j.id for j in job_tracker.list_jobs()}
    assert job.id in ids  # still there for the "abgebrochen" toast

    later = time.time() + job_tracker.CANCELLED_JOB_TTL + 1
    monkeypatch.setattr(job_tracker.time, "time", lambda: later)
    ids = {j.id for j in job_tracker.list_jobs()}
    assert job.id not in ids
    assert failed.id in ids  # errors stay visible for the usual 10 minutes


def _chunks(n=4, size=64 * 1024):
    for _ in range(n):
        yield os.urandom(size)


@needs_restic
def test_discard_result_forgets_the_snapshots_and_drops_an_empty_repo(tmp_path, monkeypatch):
    nas = tmp_path / "nas"
    cfg = {"path": str(nas)}
    target = ("local_path", json.dumps(cfg), 1)
    monkeypatch.setattr(restic_engine, "get_password", lambda: "pw")
    repo, env, _ = restic_engine.repo_url_and_env("local_path", cfg, "app-a")
    restic_engine.init_repo_if_needed(repo, env, "pw")
    sid = restic_engine.backup_volume_from_stream(_chunks(), repo, env, "pw", "app-a/vol")
    sid = sid[0] if isinstance(sid, tuple) else sid
    assert restic_engine.snapshot_count(repo, env, "pw") == 1

    d = tmp_path / "backups" / "app-a" / "20260101T000000Z"
    d.mkdir(parents=True)
    r = BackupResult(ok=True, name="app-a", path=d, streamed_target_id=1,
                     restic_repo_url=repo, restic_snapshot_ids={"vol": sid})
    backup_engine.discard_result(r, target)

    assert not d.exists() and not d.parent.exists()
    assert not Path(repo).exists()  # first run of this container -> repo folder gone


@needs_restic
def test_discard_result_keeps_older_snapshots(tmp_path, monkeypatch):
    nas = tmp_path / "nas"
    cfg = {"path": str(nas)}
    target = ("local_path", json.dumps(cfg), 1)
    monkeypatch.setattr(restic_engine, "get_password", lambda: "pw")
    repo, env, _ = restic_engine.repo_url_and_env("local_path", cfg, "app-a")
    restic_engine.init_repo_if_needed(repo, env, "pw")
    restic_engine.backup_volume_from_stream(_chunks(), repo, env, "pw", "app-a/vol")
    sid = restic_engine.backup_volume_from_stream(_chunks(), repo, env, "pw", "app-a/vol")
    sid = sid[0] if isinstance(sid, tuple) else sid

    d = tmp_path / "backups" / "app-a" / "20260102T000000Z"
    d.mkdir(parents=True)
    r = BackupResult(ok=True, name="app-a", path=d, streamed_target_id=1,
                     restic_repo_url=repo, restic_snapshot_ids={"vol": sid})
    backup_engine.discard_result(r, target)
    assert restic_engine.snapshot_count(repo, env, "pw") == 1


@needs_restic
def test_unlock_stale_removes_the_lock_of_a_killed_restic(tmp_path):
    repo = str(tmp_path / "repo")
    restic_engine.init_repo_if_needed(repo, {}, "pw")
    p = subprocess.Popen(["restic", "-r", repo, "backup", "--stdin"], stdin=subprocess.PIPE,
                         env={**os.environ, "RESTIC_PASSWORD": "pw"},
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    locks = Path(repo) / "locks"
    for _ in range(100):
        if any(locks.iterdir()):
            break
        time.sleep(0.1)
    assert any(locks.iterdir())
    p.kill()  # what a cancel does
    p.wait()
    restic_engine.unlock_stale(repo, {}, "pw")
    assert not any(locks.iterdir())


# --- Cancel during a restic bind-mount backup (hung at "wird abgebrochen") ---

def test_restic_cancel_is_a_real_cancel_not_a_skippable_error():
    assert restic_engine.BackupCancelled is backup_engine.BackupCancelled
    assert not issubclass(backup_engine.BackupCancelled, RuntimeError)


@needs_restic
def test_restic_cancel_raises_cancel_and_stops_the_data_source(tmp_path):
    repo = str(tmp_path / "repo")
    restic_engine.init_repo_if_needed(repo, {}, "pw")
    closed = []
    sent = []

    def source():
        try:
            while True:
                sent.append(1)
                yield os.urandom(64 * 1024)
        finally:
            closed.append(True)

    with pytest.raises(backup_engine.BackupCancelled):
        restic_engine.backup_volume_from_stream(source(), repo, {}, "pw", "c/bind_volume1",
                                                should_cancel=lambda: len(sent) > 3)
    assert closed == [True]  # helper container is stopped right away, not on GC


def test_volume_stream_is_closed_before_the_helper_container_is_removed(monkeypatch):
    order = []

    class Stream:
        def __iter__(self):
            for _ in range(100):
                yield b"x" * (512 * 1024)

        def close(self):
            order.append("stream.close")

    client = MagicMock()
    client.api.attach.return_value = Stream()
    container = MagicMock()
    container.remove.side_effect = lambda **kw: order.append("container.remove")
    client.containers.create.return_value = container
    monkeypatch.setattr(backup_engine, "get_client", lambda: client)
    monkeypatch.setattr(backup_engine, "_ensure_helper_image", lambda c: None)

    gen = backup_engine.iter_volume_tar_chunks("/volume1", compress=False)
    next(gen)
    gen.close()  # what a cancel in restic does
    assert order == ["stream.close", "container.remove"]


# --- Leftovers after the app was restarted in the middle of a backup ---

def _run_folder(root, *parts, finished=False, meta=None):
    d = root.joinpath(*parts)
    d.mkdir(parents=True)
    if meta is not None:
        (d / "meta.json").write_text(json.dumps(meta))
    if not finished:
        backup_engine._mark_in_progress(d)
    return d


def test_restart_cleanup_removes_an_interrupted_group_run_with_its_finished_members(tmp_path):
    old_member = _run_folder(tmp_path, "nc-db", "20250101T000000Z", finished=True, meta={})
    done_member = _run_folder(tmp_path, "nc-db", "20261229T090000Z", finished=True, meta={})
    running_member = _run_folder(tmp_path, "nc-app", "20261229T091000Z")
    group = _run_folder(tmp_path, "_landscapes", "Nextcloud", "20261229T090000Z")
    (group / "nc-db.json").write_text(json.dumps({"container_name": "nc-db", "backup_path": str(done_member)}))

    dirs = backup_engine.find_interrupted_runs(tmp_path)
    assert set(dirs) == {running_member, group}
    removed = backup_engine.cleanup_interrupted_runs(tmp_path, dirs, known_paths={str(old_member)})

    assert set(removed) == {str(done_member), str(running_member), str(group)}
    assert old_member.exists()
    assert not (tmp_path / "_landscapes").exists() and not (tmp_path / "nc-app").exists()


def test_restart_cleanup_never_touches_catalogued_or_finished_backups(tmp_path):
    finished = _run_folder(tmp_path, "npm", "20261229T080000Z", finished=True, meta={})
    odd = _run_folder(tmp_path, "npm", "20261229T081000Z")  # marker, but in the catalog
    dirs = backup_engine.find_interrupted_runs(tmp_path)
    assert dirs == [odd]
    assert backup_engine.cleanup_interrupted_runs(tmp_path, dirs, known_paths={str(odd)}) == []
    assert finished.exists() and odd.exists()


def test_finished_backup_has_no_in_progress_marker(tmp_path, monkeypatch):
    d = tmp_path / "app" / "x"
    d.mkdir(parents=True)
    backup_engine._mark_in_progress(d)
    backup_engine._clear_in_progress(d)
    assert backup_engine.find_interrupted_runs(tmp_path) == []
