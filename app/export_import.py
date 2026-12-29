"""
Complete, self-contained export of a backup point - and importing it again.

Whatever the backup looks like in the catalog (classic full, incremental
chain member, synthetic full, streamed to a target, restic snapshot, group
backup), the export holds the complete state of that point in time as an
ordinary full backup: container.json, networks.json, meta.json, image.tar,
volumes/*.tar.gz, binds/*. That file can sit on an external disk and be
imported on any other Docker Backup Manager, where it shows up as a normal
backup and restores like one - no storage target or restic repo needed.

File format (an uncompressed .tar; the archives inside are gzipped already):

    <container>/<ts>/...            one ordinary full backup per container
    _landscapes/<group>/<ts>/...    group backups: the group folder
    dbm-export.json                 manifest (format version, type, members,
                                    every file with its size) - written last

The tar is written one file at a time (write_export), so it can go straight
to the browser while it is being put together ("Durchreichen"), or into a
file that is downloaded afterwards (build_export). Either way only the file
currently being added needs temporary disk space, and data fetched from a
storage target for the export is removed again right after.

Encryption: if DBM_ENCRYPTION_KEY is set, the exported backup folders are
encrypted file by file like every other backup (importing needs the same key);
without a key the export is plaintext.
"""
from __future__ import annotations

import datetime
import io
import json
import os
import logging
import shutil
import tarfile
import tempfile
from pathlib import Path
from typing import Callable, Optional

from app import chain, encryption, restic_engine, storage_sync
from app.config import BACKUPS_DIR

logger = logging.getLogger("dbm.export")

FORMAT = "dbm-export"
FORMAT_VERSION = 2  # 2: large files may be split into parts ("split" in the manifest)
MANIFEST = "dbm-export.json"
EXPORTS_DIR_NAME = ".exports"
EXPORT_TTL_SECONDS = 24 * 3600

# meta.json keys that only make sense in the source catalog
_SOURCE_ONLY_META = ("chain", "checksums", "chain_stats", "streamed_target_id", "backup_engine",
                     "restic_repo_url", "restic_snapshot_ids", "restic_data_bytes", "restic_added_bytes",
                     "restic_password", "materialized_from", "synthesized_from")

Log = Optional[Callable[[str], None]]


def exports_dir() -> Path:
    d = BACKUPS_DIR / ".tmp" / EXPORTS_DIR_NAME
    d.mkdir(parents=True, exist_ok=True)
    return d


def cleanup_old_exports(now: Optional[float] = None) -> int:
    """Removes finished export files (and their leftovers) older than
    EXPORT_TTL_SECONDS. Runs hourly and before every export. Returns how
    many files were removed."""
    import time
    now = now or time.time()
    removed = 0
    for f in exports_dir().iterdir():
        if not f.is_file() or f.name.startswith("upload-"):
            continue
        try:
            if now - f.stat().st_mtime > EXPORT_TTL_SECONDS:
                f.unlink()
                removed += 1
        except OSError:
            pass
    return removed


# Temp entries in BACKUPS_DIR/.tmp that only live while an export, import,
# restore or decryption runs. After a restart nothing of that is running any
# more, so whatever is left there is garbage (e.g. the app was restarted in
# the middle of an export).
_TEMP_PREFIXES = ("dbm-export-", "dbm-chain-", "dbm-decrypt-", "dbm-mount-restore-", ".dbm-enc-", ".dbm-part-")


def find_startup_leftovers() -> list[Path]:
    """Lists the leftovers to remove at startup. Called before anything can
    start a new job, so everything listed is from before the restart."""
    root = BACKUPS_DIR / ".tmp"
    if not root.is_dir():
        return []
    found = [p for p in root.iterdir() if p.name.startswith(_TEMP_PREFIXES)]
    edir = root / EXPORTS_DIR_NAME
    if edir.is_dir():
        found += [p for p in edir.iterdir()]  # files are only reachable through a job, jobs are gone now
    return found


def remove_paths(paths: list[Path]) -> int:
    n = 0
    for p in paths:
        try:
            if p.is_dir() and not p.is_symlink():
                shutil.rmtree(p)
            else:
                p.unlink()
            n += 1
        except FileNotFoundError:
            pass
        except OSError:
            logger.warning("Konnte %s nicht entfernen", p, exc_info=True)
    return n


