"""
Folder layout of a storage target ("Ablage") and the one-off move from the
old to the tidy layout.

Old layout (layout 1, every target created before v1.9.0):

    <root>/<container>/restic_repo/          restic data of one container
    <root>/<container>/<timestamp>/          metadata (and non-restic data) of one version
    <root>/_landscapes/<group>/<timestamp>/  group backups

    -> one top-level folder per container, so the share fills with dozens of
       folders (Nextcloud AIO alone brings many).

Tidy layout (layout 2, new targets and targets that were moved):

    <root>/LIESMICH.txt
    <root>/Container/<container>/restic_repo/
    <root>/Container/<container>/<timestamp>/
    <root>/Gruppen/<group>/<timestamp>/

Inside the app every backup keeps its old "relative key" (<container>/<ts>,
_landscapes/<group>/<ts>, the same as the local folder below BACKUPS_DIR).
Only where a path on a target is built is the key translated (to_target),
and the catalog import translates found paths back (from_target_parts). So
the local layout, the DB and every meta.json stay as they are.

The move only renames folders on the target - no data is copied or
re-uploaded. It works per container folder (one rename each), every step can
be repeated, and the plan is recomputed from what is actually on the target.
So a cancel, an error or a restart in the middle can always be finished
(again "to 2") or taken back ("to 1"); while it is unfinished the target is
blocked, so no backup writes into a half-moved target.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Optional

logger = logging.getLogger("dbm.target_layout")

LAYOUT_LEGACY = 1
LAYOUT_TIDY = 2

CONTAINERS_DIR = "Container"
GROUPS_DIR = "Gruppen"
LEGACY_GROUPS_DIR = "_landscapes"
RESTIC_DIR = "restic_repo"
README_NAME = "LIESMICH.txt"

# Server-owned keys in a target's config_json: never taken from the client and
# not part of the target's identity (fingerprint).
STATE_KEYS = ("layout", "layout_migration")

_TS_RE = re.compile(r"^\d{8}T\d{6}Z$")

README_TEXT = """Docker Backup Manager - Sicherungsablage
========================================

Dieser Ordner wird vom Docker Backup Manager verwaltet. Bitte hier nichts von
Hand verschieben oder löschen - das geht in der App unter "Backups".

Container/<Name>/restic_repo/    Die gesicherten Daten des Containers als
                                 restic-Repository: verschlüsselt, dedupliziert,
                                 inkrementell. Jede Version ist darin vollständig.
Container/<Name>/<Zeitstempel>/  Beschreibung einer Version (meta.json,
                                 container.json, ...). Der Zeitstempel ist UTC.
Gruppen/<Name>/<Zeitstempel>/    Gruppen-Sicherungen: welche Container zu der
                                 Version gehören.

Wiederherstellen auf einem neuen Rechner: In der App dieses Speicherziel
anlegen und "Katalog importieren" wählen.

Ohne App (Notfall): restic -r Container/<Name>/restic_repo snapshots
Das Passwort ist DBM_ENCRYPTION_KEY bzw. DBM_RESTIC_PASSWORD aus der
Container-Konfiguration, sonst die Datei /data/.restic_password der App.
"""


class TargetBusy(RuntimeError):
    """The target's folders are being moved (or a move stopped half-way)."""


# ---------------------------------------------------------------------------
# Key translation
# ---------------------------------------------------------------------------

def _clean(key: str) -> str:
    return (key or "").replace("\\", "/").strip("/")


def tidy_key(key: str) -> str:
    """Old relative key -> path on a target with the tidy layout."""
    key = _clean(key)
    if not key or key == ".":
        return ""
    parts = key.split("/")
    if parts[0] == LEGACY_GROUPS_DIR:
        return "/".join([GROUPS_DIR, *parts[1:]])
    return "/".join([CONTAINERS_DIR, *parts])


def from_target_parts(parts: tuple | list) -> tuple:
    """Path parts as found on a target (either layout) -> old relative key
    parts. Layout-independent, so a catalog import finds backups in both.
    A container that is itself called "Container" in the old layout
    (Container/<timestamp>) stays recognized: in the tidy layout the second
    part is always a container name, never a timestamp."""
    parts = tuple(parts)
    if len(parts) >= 2 and parts[0] == GROUPS_DIR:
        return (LEGACY_GROUPS_DIR, *parts[1:])
    if len(parts) >= 2 and parts[0] == CONTAINERS_DIR and not _TS_RE.match(parts[1]):
        return parts[1:]
    return parts


