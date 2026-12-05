"""Blender-background integration suite for recording and tracking.

Run from the repository root with::

    blender --background --factory-startup --python-exit-code 1 \
        --python tests/blender_tracking_suite.py

The suite deliberately uses Blender's real RNA, evaluated dependency graph,
file-load handlers, undo callbacks, and compression modules.  It writes only
inside a temporary directory and raises on the first failed assertion so
``--python-exit-code`` produces a non-zero process status.
"""

from __future__ import annotations

import copy
import os
import math
from pathlib import Path
import sys
import tempfile
import time


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import bmesh  # noqa: E402
import bpy  # noqa: E402
from mathutils import Matrix, Quaternion  # noqa: E402

import render_timelapse as addon  # noqa: E402
from render_timelapse import tracking  # noqa: E402
from render_timelapse.rendering import loader  # noqa: E402
from render_timelapse.rendering import scene as scene_builder  # noqa: E402
from render_timelapse.storage import (  # noqa: E402
    read_json,
    stdlib_zstd_available,
)
from render_timelapse.tracking import depsgraph, undo_redo, viewport  # noqa: E402
from render_timelapse.tracking.recorder import EventRecorder, get_recorder  # noqa: E402


def _section(name: str) -> None:
    print(f"[tracking-suite] {name}", flush=True)


def _test_world_background_snapshot() -> None:
    _section("recorded World graph snapshot")
    world = bpy.context.scene.world
    if world is None:
        world = bpy.data.worlds.new("TrackingWorld")
        bpy.context.scene.world = world
    world.use_nodes = True
    tree = world.node_tree
    tree.nodes.clear()
    decoy_output = tree.nodes.new("ShaderNodeOutputWorld")
    decoy_background = tree.nodes.new("ShaderNodeBackground")
    tree.links.new(
        decoy_background.outputs["Background"],
        decoy_output.inputs["Surface"],
    )
    output = tree.nodes.new("ShaderNodeOutputWorld")
    output.is_active_output = True
    background = tree.nodes.new("ShaderNodeBackground")
    tree.links.new(background.outputs["Background"], output.inputs["Surface"])
    background.inputs["Color"].default_value = (0.1, 0.2, 0.3, 1.0)
    background.inputs["Strength"].default_value = 0.65

    snapshot = depsgraph._extract_world_data(world)
    assert snapshot["background_color"] == [0.1, 0.2, 0.3, 1.0]
    assert snapshot["background_strength"] == 0.65
    assert snapshot["background_source"] == {"type": "COLOR"}

    image = bpy.data.images.new("TrackingEnvironment", width=2, height=1)
    image.colorspace_settings.name = "Non-Color"
    environment = tree.nodes.new("ShaderNodeTexEnvironment")
    environment.image = image
    environment.projection = "MIRROR_BALL"
    environment.interpolation = "Closest"
    tree.links.new(environment.outputs["Color"], background.inputs["Color"])
    asset = {
        "original": "//tracking_environment.hdr",
        "copied": "assets/environment.hdr",
        "hash": "world-asset-revision",
    }
    snapshot = depsgraph._extract_world_data(world, {image.name_full: asset})
    source = snapshot["background_source"]
    assert source["type"] == "ENVIRONMENT"
    assert source["image"] == image.name_full
    assert source["image_colorspace"] == "Non-Color"
    assert source["projection"] == "MIRROR_BALL"
    assert source["interpolation"] == "Closest"
    assert source["image_asset"] == asset
    assert source["image_asset"] is not asset

    coordinates = tree.nodes.new("ShaderNodeTexCoord")
    tree.links.new(coordinates.outputs["Generated"], environment.inputs["Vector"])
    unsupported = depsgraph._extract_world_data(world)
    assert unsupported["background_source"]["type"] == "UNSUPPORTED"
    assert unsupported["background_source"]["reason"] == "linked_vector"
    tree.links.remove(environment.inputs["Vector"].links[0])

    strength = tree.nodes.new("ShaderNodeValue")
    tree.links.new(strength.outputs["Value"], background.inputs["Strength"])
    unsupported = depsgraph._extract_world_data(world)
    assert unsupported["background_source"]["type"] == "UNSUPPORTED"
    assert unsupported["background_source"]["reason"] == "linked_strength"
    tree.links.remove(background.inputs["Strength"].links[0])

    tree.links.remove(background.inputs["Color"].links[0])
    sky = tree.nodes.new("ShaderNodeTexSky")
    sky.sky_type = "PREETHAM"
    sky.sun_direction = (0.2, 0.3, 0.9)
    sky.sun_elevation = 0.42
    sky.sun_rotation = 1.15
    sky.altitude = 825.0
    sky.air_density = 0.77
    sky.aerosol_density = 1.3
    sky.ozone_density = 0.28
    tree.links.new(sky.outputs["Color"], background.inputs["Color"])
    snapshot = depsgraph._extract_world_data(world)
    source = snapshot["background_source"]
    assert source["type"] == "SKY"
    assert source["sky_type"] == "PREETHAM"
    assert source["sun_direction"] == [0.2, 0.3, 0.9]
    assert source["sun_elevation"] == 0.42
    assert source["sun_rotation"] == 1.15
    assert source["altitude"] == 825.0
    assert source["air_density"] == 0.77
    assert source["aerosol_density"] == 1.3
    assert source["ozone_density"] == 0.28

    tree.nodes.clear()
    output = tree.nodes.new("ShaderNodeOutputWorld")
    background = tree.nodes.new("ShaderNodeBackground")
    tree.links.new(background.outputs["Background"], output.inputs["Surface"])
    bpy.data.images.remove(image)


def _assert_tracking_hooks(expected: int) -> None:
    for list_name, function, key, legacy in tracking._handler_specs():
        handlers = getattr(bpy.app.handlers, list_name)
        matches = sum(
            tracking._is_our_handler(candidate, function, key, legacy)
            for candidate in handlers
        )
        assert matches == expected, (list_name, matches, expected)

    for key, function, _interval in tracking._timer_specs():
        registered = bpy.app.timers.is_registered(function)
        assert registered is bool(expected), (key, registered, expected)


def _ensure_object_mode() -> None:
    active = bpy.context.object
    if active is not None and active.mode != "OBJECT":
        bpy.ops.object.mode_set(mode="OBJECT")