def _staging() -> tempfile.TemporaryDirectory:
    root = BACKUPS_DIR / ".tmp"
    root.mkdir(parents=True, exist_ok=True)
    return tempfile.TemporaryDirectory(dir=root, prefix="dbm-export-")


def _normalize_meta(meta: dict, source_key: str) -> dict:
    meta = {k: v for k, v in meta.items() if k not in _SOURCE_ONLY_META}
    meta["backup_level"] = "full"
    meta["exported_from"] = source_key
    return meta


def _sanitize(name: str) -> str:
    from app.backup_engine import sanitize_name
    return sanitize_name(name)


class ExportCancelled(Exception):
    pass


class _TarSink:
    """Writes the export tar one file at a time.

    Every file goes into the tar as soon as it exists and temp files are
    deleted right after, so an export never needs more than one file's worth
    of extra disk space - no staging copy of the whole backup. With
    encryption enabled, plaintext files are encrypted into the work folder on
    the way (nothing is ever written next to the source backup); files that
    are already encrypted at rest with the same key are passed through as
    they are."""

    def __init__(self, tar: tarfile.TarFile, work: Path, should_cancel: Callable[[], bool],
                 on_bytes: Optional[Callable[[int], None]] = None):
        """on_bytes(n): progress - n more bytes of backup data processed."""
        self.on_bytes = on_bytes or (lambda n: None)
        self.tar = tar
        self.work = work
        self.should_cancel = should_cancel
        self.encrypt = encryption.is_enabled()
        self.files: dict[str, int] = {}
        self.split: dict[str, int] = {}  # arcname -> number of parts

    def check(self) -> None:
        if self.should_cancel():
            raise ExportCancelled("Vom Nutzer abgebrochen")

    def add_stream(self, arcname: str, produce: Callable) -> None:
        """produce(out) writes the content of arcname into out piece by
        piece. Large content goes into the export as consecutive parts
        (arcname.part00001, ...) of PART_SIZE, each one added and deleted as
        soon as it is full - so the download keeps moving and at most one
        part is ever on disk. Small content stays a single file."""
        out = _PartWriter(self, arcname)
        try:
            produce(out)
            out.finish()
        finally:
            out.discard()

    def add(self, arcname: str, path: Path, temp: bool = False, already_encrypted: bool = False) -> None:
        path = Path(path)
        if self.encrypt and not already_encrypted and not temp and path.stat().st_size > PART_SIZE:
            # big plaintext file that has to be encrypted: in parts, instead of a full encrypted copy
            def produce(out):
                with open(path, "rb") as f:
                    shutil.copyfileobj(f, out, 1024 * 1024)
            self.add_stream(arcname, produce)
            return
        try:
            self.check()
            if self.encrypt and not already_encrypted:
                enc = self.work / f".dbm-enc-out-{os.urandom(6).hex()}"
                try:
                    encryption.encrypt_file(path, remove_source=False, dest=enc)
                    self._add(arcname + encryption.ENCRYPTED_SUFFIX, enc)
                finally:
                    enc.unlink(missing_ok=True)
            else:
                self._add(arcname, path)
            if not path.name.startswith(".dbm-part-"):  # parts were counted while being written
                self.on_bytes(path.stat().st_size if path.exists() else 0)
        finally:
            if temp:
                path.unlink(missing_ok=True)

    def add_bytes(self, arcname: str, data: bytes) -> None:
        tmp = self.work / f".dbm-small-{os.urandom(6).hex()}"
        tmp.write_bytes(data)
        self.add(arcname, tmp, temp=True)

    def has(self, arcname: str) -> bool:
        return (arcname in self.files or arcname + encryption.ENCRYPTED_SUFFIX in self.files
                or arcname in self.split)

    def _add(self, arcname: str, path: Path) -> None:
        info = self.tar.gettarinfo(str(path), arcname=arcname)
        info.uid = info.gid = 0
        info.uname = info.gname = ""
        info.mtime = int(info.mtime)  # a float mtime would cost an extra PAX header per file
        with open(path, "rb") as f:
            self.tar.addfile(info, f)
        self.files[arcname] = info.size