def container_parts(config: dict, safe_name: str) -> list[str]:
    """Folder parts of a container's folder (where restic_repo lives)."""
    if layout_of(config) == LAYOUT_TIDY:
        return [CONTAINERS_DIR, safe_name]
    return [safe_name]


# ---------------------------------------------------------------------------
# Live state: which layout a target has right now, and whether it is busy.
# Keyed by a fingerprint of the target's config (without the state keys), so
# a config snapshot that a background task read before a move still resolves
# to the target's current layout.
# ---------------------------------------------------------------------------

_cond = threading.Condition()
_live: dict[str, dict] = {}
_activity = 0  # background target operations that are not jobs (remote deletes)


def fingerprint(config: dict) -> str:
    ident = {k: v for k, v in (config or {}).items() if k not in STATE_KEYS}
    return hashlib.sha256(json.dumps(ident, sort_keys=True, default=str).encode()).hexdigest()


def _state_from_config(config: dict) -> dict:
    mig = (config or {}).get("layout_migration") or {}
    return {
        "layout": int((config or {}).get("layout") or LAYOUT_LEGACY),
        "busy": bool(mig),
        "error": mig.get("error") if mig.get("state") == "error" else None,
    }


def register(config: dict) -> None:
    """Records a target's stored state (startup, after create/update)."""
    with _cond:
        _live[fingerprint(config)] = _state_from_config(config)
        _cond.notify_all()


def _set_live(config: dict, **changes) -> None:
    with _cond:
        st = _live.setdefault(fingerprint(config), _state_from_config(config))
        st.update(changes)
        _cond.notify_all()


def _state(config: dict) -> dict:
    with _cond:
        st = _live.get(fingerprint(config))
        return dict(st) if st else _state_from_config(config)


def layout_of(config: dict) -> int:
    return _state(config)["layout"]


def busy_message(config: dict) -> Optional[str]:
    st = _state(config)
    if st["error"]:
        return ("Die Umstellung der Ablage auf diesem Speicherziel wurde unterbrochen "
                f"({st['error']}). Bitte in den Einstellungen fortsetzen oder zurückstellen.")
    if st["busy"]:
        return "Die Ablage dieses Speicherziels wird gerade aufgeräumt - bitte kurz warten."
    return None


def raise_if_busy(config: dict) -> None:
    msg = busy_message(config)
    if msg:
        raise TargetBusy(msg)


def wait_ready(config: dict, should_cancel: Optional[Callable[[], bool]] = None,
               on_log: Optional[Callable[[str], None]] = None, timeout: float = 6 * 3600) -> None:
    """Blocks while the target's folders are being moved (a move of renames
    only takes seconds to minutes). Raises TargetBusy if the move stopped with
    an error, or on timeout; returns at once for an idle target."""
    deadline = time.monotonic() + timeout
    logged = False
    while True:
        st = _state(config)
        if st["error"]:
            raise TargetBusy(busy_message(config))
        if not st["busy"]:
            return
        if on_log and not logged:
            on_log("Warte: die Ablage des Speicherziels wird gerade aufgeräumt …")
            logged = True
        if should_cancel and should_cancel():
            from app.restic_engine import BackupCancelled
            raise BackupCancelled("Abgebrochen (Warten auf Aufräumen der Ablage)")
        if time.monotonic() > deadline:
            raise TargetBusy(busy_message(config))
        with _cond:
            _cond.wait(timeout=2)


def to_target(config: dict, key: str) -> str:
    """Old relative key -> the path to use on this target right now."""
    wait_ready(config)
    if layout_of(config) == LAYOUT_TIDY:
        return tidy_key(key)
    return _clean(key)


@contextmanager
def activity(config: Optional[dict] = None):
    """Marks a background operation on targets that is not a job (deleting
    remote copies). A move only starts when none runs; while a move runs, new
    ones wait here."""
    global _activity
    if config is not None:
        wait_ready(config)
    with _cond:
        _activity += 1
    try:
        yield
    finally:
        with _cond:
            _activity -= 1
            _cond.notify_all()


# ---------------------------------------------------------------------------
# Movers: the few file operations a move needs, per target type
# ---------------------------------------------------------------------------

