"""
Core backup logic. Produces a self-contained, portable backup of a single
container (image + volumes + networks + full config) so it can be restored
on a completely different host/OS as long as Docker is available there.

Layout of a container backup version folder:

  <container_name>/<timestamp>/
      meta.json          -> backup metadata (app version, docker version, sizes...)
      container.json      -> full `docker inspect` output for the container
      image.tar            -> `docker save` of the container's image
      networks.json        -> attrs of every custom network the container was attached to
      volumes/<vol>.tar.gz  -> tar of each named volume's data
      binds/<dest>.tar.gz    -> tar of each bind-mounted host directory's data
                                (e.g. a Nextcloud data dir living on a separate
                                disk) - skipped for a denylist of Docker/system
                                internals like the docker.sock (see
                                _should_backup_bind_mount)
"""
from __future__ import annotations

import datetime
from app.clock import utcnow
import json
import logging
import shutil
import tarfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterator, Optional

from app import chain, encryption, netpulse, restic_engine, storage_sync
from app.config import BACKUPS_DIR, DOCKER_HELPER_IMAGE, GZIP_LEVEL, container_path_to_host
from app.docker_client import get_client

logger = logging.getLogger("dbm.backup_engine")

# (target_type, config_json, target_id) - passed down from routers/scheduler,
# which already have DB access to resolve a StorageTarget. When set, volume
# archives are streamed straight to this target instead of ever touching
# local disk (see iter_volume_tar_chunks / stream_volume_to_target below).
StreamTarget = tuple[str, str, int]

ProgressCallback = Callable[[int, str, Optional[int]], None]
ShouldCancel = Callable[[], bool]
# Called with the number of new bytes read/written (not cumulative) so the
# job tracker can derive a live transfer speed - see job_tracker.update_bytes.
BytesCallback = Optional[Callable[[int], None]]
# Called with a human-readable message for the live log panel in the UI.
LogCallback = Optional[Callable[[str], None]]


def _noop_progress(step: int, name: str, total: Optional[int] = None) -> None:
    pass


def _never_cancel() -> bool:
    return False


# Defined in restic_engine so a cancel inside restic is the same exception
BackupCancelled = restic_engine.BackupCancelled


def _check_cancel(should_cancel: ShouldCancel, what: str) -> None:
    if should_cancel():
        raise BackupCancelled(f"Backup abgebrochen ({what})")


APP_BACKUP_FORMAT_VERSION = 1


@dataclass
class BackupResult:
    ok: bool
    name: str
    path: Path
    size_bytes: int = 0
    error: Optional[str] = None
    containers: list[str] = field(default_factory=list)
    # For landscape backups: each member container's own BackupResult, so the
    # caller can record them individually (they're real container backups
    # living in their own directory - without a BackupRecord each, they're
    # invisible in the UI, never deletable, and never subject to retention,
    # even though they still consume real disk space).
    member_results: list["BackupResult"] = field(default_factory=list)
    # Set when volumes were streamed directly to a storage target instead of
    # being written locally - restore/delete need to know to fetch/remove them
    # from there instead of expecting a local volumes/*.tar.gz file.
    streamed_target_id: Optional[int] = None
    # Distinguishes a user-requested stop from an actual error - the job
    # tracker shows a neutral "abgebrochen" status instead of a red "failed"
    # one for these.
    cancelled: bool = False
    # Incremental chains (see app/chain.py): level of this backup, its chain
    # and the backups (relative keys "<name>/<ts>") it needs for a restore.
    level: Optional[str] = None
    chain_id: Optional[str] = None
    depends_on: list[str] = field(default_factory=list)
    data_as_of: Optional[str] = None
    # Restic: bytes this run really added to the repository (size_bytes = protected data)
    added_bytes: Optional[int] = None
    # A synthetic full created right after this incremental (own directory,
    # needs its own BackupRecord) and the keys of the chain it merged.
    synthetic: Optional["BackupResult"] = None
    merged_keys: list[str] = field(default_factory=list)
    # Incremental chains are kept in the local repository and uploaded like
    # any backup; if a plain (non-restic) streaming target was chosen, the
    # caller adds it to the upload targets instead.
    fallback_sync_target_id: Optional[int] = None
    # Restic: where this run's snapshots went, so a group backup that is
    # cancelled later can take back the members that already finished.
    restic_repo_url: Optional[str] = None
    restic_snapshot_ids: dict = field(default_factory=dict)


def _timestamp() -> str:
    return utcnow().strftime("%Y%m%dT%H%M%SZ")