def _empty_current_scene() -> bpy.types.Scene:
    _ensure_object_mode()
    scene = bpy.context.scene
    assert scene is not None
    for obj in tuple(scene.objects):
        bpy.data.objects.remove(obj, do_unlink=True)
    bpy.context.view_layer.update()
    assert not scene.objects
    return scene


def _make_triangle(name: str, *, location=(0.0, 0.0, 0.0)) -> bpy.types.Object:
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


def _clear_deferred_work() -> None:
    depsgraph._pending_updates.clear()
    depsgraph._pending_scene_update = False
    depsgraph._sculpt_capture_queue.clear()
    depsgraph._sculpt_stroke_seen_active = False
    depsgraph._processing_sculpt_capture = False
    depsgraph._processing_edit_refresh = False
    depsgraph._dyntopo_pending.clear()


def _force_capture(*updates):
    """Evaluate Blender, queue selected objects, and synchronously capture."""
    bpy.context.view_layer.update()
    graph = bpy.context.evaluated_depsgraph_get()
    graph.update()

    # Real handlers remain installed throughout the test.  A deliberately
    # huge debounce interval prevents them from racing this deterministic
    # trailing-edge capture. Additions and removals are still discovered by
    # process_pending_updates itself.
    _clear_deferred_work()
    for obj, flags in updates:
        depsgraph._queue_object(obj, **flags)

    before = len(get_recorder().state_tree.nodes)
    result = depsgraph.process_pending_updates(depsgraph=graph, force=True)
    if result is not None:
        return result
    nodes = get_recorder().state_tree.nodes
    return nodes[-1] if len(nodes) > before else None


def _resolved_objects() -> dict:
    recorder = get_recorder()
    return recorder.state_tree._resolve_prev_objects(
        recorder.state_tree.current_id)


def _test_registration_and_load(temp_dir: Path) -> None:
    _section("duplicate registration and persistent save/load hooks")
    addon.register()
    addon.register()
    _assert_tracking_hooks(1)

    blend_path = temp_dir / "tracking_lifecycle.blend"
    result = bpy.ops.wm.save_as_mainfile(
        filepath=os.fspath(blend_path),
        check_existing=False,
    )
    assert result == {"FINISHED"}, result
    result = bpy.ops.wm.open_mainfile(filepath=os.fspath(blend_path))
    assert result == {"FINISHED"}, result
    assert bpy.context.scene is not None
    _assert_tracking_hooks(1)