# Size of the parts large volumes/images are split into inside an export
# (only on the way: the import joins them again).
PART_SIZE = 64 * 1024 * 1024
PART_SUFFIX = ".part"


def _part_name(arcname: str, n: int) -> str:
    return f"{arcname}{PART_SUFFIX}{n:05d}"


class _PartWriter:
    """write() target for _TarSink.add_stream (see there). A full part is
    only handed on once more data arrives, so content that fits into one
    part keeps its plain name."""

    def __init__(self, sink: "_TarSink", arcname: str):
        self.sink = sink
        self.arcname = arcname
        self.parts = 0
        self._new()

    def _new(self) -> None:
        self.path = self.sink.work / f".dbm-part-{os.urandom(6).hex()}"
        self.f = open(self.path, "wb")
        self.size = 0

    def _rotate(self) -> None:
        self.f.close()
        self.parts += 1
        self.sink.add(_part_name(self.arcname, self.parts), self.path, temp=True)
        self._new()

    def write(self, data) -> int:
        self.sink.check()
        view = memoryview(data).cast("B")
        n = len(view)
        while len(view):
            if self.size >= PART_SIZE:
                self._rotate()
            take = min(len(view), PART_SIZE - self.size)
            self.f.write(view[:take])
            self.size += take
            view = view[take:]
        self.sink.on_bytes(n)
        return n

    def flush(self) -> None:
        pass

    def finish(self) -> None:
        self.f.close()
        if self.parts == 0:
            self.sink.add(self.arcname, self.path, temp=True)
        else:
            self.parts += 1
            self.sink.add(_part_name(self.arcname, self.parts), self.path, temp=True)
            self.sink.split[self.arcname] = self.parts

    def discard(self) -> None:
        try:
            self.f.close()
        except Exception:  # noqa: BLE001
            pass
        self.path.unlink(missing_ok=True)


class _CancellableWriter:
    """File object for tarfile that checks should_cancel on every write, so
    a cancel also stops in the middle of a multi-GB image.tar."""

    def __init__(self, f, should_cancel: Callable[[], bool], on_bytes: Optional[Callable[[int], None]] = None):
        self._f = f
        self._should_cancel = should_cancel
        self._on_bytes = on_bytes

    def write(self, data) -> int:
        if self._should_cancel():
            raise ExportCancelled("Vom Nutzer abgebrochen")
        n = self._f.write(data)
        if self._on_bytes:
            self._on_bytes(len(data))
        return n

    def flush(self) -> None:
        self._f.flush()


def _export_streamed(sink: _TarSink, src: Path, key: str, meta: dict, stream_target, work: Path, _log) -> None:
    """Folder whose data lives on the streaming target (restic repo or plain
    stream): every volume/bind/image is read from there and goes straight
    into the export in parts - never as a whole local copy."""
    for rel in ("container.json", "networks.json"):
        if chain.file_exists(src, rel):
            with chain.plain_file(src, rel) as p:
                sink.add(f"{key}/{rel}", p)
    if not stream_target:
        raise RuntimeError("Die Daten dieser Sicherung liegen auf einem Speicherziel, das nicht mehr verfügbar ist")
    target_type, config_json, _tid = stream_target
    binds = meta.get("bind_mounts") or []
    if meta.get("backup_engine") == "restic":
        repo_url, env, conf = restic_engine.repo_url_and_env(
            target_type, json.loads(config_json or "{}"), meta.get("container_name") or src.parent.name)
        password = meta.get("restic_password") or restic_engine.get_password()
        snaps = meta.get("restic_snapshot_ids") or {}

        def dump(snapshot_id: str, gzip_level: Optional[int]):
            def produce(out):
                try:
                    restic_engine.dump_snapshot(repo_url, env, password, snapshot_id, out, gzip_level,
                                                should_cancel=sink.should_cancel)
                except restic_engine.DumpCancelled as exc:
                    raise ExportCancelled(str(exc)) from exc
            return produce

        try:
            for vol in meta.get("volumes", []):
                sink.check()
                _log(f"Restic: Volume {vol}")
                sink.add_stream(f"{key}/volumes/{_sanitize(vol)}.tar.gz", dump(snaps[vol], 6))
            for bind in binds:
                sink.check()
                _log(f"Restic: Bind-Mount {bind['destination']}")
                sink.add_stream(f"{key}/binds/{bind['filename']}",
                                dump(snaps[f"bind_{_sanitize(bind['destination'])}"], 6))
            if snaps.get("__image__"):
                sink.check()
                _log("Restic: Image")
                sink.add_stream(f"{key}/image.tar", dump(snaps["__image__"], None))
        finally:
            if conf:
                restic_engine.rclone_backends.discard_conf(conf)
    else:
        def fetch(rel: str):
            def produce(out):
                with storage_sync.open_from_target(target_type, config_json, f"{key}/{rel}") as f:
                    shutil.copyfileobj(f, out, 1024 * 1024)
            return produce

        for vol in meta.get("volumes", []):
            sink.check()
            name = f"{_sanitize(vol)}.tar.gz"
            _log(f"Lade Volume {vol}")
            sink.add_stream(f"{key}/volumes/{name}", fetch(f"volumes/{name}"))
        for bind in binds:
            sink.check()
            _log(f"Lade Bind-Mount {bind['destination']}")
            sink.add_stream(f"{key}/binds/{bind['filename']}", fetch(f"binds/{bind['filename']}"))
    if not sink.has(f"{key}/image.tar"):
        if chain.file_exists(src, "image.tar"):
            with chain.plain_file(src, "image.tar") as p:
                sink.add(f"{key}/image.tar", p)
        else:
            sink.check()
            _log("Lade Image")
            with storage_sync.open_from_target(target_type, config_json, f"{key}/image.tar") as f:
                sink.add_stream(f"{key}/image.tar", lambda out: shutil.copyfileobj(f, out, 1024 * 1024))