class _LocalMover:
    def __init__(self, config: dict):
        self.root = Path(config["path"])

    def _p(self, rel: str) -> Path:
        return self.root / rel if rel else self.root

    def list_dirs(self, rel: str) -> list[str]:
        p = self._p(rel)
        if not p.is_dir():
            return []
        return sorted(e.name for e in p.iterdir() if e.is_dir())

    def list_entries(self, rel: str) -> list[str]:
        p = self._p(rel)
        return sorted(e.name for e in p.iterdir()) if p.is_dir() else []

    def exists(self, rel: str) -> bool:
        return self._p(rel).exists()

    def move(self, src: str, dst: str) -> None:
        self._p(dst).parent.mkdir(parents=True, exist_ok=True)
        os.rename(self._p(src), self._p(dst))

    def rmdir(self, rel: str) -> None:
        try:
            self._p(rel).rmdir()
        except OSError:
            pass

    def write_text(self, rel: str, text: str) -> None:
        self._p(rel).write_text(text, encoding="utf-8")

    def remove_file(self, rel: str) -> None:
        self._p(rel).unlink(missing_ok=True)


class _SmbMover:
    def __init__(self, config: dict):
        import smbclient
        from app import storage_sync
        self.smb = smbclient
        self.config = config
        self._root = lambda rel: storage_sync._smb_remote_root(config, rel)
        storage_sync._smb_register_session(config)

    def _entries(self, rel: str, dirs_only: bool) -> list[str]:
        path = self._root(rel)
        if not self.smb.path.isdir(path):
            return []
        return sorted(e.name for e in self.smb.scandir(path) if not dirs_only or e.is_dir())

    def list_dirs(self, rel: str) -> list[str]:
        return self._entries(rel, True)

    def list_entries(self, rel: str) -> list[str]:
        return self._entries(rel, False)

    def exists(self, rel: str) -> bool:
        return self.smb.path.exists(self._root(rel))

    def move(self, src: str, dst: str) -> None:
        parent = dst.rsplit("/", 1)[0] if "/" in dst else ""
        if parent:
            self.smb.makedirs(self._root(parent), exist_ok=True)
        # One SMB rename: atomic on the server, no data is transferred
        self.smb.rename(self._root(src), self._root(dst))

    def rmdir(self, rel: str) -> None:
        try:
            self.smb.rmdir(self._root(rel))
        except Exception:  # noqa: BLE001
            pass

    def write_text(self, rel: str, text: str) -> None:
        with self.smb.open_file(self._root(rel), mode="w", encoding="utf-8") as f:
            f.write(text)

    def remove_file(self, rel: str) -> None:
        try:
            self.smb.remove(self._root(rel))
        except Exception:  # noqa: BLE001
            pass


class _RcloneMover:
    """rclone remotes (own rclone.conf or configured in the UI). A folder
    move uses the remote's server-side move (DirMove) where it has one."""

    def __init__(self, rclone_config: dict, conf_path: str):
        from app import storage_sync
        self.config = rclone_config
        self.conf = conf_path
        self._path = lambda rel: storage_sync._rclone_path(rclone_config, rel)

    def _run(self, *args, timeout=3600, input_text=None):
        return subprocess.run(["rclone", *args, "--config", self.conf], capture_output=True, text=True,
                              timeout=timeout, input=input_text)

    def _lsf(self, rel: str, dirs_only: bool) -> list[str]:
        proc = self._run("lsf", *(["--dirs-only"] if dirs_only else []), self._path(rel), timeout=300)
        if proc.returncode != 0:
            if "not found" in (proc.stderr or "").lower():
                return []
            raise RuntimeError(f"rclone lsf fehlgeschlagen: {(proc.stderr or proc.stdout).strip()}")
        return sorted(line.rstrip("/") for line in proc.stdout.splitlines() if line.strip())

    def list_dirs(self, rel: str) -> list[str]:
        return self._lsf(rel, True)

    def list_entries(self, rel: str) -> list[str]:
        return self._lsf(rel, False)

    def exists(self, rel: str) -> bool:
        parent, _, name = rel.rpartition("/")
        return name in self._lsf(parent, False)

    def move(self, src: str, dst: str) -> None:
        # "move" merges into an existing destination, so a move that was cut
        # off (remotes without server-side folder move go file by file) is
        # simply finished by running it again.
        proc = self._run("move", self._path(src), self._path(dst), "--delete-empty-src-dirs",
                         timeout=24 * 3600)
        if proc.returncode != 0:
            raise RuntimeError(f"rclone move fehlgeschlagen: {(proc.stderr or proc.stdout).strip()}")
        self.rmdir(src)

    def rmdir(self, rel: str) -> None:
        self._run("rmdir", self._path(rel), timeout=60)

    def write_text(self, rel: str, text: str) -> None:
        proc = self._run("rcat", self._path(rel), input_text=text, timeout=120)
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or proc.stdout).strip())

    def remove_file(self, rel: str) -> None:
        self._run("deletefile", self._path(rel), timeout=60)