def _test_rotation_and_instance_layer_roundtrip(temp_dir: Path) -> None:
    _section("rotations, parenting, light data, and flattened-instance layers")
    recorder = get_recorder()
    probe = _make_triangle("RotationProbe")
    probe.rotation_mode = 'ZYX'
    probe.rotation_euler = (0.91, -0.37, 0.28)
    expected = probe.rotation_euler.to_quaternion()
    graph = bpy.context.evaluated_depsgraph_get()
    bpy.context.view_layer.update()
    captured = depsgraph._extract_object_data(
        probe, recorder, graph, include_geometry=False, force=True)
    recorded = Quaternion(captured["rotation_quaternion"])
    assert recorded.rotation_difference(expected).angle < 1.0e-6

    scene_camera = bpy.data.objects.get("Camera")
    if scene_camera is not None:
        camera_state = depsgraph._extract_object_data(
            scene_camera,
            recorder,
            graph,
            include_geometry=False,
            force=True,
        )
        assert "camera" not in camera_state

    replay = bpy.data.objects.new("RotationReplay", None)
    bpy.context.scene.collection.objects.link(replay)
    scene_builder._set_obj_transforms(replay, captured)
    assert replay.rotation_mode == 'QUATERNION'
    assert replay.rotation_quaternion.rotation_difference(expected).angle < 1.0e-6

    parent = bpy.data.objects.new("KeepTransformParent", None)
    parent.location = (4.0, -2.0, 1.0)
    bpy.context.scene.collection.objects.link(parent)
    bpy.context.view_layer.update()
    world_before_parenting = probe.matrix_world.copy()
    probe.parent = parent
    probe.matrix_parent_inverse = parent.matrix_world.inverted_safe()
    bpy.context.view_layer.update()
    parented = depsgraph._extract_object_data(
        probe, recorder, graph, include_geometry=False, force=True)
    for actual_row, expected_row in zip(parented["matrix_world"], world_before_parenting):
        assert all(
            abs(float(actual) - float(expected_value)) <= 1.0e-6
            for actual, expected_value in zip(actual_row, expected_row)
        )
    replay_parent = bpy.data.objects.new("KeepTransformReplayParent", None)
    replay_parent.matrix_world = parent.matrix_world
    bpy.context.scene.collection.objects.link(replay_parent)
    scene_builder._set_obj_transforms(replay, parented)
    replay.parent = replay_parent
    replay.matrix_parent_inverse = Matrix(parented["matrix_parent_inverse"])
    bpy.context.view_layer.update()
    for actual_row, expected_row in zip(replay.matrix_world, world_before_parenting):
        assert all(
            abs(float(actual) - float(expected_value)) <= 1.0e-6
            for actual, expected_value in zip(actual_row, expected_row)
        ), (tuple(actual_row), tuple(expected_row), parented)

    area_data = bpy.data.lights.new("AreaRegressionData", "AREA")
    area_data.shape = 'RECTANGLE'
    area_data.size = 3.25
    area_data.size_y = 1.75
    area_data.spread = 0.61
    area = bpy.data.objects.new("AreaRegression", area_data)
    bpy.context.scene.collection.objects.link(area)
    area_state = depsgraph._extract_object_data(
        area, recorder, graph, include_geometry=False, force=True)
    assert area_state["light"]["shape"] == 'RECTANGLE'
    assert area_state["light"]["size"] == 3.25
    assert area_state["light"]["size_y"] == 1.75
    assert area_state["light"]["spread"] == 0.61

    probe_data = bpy.data.lightprobes.new("ProbeRegressionData", "SPHERE")
    probe_data.influence_distance = 7.25
    light_probe = bpy.data.objects.new("ProbeRegression", probe_data)
    bpy.context.scene.collection.objects.link(light_probe)
    probe_state = depsgraph._extract_object_data(
        light_probe, recorder, graph, include_geometry=False, force=True)
    assert probe_state["light_probe"]["probe_type"] == 'SPHERE'
    assert probe_state["light_probe"]["influence_distance"] == 7.25

    volume_data = bpy.data.lightprobes.new("VolumeProbeRegressionData", "VOLUME")
    volume_data.resolution_x = 6
    volume_data.resolution_y = 5
    volume_data.resolution_z = 4
    volume_data.intensity = 1.75
    volume_probe = bpy.data.objects.new("VolumeProbeRegression", volume_data)
    bpy.context.scene.collection.objects.link(volume_probe)
    volume_state = depsgraph._extract_object_data(
        volume_probe, recorder, graph, include_geometry=False, force=True)
    assert volume_state["light_probe"]["resolution_x"] == 6
    assert volume_state["light_probe"]["intensity"] == 1.75

    area_replay = scene_builder._create_object(
        bpy.context.scene,
        "area-replay",
        area_state,
        owner_token="typed-light-regression",
    )
    probe_replay = scene_builder._create_object(
        bpy.context.scene,
        "probe-replay",
        probe_state,
        owner_token="typed-light-regression",
    )
    volume_replay = scene_builder._create_object(
        bpy.context.scene,
        "volume-probe-replay",
        volume_state,
        owner_token="typed-light-regression",
    )
    assert area_replay.type == 'LIGHT'
    assert area_replay.data.shape == 'RECTANGLE'
    assert area_replay.data.size == 3.25
    assert area_replay.data.size_y == 1.75
    assert probe_replay.type == 'LIGHT_PROBE'
    assert probe_replay.data.influence_distance == 7.25
    assert volume_replay.type == 'LIGHT_PROBE'
    assert volume_replay.data.type == 'VOLUME'
    assert volume_replay.data.resolution_x == 6
    assert volume_replay.data.intensity == 1.75

    # Exercise the exact initial-capture path that previously failed when a
    # LightProbe was present in the scene.
    probe_recorder = EventRecorder()
    assert probe_recorder.start(os.fspath(temp_dir / "probe-recording"))
    last_view = probe_recorder.viewport.last_resolved()
    if last_view is None:
        last_view = ([0, 0, 0], [1, 0, 0, 0], 5.0, "PERSP", 50.0)
        probe_recorder.viewport.add(
            probe_recorder.start_time, 0, *last_view)
    original_viewport_reader = viewport._get_viewport_state
    try:
        viewport._get_viewport_state = lambda: (
            last_view[0], last_view[1], last_view[2], last_view[3],
            last_view[4] + 35.0, Matrix.Identity(4),
        )
        assert viewport.capture_final_viewport(probe_recorder)
        assert probe_recorder.viewport.last_resolved()[4] == last_view[4] + 35.0
    finally:
        viewport._get_viewport_state = original_viewport_reader
    # Periodic crash recovery is compact and compressed while recording.
    probe_recorder._save_to_file()
    probe_recorder._save_thread.join(timeout=30.0)
    assert not probe_recorder._save_thread.is_alive()
    raw_probe_path = Path(probe_recorder.output_path)
    compressed_probe_path = Path(probe_recorder.checkpoint_output_path)
    assert compressed_probe_path.is_file()
    assert not raw_probe_path.exists()
    assert read_json(compressed_probe_path)["state_tree"]["nodes"]
    assert loader.load_recording(os.fspath(compressed_probe_path)) is not None
    assert probe_recorder._last_file_size == probe_recorder._recording_bundle_size()
    original_write_json = tracking.recorder.write_json

    def fail_compressed_probe(path, data, **kwargs):
        if os.path.abspath(os.fspath(path)) == os.path.abspath(
                os.fspath(compressed_probe_path)):
            raise OSError("intentional compressed-write failure")
        return original_write_json(path, data, **kwargs)

    tracking.recorder.write_json = fail_compressed_probe
    try:
        assert probe_recorder.stop() > 0
        probe_recorder._finalize_thread.join(timeout=30.0)
        assert not probe_recorder._finalize_thread.is_alive()
    finally:
        tracking.recorder.write_json = original_write_json
    assert probe_recorder.last_error == ""
    assert probe_recorder.completed_output_path == os.fspath(raw_probe_path)
    assert raw_probe_path.is_file()
    assert not compressed_probe_path.exists()
    assert loader.load_recording(os.fspath(raw_probe_path)) is not None

    # Simulate an older Blender/Python build and verify that live checkpoints,
    # the final main file, and sidecars all fall back to gzip.
    original_zstd_available = tracking.recorder.stdlib_zstd_available
    tracking.recorder.stdlib_zstd_available = lambda: False
    try:
        gzip_recorder = EventRecorder()
        assert gzip_recorder.start(os.fspath(temp_dir / "gzip-recording"))
        gzip_recorder._save_to_file()
        gzip_recorder._save_thread.join(timeout=30.0)
        assert not gzip_recorder._save_thread.is_alive()
        assert gzip_recorder.checkpoint_output_path.endswith(".json.gz")
        assert Path(gzip_recorder.checkpoint_output_path).is_file()
        assert not Path(gzip_recorder.output_path).exists()
        assert gzip_recorder.stop() > 0
        gzip_recorder._finalize_thread.join(timeout=30.0)
        assert not gzip_recorder._finalize_thread.is_alive()
    finally:
        tracking.recorder.stdlib_zstd_available = original_zstd_available
    gzip_raw_path = Path(gzip_recorder.output_path)
    gzip_path = Path(f"{gzip_raw_path}.gz")
    assert gzip_recorder.completed_output_path == os.fspath(gzip_path)
    assert gzip_path.is_file()
    assert not gzip_raw_path.exists()
    assert not Path(f"{gzip_raw_path}.zst").exists()
    for reference in _mesh_references(read_json(gzip_path)):
        sidecar = gzip_path.parent / reference["file"]
        assert sidecar.name.endswith(".json.gz"), sidecar
        assert sidecar.is_file(), sidecar
    scene_builder._keyframe_object_transforms(
        bpy.context.scene,
        [{
            "id": 0,
            "start_frame": 0,
            "frame": 0,
            "objects": {"probe": captured},
        }],
        {"probe": replay},
        "rotation-regression",
    )
    bpy.context.scene.frame_set(0)
    assert replay.rotation_quaternion.rotation_difference(expected).angle < 1.0e-6

    hemisphere_replay = bpy.data.objects.new("HemisphereReplay", None)
    bpy.context.scene.collection.objects.link(hemisphere_replay)
    rotation_timeline = []
    for frame, degrees in enumerate((350.0, 10.0, 20.0)):
        quaternion = Quaternion((0.0, 0.0, 1.0), math.radians(degrees))
        rotation_timeline.append({
            "id": frame,
            "start_frame": frame,
            "frame": frame,
            "objects": {"hemisphere": {
                "rotation_quaternion": list(quaternion),
            }},
        })
    scene_builder._keyframe_object_transforms(
        bpy.context.scene,
        rotation_timeline,
        {"hemisphere": hemisphere_replay},
        "quaternion-hemisphere-regression",
    )
    emitted = []
    for frame in range(3):
        bpy.context.scene.frame_set(frame)
        emitted.append(hemisphere_replay.rotation_quaternion.copy())
    assert emitted[0].dot(emitted[1]) > 0.0
    assert emitted[1].dot(emitted[2]) > 0.0

    material = bpy.data.materials.new("InstanceMergeMaterial")

    def part(offset, color, weights, *, with_material):
        return ({
            "vertices": [
                [offset, 0, 0], [offset + 1, 0, 0], [offset, 1, 0],
            ],
            "edges": [[0, 1], [1, 2], [2, 0]],
            "faces": [[0, 1, 2]],
            "face_material_indices": [0],
            "face_smooth": [True],
            "uv_data": {"InstanceUV": [[0, 0], [1, 0], [0, 1]]},
            "color_data": {
                "InstanceColor": {
                    "domain": "POINT",
                    "data_type": "FLOAT_COLOR",
                    "values": [list(color)] * 3,
                }
            },
            "attributes": [{
                "name": "weight",
                "domain": "POINT",
                "data_type": "FLOAT",
                "property": "value",
                "values": list(weights),
            }],
        }, [material] if with_material else [], None)

    merged, merged_materials = depsgraph._merge_mesh_parts([
        part(0, (1, 0, 0, 1), (1, 2, 3), with_material=True),
        part(2, (0, 0, 1, 1), (4, 5, 6), with_material=False),
    ])
    assert merged["face_material_indices"] == [0, 1]
    assert merged_materials == [material, None]
    assert len(merged["color_data"]["InstanceColor"]["values"]) == 6
    weight = next(item for item in merged["attributes"] if item["name"] == "weight")
    assert weight["values"] == [1, 2, 3, 4, 5, 6]

    replay_area_data = area_replay.data
    replay_probe_data = probe_replay.data
    replay_volume_data = volume_replay.data
    bpy.data.objects.remove(volume_replay, do_unlink=True)
    bpy.data.objects.remove(probe_replay, do_unlink=True)
    bpy.data.objects.remove(area_replay, do_unlink=True)
    bpy.data.lightprobes.remove(replay_probe_data)
    bpy.data.lightprobes.remove(replay_volume_data)
    bpy.data.lights.remove(replay_area_data)
    bpy.data.objects.remove(light_probe, do_unlink=True)
    bpy.data.objects.remove(volume_probe, do_unlink=True)
    bpy.data.objects.remove(area, do_unlink=True)
    bpy.data.lightprobes.remove(volume_data)
    bpy.data.lightprobes.remove(probe_data)
    bpy.data.lights.remove(area_data)
    bpy.data.objects.remove(replay_parent, do_unlink=True)
    bpy.data.objects.remove(parent, do_unlink=True)
    bpy.data.objects.remove(hemisphere_replay, do_unlink=True)
    bpy.data.objects.remove(replay, do_unlink=True)
    bpy.data.objects.remove(probe, do_unlink=True)
    bpy.data.materials.remove(material)