def _skip_in_export(rel: str) -> bool:
    name = rel[:-len(encryption.ENCRYPTED_SUFFIX)] if rel.endswith(encryption.ENCRYPTED_SUFFIX) else rel
    return name == "meta.json" or name.endswith(chain.MANIFEST_SUFFIX) or Path(name).name.startswith(".")


def _export_container(sink: _TarSink, backup_dir: Path, work: Path, stream_target=None, fetch_missing=None,
                      on_log: Log = None, should_cancel: Callable[[], bool] = lambda: False) -> dict:
    """Adds the complete state of one container backup to the export as an
    ordinary full backup under its key. Returns its (normalized) meta.json.

    Whatever has to come from a storage target (the whole backup folder, or
    chain members missing locally) is fetched into work and removed again -
    it does not stay in the backup folder."""
    _log = on_log or (lambda m: None)
    backup_dir = Path(backup_dir)
    key = storage_sync._relative_key(backup_dir)
    fetched_root = work / "fetched"
    if not chain.file_exists(backup_dir, "meta.json"):
        if not stream_target:
            raise RuntimeError("Sicherung ist lokal nicht vorhanden und es gibt kein Speicherziel zum Nachladen")
        _log("Lade Sicherung vom Speicherziel")
        local = fetched_root / key
        storage_sync.download_full_backup_from_target(stream_target[0], stream_target[1], key, local)
        backup_dir = local
    if encryption.is_backup_encrypted(backup_dir) and not encryption.is_enabled():
        raise RuntimeError("Sicherung ist verschlüsselt, auf diesem System ist aber kein DBM_ENCRYPTION_KEY gesetzt")

    meta = chain.read_meta(backup_dir)
    if chain.is_chain_meta(meta):
        _log("Stelle den Zeitpunkt aus der Sicherungskette zusammen")
        for rel, p in chain.iter_point_files(backup_dir, work, fetch_missing=fetch_missing, on_log=on_log,
                                             should_cancel=should_cancel, resolver_root=BACKUPS_DIR,
                                             fetch_root=fetched_root):
            if isinstance(p, chain.MountWriter):
                sink.add_stream(f"{key}/{rel}", p.write_to)
            else:
                sink.add(f"{key}/{rel}", p)
    elif meta.get("streamed_target_id") is not None:
        _export_streamed(sink, backup_dir, key, meta, stream_target, work, _log)
    else:
        for p in sorted(backup_dir.rglob("*")):
            if not p.is_file():
                continue
            rel = p.relative_to(backup_dir).as_posix()
            if _skip_in_export(rel):
                continue
            # files encrypted at rest with this system's key go through as they are
            sink.add(f"{key}/{rel}", p, already_encrypted=rel.endswith(encryption.ENCRYPTED_SUFFIX))
    missing = [p for p in ("container.json", "image.tar") if not sink.has(f"{key}/{p}")]
    if missing:
        raise RuntimeError(f"Export unvollständig, es fehlt: {', '.join(missing)}")
    meta = _normalize_meta(meta, key)
    sink.add_bytes(f"{key}/meta.json", json.dumps(meta, indent=2).encode())
    if fetched_root.exists():
        shutil.rmtree(fetched_root, ignore_errors=True)
    return meta