def fmtbytes(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024:
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024
    return f"{n:.1f} PB"


def dir_size_bytes(path: Path) -> int:
    total = 0
    for p in path.rglob("*"):
        if p.is_file():
            total += p.stat().st_size
    return total


def sanitize_name(name: str) -> str:
    return "".join(c if c.isalnum() or c in ("-", "_", ".") else "_" for c in name)


# Bind mounts that reference Docker/system internals rather than actual
# application data - archiving these would be meaningless (sockets aren't
# regular files) or pointlessly huge (/proc, /sys, /dev). Everything else a
# container bind-mounts (e.g. a data directory on a separate disk) is
# real data and gets backed up like a named volume.
_SKIP_BIND_MOUNT_SOURCES = {"/var/run/docker.sock", "/proc", "/sys", "/dev"}


def _should_backup_bind_mount(source: str) -> bool:
    if source in _SKIP_BIND_MOUNT_SOURCES:
        return False
    if source.endswith(".sock"):
        return False
    if source.startswith(("/proc/", "/sys/", "/dev/")):
        return False
    return True


def _archive_shell_command(compress: bool, gzip_level: int = 6) -> str:
    """Shell command for the helper container that writes the archive to stdout.

    Single-file bind mounts (e.g. /etc/localtime) are mounted at /data as a
    FILE, not a directory - "tar -C /data ." would fail. The shell conditional
    handles both: directories get their contents archived, files directly.
    The default gzip level keeps busybox tar's built-in -z (identical to
    before); any other level pipes through gzip, with pipefail so a failing
    tar still makes the container exit non-zero."""
    if not compress or gzip_level == 6:
        flags = "czf" if compress else "cf"
        return f"if [ -d /data ]; then tar {flags} - -C /data .; else tar {flags} - /data; fi"
    return (f"set -o pipefail; {{ if [ -d /data ]; then tar cf - -C /data .; else tar cf - /data; fi; }}"
            f" | gzip -{int(gzip_level)}")


def iter_volume_tar_chunks(volume_name: str, should_cancel: ShouldCancel = _never_cancel,
                            on_bytes: BytesCallback = None,
                            compress: bool = True) -> Iterator[bytes]:
    """Streams a tar of a named Docker volume's contents straight from a
    disposable helper container's stdout - no bind mount involved at all.

    compress=True  → tar.gz  (für lokale Backups, spart Platz)
    compress=False → tar     (für Restic-Backups, besseres CDC-Dedup da kein gzip-Rauschen)

    This app talks to the Docker daemon over the host's docker.sock rather
    than running its own nested daemon ("Docker outside of Docker"), so a
    bind-mount path handed to containers.run() is resolved by the daemon
    against the *host* filesystem, not this container's own - a local
    tempfile path would silently resolve to an unrelated, auto-created host
    directory instead of the one this process can see. Reading the archive
    off the container's stdout instead sidesteps that entirely, and as a
    bonus lets the data be streamed directly to a storage target without ever
    touching local disk (see stream_volume_to_target).

    The stream is read via a raw attach socket with the container's logging
    driver disabled (log_config Type "none"), not via container.logs(). Logs
    go through the json-file driver by default, which JSON-escapes every
    byte onto host disk and is then re-read over the HTTP /logs endpoint -
    for a multi-GB binary tar stream that both balloons disk usage (escaped
    binary data runs ~3-5x larger than the source) and collapses throughput
    to roughly 1MB/s.

    The container is created (not run/started) first, then attached to, and
    only started after the attach connection is hijacked - not
    create-and-start-then-attach. With the log driver disabled there is no
    buffered output to fall back on, so attaching after starting races a
    fast-finishing container (a small volume can tar up in well under a
    second): if it has already exited by the time attach() connects, the
    live-only stream has nothing left to deliver and the read blocks
    forever, immune to should_cancel() since it never yields control back to
    the loop below.

    should_cancel() and on_bytes() are polled/reported once per _CHECK_INTERVAL
    bytes rather than on every raw chunk off the socket - individual frames off
    a Docker attach stream can be as small as a few KB (matching whatever the
    tar process's own stdout writes happened to be), and should_cancel in
    particular is a job-tracker lookup that takes a lock. At tens of thousands
    of tiny frames per second that per-chunk overhead is itself a meaningful
    tax on throughput; batching it still leaves cancellation responsive to
    well under a second for any real transfer rate.
    """
    client = get_client()
    _ensure_helper_image(client)
    container = client.containers.create(
        DOCKER_HELPER_IMAGE,
        command=["sh", "-c", _archive_shell_command(compress, GZIP_LEVEL)],
        volumes={volume_name: {"bind": "/data", "mode": "ro"}},
        tty=False,
        log_config={"Type": "none"},
    )
    _CHECK_INTERVAL = 1024 * 1024
    pending = 0
    stream = None
    try:
        stream = client.api.attach(container.id, stdout=True, stderr=False, stream=True, logs=False)
        container.start()
        for chunk in stream:
            if chunk:
                pending += len(chunk)
                if pending >= _CHECK_INTERVAL:
                    if should_cancel():
                        raise BackupCancelled(f"Archiving of '{volume_name}' was cancelled")
                    if on_bytes:
                        on_bytes(pending)
                    pending = 0
                yield chunk
        if should_cancel():
            raise BackupCancelled(f"Archiving of '{volume_name}' was cancelled")
        if pending and on_bytes:
            on_bytes(pending)
        result = container.wait()
        status = result.get("StatusCode", 0) if isinstance(result, dict) else result
        if status != 0:
            raise RuntimeError(f"Volume archive helper container for '{volume_name}' exited with status {status}")
    finally:
        # Close our end of the attach stream first: on a cancel the tar is
        # still writing, and with nobody reading the stream Docker can't
        # finish the container - the remove below then blocks until the
        # client timeout (several minutes, the job hangs at "wird abgebrochen").
        if stream is not None and hasattr(stream, "close"):
            try:
                stream.close()
            except Exception:  # noqa: BLE001
                pass
        try:
            container.remove(force=True)
        except Exception:  # noqa: BLE001
            pass


def backup_volume_to_file(volume_name: str, dest_tar_gz: Path, should_cancel: ShouldCancel = _never_cancel,
                           on_bytes: BytesCallback = None) -> None:
    """Tar up a named Docker volume's contents into a local file."""
    dest_tar_gz.parent.mkdir(parents=True, exist_ok=True)
    with open(dest_tar_gz, "wb") as f:
        for chunk in iter_volume_tar_chunks(volume_name, should_cancel=should_cancel, on_bytes=on_bytes):
            f.write(chunk)


def stream_volume_to_target(volume_name: str, target_type: str, config_json: str, relative_path: str,
                             should_cancel: ShouldCancel = _never_cancel, on_bytes: BytesCallback = None) -> None:
    """Tar up a named Docker volume's contents and upload it straight to a
    storage target, without ever writing the archive to local disk. Note:
    this bypasses DBM_ENCRYPTION_KEY at-rest encryption entirely, since that
    only ever applies to files that get written locally first - only use this
    for targets you trust on their own (private LAN NAS, server-side
    encryption, etc.)."""
    from app import storage_sync
    storage_sync.stream_upload_to_target(target_type, config_json, relative_path,
                                          iter_volume_tar_chunks(volume_name, should_cancel=should_cancel,
                                                                  on_bytes=on_bytes))


def _bind_source_is_file(client, source: str) -> bool:
    """Whether a bind-mount source on the Docker HOST is a single file.

    The source path is a host path - when DBM runs in a container it usually
    does not exist in our own filesystem, so Path(source).is_file() would be
    False for every single-file bind mount (e.g. a ./config.yml mounted into
    the app). Restoring such a backup elsewhere then recreated the file as a
    directory and the container failed to read its config. Only the Docker
    daemon can see the host path, so ask a tiny helper container instead."""
    local = Path(source)
    if local.exists():
        return local.is_file()
    try:
        _ensure_helper_image(client)
        out = client.containers.run(
            DOCKER_HELPER_IMAGE,
            command=["sh", "-c", "if [ -d /data ]; then echo dir; else echo file; fi"],
            volumes={source: {"bind": "/data", "mode": "ro"}},
            remove=True,
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("Konnte Typ des Bind-Mounts '%s' nicht bestimmen: %s", source, exc)
        return False
    if isinstance(out, (bytes, str)):
        text = out.decode(errors="replace") if isinstance(out, bytes) else out
        return text.strip() == "file"
    return False


def _volume_info(client, volume_name: str) -> dict:
    """Driver, labels and options of a named volume, so a restore on another
    host recreates it the same way (e.g. the com.docker.compose.* labels that
    let `docker compose up` adopt the restored volume instead of warning that
    it "was not created by Docker Compose")."""
    try:
        attrs = client.volumes.get(volume_name).attrs
    except Exception:  # noqa: BLE001
        return {}
    if not isinstance(attrs, dict):
        return {}
    info = {"Driver": attrs.get("Driver") if isinstance(attrs.get("Driver"), str) else "local"}
    for key in ("Labels", "Options"):
        if isinstance(attrs.get(key), dict) and attrs[key]:
            info[key] = attrs[key]
    return info


def _ensure_helper_image(client) -> None:
    """Zieht das Helper-Image wenn es lokal nicht vorhanden ist."""
    try:
        client.images.get(DOCKER_HELPER_IMAGE)
    except Exception:  # noqa: BLE001
        logger.info("Helper-Image %s nicht lokal vorhanden, wird gezogen …", DOCKER_HELPER_IMAGE)
        client.images.pull(DOCKER_HELPER_IMAGE)


_CLEAR_DATA = "find /data -mindepth 1 -maxdepth 1 -exec rm -rf {} + && "


def _extract_into(volume_or_path: str, archive: Path, tar_flags: str, clear: bool = False) -> None:
    """Extracts a backup archive into a named volume (or host path) through a
    helper container. clear=True empties it first, so the result is exactly
    the backed-up state (files created after the backup don't survive) -
    what a point-in-time restore over existing data needs."""
    client = get_client()
    _ensure_helper_image(client)
    src_dir = archive.parent.resolve()
    extract = f"tar {tar_flags} /backup/{archive.name} -C /data"
    command = ["sh", "-c", _CLEAR_DATA + extract] if clear else extract.split(" ")
    client.containers.run(
        DOCKER_HELPER_IMAGE,
        command=command,
        volumes={
            volume_or_path: {"bind": "/data", "mode": "rw"},
            container_path_to_host(src_dir): {"bind": "/backup", "mode": "ro"},
        },
        remove=True,
    )


def restore_volume_from_file(volume_name: str, src_tar_gz: Path, clear: bool = False) -> None:
    _extract_into(volume_name, src_tar_gz, "xzf", clear)


def restore_volume_from_tar(volume_name: str, src_tar: Path, clear: bool = False) -> None:
    """Wie restore_volume_from_file, aber für unkomprimierte .tar (restic dump)."""
    _extract_into(volume_name, src_tar, "xf", clear)


def backup_container(container_id_or_name: str, *args, **kwargs) -> BackupResult:
    """Container sichern und das Ergebnis (falls eingeschaltet) an NetPulse melden."""
    started = time.monotonic()
    try:
        result = _backup_container(container_id_or_name, *args, **kwargs)
    except Exception as exc:
        _report_async(str(container_id_or_name), "failed", str(exc), None, time.monotonic() - started)
        raise
    status = "cancelled" if result.cancelled else ("ok" if result.ok else "failed")
    _report_async(result.name, status, result.error, result.size_bytes if result.ok else None, time.monotonic() - started)
    return result


def _report_async(name: str, status: str, error, size, duration) -> None:
    # Im Hintergrund: ein nicht erreichbares NetPulse soll das Backup nicht aufhalten
    threading.Thread(target=netpulse.report, args=(name, status, error, size, round(duration, 1)),
                     daemon=True, name=f"netpulse-report-{name}").start()


def _backup_container(container_id_or_name: str, dest_root: Path = BACKUPS_DIR,
                      on_progress: ProgressCallback = _noop_progress,
                      stream_target: Optional[StreamTarget] = None,
                      should_cancel: ShouldCancel = _never_cancel,
                      stop_container: bool = False,
                      on_bytes: BytesCallback = None,
                      on_upload_bytes: BytesCallback = None,
                      on_log: LogCallback = None,
                      backup_mode: str = "full",
                      synthetic_full_every: int = 0) -> BackupResult:
    def _log(msg: str) -> None:
        if on_log:
            on_log(msg)

    incremental = backup_mode == "incremental"
    fallback_sync_target_id: Optional[int] = None
    if incremental and stream_target and not restic_engine.is_available():
        # Without restic a streaming target can't hold a chain (no way to
        # combine data there) - keep the chain in the local repository and
        # upload every member to that target instead.
        fallback_sync_target_id = stream_target[2]
        stream_target = None
        _log("Inkrementell ohne restic: Kette im lokalen Backup-Speicher, Upload danach aufs Ziel")

    client = get_client()
    container = client.containers.get(container_id_or_name)
    attrs = container.attrs
    name = container.name
    # Unique per container: a synthetic full may already hold this second
    ts = chain._timestamp_after(dest_root / sanitize_name(name))
    backup_dir = dest_root / sanitize_name(name) / ts

    if stream_target is not None:
        # The target's folders may be being tidied up right now (renames only,
        # seconds to minutes): wait before touching the container or target.
        from app import target_layout
        try:
            target_layout.wait_ready(json.loads(stream_target[1] or "{}"), should_cancel=should_cancel,
                                     on_log=on_log)
        except BackupCancelled as exc:
            return BackupResult(ok=False, name=name, path=backup_dir, error=str(exc), cancelled=True)
        except target_layout.TargetBusy as exc:
            _log(f"FEHLER: {exc}")
            return BackupResult(ok=False, name=name, path=backup_dir, error=str(exc))

    volume_mounts = [m for m in attrs.get("Mounts", []) if m.get("Type") == "volume"]
    bind_mounts = [
        m for m in attrs.get("Mounts", [])
        if m.get("Type") == "bind" and _should_backup_bind_mount(m.get("Source", ""))
    ]
    encrypt = encryption.is_enabled()
    # Only actually stop/restart if it's running to begin with - stopping an
    # already-stopped container would just be a no-op that restarts it
    # unexpectedly (the user may have stopped it deliberately).
    should_stop = stop_container and attrs.get("State", {}).get("Status") == "running"
    container_stopped = False
    # NetPulse-Pause, solange der Container gestoppt ist (keine Fehlalarme während des Backups)
    np_pause = None
    # inspect+networks, image, finalize, one per volume, one per bind mount, optional encrypt, optional stop+restart
    total_steps = 3 + len(volume_mounts) + len(bind_mounts) + (1 if encrypt else 0) + (2 if should_stop else 0)

    # Restic is used when stream_target is configured AND the restic binary is
    # available.  Falls back to the old raw-tar-stream path transparently when
    # restic is not installed (e.g. in unit-test environments).
    use_restic = stream_target is not None and restic_engine.is_available()
    restic_repo_url: Optional[str] = None
    restic_env: dict = {}
    restic_smb_conf: Optional[str] = None
    restic_lock = None
    restic_locked = False
    restic_snapshot_ids: dict = {}
    restic_stats: dict = {}  # "added": bytes really added to the repo (after dedup)
    restic_password: str = ""

    if use_restic:
        try:
            target_type_r, target_config_json_r, _target_id_r = stream_target
            target_config_r = json.loads(target_config_json_r)
            restic_password = restic_engine.get_password()
            restic_repo_url, restic_env, restic_smb_conf = restic_engine.repo_url_and_env(
                target_type_r, target_config_r, name
            )
            restic_lock = restic_engine.repo_lock(restic_repo_url)
            if not restic_lock.acquire(blocking=False):
                _log("Warte auf laufende Bereinigung dieses Restic-Repos "
                     "(Löschen einer älteren Sicherung läuft im Hintergrund) …")
                waited = 0
                # Poll instead of blocking forever, so the job stays cancellable
                while not restic_lock.acquire(timeout=5):
                    _check_cancel(should_cancel, "waiting for restic repo cleanup")
                    waited += 5
                    if waited % 300 == 0:
                        _log(f"Warte weiter auf die Bereinigung … ({waited // 60} Min)")
            restic_locked = True
            _log(f"Restic-Repo prüfen: {restic_repo_url}")
            restic_engine.init_repo_if_needed(restic_repo_url, restic_env, restic_password,
                                               on_log=on_log)
            _log("Restic-Repo bereit")
        except Exception as exc:  # noqa: BLE001
            logger.error("Restic-Init fehlgeschlagen, falle zurück auf Tar-Stream: %s", exc)
            _log(f"FEHLER Restic-Init: {exc} — falle zurück auf Tar-Stream")
            use_restic = False
            if restic_locked:
                restic_lock.release()
                restic_locked = False
            if restic_smb_conf:
                try:
                    restic_engine.rclone_backends.discard_conf(restic_smb_conf)
                except Exception:
                    pass
                restic_smb_conf = None
            if incremental:
                fallback_sync_target_id = stream_target[2]
                stream_target = None
                _log("Inkrementell: Kette im lokalen Backup-Speicher, Upload danach aufs Ziel")

    # Incremental chain in the local repository (restic targets are
    # incremental on their own: deduplicated, every snapshot a full state).
    chain_mode = incremental and not use_restic
    self_key = f"{sanitize_name(name)}/{ts}"
    level: Optional[str] = None
    chain_info: Optional[dict] = None
    parent_dir: Optional[Path] = None
    parent_meta: dict = {}
    manifests: list[dict] = []
    current_image_id = None
    if chain_mode:
        try:
            current_image_id = container.image.id
        except Exception:  # noqa: BLE001
            current_image_id = attrs.get("Image")
        parent = chain.find_parent(dest_root / sanitize_name(name))
        if parent:
            parent_dir, parent_meta = parent
            level = chain.LEVEL_INCREMENTAL
            chain_info = chain.incremental_chain_info(chain.backup_key(parent_dir), parent_meta, self_key)
            _log(f"Inkrementelles Backup auf Basis von {chain.backup_key(parent_dir)} "
                 f"(Kette {chain_info['id'][:8]}, Nr. {chain_info['seq']})")
        else:
            level = chain.LEVEL_FULL
            chain_info = chain.new_chain_info(self_key)
            _log("Initiales Vollbackup (neue Kette)")

    def _parent_manifest(rel: str) -> Optional[dict]:
        if parent_dir is None:
            return None
        if not chain.file_exists(parent_dir, rel):
            return {"entries": []}  # mount is new since the parent -> everything counts as changed
        return chain.read_manifest(parent_dir, rel)

    def _cleanup_remote_partial() -> None:
        """Remove any data already uploaded to the remote target for this failed run."""
        if use_restic and restic_repo_url and not restic_snapshot_ids:
            # Without a snapshot to forget there is no prune: restic keeps the
            # blocks an aborted run already uploaded, and the next run reuses
            # them, so its "neu" is far below its size. Say so in the log.
            _log("Hinweis: bereits hochgeladene Datenblöcke bleiben im Restic-Repository "
                 "und werden beim nächsten Lauf wiederverwendet (dessen \"neu\" fällt dann klein aus)")
        if use_restic and restic_repo_url:
            # restic may have been killed: its lock file would stay in the repo
            restic_engine.unlock_stale(restic_repo_url, restic_env, restic_password)
            if restic_snapshot_ids and restic_password:
                # Forget the volumes this run already finished, in one call and
                # without prune (their data blocks are reused by the next run;
                # a prune over SMB would hold the repo for a long time).
                try:
                    restic_engine.forget_snapshots(restic_repo_url, restic_env, restic_password,
                                                   list(restic_snapshot_ids.values()), prune=False)
                except Exception:
                    logger.exception("Partial restic snapshot cleanup failed for %s", name)
            if stream_target is not None:
                # First run of this container: drop the repo folder again
                restic_engine.cleanup_restic_repo_for_container(name, stream_target)
        if stream_target and not use_restic:
            # Plain-stream upload: delete the partial container dir from the remote target.
            try:
                t_type, t_cfg, _ = stream_target
                storage_sync.delete_from_target(t_type, t_cfg, f"{sanitize_name(name)}/{ts}")
            except Exception:
                logger.exception("Partial remote dir cleanup failed for %s", name)

    try:
        _check_cancel(should_cancel, "before start")
        backup_dir.mkdir(parents=True, exist_ok=False)
        _mark_in_progress(backup_dir)

        step = 1
        on_progress(step, f"Reading configuration for {name}", total_steps)
        _log(f"Lese Konfiguration für {name}")
        (backup_dir / "container.json").write_text(json.dumps(attrs, indent=2, default=str))

        network_settings = attrs.get("NetworkSettings", {}).get("Networks", {})
        networks_info = {}
        for net_name in network_settings.keys():
            if net_name in ("bridge", "host", "none"):
                continue
            try:
                net = client.networks.get(net_name)
                networks_info[net_name] = net.attrs
            except Exception:  # noqa: BLE001
                pass
        (backup_dir / "networks.json").write_text(json.dumps(networks_info, indent=2, default=str))

        step += 1
        on_progress(step, f"Saving image for {name}", total_steps)
        image_tag = attrs.get("Config", {}).get("Image")
        _log(f"Speichere Image: {image_tag or 'unbekannt'}")
        image_tar = backup_dir / "image.tar"
        image_size = 0
        reuse_image = (chain_mode and parent_dir is not None and current_image_id
                       and parent_meta.get("image_id") == current_image_id
                       and (parent_meta.get("chain") or {}).get("image_src"))
        if reuse_image:
            chain_info["image_src"] = parent_meta["chain"]["image_src"]
            _log(f"Image unverändert - verweise auf {chain_info['image_src']}")
        elif use_restic and incremental:
            # Image into the restic repo too: deduplicated, only changed layers use space
            on_progress(step, f"Restic: Sicherung Image {image_tag}", total_steps)

            def _image_chunks_r():
                nonlocal image_size
                for chunk in container.image.save(named=True):
                    image_size += len(chunk)
                    yield chunk

            sid, _n = restic_engine.backup_volume_from_stream(
                _image_chunks_r(), restic_repo_url, restic_env, restic_password,
                f"{sanitize_name(name)}/__image__", on_bytes=on_bytes, should_cancel=should_cancel,
                on_upload_bytes=on_upload_bytes, on_log=on_log, stats=restic_stats,
            )
            restic_snapshot_ids["__image__"] = sid
        elif stream_target:
            # Stream image directly to storage target — no local copy needed.
            # Applies to both restic and plain-stream modes: restic only handles
            # volumes/binds, the image is always streamed separately.
            target_type_s, target_config_json_s, _tid = stream_target
            relative_image = f"{sanitize_name(name)}/{ts}/image.tar"

            def _image_chunks():
                nonlocal image_size
                for chunk in container.image.save(named=True):
                    _check_cancel(should_cancel, "saving image")
                    image_size += len(chunk)
                    if on_bytes:
                        on_bytes(len(chunk))
                    yield chunk

            storage_sync.stream_upload_to_target(
                target_type_s, target_config_json_s, relative_image, _image_chunks()
            )
        else:
            with open(image_tar, "wb") as f:
                for chunk in container.image.save(named=True):
                    _check_cancel(should_cancel, "saving image")
                    if on_bytes:
                        on_bytes(len(chunk))
                    f.write(chunk)
            image_size = image_tar.stat().st_size
        _log(f"Image gespeichert ({fmtbytes(image_size)})")

        if should_stop:
            step += 1
            _check_cancel(should_cancel, f"before stopping {name}")
            on_progress(step, f"Stopping {name} for a consistent backup", total_steps)
            np_pause = netpulse.pause([name], "Backup")
            if np_pause:
                _log("NetPulse: Überwachung für diesen Container pausiert")
            _log(f"Container {name} wird gestoppt")
            container.stop()
            container_stopped = True
            _log(f"Container {name} gestoppt")

        volumes_dir = backup_dir / "volumes"
        volume_names = []
        volume_info = {}
        restic_data_bytes: int = 0
        for mount in volume_mounts:
            vol_name = mount["Name"]
            step += 1
            _check_cancel(should_cancel, f"before volume {vol_name}")
            volume_names.append(vol_name)
            info = _volume_info(client, vol_name)
            if info:
                volume_info[vol_name] = info
            vol_filename = f"{sanitize_name(vol_name)}.tar.gz"

            if chain_mode:
                on_progress(step, f"{'Inkrementell' if parent_dir else 'Voll'}: Volume {vol_name}", total_steps)
                manifest = chain.capture(
                    iter_volume_tar_chunks(vol_name, should_cancel=should_cancel, on_bytes=on_bytes,
                                           compress=False),
                    volumes_dir / vol_filename, self_key,
                    _parent_manifest(f"volumes/{sanitize_name(vol_name)}{chain.MANIFEST_SUFFIX}"),
                    GZIP_LEVEL, should_cancel)
                chain.write_manifest(volumes_dir / f"{sanitize_name(vol_name)}{chain.MANIFEST_SUFFIX}", manifest)
                manifests.append(manifest)
                st = manifest["stats"]
                _log(f"Volume '{vol_name}': {st['changed_files']} geändert/neu ({fmtbytes(st['changed_bytes'])}), "
                     f"{st['unchanged_files']} unverändert, {st['deleted']} gelöscht")
            elif use_restic:
                on_progress(step, f"Restic: Sicherung Volume {vol_name}", total_steps)
                tag = f"{sanitize_name(name)}/{sanitize_name(vol_name)}"
                _log(f"Starte restic backup für Volume '{vol_name}' (tag={tag})")
                snapshot_id, vol_bytes = restic_engine.backup_volume_from_stream(
                    iter_volume_tar_chunks(vol_name, should_cancel=should_cancel, compress=False),
                    restic_repo_url, restic_env, restic_password, tag,
                    on_bytes=on_bytes, should_cancel=should_cancel,
                    on_upload_bytes=on_upload_bytes, on_log=on_log, stats=restic_stats,
                )
                restic_snapshot_ids[vol_name] = snapshot_id
                restic_data_bytes += vol_bytes
                _log(f"Snapshot {snapshot_id[:8]} für '{vol_name}' erstellt")
            elif stream_target:
                target_type, target_config_json, _target_id = stream_target
                on_progress(step, f"Streaming volume {vol_name} to storage target", total_steps)
                relative_path = f"{sanitize_name(name)}/{ts}/volumes/{vol_filename}"
                stream_volume_to_target(vol_name, target_type, target_config_json, relative_path,
                                        should_cancel=should_cancel, on_bytes=on_bytes)
            else:
                on_progress(step, f"Archiving volume {vol_name}", total_steps)
                backup_volume_to_file(vol_name, volumes_dir / vol_filename, should_cancel=should_cancel,
                                       on_bytes=on_bytes)

        binds_dir = backup_dir / "binds"
        bind_mounts_meta = []
        for mount in bind_mounts:
            source = mount["Source"]
            destination = mount["Destination"]
            step += 1
            _check_cancel(should_cancel, f"before bind mount {destination}")
            bind_filename = f"{sanitize_name(destination)}.tar.gz"
            bind_mounts_meta.append({
                "source": source,
                "destination": destination,
                "filename": bind_filename,
                "rw": mount.get("RW", True),
                "is_file": _bind_source_is_file(client, source),
            })

            if chain_mode:
                on_progress(step, f"{'Inkrementell' if parent_dir else 'Voll'}: Bind-Mount {destination}", total_steps)
                manifest = chain.capture(
                    iter_volume_tar_chunks(source, should_cancel=should_cancel, on_bytes=on_bytes,
                                           compress=False),
                    binds_dir / bind_filename, self_key,
                    _parent_manifest(f"binds/{sanitize_name(destination)}{chain.MANIFEST_SUFFIX}"),
                    GZIP_LEVEL, should_cancel)
                chain.write_manifest(binds_dir / f"{sanitize_name(destination)}{chain.MANIFEST_SUFFIX}", manifest)
                manifests.append(manifest)
                st = manifest["stats"]
                _log(f"Bind-Mount '{destination}': {st['changed_files']} geändert/neu "
                     f"({fmtbytes(st['changed_bytes'])}), {st['unchanged_files']} unverändert, "
                     f"{st['deleted']} gelöscht")
            elif use_restic:
                on_progress(step, f"Restic: Sicherung Bind-Mount {destination}", total_steps)
                bind_key = sanitize_name(destination)
                tag = f"{sanitize_name(name)}/bind_{bind_key}"
                _log(f"Starte restic backup für Bind-Mount '{destination}'")
                try:
                    snapshot_id, bind_bytes = restic_engine.backup_volume_from_stream(
                        iter_volume_tar_chunks(source, should_cancel=should_cancel, compress=False),
                        restic_repo_url, restic_env, restic_password, tag,
                        on_bytes=on_bytes, should_cancel=should_cancel,
                        on_upload_bytes=on_upload_bytes, on_log=on_log, stats=restic_stats,
                    )
                    restic_snapshot_ids[f"bind_{bind_key}"] = snapshot_id
                    restic_data_bytes += bind_bytes
                    _log(f"Snapshot {snapshot_id[:8]} für Bind-Mount '{destination}' erstellt")
                except BackupCancelled:
                    raise
                except Exception as exc:
                    logger.warning("Bind-Mount '%s' übersprungen: %s", destination, exc)
                    _log(f"Bind-Mount '{destination}' übersprungen: {exc}")
            elif stream_target:
                target_type, target_config_json, _target_id = stream_target
                on_progress(step, f"Streaming bind mount {destination} to storage target", total_steps)
                relative_path = f"{sanitize_name(name)}/{ts}/binds/{bind_filename}"
                stream_volume_to_target(source, target_type, target_config_json, relative_path,
                                        should_cancel=should_cancel, on_bytes=on_bytes)
            else:
                on_progress(step, f"Archiving bind mount {destination}", total_steps)
                backup_volume_to_file(source, binds_dir / bind_filename, should_cancel=should_cancel,
                                       on_bytes=on_bytes)

        if container_stopped:
            step += 1
            on_progress(step, f"Starting {name} again", total_steps)
            _log(f"Container {name} wird wieder gestartet")
            container.start()
            container_stopped = False
            _log(f"Container {name} läuft wieder")
            if np_pause:
                netpulse.resume(np_pause)
                np_pause = None
                _log("NetPulse: Überwachung läuft nach kurzer Nachlaufzeit wieder")

        step += 1
        on_progress(step, "Finalizing", total_steps)
        meta = {
            "format_version": APP_BACKUP_FORMAT_VERSION,
            "backup_type": "container",
            "container_name": name,
            "image": image_tag,
            "volumes": volume_names,
            "volume_info": volume_info,
            "bind_mounts": bind_mounts_meta,
            "created_at": utcnow().isoformat() + "Z",
            "docker_api_version": client.version().get("ApiVersion"),
            "streamed_target_id": stream_target[2] if stream_target else None,
        }
        if use_restic:
            meta["backup_engine"] = "restic"
            meta["restic_repo_url"] = restic_repo_url
            meta["restic_snapshot_ids"] = restic_snapshot_ids
            meta["restic_data_bytes"] = restic_data_bytes
            meta["restic_added_bytes"] = restic_stats.get("added", 0)
            meta["restic_password"] = restic_password
            if incremental:
                meta["backup_level"] = "restic"
        if chain_mode:
            chain.finalize_depends(chain_info, manifests, self_key)
            meta["backup_level"] = level
            meta["chain"] = chain_info
            meta["image_id"] = current_image_id
            meta["data_as_of"] = meta["created_at"]
            meta["chain_stats"] = {
                k: sum(m["stats"].get(k, 0) for m in manifests)
                for k in ("files", "changed_files", "changed_bytes", "unchanged_files", "total_bytes", "deleted")
            }
            meta["checksums"] = chain.compute_checksums(backup_dir)
        (backup_dir / "meta.json").write_text(json.dumps(meta, indent=2))
        _clear_in_progress(backup_dir)

        if encrypt:
            step += 1
            on_progress(step, "Encrypting backup", total_steps)

            def encrypt_progress(label, idx, total):
                on_progress(step, label, total_steps)

            encryption.encrypt_directory_in_place(backup_dir, on_progress=encrypt_progress)

        # Restic in incremental mode also holds the image - count it like the
        # classic modes do, otherwise "neu" (image incl.) exceeds the size shown
        size = (restic_data_bytes + (image_size if "__image__" in restic_snapshot_ids else 0)
                if use_restic else dir_size_bytes(backup_dir))
        _log(f"Backup abgeschlossen ({fmtbytes(size)})")
        if use_restic:
            _log(f"Neu im Restic-Repository (nach Deduplizierung): {fmtbytes(restic_stats.get('added', 0))}")
        result = BackupResult(ok=True, name=name, path=backup_dir, size_bytes=size, containers=[name],
                              added_bytes=restic_stats.get("added") if use_restic else None,
                              streamed_target_id=stream_target[2] if stream_target else None,
                              level=meta.get("backup_level"),
                              chain_id=(chain_info or {}).get("id"),
                              depends_on=list((chain_info or {}).get("depends_on") or []),
                              data_as_of=meta["created_at"],
                              fallback_sync_target_id=fallback_sync_target_id,
                              restic_repo_url=restic_repo_url if use_restic else None,
                              restic_snapshot_ids=dict(restic_snapshot_ids) if use_restic else {})
        if (chain_mode and level == chain.LEVEL_INCREMENTAL and synthetic_full_every
                and chain_info["seq"] >= synthetic_full_every):
            result.synthetic, result.merged_keys = _make_synthetic_full(backup_dir, name, _log, should_cancel)
        return result
    except BackupCancelled as exc:
        _log(f"Backup abgebrochen: {exc}")
        shutil.rmtree(backup_dir, ignore_errors=True)
        _remove_empty_parents(backup_dir.parent, dest_root)
        _cleanup_remote_partial()
        return BackupResult(ok=False, name=name, path=backup_dir, error=str(exc), cancelled=True)
    except Exception as exc:  # noqa: BLE001
        logger.exception("Backup von %s fehlgeschlagen", name)
        # Don't leave a half-written backup directory (partial image.tar, etc.) behind.
        shutil.rmtree(backup_dir, ignore_errors=True)
        _cleanup_remote_partial()
        return BackupResult(ok=False, name=name, path=backup_dir, error=str(exc))
    finally:
        # No matter how we leave this function (cancelled mid-volume, a volume
        # archive raising, or anything else) - never leave the user's
        # container down because a backup failed partway through.
        if container_stopped:
            try:
                container.start()
            except Exception:  # noqa: BLE001
                logger.exception("Failed to restart container %s after backup", name)
        if np_pause:
            # Auch nach einem Fehler: NetPulse wieder überwachen lassen (läuft der Container nicht, meldet es das)
            netpulse.resume(np_pause)
        if restic_locked:
            restic_lock.release()
        if restic_smb_conf:
            try:
                restic_engine.rclone_backends.discard_conf(restic_smb_conf)
            except Exception:
                pass


def _make_synthetic_full(latest_dir: Path, name: str, _log, should_cancel: ShouldCancel):
    """Runs the synthetic full after an incremental. A failure here never
    fails the (already complete) incremental - the chain just keeps growing
    and the next run tries again."""
    try:
        _log(f"Kette hat das Limit erreicht - erstelle Synthetic Full im Backup-Speicher")
        merged = chain.chain_members(latest_dir)
        new_dir = chain.create_synthetic_full(latest_dir, on_log=_log, should_cancel=should_cancel,
                                              gzip_level=GZIP_LEVEL)
        new_meta = chain.read_meta(new_dir)
        _log(f"Synthetic Full erstellt: {chain.backup_key(new_dir)}")
        return BackupResult(ok=True, name=name, path=new_dir, size_bytes=dir_size_bytes(new_dir),
                            containers=[name], level=chain.LEVEL_SYNTHETIC,
                            chain_id=new_meta["chain"]["id"], depends_on=[],
                            data_as_of=new_meta.get("data_as_of")), merged
    except BackupCancelled:
        _log("Synthetic Full abgebrochen - Kette bleibt unverändert")
    except Exception as exc:  # noqa: BLE001
        logger.exception("Synthetic Full für %s fehlgeschlagen", name)
        _log(f"FEHLER Synthetic Full: {exc} - Kette bleibt unverändert, nächster Lauf versucht es erneut")
    return None, []


def list_landscape_containers(project_filter: Optional[str] = None,
                               name_contains: Optional[str] = None,
                               exclude_names: Optional[str] = None) -> list:
    client = get_client()
    containers = client.containers.list(all=True)
    if project_filter:
        containers = [
            c for c in containers
            if c.labels.get("com.docker.compose.project") == project_filter
        ]
    if name_contains:
        needle = name_contains.lower()
        containers = [c for c in containers if needle in c.name.lower()]
    if exclude_names:
        needles = [s.strip().lower() for s in exclude_names.split(",") if s.strip()]
        containers = [
            c for c in containers
            if not any(n in c.name.lower() for n in needles)
        ]
    return containers


def backup_landscape(dest_root: Path = BACKUPS_DIR, project_filter: Optional[str] = None,
                      name_contains: Optional[str] = None,
                      exclude_names: Optional[str] = None,
                      label: Optional[str] = None,
                      on_progress: ProgressCallback = _noop_progress,
                      stream_target: Optional[StreamTarget] = None,
                      should_cancel: ShouldCancel = _never_cancel,
                      stop_containers: bool = False,
                      on_bytes: BytesCallback = None,
                      on_upload_bytes: BytesCallback = None,
                      on_log: LogCallback = None,
                      backup_mode: str = "full",
                      synthetic_full_every: int = 0) -> BackupResult:
    # list_landscape_containers may raise (e.g. Docker socket timeout) — landscape_dir
    # must NOT be created before this call so there is nothing to clean up on failure.
    containers = list_landscape_containers(project_filter, name_contains, exclude_names)
    ts = _timestamp()
    landscape_name = label or project_filter or name_contains or "landscape"
    landscape_dir = dest_root / "_landscapes" / sanitize_name(landscape_name) / ts
    landscape_dir.mkdir(parents=True, exist_ok=True)
    _mark_in_progress(landscape_dir)

    chain_kwargs = ({"backup_mode": backup_mode, "synthetic_full_every": synthetic_full_every}
                    if backup_mode != "full" else {})
    member_names = []
    member_results = []
    errors = []
    cancelled = False
    total = max(len(containers), 1)
    # Bei gestoppten Containern die ganze Gruppe pausieren: z. B. ist Nextcloud auch dann gestört,
    # wenn gerade nur seine Datenbank gesichert wird
    group_pause = netpulse.pause([c.name for c in containers], f"Backup {landscape_name}") if stop_containers else None
    try:
        for idx, c in enumerate(containers, start=1):
            if should_cancel():
                cancelled = True
                break
            on_progress(idx, f"Backing up {c.name} ({idx}/{total})", total)
            result = backup_container(c.name, dest_root, stream_target=stream_target, should_cancel=should_cancel,
                                       stop_container=stop_containers, on_bytes=on_bytes,
                                       on_upload_bytes=on_upload_bytes, on_log=on_log, **chain_kwargs)
            member_names.append(result.name)
            member_results.append(result)
            if result.cancelled:
                cancelled = True
                break
            if not result.ok:
                errors.append(f"{result.name}: {result.error}")
                # Remove the partial member dir so it doesn't leave data garbage on disk.
                # backup_container() already does shutil.rmtree on its own dir when it
                # fails — this is a belt-and-suspenders guard for any edge case where
                # the dir was created but not cleaned up.
                if result.path and result.path.exists():
                    shutil.rmtree(result.path, ignore_errors=True)
            else:
                member_link = {"container_name": result.name, "backup_path": str(result.path)}
                if result.level:
                    member_link["backup_level"] = result.level
                if result.synthetic is not None:
                    # Created in the same run - pruned together with this group backup
                    member_link["synthetic_path"] = str(result.synthetic.path)
                (landscape_dir / (result.name + ".json")).write_text(json.dumps(member_link))

        if cancelled:
            # Cancelled = nothing of this run stays: take back the members that
            # already finished and drop the group folder (no catalog entry).
            on_progress(total, "Abgebrochen - räume auf …", total)
            if on_log:
                on_log("Gruppen-Backup abgebrochen - bereits gesicherte Container dieses Laufs werden entfernt")
            for r in member_results:
                discard_result(r, stream_target, on_log)
            shutil.rmtree(landscape_dir, ignore_errors=True)
            _remove_empty_parents(landscape_dir.parent, dest_root)
            return BackupResult(
                ok=False, name=landscape_name, path=landscape_dir, error="Backup abgebrochen",
                containers=[], member_results=[], cancelled=True,
                streamed_target_id=stream_target[2] if stream_target else None,
            )

        meta = {
            "format_version": APP_BACKUP_FORMAT_VERSION,
            "backup_type": "landscape",
            "label": landscape_name,
            "members": member_names,
            "created_at": utcnow().isoformat() + "Z",
            "errors": errors,
        }
        (landscape_dir / "meta.json").write_text(json.dumps(meta, indent=2))
        _clear_in_progress(landscape_dir)

        if not cancelled and encryption.is_enabled():
            encryption.encrypt_directory_in_place(landscape_dir)

        size = dir_size_bytes(landscape_dir)
        ok = len(errors) == 0 and not cancelled
        return BackupResult(
            ok=ok, name=landscape_name, path=landscape_dir, size_bytes=size,
            error="Backup abgebrochen" if cancelled else ("; ".join(errors) if errors else None),
            containers=member_names, member_results=member_results,
            streamed_target_id=stream_target[2] if stream_target else None,
            cancelled=cancelled,
        )
    except Exception:
        # Unexpected exception after landscape_dir was already created — clean up
        # so no orphaned directory is left on disk without a DB record.
        shutil.rmtree(landscape_dir, ignore_errors=True)
        raise
    finally:
        netpulse.resume(group_pause)


IN_PROGRESS_MARKER = ".dbm-in-progress"


def _mark_in_progress(d: Path) -> None:
    """Marks a backup folder as "being written". It is removed once the run
    finished; a folder that still has it after a restart of the app is the
    rest of an interrupted run (see cleanup_interrupted_runs)."""
    try:
        (d / IN_PROGRESS_MARKER).write_text(utcnow().isoformat() + "Z")
    except OSError:
        logger.warning("Markierung in %s konnte nicht geschrieben werden", d)


def _clear_in_progress(d: Path) -> None:
    try:
        (d / IN_PROGRESS_MARKER).unlink()
    except FileNotFoundError:
        pass


def _result_from_folder(d: Path) -> "BackupResult":
    """A finished container backup folder as a BackupResult, enough for
    discard_result (its restic snapshots come from an unencrypted meta.json)."""
    meta = {}
    try:
        meta = json.loads((d / "meta.json").read_text())
    except Exception:  # noqa: BLE001
        pass
    return BackupResult(ok=True, name=meta.get("container_name") or d.parent.name, path=d,
                        streamed_target_id=meta.get("streamed_target_id"),
                        restic_repo_url=meta.get("restic_repo_url") if meta.get("backup_engine") == "restic" else None,
                        restic_snapshot_ids=dict(meta.get("restic_snapshot_ids") or {}))


def find_interrupted_runs(dest_root: Path) -> list[Path]:
    """Folders still marked "in progress". Call at startup before any backup
    can start, so a run of this process is never mistaken for a leftover."""
    if not dest_root.exists():
        return []
    markers = list(dest_root.glob(f"_landscapes/*/*/{IN_PROGRESS_MARKER}"))
    markers += [m for m in dest_root.glob(f"*/*/{IN_PROGRESS_MARKER}") if m.parts[-3] != "_landscapes"]
    return [m.parent for m in markers]


def cleanup_interrupted_runs(dest_root: Path, dirs: list[Path], known_paths: set,
                             resolve_target: Callable[[Optional[int]], Optional[StreamTarget]] = lambda _id: None
                             ) -> list[str]:
    """Removes what a backup run left behind when the app was stopped or
    restarted in the middle of it (e.g. to get out of a hanging cancel): the
    folders from find_interrupted_runs, plus - for a group backup - the
    members it had already finished (and their restic snapshots). Folders
    the catalog knows are never touched. Returns the removed folders."""
    removed = []
    known = {str(Path(p)) for p in known_paths}
    for d in dirs:
        if str(d) in known or not (d / IN_PROGRESS_MARKER).exists():
            continue
        if d.parent.parent.name == "_landscapes":
            for link in d.glob("*.json"):
                if link.name == "meta.json":
                    continue
                try:
                    info = json.loads(link.read_text())
                    member = Path(info["backup_path"])
                except Exception:  # noqa: BLE001
                    continue
                if str(member) in known or not member.exists():
                    continue
                if dest_root.resolve() not in member.resolve().parents:
                    continue
                r = _result_from_folder(member)
                if info.get("synthetic_path"):
                    r.synthetic = BackupResult(ok=True, name=r.name, path=Path(info["synthetic_path"]))
                discard_result(r, resolve_target(r.streamed_target_id))
                removed.append(str(member))
        shutil.rmtree(d, ignore_errors=True)
        _remove_empty_parents(d.parent, dest_root)
        removed.append(str(d))
    for p in removed:
        logger.info("Rest eines unterbrochenen Backups entfernt: %s", p)
    return removed


def _remove_empty_parents(d: Path, stop: Path) -> None:
    """Removes now-empty folders up to (not including) stop, e.g. the
    "_landscapes/<name>" folder a cancelled first run would leave behind."""
    try:
        stop = stop.resolve()
        d = d.resolve()
        while d != stop and stop in d.parents and d.is_dir() and not any(d.iterdir()):
            d.rmdir()
            d = d.parent
    except OSError:
        pass


def discard_result(result: "BackupResult", stream_target: Optional[StreamTarget] = None,
                   on_log: LogCallback = None) -> None:
    """Takes back everything a finished container backup of this run wrote:
    its restic snapshots or streamed files on the target, a synthetic full
    created right after it and its local folder. Used when a group backup is
    cancelled after some members already finished. Best-effort."""
    if result is None or result.cancelled or not result.ok or not result.path:
        return
    name = result.name
    if result.restic_repo_url:
        if result.restic_snapshot_ids and stream_target is not None:
            _forget_result_snapshots(result, stream_target)
    elif stream_target is not None and result.streamed_target_id is not None:
        try:
            t_type, t_cfg, _tid = stream_target
            storage_sync.delete_from_target(t_type, t_cfg, f"{sanitize_name(name)}/{Path(result.path).name}")
        except Exception:  # noqa: BLE001
            logger.exception("Gestreamte Daten von %s konnten nicht entfernt werden", name)
    for p in ([result.synthetic.path] if result.synthetic is not None and result.synthetic.path else []) + [result.path]:
        p = Path(p)
        shutil.rmtree(p, ignore_errors=True)
        _remove_empty_parents(p.parent, p.parent.parent)
    if on_log:
        on_log(f"Entfernt: {name}/{Path(result.path).name}")


def _forget_result_snapshots(result: "BackupResult", stream_target: StreamTarget) -> None:
    name = result.name
    try:
        t_type, t_cfg, _tid = stream_target
        repo_url, env, smb_conf = restic_engine.repo_url_and_env(t_type, json.loads(t_cfg or "{}"), name)
        try:
            # No prune: the data blocks are reused by the next run, and a
            # prune over SMB would hold the repo for a long time.
            restic_engine.forget_snapshots(repo_url, env, restic_engine.get_password(),
                                           list(result.restic_snapshot_ids.values()), prune=False)
        finally:
            if smb_conf:
                restic_engine.rclone_backends.discard_conf(smb_conf)
        restic_engine.cleanup_restic_repo_for_container(name, stream_target)
    except Exception:  # noqa: BLE001
        logger.exception("Restic-Snapshots von %s konnten nicht entfernt werden", name)


def delete_backup(path: Path) -> None:
    p = Path(path)
    if not p.exists():
        return
    if BACKUPS_DIR.resolve() not in p.resolve().parents and p.resolve() != BACKUPS_DIR.resolve():
        raise ValueError("Refusing to delete path outside of backups directory")
    shutil.rmtree(p)