def _test_real_geometry_nodes_instances_and_multi_edit() -> None:
    _section("real unrealized GN instances and multi-object Edit mode")
    recorder = get_recorder()

    host_mesh = bpy.data.meshes.new("GNInstanceHostMesh")
    host = bpy.data.objects.new("GNInstanceHost", host_mesh)
    bpy.context.scene.collection.objects.link(host)
    group = bpy.data.node_groups.new("GNInstanceRegression", "GeometryNodeTree")
    group.interface.new_socket(
        name="Geometry", in_out='INPUT', socket_type="NodeSocketGeometry")
    group.interface.new_socket(
        name="Geometry", in_out='OUTPUT', socket_type="NodeSocketGeometry")
    output = group.nodes.new("NodeGroupOutput")
    line = group.nodes.new("GeometryNodeMeshLine")
    line.inputs["Count"].default_value = 2
    cube = group.nodes.new("GeometryNodeMeshCube")
    instances = group.nodes.new("GeometryNodeInstanceOnPoints")
    group.links.new(line.outputs["Mesh"], instances.inputs["Points"])
    group.links.new(cube.outputs["Mesh"], instances.inputs["Instance"])
    group.links.new(instances.outputs["Instances"], output.inputs["Geometry"])
    modifier = host.modifiers.new("UnrealizedInstances", "NODES")
    modifier.node_group = group
    bpy.context.view_layer.update()
    graph = bpy.context.evaluated_depsgraph_get()
    graph.update()
    mesh_state, _materials = depsgraph._extract_evaluated_geometry(host, graph)
    assert mesh_state["verts_count"] == 16, mesh_state["verts_count"]
    assert mesh_state["faces_count"] == 12, mesh_state["faces_count"]

    edit_a = _make_triangle("MultiEditA")
    edit_b = _make_triangle("MultiEditB")
    for obj in bpy.context.scene.objects:
        obj.select_set(False)
    edit_a.select_set(True)
    edit_b.select_set(True)
    bpy.context.view_layer.objects.active = edit_a
    assert bpy.ops.object.mode_set(mode="EDIT") == {"FINISHED"}
    edit_b_mesh = bmesh.from_edit_mesh(edit_b.data)
    edit_b_mesh.verts.ensure_lookup_table()
    edit_b_mesh.verts[0].co.x = 0.000456
    bmesh.update_edit_mesh(edit_b.data, loop_triangles=False, destructive=False)
    graph = bpy.context.evaluated_depsgraph_get()
    captured = depsgraph._extract_object_data(
        edit_b, recorder, graph, include_geometry=True, force=True)
    assert captured["mesh"]["vertices"][0][0] == 0.000456
    assert captured["mesh_is_evaluated"] is False
    assert bpy.ops.object.mode_set(mode="OBJECT") == {"FINISHED"}

    bpy.data.objects.remove(edit_b, do_unlink=True)
    bpy.data.objects.remove(edit_a, do_unlink=True)
    bpy.data.objects.remove(host, do_unlink=True)
    bpy.data.node_groups.remove(group)

