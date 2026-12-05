"""Pure lifecycle tests for the isolated Blender render process."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest


def _load_module(relative_path: str, name: str):
    path = Path(__file__).resolve().parents[1] / relative_path
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


render_job = _load_module(
    "render_timelapse/rendering/render_job.py",
    "_render_timelapse_render_job_tests",
)
render_worker = _load_module(
    "render_timelapse/render_worker.py",
    "_render_timelapse_render_worker_tests",
)


class _FakeProcess:
    def __init__(self):
        self.returncode = None
        self.terminated = False
        self.killed = False

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.returncode = -15

    def kill(self):
        self.killed = True
        self.returncode = -9

    def wait(self, timeout=None):
        if self.returncode is None:
            raise subprocess.TimeoutExpired("blender", timeout)
        return self.returncode


@pytest.fixture(autouse=True)
def _reset_render_job():
    render_job.cleanup(timeout=0.0)
    render_job._active_job = None
    yield
    render_job.cleanup(timeout=0.0)
    render_job._active_job = None


def _launch_fake(monkeypatch, tmp_path):
    directory = tmp_path / "render-job"
    captured = {}
    process = _FakeProcess()

    def make_directory(prefix):
        assert prefix == "render_timelapse_job_"
        directory.mkdir()
        return str(directory)

    def popen(command, **kwargs):
        captured["command"] = command
        captured["kwargs"] = kwargs
        return process

    monkeypatch.setattr(render_job.tempfile, "mkdtemp", make_directory)
    monkeypatch.setattr(render_job, "_get_blender_binary", lambda: "/blender")
    monkeypatch.setattr(render_job.subprocess, "Popen", popen)

    class RnaArray:
        def __iter__(self):
            return iter((0.1, 0.2, 0.3, 1.0))

    assert render_job.start_job(
        "recording.json.zst",
        "SMOOTH",
        {"viewport_anim_length": 12},
        {"output_path": "/tmp/movie.mp4", "face_color": RnaArray()},
        7,
    )
    return directory, process, captured


def test_start_job_serializes_rna_values_and_uses_safe_command(monkeypatch, tmp_path):
    directory, _process, captured = _launch_fake(monkeypatch, tmp_path)

    request = json.loads((directory / "job.json").read_text(encoding="utf-8"))
    assert request["schema"] == "0.1"
    assert request["parent_pid"] > 0
    assert request["camera_kwargs"] == {"viewport_anim_length": 12}
    assert request["settings"]["face_color"] == [0.1, 0.2, 0.3, 1.0]
    assert request["estimated_total"] == 7

    command = captured["command"]
    assert command[:5] == [
        "/blender",
        "--background",
        "--factory-startup",
        "--python",
        str(render_job._worker_path()),
    ]
    assert command[5] == "--"
    assert captured["kwargs"]["stdin"] is subprocess.DEVNULL
    assert captured["kwargs"]["stderr"] is subprocess.STDOUT
    assert captured["kwargs"]["stdout"] is not subprocess.PIPE


def test_poll_normalizes_atomic_completion_and_finalize_cleans(monkeypatch, tmp_path):
    directory, process, _captured = _launch_fake(monkeypatch, tmp_path)
    job = render_job._active_job
    assert job is not None
    render_job._atomic_write_json(job.progress_path, {
        "job_id": job.job_id,
        "stage": "completed",
        "completed": 999,
        "total": 7,
        "elapsed": 4.5,
        "eta": 99,
        "output": "/tmp/movie.mp4",
    })
    process.returncode = 0

    progress = render_job.poll()
    assert progress["stage"] == "completed"
    assert progress["completed"] == progress["total"] == 7
    assert progress["fraction"] == 1.0
    assert progress["percent"] == 100.0
    assert progress["eta"] == 0.0
    assert not render_job.is_active()

    final = render_job.finalize()
    assert final["stage"] == "completed"
    assert not directory.exists()
    assert render_job.get_progress(refresh=False)["stage"] == "completed"
    assert render_job.reset_progress()
    assert render_job.get_progress(refresh=False)["stage"] == "idle"


def test_cancel_terminates_child_and_finishes_as_cancelled(monkeypatch, tmp_path):
    directory, process, _captured = _launch_fake(monkeypatch, tmp_path)

    assert render_job.request_cancel()
    assert process.terminated
    progress = render_job.poll()
    assert progress["stage"] == "cancelled"
    assert progress["eta"] is None

    render_job.finalize()
    assert not directory.exists()
    assert not render_job.request_cancel()


def test_failed_worker_log_is_preserved(monkeypatch, tmp_path):
    directory, process, _captured = _launch_fake(monkeypatch, tmp_path)
    process.returncode = 7

    progress = render_job.poll()
    assert progress["stage"] == "failed"
    final = render_job.finalize()
    assert final["stage"] == "failed"
    assert directory.is_dir()
    assert Path(final["log_path"]).is_file()


def test_worker_progress_file_is_atomic_and_reports_eta(tmp_path):
    assert render_worker._process_alive(os.getpid())
    path = tmp_path / "progress.json"
    writer = render_worker._ProgressWriter(path, {
        "job_id": "abc",
        "created_at": 1.0,
        "estimated_total": 4,
        "settings": {"output_path": "/tmp/movie.mp4"},
    })
    writer.render_started(4)
    writer.frame_done(2, 4)

    progress = json.loads(path.read_text(encoding="utf-8"))
    assert progress["stage"] == "running"
    assert progress["completed"] == 2
    assert progress["total"] == 4
    assert progress["percent"] == 50.0
    assert progress["eta"] is not None and progress["eta"] >= 0.0
    assert list(tmp_path.glob("*.tmp")) == []


def test_worker_writes_one_snapshot_for_each_completed_frame(monkeypatch, tmp_path):
    snapshots = []

    def capture(_path, payload):
        snapshots.append(dict(payload))

    monkeypatch.setattr(render_worker, "_atomic_write_json", capture)
    writer = render_worker._ProgressWriter(tmp_path / "progress.json", {
        "job_id": "per-frame",
        "created_at": 1.0,
        "estimated_total": 3,
        "settings": {"output_path": "/tmp/movie.mp4"},
    })
    writer.render_started(3)
    for completed in range(1, 4):
        writer.frame_done(completed, 3)

    assert [item["completed"] for item in snapshots] == [0, 1, 2, 3]
    assert [item["fraction"] for item in snapshots] == pytest.approx([
        0.0,
        1.0 / 3.0,
        2.0 / 3.0,
        1.0,
    ])


def test_worker_uses_frame_written_handler_and_removes_it(monkeypatch):
    render_init = []
    render_write = []
    render_post = []
    owned_scene = SimpleNamespace(frame_start=10, frame_end=12, frame_current=10)
    foreign_scene = SimpleNamespace(frame_start=1, frame_end=1, frame_current=1)
    fake_bpy = SimpleNamespace(
        context=SimpleNamespace(scene=owned_scene),
        app=SimpleNamespace(handlers=SimpleNamespace(
            render_init=render_init,
            render_write=render_write,
            render_post=render_post,
        )),
    )
    monkeypatch.setitem(sys.modules, "bpy", fake_bpy)

    class Controller:
        @staticmethod
        def load_and_preview(*_args, **_kwargs):
            return {"timeline": [{}]}

        @staticmethod
        def _is_exact_owned_scene(scene):
            return scene is owned_scene

        @staticmethod
        def start_render(_scene, _settings):
            for handler in tuple(render_init):
                handler(owned_scene)
            for frame in range(10, 13):
                owned_scene.frame_current = frame
                for handler in tuple(render_write):
                    handler(foreign_scene)
                    handler(owned_scene)
            return True

        @staticmethod
        def cleanup_render():
            return None

    monkeypatch.setattr(
        render_worker,
        "_import_package_modules",
        lambda: (Controller, SimpleNamespace()),
    )
    progress = SimpleNamespace(
        render_started=lambda total: events.append(("start", total)),
        frame_done=lambda completed, total: events.append(
            ("frame", completed, total)
        ),
    )
    events = []

    assert render_worker._run_job({
        "recording_path": "/tmp/recording.json.zst",
        "camera_mode": "SMOOTH",
        "camera_kwargs": {},
        "settings": {},
    }, progress)
    assert events == [
        ("start", 3),
        ("frame", 1, 3),
        ("frame", 2, 3),
        ("frame", 3, 3),
    ]
    assert render_init == []
    assert render_write == []
    assert render_post == []