def write_export(items: list[dict], fileobj, landscape: Optional[dict] = None, on_log: Log = None,
                 on_progress: Optional[Callable[[int, str, int], None]] = None,
                 should_cancel: Optional[Callable[[], bool]] = None,
                 on_bytes: Optional[Callable[[int], None]] = None) -> dict:
    """Writes an export tar to fileobj (only write() is needed, so it can be
    a network stream). items: [{"record_path", "stream_target",
    "fetch_missing"}] - one per container backup. landscape: {"path", "name"}
    for a group backup. Returns the manifest.

    The manifest comes last and lists every file with its size: a download
    that broke off has no manifest and is rejected on import."""
    _log = on_log or (lambda m: None)
    should_cancel = should_cancel or (lambda: False)
    total = len(items) + (1 if landscape else 0)
    with _staging() as tmp:
        work = Path(tmp)
        with tarfile.open(fileobj=_CancellableWriter(fileobj, should_cancel), mode="w|",
                          format=tarfile.PAX_FORMAT) as tar:
            sink = _TarSink(tar, work, should_cancel, on_bytes)
            members = []
            for i, item in enumerate(items, 1):
                src = Path(item["record_path"])
                key = storage_sync._relative_key(src)
                if on_progress:
                    on_progress(i, f"Exportiere {src.parent.name}", total)
                _log(f"Exportiere {key}")
                meta = _export_container(sink, src, work, item.get("stream_target"), item.get("fetch_missing"),
                                         on_log=on_log, should_cancel=should_cancel)
                members.append({"name": meta.get("container_name") or src.parent.name, "key": key,
                                "created_at": meta.get("created_at")})
            manifest = {"format": FORMAT, "version": FORMAT_VERSION,
                        "type": "landscape" if landscape else "container",
                        "exported_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "encrypted": encryption.is_enabled(), "members": members}
            if landscape:
                if on_progress:
                    on_progress(total, "Gruppensicherung", total)
                lsrc = Path(landscape["path"])
                lkey = storage_sync._relative_key(lsrc)
                lmeta = {}
                if chain.file_exists(lsrc, "meta.json"):
                    with chain.plain_file(lsrc, "meta.json") as p:
                        lmeta = _read_json(Path(p))
                lmeta = _normalize_meta(lmeta, lkey)
                lmeta.setdefault("landscape_name", landscape["name"])
                sink.add_bytes(f"{lkey}/meta.json", json.dumps(lmeta, indent=2).encode())
                for m in members:  # member links: rewritten to local paths on import
                    sink.add_bytes(f"{lkey}/{m['name']}.json", json.dumps(
                        {"container_name": m["name"], "backup_key": m["key"], "backup_level": "full"}).encode())
                manifest["landscape"] = {"name": landscape["name"], "key": lkey,
                                         "created_at": lmeta.get("created_at")}
            manifest["files"] = dict(sink.files)
            if sink.split:
                manifest["split"] = dict(sink.split)
            else:
                manifest["version"] = 1  # readable by older versions of the app, too
            data = json.dumps(manifest, indent=2).encode()
            info = tarfile.TarInfo(MANIFEST)
            info.size = len(data)
            info.mtime = int(datetime.datetime.now().timestamp())
            tar.addfile(info, io.BytesIO(data))
    _log("Export fertig")
    return manifest


def build_export(items: list[dict], out_file: Path, landscape: Optional[dict] = None,
                 on_log: Log = None, on_progress: Optional[Callable[[int, str, int], None]] = None,
                 should_cancel: Optional[Callable[[], bool]] = None,
                 on_bytes: Optional[Callable[[int], None]] = None) -> dict:
    """Writes the export into a file (the "prepare as a file" way). Nothing
    is left behind if it fails or is cancelled."""
    out_file.parent.mkdir(parents=True, exist_ok=True)
    partial = out_file.with_suffix(".partial")
    try:
        with open(partial, "wb") as f:
            manifest = write_export(items, f, landscape, on_log, on_progress, should_cancel, on_bytes)
        partial.rename(out_file)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    if on_log:
        on_log(f"Exportdatei: {out_file.stat().st_size} Bytes")
    return manifest


def _read_json(p: Path) -> dict:
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return {}


# ---------------------------------------------------------------------------
# Import
# ---------------------------------------------------------------------------

def _safe_members(tar: tarfile.TarFile, allowed_roots: set[str]):
    for m in tar.getmembers():
        name = m.name
        if name.startswith("/") or ".." in Path(name).parts:
            raise RuntimeError(f"Ungültiger Pfad in der Exportdatei: {name}")
        if not (m.isfile() or m.isdir()):
            raise RuntimeError(f"Ungültiger Eintrag in der Exportdatei: {name}")
        if name != MANIFEST and not any(name == r or name.startswith(r + "/") for r in allowed_roots):
            raise RuntimeError(f"Unerwarteter Eintrag in der Exportdatei: {name}")
        yield m


def read_manifest(export_file: Path) -> dict:
    try:
        with tarfile.open(export_file, "r") as tar:
            try:
                f = tar.extractfile(MANIFEST)
            except KeyError:
                f = None
            if f is None:
                raise RuntimeError("Keine Exportdatei des Docker Backup Managers oder nicht vollständig "
                                   "heruntergeladen (dbm-export.json fehlt)")
            manifest = json.loads(f.read())
    except tarfile.TarError as exc:
        raise RuntimeError(f"Exportdatei nicht vollständig heruntergeladen oder beschädigt ({exc})") from exc
    if manifest.get("format") != FORMAT or int(manifest.get("version", 0)) > FORMAT_VERSION:
        raise RuntimeError("Unbekanntes Exportformat")
    if manifest.get("encrypted") and not encryption.is_enabled():
        raise RuntimeError("Die Exportdatei ist verschlüsselt - auf diesem System denselben DBM_ENCRYPTION_KEY "
                           "setzen wie auf dem Quellsystem")
    return manifest


def _check_key(key: str) -> str:
    parts = Path(key).parts
    if not key or key.startswith("/") or ".." in parts or len(parts) not in (2, 3):
        raise RuntimeError(f"Ungültiger Sicherungspfad in der Exportdatei: {key}")
    return key


class ImportCancelled(Exception):
    pass


class _ProgressReader:
    """Wraps the export file for tarfile and reports every byte read, so the
    progress bar moves smoothly even through a single multi-GB image.tar.
    tarfile only reads headers while listing members and skips the data with
    seek(), so the read bytes add up to roughly the file size."""

    def __init__(self, f, on_bytes: Optional[Callable[[int], None]], should_cancel: Optional[Callable[[], bool]]):
        self._f = f
        self._on_bytes = on_bytes
        self._should_cancel = should_cancel

    def read(self, size=-1):
        if self._should_cancel and self._should_cancel():
            raise ImportCancelled("Vom Nutzer abgebrochen")
        data = self._f.read(size)
        if data and self._on_bytes:
            self._on_bytes(len(data))
        return data

    def __getattr__(self, name):
        return getattr(self._f, name)


def import_export(export_file: Path, db, on_log: Log = None,
                  on_step: Optional[Callable[[int, str, int], None]] = None,
                  on_bytes: Optional[Callable[[int], None]] = None,
                  should_cancel: Optional[Callable[[], bool]] = None) -> list:
    """Extracts an export into BACKUPS_DIR and creates the catalog records.
    Returns the created BackupRecords (group record last).

    Progress: on_step(1, "Entpacken", file_size) starts the extraction (then
    on_bytes(n) for every n bytes read from the file), on_step(2, ..., 0)
    starts taking the folders over into the catalog. should_cancel() is
    polled while extracting; raising ImportCancelled leaves nothing behind."""
    from app.backup_engine import dir_size_bytes
    from app.models import BackupRecord
    _log = on_log or (lambda m: None)
    _step = on_step or (lambda *a: None)
    manifest = read_manifest(export_file)
    keys = [_check_key(m["key"]) for m in manifest.get("members", [])]
    lkey = _check_key(manifest["landscape"]["key"]) if manifest.get("landscape") else None
    roots = set(keys) | ({lkey} if lkey else set())
    for k in roots:
        if (BACKUPS_DIR / k).exists():
            raise RuntimeError(f"Diese Sicherung ist hier schon vorhanden: {k}")
    _step(1, "Entpacken", export_file.stat().st_size)
    with _staging() as tmp, open(export_file, "rb") as raw, \
            tarfile.open(fileobj=_ProgressReader(raw, on_bytes, should_cancel), mode="r") as tar:
        kwargs = {"filter": "data"} if hasattr(tarfile, "data_filter") else {}
        tar.extractall(tmp, members=_safe_members(tar, roots), **kwargs)
        for k in roots:
            if not (Path(tmp) / k).is_dir():
                raise RuntimeError(f"Exportdatei unvollständig: {k} fehlt")
        for arc, size in (manifest.get("files") or {}).items():
            p = Path(tmp) / arc
            if not p.is_file() or p.stat().st_size != int(size):
                raise RuntimeError(f"Exportdatei unvollständig oder beschädigt: {arc}")
        for arc, n in (manifest.get("split") or {}).items():
            _join_parts(Path(tmp), arc, int(n), roots)
        _step(2, "In den Katalog übernehmen", 0)
        for k in roots:
            dest = BACKUPS_DIR / k
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(Path(tmp) / k), str(dest))
            _log(f"Importiert: {k}")

    created = []
    records = {}
    for m, k in zip(manifest["members"], keys):
        path = BACKUPS_DIR / k
        r = BackupRecord(backup_type="container", name=m["name"], path=str(path), status="ok",
                         size_bytes=dir_size_bytes(path), containers_json=json.dumps([m["name"]]),
                         backup_level="full", created_at=_parse(m.get("created_at")))
        db.add(r)
        records[k] = r
        created.append(r)
    if lkey:
        ldir = BACKUPS_DIR / lkey
        _rewrite_member_links(ldir, {k: str(BACKUPS_DIR / k) for k in keys})
        land = manifest["landscape"]
        lr = BackupRecord(backup_type="landscape", name=land["name"], path=str(ldir), status="ok",
                          size_bytes=dir_size_bytes(ldir),
                          containers_json=json.dumps([m["name"] for m in manifest["members"]]),
                          created_at=_parse(land.get("created_at")))
        db.add(lr)
        created.append(lr)
    db.commit()
    return created


