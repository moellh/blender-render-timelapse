"""Blender regression coverage for branching history and scene restoration.

Run from the repository root with::

    blender --background --factory-startup --python-exit-code 1 \
        --python tests/blender_history_regression.py
"""

from __future__ import annotations

import inspect
import os
from pathlib import Path
import sys
import tempfile
import time


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import bpy  # noqa: E402

import render_timelapse as addon  # noqa: E402
from render_timelapse import history_ui, rendering  # noqa: E402
from render_timelapse.tracking import depsgraph  # noqa: E402
from render_timelapse.tracking import recorder as recorder_module  # noqa: E402
from render_timelapse.tracking.recorder import EventRecorder  # noqa: E402


def _empty_scene():
    active = bpy.context.object
    if active is not None and active.mode != "OBJECT":
        bpy.ops.object.mode_set(mode="OBJECT")
    for obj in tuple(bpy.context.scene.objects):
        bpy.data.objects.remove(obj, do_unlink=True)
    bpy.context.view_layer.update()


def _triangle(name: str, location=(0.0, 0.0, 0.0)):
    mesh = bpy.data.meshes.new(f"{name}Mesh")
    mesh.from_pydata(
        [(0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0)],
        [(0, 1), (1, 2), (2, 0)],
        [(0, 1, 2)],
    )
    mesh.update()
    obj = bpy.data.objects.new(name, mesh)
    obj.location = location
    bpy.context.scene.collection.objects.link(obj)
    return obj


def _snapshot(recorder, *objects):
    bpy.context.view_layer.update()
    graph = bpy.context.evaluated_depsgraph_get()
    graph.update()
    return {
        recorder.object_key(obj): depsgraph._extract_object_data(
            obj,
            recorder,
            graph,
            include_geometry=True,
            force=True,
        )
        for obj in objects
    }


