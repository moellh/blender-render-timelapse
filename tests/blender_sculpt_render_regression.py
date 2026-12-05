"""Sculpt-style remeshed recording rendered with default visualization.

Blender 5.1.2 itself segfaults when ``object.voxel_remesh`` is invoked in
background mode, even with no add-on loaded. The REMESH modifier creates the
same high-topology regression shape without that unrelated Blender bug.
"""

from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile

import bpy


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from render_timelapse.rendering.controller import (  # noqa: E402
    load_and_preview,
    render_active,
    start_render,
)
from render_timelapse.storage import stdlib_zstd_available  # noqa: E402
from render_timelapse.tracking import depsgraph  # noqa: E402
from render_timelapse.tracking import recorder as recorder_module  # noqa: E402
from render_timelapse.tracking.recorder import EventRecorder  # noqa: E402


def main() -> None:
    output_dir = tempfile.mkdtemp(prefix="render-timelapse-sculpt-")
    recorder = EventRecorder()
    recorder_module._recorder = recorder
    assert recorder.start(output_dir), recorder.last_error

    cube = bpy.data.objects["Cube"]
    bpy.context.view_layer.objects.active = cube
    cube.select_set(True)
    remesh = cube.modifiers.new("VoxelStyleRemesh", "REMESH")
    remesh.mode = 'VOXEL'
    remesh.octree_depth = 5
    assert bpy.ops.object.modifier_apply(modifier=remesh.name) == {"FINISHED"}
    assert len(cube.data.vertices) > 1000
    assert bpy.ops.sculpt.sculptmode_toggle() == {"FINISHED"}
    bpy.context.view_layer.update()
    depsgraph._queue_object(cube, geometry=True, shading=True, transform=True)
    depsgraph.process_pending_updates(force=True)

    recorder.stop()
    recorder._finalize_thread.join(timeout=30.0)
    assert not recorder._finalize_thread.is_alive()
    recording_path = recorder.completed_output_path
    assert os.path.isfile(recording_path), recording_path
    expected_suffix = ".json.zst" if stdlib_zstd_available() else ".json.gz"
    assert recording_path.endswith(expected_suffix), recording_path
    assert not os.path.exists(recorder.output_path), recorder.output_path

    state = load_and_preview(
        recording_path,
        camera_mode="SMOOTH",
        camera_kwargs={"state_anim_length": 1, "viewport_anim_length": 1},
        orig_scene=bpy.context.scene,
    )
    assert state is not None
    output_path = Path(output_dir) / "sculpt.mp4"
    settings = {
        "resolution_x": 64,
        "resolution_y": 64,
        "resolution_percentage": 100,
        "render_engine": "BLENDER_EEVEE",
        "fps": 24,
        "show_vertices": True,
        "show_edges": True,
        "show_faces": True,
        "dynamic_primitives": True,
        "vertex_primitive": "ICOSPHERE",
        "output_path": os.fspath(output_path),
    }
    assert start_render(bpy.context.scene, settings)
    assert not render_active()
    candidates = [output_path, *output_path.parent.glob("sculpt*.mp4")]
    video = next((path for path in candidates if path.is_file()), None)
    assert video is not None and video.stat().st_size > 1000
    assert not any(scene.get("_render_timelapse_owner") for scene in bpy.data.scenes)
    print("blender sculpt render regression: PASS", flush=True)


if __name__ == "__main__":
    main()
