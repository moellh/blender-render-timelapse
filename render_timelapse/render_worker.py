"""Background Blender entry point for an isolated timelapse render job."""

from __future__ import annotations

import importlib
import json
import math
import os
from pathlib import Path
import sys
import threading
import time
import traceback
import uuid
from typing import Any, Optional


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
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


def _read_job(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        value = json.load(handle)
    if not isinstance(value, dict):
        raise ValueError("render job root must be a JSON object")
    if value.get("schema") != "0.1":
        raise ValueError(f"unsupported render job schema {value.get('schema')!r}")
    return value


def _positive_int(value: Any, default: int = 1) -> int:
    try:
        result = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(1, result)


def _finite_nonnegative(value: Any, default: float = 0.0) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return result if math.isfinite(result) and result >= 0.0 else default


def _process_alive(pid: int) -> bool:
    """Check a process without signalling or otherwise mutating it."""
    if pid <= 0:
        return True
    if os.name == "nt":
        try:
            import ctypes

            query_limited_information = 0x1000
            still_active = 259
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(
                query_limited_information,
                False,
                pid,
            )
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong()
                if not kernel32.GetExitCodeProcess(
                    handle,
                    ctypes.byref(exit_code),
                ):
                    return False
                return exit_code.value == still_active
            finally:
                kernel32.CloseHandle(handle)
        except (AttributeError, OSError, TypeError, ValueError):
            return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _start_parent_watchdog(job: dict[str, Any]) -> None:
    """Hard-exit an orphan worker if the interactive Blender disappears."""
    try:
        parent_pid = int(job.get("parent_pid", 0))
    except (TypeError, ValueError, OverflowError):
        return
    if parent_pid <= 0:
        return

    def watch() -> None:
        while True:
            time.sleep(1.0)
            if not _process_alive(parent_pid):
                os._exit(3)

    threading.Thread(
        target=watch,
        name="RenderTimelapseParentWatchdog",
        daemon=True,
    ).start()


class _ProgressWriter:
    def __init__(self, path: Path, job: dict[str, Any]):
        self.path = path
        self.started_at = _finite_nonnegative(job.get("created_at"), time.time())
        self.started_mono = time.monotonic()
        self.render_started_mono: Optional[float] = None
        self.total = _positive_int(job.get("estimated_total"))
        self.completed = 0
        settings = job.get("settings")
        output = settings.get("output_path", "") if isinstance(settings, dict) else ""
        self.snapshot: dict[str, Any] = {
            "stage": "preparing",
            "completed": 0,
            "total": self.total,
            "fraction": 0.0,
            "percent": 0.0,
            "elapsed": 0.0,
            "eta": None,
            "error": "",
            "output": output if isinstance(output, str) else str(output),
            "started_at": self.started_at,
            "updated_at": time.time(),
            "job_id": str(job.get("job_id", "")),
            "pid": os.getpid(),
        }

    def write(
        self,
        stage: str,
        *,
        completed: Optional[int] = None,
        total: Optional[int] = None,
        eta: Any = ...,
        error: Optional[str] = None,
    ) -> None:
        if total is not None:
            self.total = _positive_int(total, self.total)
        if completed is not None:
            self.completed = min(self.total, max(0, int(completed)))
        if stage == "completed":
            self.completed = self.total

        fraction = self.completed / self.total
        self.snapshot.update({
            "stage": stage,
            "completed": self.completed,
            "total": self.total,
            "fraction": fraction,
            "percent": 100.0 * fraction,
            "elapsed": max(0.0, time.monotonic() - self.started_mono),
            "updated_at": time.time(),
        })
        if eta is not ...:
            self.snapshot["eta"] = (
                None if eta is None else _finite_nonnegative(eta)
            )
        if stage == "completed":
            self.snapshot["eta"] = 0.0
        elif stage in {"failed", "cancelled"}:
            self.snapshot["eta"] = None
        if error is not None:
            self.snapshot["error"] = str(error)
        _atomic_write_json(self.path, self.snapshot)

    def render_started(self, total: int) -> None:
        self.render_started_mono = time.monotonic()
        self.write("running", completed=0, total=total, eta=None)

    def frame_done(self, completed: int, total: int) -> None:
        now = time.monotonic()
        if self.render_started_mono is None:
            self.render_started_mono = now
        done = min(_positive_int(total), max(0, int(completed)))
        render_elapsed = max(0.0, now - self.render_started_mono)
        eta = None
        if done > 0:
            eta = (render_elapsed / done) * max(0, int(total) - done)
        self.write("running", completed=done, total=total, eta=eta)


def _import_package_modules():
    """Import the package whether run from a source tree or installation."""
    package_dir = Path(__file__).resolve().parent
    package_parent = str(package_dir.parent)
    if package_parent not in sys.path:
        sys.path.insert(0, package_parent)
    package_name = package_dir.name
    if not package_name.isidentifier():
        raise ImportError(f"invalid add-on package directory {package_name!r}")

    controller = importlib.import_module(
        f"{package_name}.rendering.controller"
    )
    rendering = importlib.import_module(f"{package_name}.rendering")
    return controller, rendering


def _append_once(handler_list: Any, function: Any) -> None:
    while function in handler_list:
        handler_list.remove(function)
    handler_list.append(function)


def _remove_handler(handler_list: Any, function: Any) -> None:
    while function in handler_list:
        handler_list.remove(function)


def _run_job(job: dict[str, Any], progress: _ProgressWriter) -> bool:
    import bpy  # type: ignore[import-not-found]

    controller, _rendering = _import_package_modules()
    recording_path = job.get("recording_path")
    if not isinstance(recording_path, str) or not recording_path:
        raise ValueError("recording_path must be a non-empty string")
    camera_mode = str(job.get("camera_mode") or "SMOOTH")
    camera_kwargs = job.get("camera_kwargs") or {}
    settings = job.get("settings") or {}
    if not isinstance(camera_kwargs, dict):
        raise ValueError("camera_kwargs must be an object")
    if not isinstance(settings, dict):
        raise ValueError("settings must be an object")

    loaded = controller.load_and_preview(
        recording_path,
        camera_mode=camera_mode,
        camera_kwargs=camera_kwargs,
        orig_scene=bpy.context.scene,
    )
    if loaded is None:
        raise RuntimeError(f"could not load recording: {recording_path}")

    def is_owned(scene: Any) -> bool:
        try:
            return bool(controller._is_exact_owned_scene(scene))
        except (AttributeError, ReferenceError, TypeError):
            try:
                return bool(scene.get("_render_timelapse_owner"))
            except (AttributeError, ReferenceError, TypeError):
                return False

    def on_render_init(scene: Any, *_args: Any) -> None:
        if not is_owned(scene):
            return
        total = max(1, int(scene.frame_end) - int(scene.frame_start) + 1)
        try:
            progress.render_started(total)
        except Exception:
            traceback.print_exc()

    def on_render_write(scene: Any, *_args: Any) -> None:
        if not is_owned(scene):
            return
        total = max(1, int(scene.frame_end) - int(scene.frame_start) + 1)
        completed = int(scene.frame_current) - int(scene.frame_start) + 1
        try:
            progress.frame_done(completed, total)
        except Exception:
            traceback.print_exc()

    _append_once(bpy.app.handlers.render_init, on_render_init)
    _append_once(bpy.app.handlers.render_write, on_render_write)
    try:
        return bool(controller.start_render(bpy.context.scene, settings))
    finally:
        _remove_handler(bpy.app.handlers.render_write, on_render_write)
        _remove_handler(bpy.app.handlers.render_init, on_render_init)
        try:
            controller.cleanup_render()
        except Exception:
            traceback.print_exc()


def _arguments(argv: list[str]) -> tuple[Path, Path]:
    try:
        separator = argv.index("--")
    except ValueError as exc:
        raise ValueError("expected '-- job.json progress.json'") from exc
    values = argv[separator + 1:]
    if len(values) != 2:
        raise ValueError("expected exactly job.json and progress.json")
    return Path(values[0]).resolve(), Path(values[1]).resolve()


def main(argv: Optional[list[str]] = None) -> int:
    argv = list(sys.argv if argv is None else argv)
    try:
        job_path, progress_path = _arguments(argv)
    except Exception as exc:
        print(f"Render Timelapse worker arguments failed: {exc}", file=sys.stderr)
        return 2

    job: dict[str, Any] = {}
    progress: Optional[_ProgressWriter] = None
    try:
        job = _read_job(job_path)
        _start_parent_watchdog(job)
        progress = _ProgressWriter(progress_path, job)
        progress.write("preparing", eta=None)
        if not _run_job(job, progress):
            raise RuntimeError("timelapse render did not complete")
        progress.write("completed", eta=0.0)
        return 0
    except BaseException as exc:
        traceback.print_exc()
        if progress is None:
            # Even a malformed job should leave a machine-readable failure.
            fallback_job = {
                "job_id": str(job.get("job_id", "")),
                "created_at": time.time(),
                "estimated_total": job.get("estimated_total", 1),
                "settings": job.get("settings", {}),
            }
            progress = _ProgressWriter(progress_path, fallback_job)
        try:
            progress.write(
                "failed",
                eta=None,
                error=f"{type(exc).__name__}: {exc}",
            )
        except Exception:
            traceback.print_exc()
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