def main() -> None:
    addon.register()
    addon.register()
    assert history_ui._registered
    wide_pixels = [
        channel
        for y in range(2)
        for x in range(4)
        for channel in (x + y * 10, 0, 0, 255)
    ]
    width, height, cropped = history_ui._thumbnail_pixels(
        wide_pixels, 4, 2)
    assert (width, height) == (2, 2)
    assert [round(cropped[index] * 255) for index in range(0, 16, 4)] == [
        1, 2, 11, 12,
    ]

    tall_pixels = [
        channel
        for y in range(4)
        for x in range(2)
        for channel in (x + y * 10, 0, 0, 255)
    ]
    width, height, cropped = history_ui._thumbnail_pixels(
        tall_pixels, 2, 4)
    assert (width, height) == (2, 2)
    assert [round(cropped[index] * 255) for index in range(0, 16, 4)] == [
        10, 11, 20, 21,
    ]
    original_recorder = recorder_module._recorder
    try:
        _empty_scene()
        subject = _triangle("HistorySubject")
        material = bpy.data.materials.new("HistoryMaterial")
        material.diffuse_color = (0.85, 0.05, 0.02, 1.0)
        subject.data.materials.append(material)
        subject.select_set(True)
        bpy.context.view_layer.objects.active = subject

        with tempfile.TemporaryDirectory(prefix="rtl-history-") as tmp:
            recorder = EventRecorder()
            recorder_module._recorder = recorder
            assert recorder.start(tmp), recorder.last_error
            recorder.depsgraph_rate_limit = 1.0e30
            root = recorder.state_tree.nodes[0]
            key = recorder.object_key(subject)
            assert root.preview is None
            assert "preview" not in root.to_dict()

            subject.location.x = 2.0
            first = recorder.state_tree.add_change(
                time.time(), {}, _snapshot(recorder, subject))
            assert first is not None

            subject.location.x = 4.0
            abandoned = recorder.state_tree.add_change(
                time.time(), {}, _snapshot(recorder, subject))
            assert abandoned is not None

            assert recorder.state_tree.navigate_to(first.id)
            subject.location.x = -3.0
            subject.data.vertices[1].co.x = 2.0
            subject.data.update()
            material.diffuse_color = (0.02, 0.08, 0.9, 1.0)
            marker = _triangle("HistoryMarker", (0.0, 2.0, 0.0))
            marker_key = recorder.object_key(marker)
            branch = recorder.state_tree.add_change(
                time.time(), {}, _snapshot(recorder, subject, marker))
            assert branch is not None
            assert set(first.child_ids) == {abandoned.id, branch.id}

            source = history_ui._live_source(recorder)
            visible = history_ui.visible_branch(source)
            assert visible == [root.id, first.id, branch.id], (
                visible,
                root.id,
                first.id,
                branch.id,
                source["current_id"],
                source["children"],
            )
            history_ui._branch_choices[(source["key"], first.id)] = abandoned.id
            assert history_ui.visible_branch(source) == [
                root.id, first.id, abandoned.id]

            branch.preview = os.path.join("previews_old", "branch.png")
            assert branch.to_dict()["preview"] == branch.preview
            assert history_ui._preview_path(source, root) == ""
            preview_path, relative = history_ui._preview_relative_path(
                recorder, branch.id)
            assert preview_path.endswith(".jpg")
            assert relative.endswith(".jpg")

            old_data = recorder._build_output()
            for raw_node in old_data["state_tree"]["nodes"]:
                raw_node.pop("preview", None)
            old_source = history_ui._make_source(
                kind="loaded",
                key=("loaded", "old-recording"),
                nodes=old_data["state_tree"]["nodes"],
                current_id=old_data["state_tree"]["current_id"],
                start_time=old_data["start_time"],
                data=old_data,
                recorder=None,
                recording_dir=tmp,
            )
            assert history_ui.visible_branch(old_source)[-1] == branch.id
            assert all(
                history_ui._preview_path(old_source, node) == ""
                for node in old_source["nodes"]
            )

            recorder.recording = False
            original_get_state = rendering.get_state
            rendering.get_state = lambda: {
                "data": old_data,
                "recording_path": os.path.join(tmp, "previous.json"),
                "recording_dir": tmp,
            }
            try:
                recorder._compressing = True
                assert history_ui._history_source()["kind"] == "live"
                recorder._compressing = False
                recorder._completion_pending = True
                assert history_ui._history_source()["kind"] == "live"
                recorder._completion_pending = False
                assert history_ui._history_source()["kind"] == "loaded"
            finally:
                recorder._compressing = False
                recorder._completion_pending = False
                rendering.get_state = original_get_state

            result = bpy.ops.render_timelapse.restore_history_state(
                node_id=abandoned.id)
            assert result == {"FINISHED"}, result
            active_item = bpy.context.scene.rtl_history_items[
                bpy.context.scene.rtl_history_index]
            assert active_item.node_id == abandoned.id
            restored_subject = next(
                obj for obj in bpy.context.scene.objects
                if obj.get(history_ui._HISTORY_KEY_PROP) == key)
            assert abs(restored_subject.location.x - 4.0) < 1.0e-5
            assert bpy.data.objects.get("HistoryMarker") is None
            assert recorder.state_tree.current_id == abandoned.id
            red = restored_subject.data.materials[0].diffuse_color
            assert red[0] > red[2], tuple(red)
            assert max(vertex.co.x for vertex in restored_subject.data.vertices) <= 1.0

            restored_subject.location.x = 6.0
            continued = recorder.state_tree.add_change(
                time.time(), {}, _snapshot(recorder, restored_subject))
            assert continued is not None
            assert continued.parent_id == abandoned.id

            source = history_ui._live_source(recorder)
            result = bpy.ops.render_timelapse.restore_history_state(
                node_id=branch.id)
            assert result == {"FINISHED"}, result
            restored_subject = next(
                obj for obj in bpy.context.scene.objects
                if obj.get(history_ui._HISTORY_KEY_PROP) == key)
            restored_marker = next(
                obj for obj in bpy.context.scene.objects
                if obj.get(history_ui._HISTORY_KEY_PROP) == marker_key)
            assert abs(restored_subject.location.x + 3.0) < 1.0e-5
            assert abs(restored_marker.location.y - 2.0) < 1.0e-5
            blue = restored_subject.data.materials[0].diffuse_color
            assert blue[2] > blue[0], tuple(blue)
            assert max(vertex.co.x for vertex in restored_subject.data.vertices) >= 2.0
            assert recorder.state_tree.current_id == branch.id
            assert recorder._known_object_keys == {
                key, marker_key}

            # A live History click changes only the current tree pointer. Its
            # mesh/material/mode restoration emits delayed depsgraph updates,
            # but those updates must not become a child state of the target.
            recorder.recording = True
            before_restore = len(recorder.state_tree.nodes)
            result = bpy.ops.render_timelapse.restore_history_state(
                node_id=first.id)
            assert result == {"FINISHED"}, result
            assert recorder.state_tree.current_id == first.id
            assert recorder.state_tree.is_restoring is True
            token = recorder._history_restore_guard_token
            assert isinstance(token, int)

            graph = bpy.context.evaluated_depsgraph_get()
            graph.update()
            depsgraph._depsgraph_callback(bpy.context.scene, graph)
            assert not depsgraph._pending_updates
            history_ui._finish_history_restore(recorder, token)
            assert recorder.state_tree.is_restoring is False
            depsgraph._last_depsgraph_fire_time = 0.0
            assert depsgraph.process_pending_updates(graph) is None
            assert len(recorder.state_tree.nodes) == before_restore

            restored_subject = next(
                obj for obj in bpy.context.scene.objects
                if obj.get(history_ui._HISTORY_KEY_PROP) == key)
            restored_subject.location.x = 2.5
            bpy.context.view_layer.update()
            depsgraph._queue_object(restored_subject, transform=True)
            changed_after_restore = depsgraph.process_pending_updates(
                bpy.context.evaluated_depsgraph_get(), force=True)
            assert changed_after_restore is not None
            assert changed_after_restore.parent_id == first.id
            assert recorder.state_tree.current_id == changed_after_restore.id
            recorder.recording = False

            # An older loaded recording has no preview field but still
            # expands and restores an arbitrary branch state.
            history_ui.restore_state(bpy.context, old_source, abandoned.id)
            loaded_subject = next(
                obj for obj in bpy.context.scene.objects
                if obj.get(history_ui._HISTORY_KEY_PROP) == key)
            assert abs(loaded_subject.location.x - 4.0) < 1.0e-5
            assert history_ui._loaded_current_ids[old_source["key"]] == abandoned.id

            # Restoring a shared object must fail before it can delete or
            # mutate the object in another scene.
            second_scene = bpy.data.scenes.new("History Shared Scene")
            second_scene.collection.objects.link(loaded_subject)
            try:
                try:
                    history_ui.restore_state(
                        bpy.context, old_source, abandoned.id)
                except RuntimeError as exc:
                    assert "linked to multiple scenes" in str(exc)
                else:
                    raise AssertionError("Shared-scene restore was not rejected")
                assert loaded_subject.name in bpy.context.scene.objects
                assert loaded_subject.name in second_scene.objects
            finally:
                second_scene.collection.objects.unlink(loaded_subject)
                bpy.data.scenes.remove(second_scene)

            # Reusing a compatible Sky Texture graph must still restore its
            # changing inputs, not only the Background color and strength.
            first_sky = {
                "use_nodes": True,
                "background_color": [0.1, 0.2, 0.3, 1.0],
                "background_strength": 0.4,
                "background_source": {
                    "type": "SKY",
                    "sky_type": "PREETHAM",
                    "sun_disc": True,
                    "turbidity": 2.0,
                    "ground_albedo": 0.1,
                },
            }
            second_sky = {
                **first_sky,
                "background_strength": 0.8,
                "background_source": {
                    **first_sky["background_source"],
                    "turbidity": 6.0,
                    "ground_albedo": 0.35,
                },
            }
            history_ui._apply_scene_state(
                bpy.context.scene, {"world": first_sky}, old_source)
            history_ui._apply_scene_state(
                bpy.context.scene, {"world": second_sky}, old_source)
            background = next(
                node for node in bpy.context.scene.world.node_tree.nodes
                if node.type == "BACKGROUND"
            )
            sky = background.inputs["Color"].links[0].from_node
            assert (
                abs(background.inputs["Strength"].default_value - 0.8)
                < 1.0e-6
            )
            assert abs(sky.turbidity - 6.0) < 1.0e-6
            assert abs(sky.ground_albedo - 0.35) < 1.0e-6

            recorder.recording = True
            history_ui.reset_session(recorder)
            # Panel drawing is an RNA read-only context. Collection and active
            # preview synchronization belongs to the timer, never draw().
            panel_source = inspect.getsource(
                history_ui.RENDER_TIMELAPSE_PT_history.draw)
            assert "sync_scene(" not in panel_source
            assert "Start recording to build history" not in panel_source
            bpy.context.scene.rtl_history_preview_id = root.id
            history_ui.sync_scene(bpy.context.scene)
            assert (
                bpy.context.scene.rtl_history_preview_id
                == recorder.state_tree.current_id
            )
            # Following a live recording is edge-triggered. Manual preview
            # selection must survive later timer synchronization until the
            # recorder actually moves to a different current state.
            result = bpy.ops.render_timelapse.preview_history_state(
                node_id=root.id)
            assert result == {"FINISHED"}
            history_ui.sync_scene(bpy.context.scene)
            assert bpy.context.scene.rtl_history_preview_id == root.id

            # The visible scroll tail uses the same persistent selection
            # during an active recording as it does for a completed one.
            live_source = history_ui._history_source()
            live_path = history_ui.visible_branch(live_source)
            assert first.id in live_path
            bpy.context.scene.rtl_history_preview_id = first.id
            bpy.context.scene.rtl_history_index = live_path.index(first.id)
            history_ui.sync_scene(bpy.context.scene)
            assert bpy.context.scene.rtl_history_preview_id == first.id

            # A genuine current-state change resumes live following once.
            latest_id = recorder.state_tree.current_id
            assert recorder.state_tree.navigate_to(root.id)
            history_ui.sync_scene(bpy.context.scene)
            assert bpy.context.scene.rtl_history_preview_id == root.id
            assert recorder.state_tree.navigate_to(latest_id)
            history_ui.sync_scene(bpy.context.scene)
            assert bpy.context.scene.rtl_history_preview_id == latest_id
            original_capture_check = history_ui._can_capture_previews
            original_thumbnail_save = history_ui._save_viewport_thumbnail
            try:
                history_ui._can_capture_previews = lambda: True
                history_ui.queue_state_preview(recorder, branch.id)
                assert (recorder, branch.id) in history_ui._pending_previews
                assert not recorder._history_preview_event.is_set()
                recorder.state_tree.is_restoring = True
                history_ui.queue_state_preview(recorder, root.id)
                assert (recorder, root.id) not in history_ui._pending_previews
                recorder.state_tree.is_restoring = False

                # A permanently unavailable GPU context must not leave the
                # recording finalizer waiting on an immortal capture request.
                history_ui.reset_session(recorder)

                def fail_thumbnail(_filepath):
                    raise RuntimeError("test capture failure")

                history_ui._save_viewport_thumbnail = fail_thumbnail
                history_ui.queue_state_preview(recorder, branch.id)
                for _attempt in range(
                    history_ui._MAX_PREVIEW_CAPTURE_FAILURES - 1
                ):
                    history_ui._capture_draw_callback()
                assert (recorder, branch.id) not in history_ui._pending_previews
                assert recorder._history_preview_event.is_set()
                assert not history_ui._preview_capture_failures
            finally:
                history_ui._can_capture_previews = original_capture_check
                history_ui._save_viewport_thumbnail = original_thumbnail_save
            recorder.recording = False
            history_ui.reset_session(recorder)

        print("blender history regression: PASS", flush=True)
    finally:
        recorder_module._recorder = original_recorder
        addon.unregister()
        addon.unregister()
        assert not history_ui._registered
        bpy.ops.wm.read_factory_settings(use_empty=True)


if __name__ == "__main__":
    main()
