"""Manage a timelapse render in an isolated background Blender process.

The interactive Blender process must remain free to draw progress UI while a
render is running.  Rendering in a child process also keeps render-time mesh
swaps away from the interactive window manager's notifier queue.

This module deliberately has no top-level :mod:`bpy` import so its file and
process lifecycle can be exercised by normal Python tests.
"""

from __future__ import annotations

import atexit
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from typing import Any, Optional


_TERMINAL_STAGES = frozenset({"completed", "failed", "cancelled"})
_KNOWN_STAGES = frozenset({
    "idle",
    "launching",
    "preparing",
    "running",
    "cancelling",
    *_TERMINAL_STAGES,
})
_CANCEL_GRACE_SECONDS = 3.0


@dataclass
class _Job:
    job_id: str
    directory: Path
    request_path: Path
    progress_path: Path
    log_path: Path
    process: Any
    snapshot: dict[str, Any]
    cancel_requested_at: Optional[float] = None


_lock = threading.RLock()
_active_job: Optional[_Job] = None


def _idle_progress() -> dict[str, Any]:
    return {
        "stage": "idle",
        "completed": 0,
        "total": 0,
        "fraction": 0.0,
        "percent": 0.0,
        "elapsed": 0.0,
        "eta": None,
        "error": "",
        "output": "",
        "returncode": None,
        "job_id": "",
        "job_dir": "",
        "log_path": "",
    }


_last_progress: dict[str, Any] = _idle_progress()


def _json_default(value: Any) -> Any:
    """Convert Blender RNA arrays and path-like values to JSON values."""
    if isinstance(value, os.PathLike):
        return os.fspath(value)
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", errors="replace")
    try:
        return list(value)
    except TypeError as exc:
        raise TypeError(
            f"{type(value).__name__} is not JSON serializable"
        ) from exc