def movable_types() -> set[str]:
    from app import rclone_backends
    return {"local_path", "smb", "rclone", *rclone_backends.TARGET_TYPES}


@contextmanager
def _mover(target_type: str, config: dict):
    from app import rclone_backends
    if target_type == "local_path":
        yield _LocalMover(config)
    elif target_type == "smb":
        yield _SmbMover(config)
    elif target_type == "rclone":
        from app.storage_sync import RCLONE_CONFIG_PATH
        yield _RcloneMover(config, RCLONE_CONFIG_PATH)
    elif rclone_backends.is_managed(target_type):
        with rclone_backends.materialized(target_type, config) as (conf_path, rclone_config):
            yield _RcloneMover(rclone_config, conf_path)
    else:
        raise ValueError(f"Die Ablage kann für den Zieltyp '{target_type}' nicht umgestellt werden.")


# ---------------------------------------------------------------------------
# The move
# ---------------------------------------------------------------------------

class ConflictError(RuntimeError):
    pass


def plan_moves(mover, to_layout: int) -> list[tuple[str, str]]:
    """What has to be renamed, computed from what is on the target now (so a
    resumed or reversed move only does what is left)."""
    moves: list[tuple[str, str]] = []
    top = mover.list_dirs("")
    if to_layout == LAYOUT_TIDY:
        for name in top:
            if name in (CONTAINERS_DIR, GROUPS_DIR) or name.startswith("."):
                continue
            if name == LEGACY_GROUPS_DIR:
                moves.append((LEGACY_GROUPS_DIR, GROUPS_DIR))
                continue
            # Only folders this app made: a restic repo or version folders.
            # Anything else the user keeps on the share stays where it is.
            children = mover.list_dirs(name)
            if RESTIC_DIR in children or any(_TS_RE.match(c) for c in children):
                moves.append((name, f"{CONTAINERS_DIR}/{name}"))
    else:
        if CONTAINERS_DIR in top:
            moves += [(f"{CONTAINERS_DIR}/{n}", n) for n in mover.list_dirs(CONTAINERS_DIR)]
        if GROUPS_DIR in top:
            moves.append((GROUPS_DIR, LEGACY_GROUPS_DIR))
    return moves


def _apply_move(mover, src: str, dst: str) -> None:
    """Idempotent: nothing to do when src is already gone. When both exist
    (a cut-off rclone move, a group folder in both places) the contents are
    merged folder by folder; the same file name in both places stops the move
    instead of overwriting anything."""
    if not mover.exists(src):
        return
    if not mover.exists(dst):
        mover.move(src, dst)
        return
    if isinstance(mover, _RcloneMover):
        mover.move(src, dst)
        return
    _merge(mover, src, dst)


def _merge(mover, src: str, dst: str) -> None:
    src_dirs = set(mover.list_dirs(src))
    dst_dirs = set(mover.list_dirs(dst))
    for child in mover.list_entries(src):
        s, d = f"{src}/{child}", f"{dst}/{child}"
        if not mover.exists(d):
            mover.move(s, d)
        elif child in src_dirs and child in dst_dirs:
            _merge(mover, s, d)
        else:
            raise ConflictError(f"'{child}' liegt sowohl in '{src}' als auch in '{dst}'")
    mover.rmdir(src)


def move_folders(target_type: str, config: dict, to_layout: int,
                 should_cancel: Optional[Callable[[], bool]] = None,
                 on_progress: Optional[Callable[[int, int, str], None]] = None) -> bool:
    """Moves the target's folders into to_layout. Returns False when it was
    cancelled between two steps (the target is then half moved; the caller
    finishes or reverses it)."""
    with _mover(target_type, config) as mover:
        moves = plan_moves(mover, to_layout)
        for i, (src, dst) in enumerate(moves):
            if should_cancel and should_cancel():
                return False
            if on_progress:
                on_progress(i, len(moves), f"{src} → {dst}")
            _apply_move(mover, src, dst)
        if on_progress:
            on_progress(len(moves), len(moves), "fertig")
        try:
            if to_layout == LAYOUT_TIDY:
                mover.write_text(README_NAME, README_TEXT)
            else:
                mover.remove_file(README_NAME)
        except Exception as exc:  # noqa: BLE001 - only the readme
            logger.warning("%s konnte nicht geschrieben/entfernt werden: %s", README_NAME, exc)
    return True