def _test_object_lifecycle() -> None:
    _section("empty start and create/rename/unparent/delete lifecycle")
    recorder = get_recorder()
    scene = _empty_current_scene()
    recorder.depsgraph_rate_limit = 1.0e30
    assert recorder.start(recorder.data_dir)
    assert recorder.state_tree.current_id == 0
    assert recorder.state_tree.nodes[0].objects == {}
    _clear_deferred_work()

    # A modal transform can emit many depsgraph updates. They must remain one
    # pending snapshot until the dependency graph has been quiet for the
    # debounce interval.
    debounce_probe = _make_triangle("DebounceProbe")
    assert _force_capture() is not None
    recorder.depsgraph_rate_limit = 0.2
    before = len(recorder.state_tree.nodes)
    for location in (1.0, 2.0, 3.0):
        debounce_probe.location.x = location
        bpy.context.view_layer.update()
        graph = bpy.context.evaluated_depsgraph_get()
        graph.update()
        depsgraph._queue_object(debounce_probe, transform=True)
        depsgraph._last_depsgraph_fire_time = time.time()
        assert depsgraph.process_pending_updates(graph) is None
        assert len(recorder.state_tree.nodes) == before
    depsgraph._last_depsgraph_fire_time -= 1.0
    debounced = depsgraph.process_pending_updates(graph)
    assert debounced is not None
    assert len(recorder.state_tree.nodes) == before + 1
    probe_key = recorder.object_key(debounce_probe)
    assert _resolved_objects()[probe_key]["location"] == [3.0, 0.0, 0.0]
    bpy.data.objects.remove(debounce_probe, do_unlink=True)
    assert _force_capture() is not None
    recorder.depsgraph_rate_limit = 1.0e30

    parent = bpy.data.objects.new("LifecycleParent", None)
    scene.collection.objects.link(parent)
    subject = _make_triangle("LifecycleSubject")
    subject.parent = parent
    created = _force_capture()
    assert created is not None

    parent_key = recorder.object_key(parent)
    subject_key = recorder.object_key(subject)
    state = _resolved_objects()
    assert state[subject_key]["name"] == "LifecycleSubject"
    assert state[subject_key]["parent"] == parent_key

    subject.name = "LifecycleRenamed"
    renamed = _force_capture((subject, {"transform": True}))
    assert renamed is not None
    assert recorder.object_key(subject) == subject_key
    assert renamed.objects[subject_key]["name"] == "LifecycleRenamed"
    assert _resolved_objects()[subject_key]["name"] == "LifecycleRenamed"

    subject.parent = None
    unparented = _force_capture((subject, {"transform": True}))
    assert unparented is not None
    assert subject_key in unparented.objects
    assert "parent" in unparented.objects[subject_key]
    assert unparented.objects[subject_key]["parent"] is None
    assert _resolved_objects()[subject_key]["parent"] is None

    bpy.data.objects.remove(subject, do_unlink=True)
    deleted = _force_capture()
    assert deleted is not None
    assert deleted.objects == {f"{subject_key}_removed": True}
    assert subject_key not in _resolved_objects()

    bpy.data.objects.remove(parent, do_unlink=True)
    parent_deleted = _force_capture()
    assert parent_deleted is not None
    assert parent_deleted.objects == {f"{parent_key}_removed": True}


def _test_partial_updates_and_evaluated_modifier():
    _section("partial two-object updates and evaluated modifier geometry")
    recorder = get_recorder()
    obj_a = _make_triangle("TrackedA")
    obj_b = _make_triangle("TrackedB", location=(5.0, 0.0, 0.0))
    created = _force_capture()
    assert created is not None

    key_a = recorder.object_key(obj_a)
    key_b = recorder.object_key(obj_b)
    initial = _resolved_objects()
    assert {key_a, key_b}.issubset(initial)
    b_location = list(initial[key_b]["location"])
    b_mesh = initial[key_b]["mesh"]

    obj_a.location.x = 2.5
    partial = _force_capture((obj_a, {"transform": True}))
    assert partial is not None
    assert set(partial.objects) == {key_a}, partial.objects
    resolved = _resolved_objects()
    assert resolved[key_a]["location"] == [2.5, 0.0, 0.0]
    assert resolved[key_b]["location"] == b_location
    assert resolved[key_b]["mesh"] == b_mesh

    modifier = obj_a.modifiers.new("IntegrationArray", "ARRAY")
    modifier.count = 3
    modifier.use_relative_offset = True
    modifier.relative_offset_displace = (2.0, 0.0, 0.0)
    evaluated = _force_capture((obj_a, {"geometry": True}))
    assert evaluated is not None
    resolved_a = _resolved_objects()[key_a]
    mesh = resolved_a["mesh"]
    assert resolved_a["mesh_is_evaluated"] is True
    assert mesh["verts_count"] == 9, mesh["verts_count"]
    assert mesh["faces_count"] == 3, mesh["faces_count"]
    assert len(mesh["vertices"]) == 9
    assert any(
        item["type"] == "ARRAY" and item["count"] == 3
        for item in resolved_a["modifiers"]
    )
    assert key_b in _resolved_objects()
    return obj_a, obj_b, key_a, key_b