def _json_safe(value: Any) -> Any:
    """Return a detached JSON-compatible copy of *value*."""
    return json.loads(json.dumps(value, default=_json_default))


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """Atomically replace *path* with a compact JSON document."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(
        f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    )
    try:
        with temporary.open("w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
            handle.write("\n")
            handle.flush()
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def _read_json(path: Path) -> Optional[dict[str, Any]]:
    try:
        with path.open("r", encoding="utf-8") as handle:
            value = json.load(handle)
    except (FileNotFoundError, OSError, UnicodeError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def _finite_number(value: Any, default: float = 0.0) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return result if math.isfinite(result) else default


def _positive_int(value: Any, default: int = 1) -> int:
    try:
        result = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(1, result)


def _normalise_progress(
    raw: dict[str, Any],
    previous: dict[str, Any],
) -> dict[str, Any]:
    """Validate worker-owned fields and retain parent-owned metadata."""
    result = dict(previous)
    stage = raw.get("stage")
    if stage in _KNOWN_STAGES:
        result["stage"] = stage

    total = _positive_int(raw.get("total"), _positive_int(result.get("total")))
    try:
        completed = int(raw.get("completed", result.get("completed", 0)))
    except (TypeError, ValueError, OverflowError):
        completed = int(result.get("completed", 0) or 0)
    completed = min(total, max(0, completed))
    if result["stage"] == "completed":
        completed = total

    fraction = completed / total
    result.update({
        "completed": completed,
        "total": total,
        "fraction": fraction,
        "percent": 100.0 * fraction,
        "elapsed": max(0.0, _finite_number(
            raw.get("elapsed"), _finite_number(result.get("elapsed")),
        )),
    })

    eta = raw.get("eta", result.get("eta"))
    if eta is None or result["stage"] in _TERMINAL_STAGES:
        result["eta"] = None if result["stage"] != "completed" else 0.0
    else:
        result["eta"] = max(0.0, _finite_number(eta))

    for key in ("error", "output"):
        value = raw.get(key)
        if isinstance(value, str):
            result[key] = value
    for key in ("started_at", "updated_at", "pid"):
        if key in raw:
            result[key] = raw[key]
    return result


def _get_blender_binary() -> str:
    import bpy  # type: ignore[import-not-found]

    return str(bpy.app.binary_path or "")


def _worker_path() -> Path:
    return Path(__file__).resolve().parent.parent / "render_worker.py"


def _new_snapshot(
    job_id: str,
    directory: Path,
    log_path: Path,
    total: int,
    output: str,
) -> dict[str, Any]:
    now = time.time()
    return {
        "stage": "launching",
        "completed": 0,
        "total": total,
        "fraction": 0.0,
        "percent": 0.0,
        "elapsed": 0.0,
        "eta": None,
        "error": "",
        "output": output,
        "returncode": None,
        "started_at": now,
        "updated_at": now,
        "job_id": job_id,
        "job_dir": str(directory),
        "log_path": str(log_path),
    }


def start_job(
    recording_path: str,
    camera_mode: str,
    camera_kwargs: Optional[dict[str, Any]],
    settings: dict[str, Any],
    estimated_total: int,
) -> bool:
    """Launch a background Blender render.

    Only one child is owned at a time. A finished, un-finalized child is
    finalized automatically before a new job starts. Call :func:`poll` from a
    modal timer and draw :func:`get_progress` in the panel.
    """
    global _active_job, _last_progress

    with _lock:
        if _active_job is not None:
            poll()
            if _process_running(_active_job.process):
                return False
            finalize()

        try:
            request = {
                "schema": "0.1",
                "job_id": uuid.uuid4().hex,
                "parent_pid": os.getpid(),
                "created_at": time.time(),
                "recording_path": os.path.abspath(os.path.expanduser(
                    os.fspath(recording_path),
                )),
                "camera_mode": str(camera_mode or "SMOOTH"),
                "camera_kwargs": _json_safe(camera_kwargs or {}),
                "settings": _json_safe(settings or {}),
                "estimated_total": _positive_int(estimated_total),
            }
        except (TypeError, ValueError, OSError) as exc:
            _last_progress = dict(_last_progress)
            _last_progress.update({
                "stage": "failed",
                "error": f"Invalid render job: {exc}",
                "eta": None,
                "updated_at": time.time(),
            })
            return False

        try:
            directory = Path(tempfile.mkdtemp(prefix="render_timelapse_job_"))
        except OSError as exc:
            _last_progress = {
                **_last_progress,
                "stage": "failed",
                "completed": 0,
                "fraction": 0.0,
                "percent": 0.0,
                "eta": None,
                "error": f"Could not create render job directory: {exc}",
                "updated_at": time.time(),
            }
            return False
        request_path = directory / "job.json"
        progress_path = directory / "progress.json"
        log_path = directory / "worker.log"
        output = request["settings"].get("output_path", "")
        output = output if isinstance(output, str) else str(output)
        snapshot = _new_snapshot(
            request["job_id"],
            directory,
            log_path,
            request["estimated_total"],
            output,
        )
        request["progress_path"] = str(progress_path)
        request["log_path"] = str(log_path)

        try:
            binary = _get_blender_binary()
            worker = _worker_path()
            if not binary:
                raise RuntimeError("Blender executable path is unavailable")
            if not worker.is_file():
                raise RuntimeError(f"Render worker is missing: {worker}")
            _atomic_write_json(request_path, request)
            _atomic_write_json(progress_path, snapshot)

            command = [
                binary,
                "--background",
                "--factory-startup",
                "--python",
                str(worker),
                "--",
                str(request_path),
                str(progress_path),
            ]
            popen_kwargs: dict[str, Any] = {
                "stdin": subprocess.DEVNULL,
                "stderr": subprocess.STDOUT,
                "cwd": str(directory),
            }
            if os.name == "nt":
                popen_kwargs["creationflags"] = getattr(
                    subprocess, "CREATE_NO_WINDOW", 0,
                )
            with log_path.open("wb") as log_handle:
                process = subprocess.Popen(
                    command,
                    stdout=log_handle,
                    **popen_kwargs,
                )
        except Exception as exc:
            snapshot.update({
                "stage": "failed",
                "error": f"Could not launch Blender worker: {exc}",
                "eta": None,
                "updated_at": time.time(),
            })
            _last_progress = snapshot
            shutil.rmtree(directory, ignore_errors=True)
            return False

        _active_job = _Job(
            job_id=request["job_id"],
            directory=directory,
            request_path=request_path,
            progress_path=progress_path,
            log_path=log_path,
            process=process,
            snapshot=snapshot,
        )
        _last_progress = dict(snapshot)
        return True


def _process_running(process: Any) -> bool:
    try:
        return process.poll() is None
    except (OSError, ValueError):
        return False


def poll() -> dict[str, Any]:
    """Read the latest atomic worker update and process exit state."""
    global _last_progress

    with _lock:
        job = _active_job
        if job is None:
            return dict(_last_progress)

        raw = _read_json(job.progress_path)
        if raw is not None and raw.get("job_id") in (None, job.job_id):
            job.snapshot = _normalise_progress(raw, job.snapshot)

        try:
            returncode = job.process.poll()
        except (OSError, ValueError) as exc:
            returncode = -1
            if not job.snapshot.get("error"):
                job.snapshot["error"] = f"Could not query Blender worker: {exc}"

        if (
            job.cancel_requested_at is not None
            and returncode is None
            and time.monotonic() - job.cancel_requested_at >= _CANCEL_GRACE_SECONDS
        ):
            try:
                job.process.kill()
            except (OSError, ValueError):
                pass
            try:
                returncode = job.process.poll()
            except (OSError, ValueError):
                returncode = -1

        if returncode is None:
            if job.cancel_requested_at is not None:
                job.snapshot.update({"stage": "cancelling", "eta": None})
        else:
            job.snapshot["returncode"] = returncode
            stage = job.snapshot.get("stage")
            if (
                job.cancel_requested_at is not None
                and not (returncode == 0 and stage == "completed")
            ):
                job.snapshot.update({
                    "stage": "cancelled",
                    "eta": None,
                    "error": "",
                })
            elif returncode != 0:
                existing = job.snapshot.get("error", "")
                job.snapshot.update({
                    "stage": "failed",
                    "eta": None,
                    "error": existing or (
                        f"Blender worker exited with status {returncode}. "
                        "see the worker log"
                    ),
                })
            elif stage not in _TERMINAL_STAGES:
                job.snapshot.update({
                    "stage": "failed",
                    "eta": None,
                    "error": (
                        "Blender worker exited without a final progress status. "
                        "see the worker log"
                    ),
                })

        job.snapshot["updated_at"] = max(
            _finite_number(job.snapshot.get("updated_at")),
            time.time() if returncode is not None else 0.0,
        )
        _last_progress = dict(job.snapshot)
        return dict(job.snapshot)


def update() -> dict[str, Any]:
    """Alias for :func:`poll`, convenient for modal timer callbacks."""
    return poll()


def get_progress(*, refresh: bool = True) -> dict[str, Any]:
    """Return a detached render-progress snapshot."""
    if refresh:
        return poll()
    with _lock:
        if _active_job is not None:
            return dict(_active_job.snapshot)
        return dict(_last_progress)


def reset_progress() -> bool:
    """Forget terminal UI status when no child process is owned."""
    global _last_progress
    with _lock:
        if _active_job is not None:
            return False
        _last_progress = _idle_progress()
        return True


def is_active(*, refresh: bool = True) -> bool:
    """Return whether the owned Blender child is still alive."""
    with _lock:
        if _active_job is None:
            return False
        if refresh:
            poll()
        return _process_running(_active_job.process)


def request_cancel() -> bool:
    """Request non-blocking termination of the active Blender child."""
    global _last_progress

    with _lock:
        job = _active_job
        if job is None or not _process_running(job.process):
            poll()
            return False
        if job.cancel_requested_at is None:
            job.cancel_requested_at = time.monotonic()
            job.snapshot.update({
                "stage": "cancelling",
                "eta": None,
                "updated_at": time.time(),
            })
            try:
                _atomic_write_json(job.progress_path, job.snapshot)
            except OSError:
                pass
            try:
                job.process.terminate()
            except (OSError, ValueError) as exc:
                job.snapshot["error"] = f"Could not terminate Blender worker: {exc}"
            _last_progress = dict(job.snapshot)
        return True


def finalize(*, cleanup_files: bool = True) -> dict[str, Any]:
    """Release a finished job and optionally remove its temporary directory.

    Calling this while the child is alive is harmless and leaves it owned.
    Use :func:`cleanup` when an active job must be terminated as well.
    """
    global _active_job, _last_progress

    with _lock:
        job = _active_job
        if job is None:
            return dict(_last_progress)
        snapshot = poll()
        if _process_running(job.process):
            return snapshot
        _last_progress = dict(snapshot)
        _active_job = None
        # Keep failed-worker diagnostics: the progress snapshot exposes this
        # log path and the OS temporary directory will eventually expire it.
        if cleanup_files and snapshot.get("stage") != "failed":
            shutil.rmtree(job.directory, ignore_errors=True)
        return dict(_last_progress)


def cleanup(*, timeout: float = 5.0) -> dict[str, Any]:
    """Terminate any active child, reap it, and remove owned temp files."""
    with _lock:
        job = _active_job
        if job is None:
            return dict(_last_progress)
        if _process_running(job.process):
            request_cancel()
            try:
                job.process.wait(timeout=max(0.0, float(timeout)))
            except (subprocess.TimeoutExpired, OSError, ValueError):
                try:
                    job.process.kill()
                except (OSError, ValueError):
                    pass
                try:
                    job.process.wait(timeout=2.0)
                except (subprocess.TimeoutExpired, OSError, ValueError):
                    pass
        poll()
        return finalize(cleanup_files=True)


def register() -> None:
    """Blender module registration hook (no classes are registered)."""


def unregister() -> None:
    """Never leave a background Blender child behind when disabling."""
    cleanup()


atexit.register(cleanup)