TIDY_DEFAULT_TYPES_EXTRA = {"s3"}


def supports_tidy(target_type: str) -> bool:
    """Google Drive / OneDrive keep the old layout (no folder move and no
    catalog import for them)."""
    return target_type in movable_types() or target_type in TIDY_DEFAULT_TYPES_EXTRA


def _s3_top_level(config: dict) -> list[str]:
    from app import storage_sync
    s3 = storage_sync._s3_client(config)
    prefix = config.get("prefix", "").strip("/")
    list_prefix = prefix + "/" if prefix else ""
    names: list[str] = []
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=config["bucket"], Prefix=list_prefix,
                                                              Delimiter="/"):
        names += [cp["Prefix"][len(list_prefix):].strip("/") for cp in page.get("CommonPrefixes", [])]
    return names


def detect_layout(target_type: str, config: dict) -> Optional[int]:
    """Which layout the backups already on a target have: LAYOUT_LEGACY or
    LAYOUT_TIDY when only one is there, None when the target holds no
    backups yet, has both, or can't be looked at."""
    try:
        if target_type in movable_types():
            with _mover(target_type, config) as mover:
                top = mover.list_dirs("")
                has_tidy = CONTAINERS_DIR in top or GROUPS_DIR in top
                has_legacy = bool(plan_moves(mover, LAYOUT_TIDY))
        elif target_type == "s3":
            top = _s3_top_level(config)
            has_tidy = CONTAINERS_DIR in top or GROUPS_DIR in top
            has_legacy = any(n not in (CONTAINERS_DIR, GROUPS_DIR) and not n.startswith(".") for n in top)
        else:
            return None
    except Exception as exc:  # noqa: BLE001
        logger.info("Ablage des Ziels nicht erkannt: %s", exc)
        return None
    if has_tidy and not has_legacy:
        return LAYOUT_TIDY
    if has_legacy and not has_tidy:
        return LAYOUT_LEGACY
    return None


def initial_layout(target_type: str, config: dict) -> int:
    """Layout for a newly added target: tidy, unless it already holds
    backups in the old layout (e.g. a new install pointed at the old NAS)."""
    if not supports_tidy(target_type):
        return LAYOUT_LEGACY
    return detect_layout(target_type, config) or LAYOUT_TIDY


def write_readme(target_type: str, config: dict) -> None:
    """Best-effort: puts LIESMICH.txt on a target with the tidy layout."""
    if target_type not in movable_types():
        return
    try:
        with _mover(target_type, config) as mover:
            mover.write_text(README_NAME, README_TEXT)
    except Exception as exc:  # noqa: BLE001
        logger.info("%s nicht geschrieben: %s", README_NAME, exc)


# ---------------------------------------------------------------------------
# Orchestration: job, DB state, resume after a restart
# ---------------------------------------------------------------------------

def _save_config(target_id: int, update: Callable[[dict], None]) -> dict:
    from app.database import SessionLocal
    from app.models import StorageTarget
    db = SessionLocal()
    try:
        t = db.query(StorageTarget).filter(StorageTarget.id == target_id).first()
        if t is None:
            raise RuntimeError("Speicherziel nicht gefunden")
        cfg = json.loads(t.config_json or "{}")
        update(cfg)
        t.config_json = json.dumps(cfg)
        db.commit()
        return cfg
    finally:
        db.close()


def _active_jobs() -> list:
    from app import job_tracker
    return [j for j in job_tracker.list_jobs(active_only=True) if j.status in ("running", "cancelling")]


