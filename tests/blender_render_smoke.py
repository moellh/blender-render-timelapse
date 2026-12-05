"""Small real Eevee render through the isolated background worker."""

from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import time

import bpy


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from render_timelapse.rendering import render_job  # noqa: E402
from render_timelapse.rendering.controller import (  # noqa: E402
    load_and_preview,
    preview_frame_count,
)
from render_timelapse.storage import stdlib_zstd_available  # noqa: E402
from render_timelapse.tracking import depsgraph  # noqa: E402
from render_timelapse.tracking import recorder as recorder_module  # noqa: E402
from render_timelapse.tracking.recorder import EventRecorder  # noqa: E402


def main():
    output_dir = tempfile.mkdtemp(prefix="render-timelapse-render-")
    recorder = EventRecorder()
    recorder_module._recorder = recorder
    assert recorder.start(output_dir), recorder.last_error

    cube = bpy.data.objects["Cube"]
    modifier = cube.modifiers.new("Smoke Bevel", "BEVEL")
    modifier.width = 0.12
    modifier.segments = 2
    if cube.data.materials:
        material = cube.data.materials[0]
    else:
        material = bpy.data.materials.new("Smoke Material")
        material.use_nodes = True
        cube.data.materials.append(material)
    material.node_tree.nodes["Principled BSDF"].inputs["Base Color"].default_value = (
        0.08, 0.32, 0.8, 1.0)
    bpy.context.view_layer.update()
    depsgraph._queue_object(cube, geometry=True, shading=True)
    depsgraph.process_pending_updates(force=True)

    recorder.stop()
    recorder._finalize_thread.join()
    recording_path = recorder.completed_output_path
    assert os.path.isfile(recording_path), recording_path
    expected_suffix = ".json.zst" if stdlib_zstd_available() else ".json.gz"
    assert recording_path.endswith(expected_suffix), recording_path
    assert not os.path.exists(recorder.output_path), recorder.output_path

    camera_kwargs = {"state_anim_length": 2, "viewport_anim_length": 2}
    state = load_and_preview(
        recording_path,
        camera_mode="SMOOTH",
        camera_kwargs=camera_kwargs,
        orig_scene=bpy.context.scene,
    )
    assert state is not None
    settings = {
        "resolution_x": 96,
        "resolution_y": 96,
        "resolution_percentage": 100,
        "render_engine": "BLENDER_EEVEE",
        "fps": 24,
        # The final-hold behavior has dedicated controller coverage. Keeping
        # it out of this smoke test avoids 24 redundant frames on software
        # OpenGL systems where each Eevee frame can take over 20 seconds.
        "final_hold_seconds": 0.0,
        "show_vertices": False,
        "show_edges": False,
        "show_faces": True,
        "output_path": os.path.join(output_dir, "smoke.mp4"),
    }
    expected_frames = preview_frame_count(
        state,
        fps=settings["fps"],
        final_hold_seconds=settings["final_hold_seconds"],
    )
    assert render_job.start_job(
        recording_path,
        "SMOOTH",
        camera_kwargs,
        settings,
        expected_frames,
    )
    deadline = time.monotonic() + 180.0
    while render_job.is_active() and time.monotonic() < deadline:
        render_job.poll()
        time.sleep(0.1)
    if render_job.is_active():
        render_job.cleanup(timeout=1.0)
        raise AssertionError("isolated render worker timed out")
    progress = render_job.finalize()
    assert progress["stage"] == "completed", progress
    assert progress["completed"] == progress["total"] == expected_frames
    output = Path(settings["output_path"])
    candidates = [output, *output.parent.glob(f"{output.stem}*.mp4")]
    video = next((path for path in candidates if path.is_file()), None)
    assert video is not None and video.stat().st_size > 1000
    assert not any(scene.get("_render_timelapse_owner") for scene in bpy.data.scenes)
    print("blender render smoke: PASS")


if __name__ == "__main__":
    main()