def _join_parts(root: Path, arcname: str, n: int, roots: set) -> None:
    """Puts a file that was split into parts for the export back together
    (encrypted parts: decrypted one by one, the whole file encrypted again,
    as it is stored at rest)."""
    if ".." in Path(arcname).parts or not any(arcname.startswith(r + "/") for r in roots):
        raise RuntimeError(f"Ungültiger Eintrag in der Exportdatei: {arcname}")
    plain = root / arcname
    enc = encryption.ENCRYPTED_SUFFIX
    was_encrypted = False
    with open(plain, "wb") as out:
        for i in range(1, n + 1):
            part = root / _part_name(arcname, i)
            if part.is_file():
                with open(part, "rb") as f:
                    shutil.copyfileobj(f, out, 1024 * 1024)
            elif (part.parent / (part.name + enc)).is_file():
                epart = part.parent / (part.name + enc)
                encryption.decrypt_file(epart, part)
                with open(part, "rb") as f:
                    shutil.copyfileobj(f, out, 1024 * 1024)
                part.unlink()
                part = epart
                was_encrypted = True
            else:
                raise RuntimeError(f"Exportdatei unvollständig: Teil {i} von {arcname} fehlt")
            part.unlink()
    if was_encrypted:
        encryption.encrypt_file(plain)