def start_move(target_id: int, target_type: str, config: dict, target_name: str, to_layout: int,
               resume: bool = False) -> str:
    """Starts moving a target's folders in a background job and returns the
    job id. Refuses while backups/restores/exports run or remote copies are
    being deleted (they hold paths of the old layout)."""
    from app import job_tracker
    if target_type not in movable_types():
        raise ValueError(f"Die Ablage kann für den Zieltyp '{target_type}' nicht umgestellt werden.")
    if to_layout not in (LAYOUT_LEGACY, LAYOUT_TIDY):
        raise ValueError("Unbekannte Ablage")
    st = _state(config)
    if st["busy"] and not st["error"] and not resume:
        raise TargetBusy("Die Ablage dieses Speicherziels wird bereits umgestellt.")
    if not st["busy"] and st["layout"] == to_layout:
        raise ValueError("Das Speicherziel hat diese Ablage bereits.")

    # Block the target first, then check: anything that starts after this
    # waits in wait_ready(); anything already running is seen below.
    with _cond:
        was = dict(_live.get(fingerprint(config)) or _state_from_config(config))
        _live[fingerprint(config)] = {**was, "busy": True, "error": None}
        busy_ops = _activity
    if not resume and (busy_ops or _active_jobs()):
        with _cond:
            _live[fingerprint(config)] = was
            _cond.notify_all()
        raise TargetBusy("Gerade läuft eine Sicherung, Wiederherstellung, ein Download oder ein Löschvorgang. "
                         "Bitte danach erneut versuchen.")

    _save_config(target_id, lambda c: c.__setitem__("layout_migration", {"to": to_layout, "state": "running"}))
    label = f"Ablage aufräumen: {target_name}" if to_layout == LAYOUT_TIDY else f"Ablage zurückstellen: {target_name}"
    job = job_tracker.create_job("maintenance", label, total_steps=1)
    threading.Thread(target=_run_move, args=(job.id, target_id, target_type, config, to_layout),
                     daemon=True, name=f"layout-move-{target_id}").start()
    return job.id


def _run_move(job_id: str, target_id: int, target_type: str, config: dict, to_layout: int) -> None:
    from app import event_log, job_tracker

    def progress(i, n, what):
        job_tracker.update_progress(job_id, i, what, total_steps=max(n, 1))
        if what != "fertig":
            job_tracker.add_log(job_id, f"Verschiebe {what}")

    def cancelled() -> bool:
        return to_layout == LAYOUT_TIDY and job_tracker.is_cancel_requested(job_id)

    try:
        job_tracker.add_log(job_id, "Plane die Umstellung (nur Umbenennen, keine Daten werden kopiert) …")
        done = move_folders(target_type, config, to_layout, should_cancel=cancelled, on_progress=progress)
        if not done:
            # Cancelled half-way: put everything back, so the target is never
            # left in a mix of both layouts.
            job_tracker.add_log(job_id, "Abgebrochen - stelle die bisherigen Schritte zurück …")
            move_folders(target_type, config, LAYOUT_LEGACY, on_progress=progress)
            to_layout = LAYOUT_LEGACY

        def finish(c):
            c["layout"] = to_layout
            c.pop("layout_migration", None)
        _save_config(target_id, finish)
        _set_live(config, layout=to_layout, busy=False, error=None)
        if done:
            text = "Ablage aufgeräumt" if to_layout == LAYOUT_TIDY else "Alte Ablage wiederhergestellt"
            event_log.log_event("backup", f"{text}: Speicherziel #{target_id}")
            job_tracker.finish_job(job_id, ok=True)
        else:
            event_log.log_event("backup", f"Aufräumen der Ablage abgebrochen, alles zurückgestellt: Speicherziel #{target_id}")
            job_tracker.cancel_job(job_id, "Abgebrochen - alte Ablage wiederhergestellt")
    except Exception as exc:  # noqa: BLE001
        logger.exception("Umstellung der Ablage fehlgeschlagen (Ziel %s)", target_id)
        msg = str(exc) or exc.__class__.__name__
        try:
            _save_config(target_id, lambda c: c.__setitem__(
                "layout_migration", {"to": to_layout, "state": "error", "error": msg}))
        except Exception:  # noqa: BLE001
            logger.exception("Fehlerzustand der Umstellung nicht gespeichert")
        _set_live(config, busy=True, error=msg)
        try:
            event_log.log_event("backup", f"Umstellung der Ablage unterbrochen: {msg}", level="error")
        except Exception:  # noqa: BLE001
            pass
        job_tracker.finish_job(job_id, ok=False, error=msg)


def load_and_resume() -> None:
    """At startup: registers every target's state and finishes a move that
    was running when the app stopped (each step can be repeated)."""
    from app.database import SessionLocal
    from app.models import StorageTarget
    db = SessionLocal()
    try:
        targets = [(t.id, t.name, t.type, json.loads(t.config_json or "{}")) for t in db.query(StorageTarget).all()]
    finally:
        db.close()
    for tid, name, ttype, cfg in targets:
        register(cfg)
        mig = cfg.get("layout_migration") or {}
        if mig.get("state") == "running":
            logger.info("Setze unterbrochene Umstellung der Ablage fort: %s", name)
            try:
                start_move(tid, ttype, cfg, name, int(mig.get("to") or LAYOUT_TIDY), resume=True)
            except Exception:  # noqa: BLE001
                logger.exception("Fortsetzen der Umstellung fehlgeschlagen: %s", name)
