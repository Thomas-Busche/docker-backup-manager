"""
Inkrementelle, deduplizierte und verschlüsselte Volume-Sicherung mit restic.

Wird eingesetzt wenn bei einem Backup ein stream_target (stream_volumes_target_id)
konfiguriert ist – ersetzt das bisherige rohe Tar-Streaming durch ein restic-Repo
auf dem Ziel, das deduplizierung, Inkrementalität und eingebaute Verschlüsselung
liefert.

Restic-Repo-Layout pro Container:
  <target_root>/<container_name>/restic_repo/
      config
      data/
      index/
      keys/
      locks/
      snapshots/

Jedes Volume-/Bind-Backup erzeugt einen restic-Snapshot mit einem eindeutigen
Tag (z. B. "nextcloud/nextcloud_data"). Der Snapshot enthält eine einzige Datei
"data.tar" – den ungepackten Tar-Stream des Volumes. restic selbst übernimmt
Content-Defined Chunking, Dedup und AES-256-Verschlüsselung.
"""
from __future__ import annotations

import json
import logging
import os
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable, Iterator, Optional

from app import rclone_backends
from app.config import BASE_DIR

logger = logging.getLogger("dbm.restic_engine")

RESTIC_BIN = "restic"


def _fmtb(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024:
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024
    return f"{n:.1f} PB"


# ---------------------------------------------------------------------------
# Availability + password
# ---------------------------------------------------------------------------

def is_available() -> bool:
    """True wenn restic-Binary im PATH gefunden wurde."""
    return shutil.which(RESTIC_BIN) is not None


def get_password() -> str:
    """
    Restic-Repo-Passwort.

    Reihenfolge:
    1. DBM_ENCRYPTION_KEY   – bestehender At-Rest-Key wird als Restic-PW mitgenutzt
    2. DBM_RESTIC_PASSWORD  – eigener Restic-Key wenn At-Rest-Verschlüsselung getrennt gehalten werden soll
    3. Auto-generiert       – einmalig erzeugt, persistiert in /data/.restic_password

    So sind Restic-Repos auch ohne explizite Konfiguration sofort verschlüsselt.
    """
    pw = os.environ.get("DBM_ENCRYPTION_KEY") or os.environ.get("DBM_RESTIC_PASSWORD")
    if pw:
        return pw
    pw_path = BASE_DIR / ".restic_password"
    if pw_path.exists():
        return pw_path.read_text().strip()
    pw = secrets.token_hex(32)
    pw_path.write_text(pw)
    try:
        os.chmod(pw_path, 0o600)
    except OSError:
        pass
    logger.info("Restic-Passwort automatisch generiert und in %s gespeichert", pw_path)
    return pw


# ---------------------------------------------------------------------------
# rclone config helper for SMB backend
# ---------------------------------------------------------------------------

def _obscure_rclone_password(plain: str) -> str:
    """Gibt das rclone-obfuskierte Passwort zurück (benötigt für rclone.conf)."""
    result = subprocess.run(
        ["rclone", "obscure", plain], capture_output=True, text=True, timeout=10
    )
    if result.returncode != 0:
        raise RuntimeError(f"rclone obscure fehlgeschlagen: {result.stderr.strip()}")
    return result.stdout.strip()


def _write_smb_rclone_conf(config: dict) -> str:
    """
    Schreibt eine temporäre rclone.conf für einen SMB-Target und gibt den Pfad zurück.
    Der Aufrufer muss die Datei nach Abschluss des restic-Prozesses löschen.
    """
    obscured_pw = _obscure_rclone_password(config["password"])
    domain = config.get("domain", "").strip()
    port = int(config.get("port") or 445)
    lines = [
        "[dbm_smb]",
        "type = smb",
        f"host = {config['server']}",
        f"port = {port}",
        f"user = {config['username']}",
        f"pass = {obscured_pw}",
    ]
    if domain:
        lines.append(f"domain = {domain}")
    # Close idle TCP connections quickly so a stale/dropped SMB connection
    # doesn't silently block rclone forever.
    lines.append("idle_timeout = 1m")
    conf_text = "\n".join(lines) + "\n"
    tmp_dir = BASE_DIR / ".tmp"
    tmp_dir.mkdir(exist_ok=True)
    tmp_path = tmp_dir / f"rclone_restic_{secrets.token_hex(8)}.conf"
    tmp_path.write_text(conf_text)
    try:
        os.chmod(tmp_path, 0o600)
    except OSError:
        pass
    return str(tmp_path)


# ---------------------------------------------------------------------------
# Repo URL + environment
# ---------------------------------------------------------------------------

def _safe(name: str) -> str:
    return "".join(c if c.isalnum() or c in "-_." else "_" for c in name)


def repo_url_and_env(
    target_type: str, config: dict, container_name: str
) -> tuple[str, dict, Optional[str]]:
    """
    Gibt (repo_url, env_dict, smb_conf_path_oder_None) zurück.

    smb_conf_path ist eine temporäre rclone.conf die nach dem restic-Aufruf
    gelöscht werden muss; für alle anderen Target-Typen ist es None.

    Unterstützte Typen: local_path, smb, s3, rclone
    """
    safe = _safe(container_name)
    env: dict = {}
    smb_conf_path: Optional[str] = None

    if target_type == "local_path":
        repo = str(Path(config["path"]) / safe / "restic_repo")

    elif target_type == "smb":
        # Users sometimes type Windows-style paths ("Backup\\Clients"); rclone needs "/".
        share = config["share"].replace("\\", "/").strip("/")
        base = config.get("base_path", "").replace("\\", "/").strip("/")
        parts = [p for p in [share, base, safe, "restic_repo"] if p]
        repo = "rclone:dbm_smb:" + "/".join(parts)
        smb_conf_path = _write_smb_rclone_conf(config)
        env["RCLONE_CONFIG"] = smb_conf_path

    elif target_type == "s3":
        endpoint = config.get("endpoint_url", "").strip().rstrip("/")
        bucket = config["bucket"]
        prefix = config.get("prefix", "").strip("/")
        base_parts = [p for p in [prefix, safe, "restic_repo"] if p]
        if endpoint:
            repo = f"s3:{endpoint}/{bucket}/" + "/".join(base_parts)
            if config.get("region"):
                # e.g. Backblaze/Hetzner/R2 - restic otherwise guesses the
                # region via GetBucketLocation, which not every provider answers.
                env["AWS_DEFAULT_REGION"] = config["region"]
        else:
            region = config.get("region", "us-east-1") or "us-east-1"
            repo = f"s3:s3.amazonaws.com/{bucket}/" + "/".join(base_parts)
            env["AWS_DEFAULT_REGION"] = region
        env["AWS_ACCESS_KEY_ID"] = config["access_key"]
        env["AWS_SECRET_ACCESS_KEY"] = config["secret_key"]

    elif target_type == "rclone":
        remote = config["remote"]
        remote_path = config.get("remote_path", "").strip("/")
        base_parts = [p for p in [remote_path, safe, "restic_repo"] if p]
        repo = f"rclone:{remote}:" + "/".join(base_parts)
        # restic spawns rclone itself; without this it looks for
        # ~/.config/rclone/rclone.conf and can't find the configured remote.
        from app.storage_sync import RCLONE_CONFIG_PATH
        env["RCLONE_CONFIG"] = RCLONE_CONFIG_PATH

    elif rclone_backends.is_managed(target_type):
        # SFTP, WebDAV, FTP, Azure, Dropbox, ... configured in the UI: restic
        # talks to them through rclone with a generated temp rclone.conf,
        # which the caller removes afterwards (same contract as for SMB).
        smb_conf_path, rclone_config = rclone_backends.write_conf(target_type, config)
        base_parts = [p for p in [rclone_config["remote_path"], safe, "restic_repo"] if p]
        repo = f"rclone:{rclone_config['remote']}:" + "/".join(base_parts)
        env["RCLONE_CONFIG"] = smb_conf_path

    else:
        raise ValueError(
            f"Restic unterstützt diesen Zieltyp nicht: '{target_type}' "
            "(nicht für Google Drive und OneDrive)"
        )

    return repo, env, smb_conf_path


def _full_env(env: dict, password: str) -> dict:
    return {**os.environ, **env, "RESTIC_PASSWORD": password}


# ---------------------------------------------------------------------------
# Network upload monitor (reads /proc/net/dev TX bytes from container)
# ---------------------------------------------------------------------------

def _net_tx_bytes() -> Optional[int]:
    """Total TX bytes across all non-loopback interfaces from /proc/net/dev."""
    try:
        with open("/proc/net/dev") as f:
            total = 0
            for line in f.readlines()[2:]:
                parts = line.split(":")
                if len(parts) != 2:
                    continue
                if parts[0].strip() == "lo":
                    continue
                fields = parts[1].split()
                if len(fields) >= 9:
                    total += int(fields[8])  # TX bytes column
            return total
    except Exception:
        return None


def _start_upload_monitor(on_upload_bytes: Callable, stop_event: threading.Event) -> threading.Thread:
    """Starts a background thread sampling /proc/net/dev every second."""
    def _monitor():
        prev = _net_tx_bytes()
        while not stop_event.wait(1.0):
            curr = _net_tx_bytes()
            if prev is not None and curr is not None:
                delta = curr - prev
                if delta > 0:
                    on_upload_bytes(delta)
            prev = curr

    t = threading.Thread(target=_monitor, daemon=True)
    t.start()
    return t


# ---------------------------------------------------------------------------
# Core restic operations
# ---------------------------------------------------------------------------

_RESTIC_EXIT_WRONG_PASSWORD = 12
_RESTIC_EXIT_NO_REPO = 10  # restic >= 0.17: "repository does not exist" (no config file)


def _previous_passwords(current: str) -> list[str]:
    """Passwords this install may have used for restic repos before."""
    candidates = [os.environ.get("DBM_RESTIC_PASSWORD", "")]
    pw_path = BASE_DIR / ".restic_password"
    if pw_path.exists():
        candidates.append(pw_path.read_text().strip())
    seen, result = {current}, []
    for c in candidates:
        if c and c not in seen:
            seen.add(c)
            result.append(c)
    return result


def _add_current_password_as_key(repo_url: str, env: dict, password: str, _log) -> None:
    for old in _previous_passwords(password):
        check = subprocess.run([RESTIC_BIN, "-r", repo_url, "cat", "config", "--no-lock"],
                               capture_output=True, env=_full_env(env, old), timeout=60)
        if check.returncode != 0:
            continue
        fd, pw_file = tempfile.mkstemp(prefix="dbm-restic-pw-")
        try:
            with os.fdopen(fd, "w") as f:
                f.write(password)
            add = subprocess.run([RESTIC_BIN, "-r", repo_url, "key", "add", "--new-password-file", pw_file],
                                 capture_output=True, env=_full_env(env, old), timeout=120)
        finally:
            try:
                os.unlink(pw_file)
            except OSError:
                pass
        if add.returncode != 0:
            err = add.stderr.decode(errors="replace").strip()
            raise RuntimeError(f"restic key add fehlgeschlagen: {err}")
        logger.info("Aktuelles Passwort als zusätzlicher Schlüssel zu %s hinzugefügt", repo_url)
        _log("Repo mit früherem Passwort geöffnet, aktuelles Passwort als Schlüssel ergänzt")
        return
    raise RuntimeError(
        "Restic-Repo existiert, lässt sich aber mit dem aktuellen Passwort nicht öffnen "
        "(DBM_ENCRYPTION_KEY / DBM_RESTIC_PASSWORD geändert?). Früheren Schlüssel wieder setzen "
        "oder als DBM_RESTIC_PASSWORD hinterlegen."
    )


# One lock per repository inside this process: a backup (init + all its
# snapshots) and the cleanup of deleted backups (forget / purging the whole
# repo folder) must not interleave. Otherwise a cleanup still running from a
# deletion can purge a repo that a new backup has just created, or hold the
# exclusive prune lock so the new backup's restic exits right away.
_repo_locks: dict[str, threading.RLock] = {}
_repo_locks_guard = threading.Lock()

# restic waits this long for another process' lock instead of failing at once
RETRY_LOCK = "30m"


def repo_lock(repo_url: str) -> threading.RLock:
    with _repo_locks_guard:
        return _repo_locks.setdefault(repo_url, threading.RLock())


def snapshot_count(repo_url: str, env: dict, password: str) -> Optional[int]:
    """Number of snapshots in the repo, None if it doesn't exist / can't be read."""
    result = subprocess.run([RESTIC_BIN, "-r", repo_url, "snapshots", "--json", "--no-lock"],
                            capture_output=True, env=_full_env(env, password), timeout=120)
    if result.returncode != 0:
        return None
    try:
        return len(json.loads(result.stdout or b"[]") or [])
    except ValueError:
        return None


def _repo_missing(returncode: int, stderr: str) -> bool:
    """True when restic says there is no repo config at the location. restic
    >= 0.17 uses exit code 10; older versions exit with 1, so the message is
    checked too. Network/auth errors don't match and never cause a delete."""
    if returncode == _RESTIC_EXIT_NO_REPO:
        return True
    s = (stderr or "").lower()
    return ("unable to open config file" in s or "repository does not exist" in s
            or "is there a repository at the following location" in s)


def init_repo_if_needed(repo_url: str, env: dict, password: str,
                         on_log: Optional[Callable] = None) -> None:
    """Initialisiert das Restic-Repo wenn es noch nicht existiert."""
    def _log(msg):
        if on_log:
            on_log(msg)

    _log("Verbinde mit Restic-Repo …")
    result = subprocess.run(
        [RESTIC_BIN, "-r", repo_url, "snapshots", "--json", "--no-lock"],
        capture_output=True,
        env=_full_env(env, password),
        timeout=60,
    )
    if result.returncode == 0:
        _log("Repo vorhanden, verwende vorhandenes Repo (inkrementell)")
        _clear_foreign_locks(repo_url, env, password, _log)
        return
    stderr = result.stderr.decode(errors="replace") if isinstance(result.stderr, bytes) else str(result.stderr or "")
    if result.returncode == _RESTIC_EXIT_WRONG_PASSWORD or "wrong password" in stderr:
        # The repo exists but was created with another password - typically
        # the auto-generated one, before DBM_ENCRYPTION_KEY was set. Running
        # "init" would only fail with "config file already exists" (and the
        # backup silently fell back to an unencrypted tar stream). Instead
        # add the current password as an extra key, using the old one.
        _add_current_password_as_key(repo_url, env, password, _log)
        return
    if _repo_missing(result.returncode, stderr):
        # No config file = no usable repo. Whatever is still in the folder
        # (an earlier repo deleted only partly) would break the new one:
        # foreign locks/snapshots fail with "ciphertext verification failed".
        try:
            _delete_repo_folder(repo_url, env)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Reste im Repo-Ordner %s nicht gelöscht: %s", repo_url, exc)
    _log("Repo nicht gefunden, lege neues Repo an …")
    result = subprocess.run(
        [RESTIC_BIN, "-r", repo_url, "init"],
        capture_output=True,
        env=_full_env(env, password),
        timeout=120,
    )
    if result.returncode != 0:
        err = result.stderr.decode(errors='replace').strip()
        _log(f"FEHLER restic init: {err}")
        raise RuntimeError(f"restic init fehlgeschlagen: {err}")
    logger.info("Restic-Repo angelegt: %s", repo_url)
    _log("Neues Restic-Repo angelegt")
    _clear_foreign_locks(repo_url, env, password, _log)


def _clear_foreign_locks(repo_url: str, env: dict, password: str, _log) -> None:
    """Removes lock files restic can't decrypt. They are left over when a repo
    folder was deleted only partly (an aborted cleanup over SMB) and a new repo
    was created in the same place: every backup then fails with "unable to
    create lock in backend: ciphertext verification failed". Called while this
    app holds repo_lock(), so no backup/forget of ours is running on the repo."""
    probe = subprocess.run([RESTIC_BIN, "-r", repo_url, "list", "keys"],
                           capture_output=True, env=_full_env(env, password), timeout=120)
    err = probe.stderr.decode(errors="replace") if isinstance(probe.stderr, bytes) else str(probe.stderr or "")
    if probe.returncode == 0 or "ciphertext verification failed" not in err or "lock" not in err:
        return
    _log("Repo enthält unlesbare Sperrdateien (Reste eines früheren Repos) - werden entfernt")
    result = subprocess.run([RESTIC_BIN, "-r", repo_url, "unlock", "--remove-all"],
                            capture_output=True, env=_full_env(env, password), timeout=120)
    if result.returncode != 0:
        raise RuntimeError("Unlesbare Sperrdateien konnten nicht entfernt werden: "
                           + result.stderr.decode(errors="replace").strip())
    logger.warning("Fremde Sperrdateien in %s entfernt", repo_url)


def unlock_stale(repo_url: str, env: dict, password: str) -> None:
    """`restic unlock` after a restic process of ours was killed (cancel):
    removes only stale locks, i.e. the one the killed process left behind.
    Best-effort."""
    try:
        subprocess.run([RESTIC_BIN, "-r", repo_url, "unlock"], capture_output=True,
                       env=_full_env(env, password), timeout=120)
    except Exception as exc:  # noqa: BLE001
        logger.warning("restic unlock nach Abbruch fehlgeschlagen: %s", exc)


# Seconds without any stdout output before the restic process is considered
# hung and gets killed.  30 minutes is conservative enough for large volumes
# on slow NAS links while still catching a silently stalled SMB connection.
_RESTIC_HANG_TIMEOUT = 30 * 60


class BackupCancelled(Exception):
    """Raised (cooperatively - nothing preemptively interrupts a thread) when
    should_cancel() reports the user asked to stop. Lives here so restic's own
    cancel is the same exception backup_engine handles as a cancel, not as an
    error (a bind mount error is skipped - a cancel must stop the backup)."""


def backup_volume_from_stream(
    chunks: Iterator[bytes],
    repo_url: str,
    env: dict,
    password: str,
    tag: str,
    on_bytes=None,
    should_cancel=None,
    on_upload_bytes: Optional[Callable] = None,
    on_log: Optional[Callable] = None,
    stats: Optional[dict] = None,
) -> tuple[str, int]:
    """
    Streamt einen unkomprimierten Tar eines Volumes in ein Restic-Repo.
    Gibt (snapshot_id, total_bytes_processed) zurück — total_bytes_processed
    ist die tatsächliche unkomprimierte Datenmenge des Volumes (aus restic summary).

    chunks          – Iterator von Bytes (unkomprimierter Tar-Stream, kein gzip)
    tag             – wird am Snapshot gespeichert, z. B. "nextcloud/nextcloud_data"
    on_bytes        – Callback für Leserate (bytes aus Docker-Volume gelesen)
    on_upload_bytes – Callback für Uploadrate (bytes tatsächlich übers Netz übertragen)
    on_log          – Callback für Live-Log-Nachrichten in der UI
    """
    def _log(msg):
        if on_log:
            on_log(msg)

    proc = subprocess.Popen(
        [
            RESTIC_BIN, "-r", repo_url,
            "backup", "--retry-lock", RETRY_LOCK, "--stdin", "--stdin-filename", "data.tar",
            "--tag", tag, "--json",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=_full_env(env, password),
    )

    # Read stdout in a background thread so we can (a) collect it while stdin
    # is being written without deadlocking on a full pipe buffer, (b) track
    # the timestamp of the last output for the hang watchdog, and (c) forward
    # restic's JSON status/summary messages to the live log in real-time.
    stdout_lines: list[bytes] = []
    last_output_at: list[float] = [time.monotonic()]

    last_status_bucket: list[int] = [-1]

    def _read_stdout():
        for raw_line in proc.stdout:
            stdout_lines.append(raw_line)
            last_output_at[0] = time.monotonic()
            if on_log:
                line = raw_line.decode(errors="replace").strip()
                if not line:
                    continue
                try:
                    data = json.loads(line)
                    mtype = data.get("message_type", "")
                    if mtype == "status":
                        elapsed = int(data.get("seconds_elapsed", 0))
                        bucket = elapsed // 30
                        if bucket > 0 and bucket != last_status_bucket[0]:
                            last_status_bucket[0] = bucket
                            _log(f"restic läuft … {elapsed}s")
                    elif mtype == "summary":
                        added = data.get("data_added_packed", 0)
                        total = data.get("total_bytes_processed", 0)
                        sid = data.get("snapshot_id", "")[:8]
                        _log(
                            f"restic fertig: Snapshot {sid} — "
                            f"gelesen {_fmtb(total)}, neu auf NAS {_fmtb(added)}"
                        )
                    elif mtype == "error":
                        _log(f"restic FEHLER: {data.get('error', line)}")
                except json.JSONDecodeError:
                    if line.startswith("Fatal"):
                        _log(f"restic: {line}")

    stdout_thread = threading.Thread(target=_read_stdout, daemon=True)
    stdout_thread.start()

    stop_monitor = threading.Event()
    monitor_thread = None
    if on_upload_bytes is not None:
        monitor_thread = _start_upload_monitor(on_upload_bytes, stop_monitor)

    _REPORT_INTERVAL = 1024 * 1024  # on_bytes alle 1 MB aufrufen
    pending = 0
    try:
        for chunk in chunks:
            if should_cancel and should_cancel():
                proc.kill()
                raise BackupCancelled("Backup abgebrochen")
            proc.stdin.write(chunk)
            if on_bytes:
                pending += len(chunk)
                if pending >= _REPORT_INTERVAL:
                    on_bytes(pending)
                    pending = 0
        proc.stdin.close()
        if on_bytes and pending:
            on_bytes(pending)
    except BrokenPipeError:
        # restic quit before it had read all the data - report WHY instead of
        # a bare "Broken pipe" (lock held by a cleanup, repo gone, NAS error …)
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        stdout_thread.join(timeout=5)
        reason = proc.stderr.read().decode(errors="replace").strip()
        for raw in stdout_lines:
            try:
                data = json.loads(raw)
                if data.get("message_type") == "error":
                    reason = (reason + " " + str(data.get("error", ""))).strip()
            except ValueError:
                pass
        _log(f"restic FEHLER: {reason or 'ohne Meldung beendet'}")
        raise RuntimeError(f"restic hat sich vorzeitig beendet (Exit {proc.returncode}): "
                           f"{reason or 'keine Fehlermeldung'}") from None
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
        raise
    finally:
        stop_monitor.set()
        if monitor_thread is not None:
            monitor_thread.join(timeout=2)
        # Stop the data source right away (e.g. the helper container that
        # tars a bind mount) instead of whenever it gets garbage-collected
        close = getattr(chunks, "close", None)
        if close is not None:
            try:
                close()
            except Exception:  # noqa: BLE001
                logger.warning("Datenquelle ließ sich nicht schließen", exc_info=True)

    # Wait for restic to finish.  Poll in 5 s intervals so we can respond to
    # cancellation requests and detect a hung process without blocking forever.
    while True:
        try:
            proc.wait(timeout=5)
            break
        except subprocess.TimeoutExpired:
            if should_cancel and should_cancel():
                _log("Backup wird abgebrochen — restic wird beendet …")
                proc.kill()
                raise BackupCancelled("Backup abgebrochen")
            idle = time.monotonic() - last_output_at[0]
            if idle > _RESTIC_HANG_TIMEOUT:
                _log(
                    f"⚠️ restic hängt seit {int(idle // 60)} Min ohne Ausgabe — "
                    "Prozess wird abgebrochen (SMB-Verbindung unterbrochen?)"
                )
                proc.kill()
                raise RuntimeError(
                    f"restic backup hängt: kein Fortschritt seit {int(idle // 60)} Minuten — "
                    "Prozess abgebrochen. Mögliche Ursache: SMB-Verbindung zum NAS unterbrochen."
                )
            if idle > 60 and int(idle) % 60 < 5:
                _log(f"restic schreibt auf NAS … (letzte Aktivität vor {int(idle)}s)")
            logger.debug("restic läuft noch, letzte Ausgabe vor %.0fs", idle)

    stdout_thread.join(timeout=5)
    stderr = proc.stderr.read()
    code = proc.returncode

    if code != 0:
        raise RuntimeError(
            f"restic backup fehlgeschlagen: {stderr.decode(errors='replace').strip()}"
        )

    for raw in stdout_lines:
        line = raw.decode(errors="replace").strip()
        if not line:
            continue
        try:
            data = json.loads(line)
            if data.get("message_type") == "summary":
                sid = data.get("snapshot_id", "")
                if sid:
                    logger.info("Restic-Snapshot %s erstellt (tag=%s)", sid[:8], tag)
                    if stats is not None:
                        # What this snapshot really added to the repo after dedup (+compression)
                        stats["added"] = stats.get("added", 0) + int(
                            data.get("data_added_packed", data.get("data_added", 0)) or 0)
                    # total_bytes_processed = full uncompressed source size read by restic.
                    # This reflects the actual data volume being protected, not just the
                    # incremental delta (data_added_packed), which shrinks to near-zero for
                    # subsequent backups of mostly-unchanged data (e.g. a photo library).
                    return sid, data.get("total_bytes_processed", data.get("data_added_packed", 0))
        except json.JSONDecodeError:
            pass

    raise RuntimeError(
        "Restic-Snapshot-ID nicht in Ausgabe gefunden: "
        + b"".join(stdout_lines).decode(errors="replace")[:500]
    )


def _delete_repo_folder(repo_url: str, env: dict) -> None:
    """Löscht den gesamten Restic-Repo-Ordner auf dem Speicherziel.
    Wird aufgerufen wenn das Repo leer ist (keine Snapshots mehr übrig).
    Wirft RuntimeError bei echten Fehlern; gibt None zurück wenn der Ordner
    nicht existiert (kein Fehler — schon weg)."""
    if repo_url.startswith("rclone:"):
        # "rclone:remote:path" → rclone erwartet "remote:path"
        rclone_target = repo_url[len("rclone:"):]
        result = subprocess.run(
            ["rclone", "purge", rclone_target],
            capture_output=True,
            env={**os.environ, **env},
            # A repo of several GB over SMB has thousands of pack files - with
            # 2 minutes the purge was cut off halfway and left a broken folder
            timeout=3600,
        )
        if result.returncode != 0:
            stderr = result.stderr.decode(errors="replace").strip()
            # rclone exits with non-zero when the path doesn't exist — that's OK
            if "directory not found" in stderr.lower() or "object not found" in stderr.lower() or "not found" in stderr.lower():
                logger.info("Restic-Repo-Ordner nicht vorhanden (bereits gelöscht): %s", rclone_target)
                return
            raise RuntimeError(f"rclone purge fehlgeschlagen: {stderr}")
        logger.info("Restic-Repo-Ordner gelöscht: %s", rclone_target)
    elif not repo_url.startswith("s3:"):
        # Lokaler Pfad
        import shutil
        shutil.rmtree(repo_url, ignore_errors=True)
        logger.info("Lokaler Restic-Repo-Ordner gelöscht: %s", repo_url)
    # S3: Bucket-Pfad wird über rclone verwaltet — TODO wenn benötigt


def _repo_is_empty(repo_url: str, env: dict, password: str) -> bool:
    """Gibt True zurück wenn das Repo keine Snapshots mehr enthält."""
    result = subprocess.run(
        [RESTIC_BIN, "-r", repo_url, "snapshots", "--json", "--no-lock"],
        capture_output=True,
        env=_full_env(env, password),
        timeout=60,
    )
    if result.returncode != 0:
        return False
    try:
        return json.loads(result.stdout.decode()) == []
    except Exception:
        return False


def forget_snapshot(repo_url: str, env: dict, password: str, snapshot_id: str) -> None:
    """Löscht einen Restic-Snapshot und bereinigt nicht mehr referenzierte Daten."""
    forget_snapshots(repo_url, env, password, [snapshot_id])


def forget_snapshots(repo_url: str, env: dict, password: str, snapshot_ids: list[str],
                     prune: bool = True) -> None:
    """Forgets several snapshots in ONE restic call. A prune on a large repo
    over SMB takes a long time and holds the repo lock (a backup of the same
    container waits for it), so it runs once per deleted backup instead of
    once per volume. prune=False when the whole repo is deleted right after."""
    ids = [s for s in snapshot_ids if s]
    if not ids:
        return
    args = [RESTIC_BIN, "-r", repo_url, "forget", "--retry-lock", RETRY_LOCK]
    if prune:
        args.append("--prune")
    with repo_lock(repo_url):
        result = subprocess.run(
            args + ids,
            capture_output=True,
            env=_full_env(env, password),
            # prune rewrites pack files - on a large repo over a WAN link this
            # takes far longer than a few minutes.
            timeout=3 * 3600,
        )
    if result.returncode != 0:
        stderr = result.stderr.decode(errors="replace").strip()
        if _repo_missing(result.returncode, stderr):
            raise RepoMissing(f"Restic-Repo existiert nicht mehr: {repo_url}")
        raise RuntimeError(f"restic forget fehlgeschlagen: {stderr}")


class RepoMissing(RuntimeError):
    """The repo folder is gone (deleted by hand on the target) - nothing to forget."""


class DumpCancelled(Exception):
    pass


def dump_snapshot(
    repo_url: str, env: dict, password: str, snapshot_id: str, out,
    gzip_level: Optional[int] = None, should_cancel: Optional[Callable[[], bool]] = None,
) -> None:
    """
    Schreibt data.tar eines Restic-Snapshots Stück für Stück nach `out`
    (Datei-Objekt mit write()), optional gzip-komprimiert.

    should_cancel() wird laufend geprüft, auch wenn restic gerade nichts
    liefert (z. B. langsames NAS): dann wird restic beendet, die verwaiste
    Sperre entfernt und DumpCancelled ausgelöst. Eine Ausnahme aus out.write()
    (z. B. Abbruch durch den Empfänger) beendet restic genauso.
    """
    import gzip
    proc = subprocess.Popen(
        [RESTIC_BIN, "-r", repo_url, "dump", snapshot_id, "data.tar"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=_full_env(env, password),
    )
    # stderr in a thread: a chatty restic must not block on a full stderr pipe
    err_chunks: list = []
    err_reader = threading.Thread(target=lambda: err_chunks.append(proc.stderr.read()), daemon=True)
    err_reader.start()
    cancelled = threading.Event()
    done = threading.Event()

    def watch():
        while not done.wait(0.5):
            if should_cancel():
                cancelled.set()
                proc.kill()
                return

    if should_cancel:
        threading.Thread(target=watch, daemon=True, name="restic-dump-cancel").start()
    killed = False
    try:
        f = gzip.GzipFile(fileobj=out, mode="wb", compresslevel=gzip_level, mtime=0) if gzip_level else out
        try:
            for chunk in iter(lambda: proc.stdout.read(1024 * 1024), b""):
                if cancelled.is_set():
                    break
                f.write(chunk)
        except BaseException:
            if f is not out:
                f.fileobj = None  # abandoned: don't let gzip write its trailer into out later
            raise
        if f is not out:
            if cancelled.is_set():
                f.fileobj = None
            else:
                f.close()
    except BaseException:
        proc.kill()
        killed = True
        raise
    finally:
        done.set()
        code = proc.wait()
        err_reader.join(10)
        if killed or cancelled.is_set():
            unlock_stale(repo_url, env, password)
    if cancelled.is_set():
        raise DumpCancelled("Vom Nutzer abgebrochen")
    stderr = b"".join(err_chunks)
    if code != 0:
        raise RuntimeError(
            f"restic dump fehlgeschlagen: {stderr.decode(errors='replace').strip()}"
        )


def dump_snapshot_to_file(
    repo_url: str, env: dict, password: str, snapshot_id: str, dest_path: Path,
    gzip_level: Optional[int] = None, should_cancel: Optional[Callable[[], bool]] = None,
) -> None:
    """
    Extrahiert data.tar aus einem Restic-Snapshot in eine lokale Datei.
    Die Datei kann anschließend per 'tar xf' in ein Docker-Volume eingespielt werden.
    gzip_level: direkt gzip-komprimiert schreiben (ohne unkomprimierte Zwischendatei).
    """
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    with open(dest_path, "wb") as raw:
        dump_snapshot(repo_url, env, password, snapshot_id, raw, gzip_level, should_cancel)


# ---------------------------------------------------------------------------
# Convenience: snapshot cleanup on backup delete
# ---------------------------------------------------------------------------

def cleanup_restic_repo_for_container(
    container_name: str, stream_target: tuple
) -> None:
    """Prüft ob das Restic-Repo für einen Container leer ist und löscht es ggf.
    Wird für abgebrochene/fehlgeschlagene Backups ohne meta.json verwendet."""
    if not container_name or stream_target is None:
        return
    target_type, target_config_json, _tid = stream_target
    target_config = json.loads(target_config_json or "{}")
    password = get_password()
    repo_url, env, smb_conf_path = repo_url_and_env(target_type, target_config, container_name)
    try:
        if _repo_is_empty(repo_url, env, password):
            logger.info("Restic-Repo für '%s' leer/nicht initialisiert, lösche Ordner", container_name)
            try:
                _delete_repo_folder(repo_url, env)
            except Exception as exc:
                logger.warning("Restic-Repo-Ordner konnte nicht gelöscht werden: %s", exc)
    except Exception as exc:
        logger.warning("Restic-Repo-Cleanup für '%s' fehlgeschlagen: %s", container_name, exc)
    finally:
        if smb_conf_path:
            try:
                rclone_backends.discard_conf(smb_conf_path)
            except Exception:
                pass


def purge_restic_repo(container_name: str, stream_target: tuple) -> None:
    """Löscht den gesamten Restic-Repo-Ordner für einen Container — auch wenn
    noch Snapshots darin sind (z.B. orphaned Daten aus fehlgeschlagenen Backups).
    Nur aufrufen wenn keine weiteren Backup-Records für diesen Container existieren.
    Wirft bei echten Fehlern (Verbindungsprobleme, Rechtefehler) eine Exception
    damit der Aufrufer weiß dass Daten möglicherweise noch auf dem Ziel verbleiben."""
    if not container_name or stream_target is None:
        return
    target_type, target_config_json, _tid = stream_target
    target_config = json.loads(target_config_json or "{}")
    repo_url, env, smb_conf_path = repo_url_and_env(target_type, target_config, container_name)
    try:
        with repo_lock(repo_url):
            # A backup may have written a new snapshot since the last record
            # was deleted (the cleanup runs in the background) - keep the repo then
            remaining = snapshot_count(repo_url, env, get_password())
            if remaining:
                logger.info("Restic-Repo für '%s' bleibt erhalten: %d neue Snapshot(s)", container_name, remaining)
                return
            _delete_repo_folder(repo_url, env)
        logger.info("Restic-Repo für '%s' vollständig gelöscht", container_name)
    finally:
        if smb_conf_path:
            try:
                rclone_backends.discard_conf(smb_conf_path)
            except Exception:
                pass


def maybe_forget_restic(backup_path: Path, stream_target: Optional[tuple]) -> None:
    """
    Liest meta.json und vergisst restic-Snapshots wenn es sich um ein restic-Backup
    handelt. Nach dem Vergessen wird geprüft ob das Repo leer ist und ggf. der
    gesamte Ordner auf dem Speicherziel gelöscht. Best-effort: Fehler werden
    geloggt aber nicht weitergeworfen.

    stream_target – (target_type, config_json, target_id) Tupel aus der DB
    """
    if stream_target is None:
        return
    meta_path = Path(backup_path) / "meta.json"
    if not meta_path.exists():
        return
    try:
        meta = json.loads(meta_path.read_text())
    except Exception:
        return
    if meta.get("backup_engine") != "restic":
        return

    snapshot_ids: dict = meta.get("restic_snapshot_ids", {})
    repo_url: str = meta.get("restic_repo_url", "")
    if not repo_url:
        return

    target_type, target_config_json, _tid = stream_target
    target_config = json.loads(target_config_json or "{}")
    container_name = meta.get("container_name", "")
    password = get_password()
    _, env, smb_conf_path = repo_url_and_env(target_type, target_config, container_name)
    try:
        try:
            forget_snapshots(repo_url, env, password, list(snapshot_ids.values()))
            logger.info("Restic-Snapshots vergessen: %s", ", ".join(snapshot_ids))
        except RepoMissing:
            logger.info("Restic-Repo existiert nicht mehr, nichts zu vergessen: %s", repo_url)
            return
        except Exception as exc:
            logger.warning("Restic forget fehlgeschlagen (%s): %s", ", ".join(snapshot_ids), exc)
        # Prüfen ob Repo nun leer ist — wenn ja, Ordner komplett löschen
        try:
            if _repo_is_empty(repo_url, env, password):
                logger.info("Restic-Repo leer nach forget, lösche Ordner: %s", repo_url)
                _delete_repo_folder(repo_url, env)
        except Exception as exc:
            logger.warning("Restic-Repo-Ordner-Cleanup fehlgeschlagen: %s", exc)
    finally:
        if smb_conf_path:
            try:
                rclone_backends.discard_conf(smb_conf_path)
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Integrity check (incremental restic chains: every snapshot is a full state,
# so "is the chain intact" == "is the repository intact")
# ---------------------------------------------------------------------------

def check_repo(repo_url: str, env: dict, password: str, read_data_subset: str = "5%") -> None:
    """`restic check` with a random sample of the pack data re-read and
    verified, so bit rot on the target is noticed without downloading it all."""
    args = [RESTIC_BIN, "-r", repo_url, "check"]
    if read_data_subset:
        args += ["--read-data-subset", read_data_subset]
    result = subprocess.run(args, capture_output=True, env=_full_env(env, password), timeout=6 * 3600)
    if result.returncode != 0:
        raise RuntimeError("restic check fehlgeschlagen: "
                           + (result.stderr.decode(errors="replace").strip()
                              or result.stdout.decode(errors="replace").strip()))


def missing_snapshots(repo_url: str, env: dict, password: str, snapshot_ids: list[str]) -> list[str]:
    result = subprocess.run([RESTIC_BIN, "-r", repo_url, "snapshots", "--json"], capture_output=True,
                            env=_full_env(env, password), timeout=600)
    if result.returncode != 0:
        raise RuntimeError("restic snapshots fehlgeschlagen: " + result.stderr.decode(errors="replace").strip())
    present = set()
    for snap in json.loads(result.stdout.decode() or "[]"):
        present.add(snap.get("id", ""))
        present.add(snap.get("short_id", ""))
    return [sid for sid in snapshot_ids
            if not any(p and (p.startswith(sid) or sid.startswith(p)) for p in present)]