def _test_material_revisions_and_slot_removal(
    obj: bpy.types.Object,
    object_key: str,
    output_dir: Path,
) -> tuple[str, str]:
    _section("material revisions and explicit slot removal")
    recorder = get_recorder()
    material = bpy.data.materials.new("TrackingRevisionMaterial")
    material.diffuse_color = (0.8, 0.1, 0.05, 1.0)
    material.roughness = 0.65
    obj.data.materials.append(material)

    first_node = _force_capture((obj, {"shading": True}))
    assert first_node is not None
    first_slots = _resolved_objects()[object_key]["material_slots"]
    assert len(first_slots) == 1
    first_snapshot = first_slots[0]["snapshot"]
    assert first_snapshot in recorder._material_library

    material.diffuse_color = (0.05, 0.2, 0.9, 1.0)
    material.roughness = 0.15
    second_node = _force_capture((obj, {"shading": True}))
    assert second_node is not None
    second_slots = _resolved_objects()[object_key]["material_slots"]
    second_snapshot = second_slots[0]["snapshot"]
    assert second_snapshot != first_snapshot
    assert {first_snapshot, second_snapshot}.issubset(
        recorder._material_library)

    for snapshot in (first_snapshot, second_snapshot):
        entry = recorder._material_library[snapshot]
        assert entry["snapshot"]["name"] == material.name_full
        library = entry.get("library")
        assert library, entry
        assert (output_dir / library).is_file(), library

    obj.data.materials.clear()
    removed = _force_capture((obj, {"shading": True}))
    assert removed is not None
    assert removed.objects[object_key]["material_slots"] == []
    assert _resolved_objects()[object_key]["material_slots"] == []
    return first_snapshot, second_snapshot


def _test_edit_mode_trailing_flush(
    obj: bpy.types.Object,
    object_key: str,
) -> None:
    _section("edit-mode modal deferral and one-shot trailing flush")
    recorder = get_recorder()
    for candidate in bpy.context.scene.objects:
        candidate.select_set(False)
    obj.select_set(True)
    bpy.context.view_layer.objects.active = obj
    assert bpy.ops.object.mode_set(mode="EDIT") == {"FINISHED"}

    edit_mesh = bmesh.from_edit_mesh(obj.data)
    edit_mesh.verts.ensure_lookup_table()
    edit_mesh.verts[0].co.x = 1.75
    bmesh.ops.subdivide_edges(
        edit_mesh,
        edges=list(edit_mesh.edges),
        cuts=23,
    )
    bmesh.update_edit_mesh(obj.data, loop_triangles=False, destructive=True)

    _force_capture((obj, {"geometry": True}))
    pending = recorder._edit_pending.get(object_key)
    assert pending is not None
    assert pending["pending_mesh"]["vertices"][0][0] == 1.75
    assert pending["pending_mesh"]["verts_count"] > 23

    pending["t_last_update"] = time.time() - 1.0
    before = len(recorder.state_tree.nodes)
    original_modal_check = depsgraph._edit_mesh_operation_is_modal
    try:
        depsgraph._edit_mesh_operation_is_modal = lambda: True
        for _iteration in range(3):
            assert tracking._ui_redraw_timer() == 0.5
            assert object_key in recorder._edit_pending
            assert len(recorder.state_tree.nodes) == before
    finally:
        depsgraph._edit_mesh_operation_is_modal = original_modal_check

    assert tracking._ui_redraw_timer() == 0.5
    assert object_key not in recorder._edit_pending
    assert len(recorder.state_tree.nodes) == before + 1
    moved = _resolved_objects()[object_key]["mesh"]
    assert moved["vertices"][0][0] == 1.75, moved["vertices"][0]

    # Synchronizing evaluated Edit geometry must not feed its own depsgraph
    # notification back into a fresh pending state on every UI timer tick.
    for _iteration in range(5):
        bpy.context.view_layer.update()
        assert tracking._ui_redraw_timer() == 0.5
        assert object_key not in recorder._edit_pending
        assert len(recorder.state_tree.nodes) == before + 1

    assert bpy.ops.object.mode_set(mode="OBJECT") == {"FINISHED"}
    _force_capture((obj, {"geometry": True}))