def _rewrite_member_links(ldir: Path, path_by_key: dict) -> None:
    """Member links of the group point to the imported folders on this host."""
    for f in list(ldir.glob("*.json")) + list(ldir.glob("*.json.enc")):
        if f.name in ("meta.json", "meta.json.enc"):
            continue
        if f.suffix == ".enc":
            plain = f.with_suffix("")
            encryption.decrypt_file(f, plain)
            data = _read_json(plain)
            f.unlink()
        else:
            plain = f
            data = _read_json(f)
        key = data.pop("backup_key", None)
        if key in path_by_key:
            data["backup_path"] = path_by_key[key]
        data.pop("synthetic_path", None)
        plain.write_text(json.dumps(data))
        if encryption.is_enabled() and f.suffix == ".enc":
            encryption.encrypt_file(plain)


def _parse(value: Optional[str]) -> datetime.datetime:
    if value:
        try:
            return datetime.datetime.fromisoformat(value.rstrip("Z"))
        except ValueError:
            pass
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)


# ---------------------------------------------------------------------------
# Passing the export straight through to the browser
# ---------------------------------------------------------------------------

class ExportPipe:
    """Connects write_export (running in a worker thread) with the HTTP
    response: the worker writes, the response reads. Only a few MB are
    buffered in memory, nothing is put on disk.

    If the browser goes away (download cancelled, tab closed, connection
    lost), the reader calls abort(): the next write in the worker raises
    ExportCancelled and the export cleans up its temp files right away. A
    worker that cannot get rid of data for IDLE_TIMEOUT seconds gives up the
    same way, so a stuck connection never keeps temp files forever."""

    CHUNK = 1024 * 1024
    IDLE_TIMEOUT = 15 * 60
    _DONE = object()

    def __init__(self, max_chunks: int = 8):
        import queue
        import threading
        self._q: "queue.Queue" = queue.Queue(maxsize=max_chunks)
        self._aborted = threading.Event()
        self._buf = bytearray()
        self.error: Optional[BaseException] = None
        self.bytes_written = 0

    # --- worker side ---
    def write(self, data) -> int:
        self._buf += data
        if len(self._buf) >= self.CHUNK:
            self._put(bytes(self._buf))
            self._buf.clear()
        return len(data)

    def flush(self) -> None:
        pass

    def _put(self, item) -> None:
        import queue
        import time
        deadline = time.monotonic() + self.IDLE_TIMEOUT
        while True:
            if self._aborted.is_set():
                raise ExportCancelled("Download abgebrochen")
            try:
                self._q.put(item, timeout=0.5)
                if isinstance(item, bytes):
                    self.bytes_written += len(item)
                return
            except queue.Full:
                if time.monotonic() > deadline:
                    self._aborted.set()
                    raise ExportCancelled("Download hängt (keine Daten abgeholt)")

    def finish(self, error: Optional[BaseException] = None) -> None:
        """Called by the worker when write_export returned or failed."""
        self.error = error
        try:
            if error is None and self._buf:
                self._put(bytes(self._buf))
            self._buf.clear()
            self._put(self._DONE)
        except ExportCancelled:
            pass

    @property
    def aborted(self) -> bool:
        return self._aborted.is_set()

    # --- response side ---
    def abort(self) -> None:
        self._aborted.set()

    def get(self, timeout: float = 1.0):
        """Next chunk, None on timeout, or ExportPipe._DONE at the end."""
        import queue
        try:
            return self._q.get(timeout=timeout)
        except queue.Empty:
            return None

    async def body(self):
        """Async iterator for StreamingResponse. Raises if the export failed,
        so the connection is cut off and the browser marks the download as
        failed instead of keeping a truncated file as finished."""
        from starlette.concurrency import run_in_threadpool
        try:
            while True:
                item = await run_in_threadpool(self.get)
                if item is None:
                    continue
                if item is self._DONE:
                    if self.error is not None:
                        raise RuntimeError(f"Export abgebrochen: {self.error}")
                    return
                yield item
        finally:
            self.abort()


def pipe_response(pipe: ExportPipe, filename: str):
    """StreamingResponse for an ExportPipe that aborts the export as soon as
    the response ends for whatever reason (also when the browser hangs up),
    without relying on garbage collection to close the body iterator."""
    from starlette.responses import StreamingResponse

    class _PipeResponse(StreamingResponse):
        async def __call__(self, scope, receive, send):
            try:
                await super().__call__(scope, receive, send)
            finally:
                pipe.abort()

    return _PipeResponse(pipe.body(), media_type="application/x-tar",
                         headers={"Content-Disposition": f'attachment; filename="{filename}"'})