def _test_sculpt_stroke_capture(
    obj: bpy.types.Object,
    object_key: str,
) -> None:
    _section("completed sculpt strokes use the live original mesh")
    for candidate in bpy.context.scene.objects:
        candidate.select_set(False)
    obj.select_set(True)
    bpy.context.view_layer.objects.active = obj
    assert bpy.ops.sculpt.sculptmode_toggle() == {"FINISHED"}
    assert bpy.context.mode == "SCULPT"
    assert _force_capture((obj, {"geometry": True})) is not None

    graph = bpy.context.evaluated_depsgraph_get()
    stale_mesh, stale_materials = depsgraph._extract_evaluated_geometry(
        obj, graph)
    assert stale_mesh is not None
    original_extract = depsgraph._extract_evaluated_geometry

    def frozen_evaluated_geometry(_obj, _graph):
        # Blender's evaluated copy can remain at mode-entry geometry between
        # strokes. This models that real behavior without requiring a GUI
        # brush operator in the background integration suite.
        return copy.deepcopy(stale_mesh), list(stale_materials)

    depsgraph._extract_evaluated_geometry = frozen_evaluated_geometry
    try:
        previous_z = obj.data.vertices[0].co.z
        previous_count = len(get_recorder().state_tree.nodes)
        for offset in (0.25, 0.5):
            obj.data.vertices[0].co.z = previous_z + offset
            obj.data.update()
            stroke = _force_capture((obj, {"geometry": True}))
            assert stroke is not None
            assert len(get_recorder().state_tree.nodes) == previous_count + 1
            previous_count += 1
            recorded = _resolved_objects()[object_key]
            assert recorded["mesh_is_evaluated"] is False
            assert (
                recorded["mesh"]["vertices"][0][2]
                == round(previous_z + offset, 6)
            )

        # The dedicated sculpt timer waits for the stroke's trailing edge,
        # then commits without waiting for the slower panel redraw timer.
        obj.data.vertices[0].co.z = previous_z + 0.75
        obj.data.update()
        _clear_deferred_work()
        depsgraph._queue_object(obj, geometry=True)
        depsgraph._sculpt_capture_queue.append(obj.name_full)
        depsgraph._dyntopo_pending.add(int(obj.session_uid))
        previous_count = len(get_recorder().state_tree.nodes)
        original_modal_check = depsgraph._sculpt_stroke_is_modal
        try:
            depsgraph._sculpt_stroke_is_modal = lambda: True
            depsgraph._last_depsgraph_fire_time = 0.0
            assert depsgraph.process_pending_updates() is None
            assert int(obj.session_uid) in depsgraph._pending_updates
            depsgraph.process_dyntopo_pending()
            assert int(obj.session_uid) in depsgraph._dyntopo_pending
            assert depsgraph.process_sculpt_capture() == 0.03
            assert depsgraph._sculpt_stroke_seen_active is True
            assert len(get_recorder().state_tree.nodes) == previous_count
            assert depsgraph._sculpt_capture_queue == [obj.name_full]

            depsgraph._sculpt_stroke_is_modal = lambda: False
            assert depsgraph.process_sculpt_capture() is None
            assert depsgraph._sculpt_stroke_seen_active is False
            assert len(get_recorder().state_tree.nodes) == previous_count + 1
            assert depsgraph._sculpt_capture_queue == []
            recorded = _resolved_objects()[object_key]
            assert recorded["mesh"]["vertices"][0][2] == round(
                previous_z + 0.75, 6
            )
        finally:
            depsgraph._sculpt_stroke_is_modal = original_modal_check
    finally:
        depsgraph._extract_evaluated_geometry = original_extract

    # Dynamic Topology uses an internal BMesh. It must retain the evaluated
    # fallback instead of reading regular Sculpt mode's original Mesh path.
    assert bpy.ops.sculpt.dynamic_topology_toggle() == {"FINISHED"}
    assert obj.use_dynamic_topology_sculpting is True
    evaluated_marker = copy.deepcopy(stale_mesh)
    evaluated_marker["vertices"][0][2] = 123.456
    original_sculpt_extract = depsgraph._extract_sculpt_mesh_fresh

    def reject_regular_sculpt_path(_obj):
        raise AssertionError("Dyntopo read the regular sculpt Mesh")

    depsgraph._extract_sculpt_mesh_fresh = reject_regular_sculpt_path
    depsgraph._extract_evaluated_geometry = lambda _obj, _graph: (
        copy.deepcopy(evaluated_marker), list(stale_materials))
    try:
        attrs = depsgraph._extract_object_data(
            obj, get_recorder(), graph, include_geometry=True, force=True)
        assert attrs["mesh_is_evaluated"] is True
        assert attrs["mesh"]["vertices"][0][2] == 123.456
    finally:
        depsgraph._extract_sculpt_mesh_fresh = original_sculpt_extract
        depsgraph._extract_evaluated_geometry = original_extract
    assert bpy.ops.sculpt.dynamic_topology_toggle() == {"FINISHED"}
    assert obj.use_dynamic_topology_sculpting is False

    assert bpy.ops.sculpt.sculptmode_toggle() == {"FINISHED"}
    assert bpy.context.mode == "OBJECT"
    _force_capture((obj, {"geometry": True}))


def _test_undo_branch_and_active_timeline(
    obj_a: bpy.types.Object,
    key_a: str,
    key_b: str,
) -> tuple[int, int, list[int]]:
    _section("undo branch and active-path timeline")
    recorder = get_recorder()

    # Undo may be invoked before the trailing-edge debounce has committed the
    # transform.  Its pre callback must capture the edited state so Undo can
    # navigate to the parent and Redo can still recover the exact edit.
    base_id = recorder.state_tree.current_id
    base_location = list(obj_a.location)
    before = len(recorder.state_tree.nodes)
    obj_a.location.x = 3.25
    bpy.context.view_layer.update()
    graph = bpy.context.evaluated_depsgraph_get()
    graph.update()
    _clear_deferred_work()
    depsgraph._queue_object(obj_a, transform=True)
    depsgraph._last_depsgraph_fire_time = time.time()

    undo_redo._undo_pre_callback(bpy.context.scene)
    assert recorder.state_tree.is_restoring is True
    assert len(recorder.state_tree.nodes) == before + 1
    rapid_edit = recorder.state_tree.nodes[-1]
    assert rapid_edit.parent_id == base_id
    assert recorder.state_tree.current_id == rapid_edit.id
    assert rapid_edit.objects[key_a]["location"] == [3.25, 0.0, 0.0]

    obj_a.location = base_location
    bpy.context.view_layer.update()
    undo_redo._undo_post_callback(bpy.context.scene)
    assert recorder.state_tree.current_id == base_id
    assert recorder.state_tree.redo_candidates() == [rapid_edit.id]

    undo_redo._redo_pre_callback(bpy.context.scene)
    obj_a.location.x = 3.25
    bpy.context.view_layer.update()
    undo_redo._redo_post_callback(bpy.context.scene)
    assert recorder.state_tree.current_id == rapid_edit.id

    # Return to the parent, then record a different child.  The rapid edit is
    # preserved as an abandoned branch instead of vanishing from history.
    undo_redo._undo_pre_callback(bpy.context.scene)
    obj_a.location = base_location
    bpy.context.view_layer.update()
    undo_redo._undo_post_callback(bpy.context.scene)
    assert recorder.state_tree.current_id == base_id

    obj_a.location.x = 4.0
    first = _force_capture((obj_a, {"transform": True}))
    assert first is not None
    assert first.parent_id == base_id
    assert set(recorder.state_tree._find_node(base_id).child_ids) >= {
        rapid_edit.id, first.id,
    }
    assert rapid_edit.id not in {
        node.id for node in recorder.state_tree._active_path(first.id)
    }
    obj_a.location.x = 6.0
    intermediate = _force_capture((obj_a, {"transform": True}))
    assert intermediate is not None and intermediate.parent_id == first.id
    obj_a.location.x = 8.0
    abandoned = _force_capture((obj_a, {"transform": True}))
    assert abandoned is not None and abandoned.parent_id == intermediate.id

    undo_redo._undo_pre_callback(bpy.context.scene)
    assert recorder.state_tree.is_restoring is True
    # One Blender modal undo can cover multiple depsgraph snapshots. Restore
    # the actual Blender state before the post callback and ensure matching
    # skips the intermediate recorder node.
    obj_a.location.x = 4.0
    bpy.context.view_layer.update()
    undo_redo._undo_post_callback(bpy.context.scene)
    assert recorder.state_tree.is_restoring is False
    assert recorder.state_tree.current_id == first.id
    assert recorder._known_object_keys == {
        recorder.object_key(obj) for obj in bpy.context.scene.objects
    }
    assert not depsgraph._pending_updates

    obj_a.location.x = 12.0
    branch = _force_capture((obj_a, {"transform": True}))
    assert branch is not None and branch.parent_id == first.id
    assert set(first.child_ids) >= {intermediate.id, branch.id}

    in_memory = recorder._build_output()
    timeline = loader.build_active_timeline(in_memory)
    active_ids = [state["id"] for state in timeline]
    assert active_ids[-1] == branch.id
    assert intermediate.id not in active_ids
    assert abandoned.id not in active_ids
    assert timeline[-1]["objects"][key_a]["location"] == [12.0, 0.0, 0.0]
    assert key_b in timeline[-1]["objects"]
    return abandoned.id, branch.id, active_ids


def _mesh_references(data: dict) -> list[dict]:
    references = []
    for node in data["state_tree"]["nodes"]:
        for attrs in (node.get("objects") or {}).values():
            if not isinstance(attrs, dict):
                continue
            mesh = attrs.get("mesh")
            if isinstance(mesh, dict) and "file" in mesh:
                references.append(mesh)
    return references


def _test_finalization_and_loader(
    output_dir: Path,
    obj_a: bpy.types.Object,
    key_a: str,
    key_b: str,
    snapshots: tuple[str, str],
    abandoned_id: int,
    branch_id: int,
    expected_active_ids: list[int],
) -> None:
    _section("automatic compressed finalization and compact sidecar loading")
    recorder = get_recorder()

    # Simulate clicking Stop before the trailing-edge debounce fires. The
    # recorder must drain this queued transform into one final state.
    before_stop = len(recorder.state_tree.nodes)
    obj_a.location.y = 3.75
    bpy.context.view_layer.update()
    depsgraph._queue_object(obj_a, transform=True)
    count = recorder.stop()
    assert count > 0
    assert len(recorder.state_tree.nodes) == before_stop + 1
    final_id = recorder.state_tree.current_id
    assert recorder.state_tree._find_node(final_id).parent_id == branch_id
    expected_active_ids = [*expected_active_ids, final_id]
    finalizer = recorder._finalize_thread
    assert finalizer is not None
    finalizer.join(timeout=30.0)
    assert not finalizer.is_alive(), "recording finalizer did not finish"
    assert recorder.last_error == "", recorder.last_error

    raw = Path(recorder.output_path)
    compression_suffix = ".zst" if stdlib_zstd_available() else ".gz"
    compressed = Path(f"{raw}{compression_suffix}")
    alternate_suffix = ".gz" if compression_suffix == ".zst" else ".zst"
    alternate = Path(f"{raw}{alternate_suffix}")
    assert raw.parent == output_dir
    assert compressed.is_file() and compressed.stat().st_size > 0, compressed
    assert not raw.exists(), raw
    assert not alternate.exists(), alternate
    assert recorder.completed_output_path == os.fspath(compressed)
    main_files_size = compressed.stat().st_size
    assert recorder._last_file_size == recorder._recording_bundle_size()
    assert recorder._last_file_size > main_files_size

    for path in (compressed,):
        stored = read_json(path)
        assert stored["version"] == "0.1"
        assert stored["addon"] == "render_timelapse"
        assert stored["state_tree"]["current_id"] == final_id
        assert {abandoned_id, branch_id}.issubset(
            {node["id"] for node in stored["state_tree"]["nodes"]})

        references = _mesh_references(stored)
        assert references, path
        for reference in references:
            sidecar = output_dir / reference["file"]
            assert sidecar.is_file(), sidecar
            assert sidecar.name.endswith(
                f".json{compression_suffix}"), sidecar

        for snapshot in snapshots:
            entry = stored["materials"][snapshot]
            assert entry["snapshot"]
            assert (output_dir / entry["library"]).is_file()

        loaded = loader.load_recording(os.fspath(path))
        assert loaded is not None, path
        timeline = loader.build_active_timeline(loaded)
        assert [state["id"] for state in timeline] == expected_active_ids
        assert isinstance(timeline[0]["scene"].get("world"), dict)
        assert "color" in timeline[0]["scene"]["world"]
        final = timeline[-1]
        assert abandoned_id not in [state["id"] for state in timeline]
        assert final["objects"][key_a]["location"] == [12.0, 3.75, 0.0]
        assert final["objects"][key_a]["mesh_is_evaluated"] is True
        assert len(final["objects"][key_a]["mesh"]["vertices"]) == 9
        assert final["objects"][key_b]["material_slots"] == []
        assert final["objects"][key_b]["mesh"]["vertices"][0][0] == 1.75


def main() -> None:
    registered = False
    with tempfile.TemporaryDirectory(prefix="render-timelapse-tracking-") as tmp:
        temp_dir = Path(tmp)
        output_dir = temp_dir / "recording"
        output_dir.mkdir()
        try:
            _test_world_background_snapshot()
            _test_registration_and_load(temp_dir)
            registered = True
            _test_rotation_and_instance_layer_roundtrip(temp_dir)
            _test_real_geometry_nodes_instances_and_multi_edit()

            # _test_object_lifecycle starts the one recording used by every
            # remaining integration scenario.
            recorder = get_recorder()
            recorder.data_dir = os.fspath(output_dir)
            _test_object_lifecycle()
            obj_a, obj_b, key_a, key_b = (
                _test_partial_updates_and_evaluated_modifier())
            snapshots = _test_material_revisions_and_slot_removal(
                obj_b, key_b, output_dir)
            _test_edit_mode_trailing_flush(obj_b, key_b)
            _test_sculpt_stroke_capture(obj_b, key_b)
            abandoned, branch, active_ids = _test_undo_branch_and_active_timeline(
                obj_a, key_a, key_b)
            _test_finalization_and_loader(
                output_dir,
                obj_a,
                key_a,
                key_b,
                snapshots,
                abandoned,
                branch,
                active_ids,
            )

            _section("duplicate unregistration")
            addon.unregister()
            addon.unregister()
            registered = False
            _assert_tracking_hooks(0)
        finally:
            if registered:
                # This also stops and joins an active recorder after failures.
                addon.unregister()
                addon.unregister()
            try:
                bpy.ops.wm.read_factory_settings(use_empty=True)
            except RuntimeError:
                pass

    print("blender tracking suite: PASS", flush=True)


if __name__ == "__main__":
    main()
