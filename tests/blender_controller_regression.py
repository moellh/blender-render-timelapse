"""Blender-background regression checks for rendering.controller.

Run with::

    blender --factory-startup --background --python-exit-code 1 \
        --python tests/blender_controller_regression.py
"""
from __future__ import annotations

from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import bpy  # noqa: E402

from render_timelapse import panel, preferences  # noqa: E402
from render_timelapse import rendering  # noqa: E402
from render_timelapse.rendering import controller  # noqa: E402
from render_timelapse.rendering.scene import (  # noqa: E402
    active_world_background,
    cleanup_render_scene,
    create_render_scene,
    final_hold_frames,
)


OWNER_PROP = "_render_timelapse_owner"
CARRIER_BASE_PROP = "_render_timelapse_base"
CARRIER_ROLE_PROP = "_render_timelapse_transition_role"


def _mesh_state(vertices, edges, faces, topology_hash, *, weights):
    result = {
        "vertices": [list(vertex) for vertex in vertices],
        "edges": [list(edge) for edge in edges],
        "faces": [list(face) for face in faces],
        "topology_hash": topology_hash,
        "face_material_indices": [0] * len(faces),
        "face_smooth": [True] * len(faces),
        "attributes": [
            {
                "name": "weight",
                "domain": "POINT",
                "data_type": "FLOAT",
                "property": "value",
                "values": list(weights),
            }
        ] if vertices else [],
    }
    if faces:
        result["uv_data"] = {
            "RecordedUV": [[0, 0], [1, 0], [1, 1], [0, 1]],
        }
        result["color_data"] = {
            "RecordedColor": {
                "domain": "POINT",
                "data_type": "FLOAT_COLOR",
                "values": [[1, 0, 0, 1]] * len(vertices),
            }
        }
    return result


def _object_state(mesh, material, *, visible=True, link="DATA"):
    slot = dict(material) if isinstance(material, dict) else {"name": material}
    slot["link"] = link
    return {
        "mesh": mesh,
        "material_slots": [slot],
        "visible_render": visible,
        "visible_viewport": visible,
    }


def _coordinates(mesh):
    return [tuple(round(value, 5) for value in vertex.co) for vertex in mesh.vertices]


def _edge_set(mesh):
    return {tuple(sorted(edge.vertices[:])) for edge in mesh.edges}


def _assert_close(actual, expected, tolerance=1e-5):
    assert len(actual) == len(expected), (actual, expected)
    for actual_vertex, expected_vertex in zip(actual, expected):
        assert all(
            abs(left - right) <= tolerance
            for left, right in zip(actual_vertex, expected_vertex)
        ), (actual, expected)


def _handler_count(handler_name, function):
    return sum(
        candidate is function
        or (
            getattr(candidate, "__module__", None) == function.__module__
            and getattr(candidate, "__name__", None) == function.__name__
        )
        for candidate in getattr(bpy.app.handlers, handler_name)
    )


def _mesh_carriers(scene, timeline_key):
    """Return transition carriers without relying on generated object names."""
    carriers = {}
    for obj in scene.objects:
        if obj.type != "MESH" or obj.get(CARRIER_BASE_PROP) != timeline_key:
            continue
        role = obj.get(CARRIER_ROLE_PROP)
        assert role in {"SOURCE", "TARGET"}, (timeline_key, role, obj.name)
        assert role not in carriers, (timeline_key, role)
        carriers[role] = obj
    assert set(carriers) == {"SOURCE", "TARGET"}, (
        timeline_key,
        [(obj.name, obj.get(CARRIER_ROLE_PROP)) for obj in scene.objects],
    )
    return carriers


def _carrier_signature(scene, timeline_keys):
    """Capture only render-visible transition state for scrub comparisons."""
    signature = {}
    for timeline_key in timeline_keys:
        for role, obj in _mesh_carriers(scene, timeline_key).items():
            alpha = round(float(obj.color[3]), 6)
            visible = not obj.hide_render and alpha > 0.0
            material = next(
                (slot.material for slot in obj.material_slots
                 if slot.material is not None),
                None,
            )
            signature[(timeline_key, role)] = {
                "alpha": alpha,
                "hidden": bool(obj.hide_render),
                "edges": tuple(sorted(_edge_set(obj.data))) if visible else None,
                "material": (
                    tuple(round(float(value), 5)
                          for value in material.diffuse_color[:3])
                    if visible and material is not None else None
                ),
            }
    return signature


def run_playback_and_cleanup_checks():
    original_scene = bpy.context.scene

    # This is deliberately a user-owned collision with the add-on's requested
    # base name.  Cleanup must retain this exact datablock.
    user_scene = bpy.data.scenes.new("__rtl_render__")
    user_pointer = user_scene.as_pointer()

    render_scene = bpy.data.scenes.new("__rtl_render__")
    assert render_scene.name != user_scene.name
    token = "controller-regression-owned"
    render_scene[OWNER_PROP] = token

    initial_mesh = bpy.data.meshes.new("controller_initial")
    initial_mesh[OWNER_PROP] = token
    initial_mesh.from_pydata(
        [(0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0)],
        [(0, 1), (1, 2), (2, 3), (3, 0)],
        [(0, 1, 2, 3)],
    )
    obj = bpy.data.objects.new("controller_object", initial_mesh)
    obj[OWNER_PROP] = token
    render_scene.collection.objects.link(obj)

    material_a = bpy.data.materials.new("ControllerMaterialA")
    material_b = bpy.data.materials.new("ControllerMaterialB")
    # The scene object already carries multiple slots.  Each baked state must
    # replace these with the recorded state slots rather than duplicating them.
    initial_mesh.materials.append(material_a)
    initial_mesh.materials.append(material_b)
    initial_weight = initial_mesh.attributes.new(
        name="weight", type="FLOAT", domain="POINT"
    )
    for item in initial_weight.data:
        item.value = -1.0

    vertices_a = [(0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0)]
    vertices_b = [(10, 0, 0), (11, 0, 0), (11, 1, 0), (10, 1, 0)]
    edges_a = [(0, 1), (1, 2), (2, 3), (3, 0)]
    face_a = [(0, 1, 2, 3)]
    # Same element counts, different connectivity/order.
    edges_rewired = [(0, 2), (2, 1), (1, 3), (3, 0)]
    faces_rewired = [(0, 2, 1, 3)]

    timeline = [
        {
            "id": 10,
            "start_frame": 0,
            "frame": 0,
            "objects": {
                "tracked": _object_state(
                    _mesh_state(
                        vertices_a,
                        edges_a,
                        face_a,
                        "square-connectivity-a",
                        weights=(0, 1, 2, 3),
                    ),
                    "ControllerMaterialA",
                )
            },
        },
        {
            "id": 20,
            "start_frame": 2,
            "frame": 6,
            "objects": {
                "tracked": _object_state(
                    _mesh_state(
                        vertices_b,
                        edges_a,
                        face_a,
                        "square-connectivity-a",
                        weights=(4, 5, 6, 7),
                    ),
                    "ControllerMaterialB",
                    visible=False,
                    link="OBJECT",
                )
            },
        },
        {
            "id": 30,
            "start_frame": 8,
            "frame": 10,
            "objects": {
                "tracked": _object_state(
                    _mesh_state(
                        vertices_b,
                        edges_rewired,
                        faces_rewired,
                        "square-connectivity-b",
                        weights=(8, 9, 10, 11),
                    ),
                    {"snapshot": "recorded-material-c", "name": "ControllerMaterialC"},
                )
            },
        },
        {
            "id": 40,
            "start_frame": 10,
            "frame": 12,
            "objects": {
                "tracked": _object_state(
                    _mesh_state([], [], [], "empty-connectivity", weights=()),
                    "ControllerMaterialB",
                )
            },
        },
    ]

    rendering.set_loaded(
        {
            "materials": {
                "recorded-material-c": {
                    "snapshot": {
                        "name": "ControllerMaterialC",
                        "diffuse_color": [0.1, 0.2, 0.3, 1.0],
                        "roughness": 0.25,
                        "metallic": 0.75,
                        "use_nodes": False,
                    }
                }
            },
            "assets": {},
        },
        timeline,
        [],
        [],
        {},
        original_scene,
    )
    rendering.set_obj_name_map({"tracked": obj})
    assert controller._adopt_owned_scene(render_scene, original_scene, None)
    controller._pre_bake_meshes(timeline, {"tracked": obj})

    assert len(controller._baked_meshes[40]["tracked"].vertices) == 0
    assert len(controller._baked_meshes[10]["tracked"].materials) == 1
    owned_material_a = controller._baked_meshes[10]["tracked"].materials[0]
    assert owned_material_a != material_a
    assert owned_material_a.get(OWNER_PROP) == token
    assert owned_material_a.name.endswith(material_a.name)
    assert owned_material_a.get("_render_timelapse_opacity_wrapper") == token
    assert material_a.get("_render_timelapse_opacity_wrapper") is None
    assert material_a.node_tree.nodes.get("rtl_transition_mix") is None
    assert len(controller._baked_meshes[20]["tracked"].materials) == 1
    assert controller._baked_meshes[20]["tracked"].materials[0] is None
    owned_material_b = controller._material_bindings[20]["tracked"][0][1]
    assert owned_material_b != material_b
    assert owned_material_b.get(OWNER_PROP) == token
    assert owned_material_b.name.endswith(material_b.name)

    # This state also becomes hidden and changes material ownership. It must
    # therefore fade the source carrier instead of treating the edit as a
    # geometry-only morph into an invisible target.
    render_scene.frame_current = 4
    controller._frame_handler(render_scene)
    _assert_close(_coordinates(obj.data), vertices_a)
    assert round(obj.color[3], 5) == 0.5
    assert controller._mesh_carriers["tracked"].hide_render is True
    assert obj.data.materials[0] == owned_material_a

    # The target was explicitly recorded hidden. Presence must not show it.
    render_scene.frame_current = 6
    controller._frame_handler(render_scene)
    _assert_close(_coordinates(obj.data), vertices_b)
    assert obj.hide_render is True
    assert obj.material_slots[0].link == "OBJECT"
    assert obj.material_slots[0].material == owned_material_b
    weights = obj.data.attributes["weight"].data
    assert [round(item.value, 5) for item in weights] == [4, 5, 6, 7]
    assert obj.data.uv_layers.get("RecordedUV") is not None
    assert obj.data.color_attributes.get("RecordedColor") is not None

    # Count-only detection would incorrectly interpolate this rewiring. Hold
    # the prior topology until the target's realization frame.
    render_scene.frame_current = 9
    controller._frame_handler(render_scene)
    assert _edge_set(obj.data) == {tuple(sorted(edge)) for edge in edges_a}
    render_scene.frame_current = 10
    controller._frame_handler(render_scene)
    assert _edge_set(obj.data) == {tuple(sorted(edge)) for edge in edges_rewired}
    assert obj.data.materials[0].name.startswith("__rtl_recorded-material-c_")

    # Scrub backwards after later states. The result must depend only on frame,
    # not the order in which frame callbacks happened.
    render_scene.frame_current = 3
    controller._frame_handler(render_scene)
    _assert_close(_coordinates(obj.data), vertices_a)
    assert round(obj.color[3], 5) == 0.84375
    assert obj.hide_render is False

    render_scene.frame_current = 12
    controller._frame_handler(render_scene)
    assert len(obj.data.vertices) == 0

    # Registration and deferred cleanup are both duplicate-proof.
    controller._register_handlers()
    controller._register_handlers()
    assert _handler_count("frame_change_pre", controller._frame_handler) == 1
    assert _handler_count(
        "frame_change_post", controller._parent_frame_handler,
    ) == 1
    assert _handler_count("render_complete", controller._render_complete_handler) == 1
    assert _handler_count("render_cancel", controller._render_cancel_handler) == 1
    controller._schedule_cleanup(render_scene)
    controller._schedule_cleanup(render_scene)
    assert bpy.app.timers.is_registered(controller._deferred_cleanup)

    controller.cleanup_render()
    controller.cleanup_render()
    assert not bpy.app.timers.is_registered(controller._deferred_cleanup)
    assert _handler_count("frame_change_pre", controller._frame_handler) == 0
    assert _handler_count(
        "frame_change_post", controller._parent_frame_handler,
    ) == 0
    assert _handler_count("render_complete", controller._render_complete_handler) == 0
    assert _handler_count("render_cancel", controller._render_cancel_handler) == 0
    assert not controller._baked_meshes
    assert not controller._interpolation_meshes
    assert any(scene.as_pointer() == user_pointer for scene in bpy.data.scenes)
    assert not any(scene.get(OWNER_PROP) == token for scene in bpy.data.scenes)

    return original_scene, user_scene


def run_failed_start_checks(original_scene, user_scene):
    original_create = controller.create_render_scene
    original_prebake = controller._pre_bake_meshes
    original_invoke = controller._invoke_animation_render
    leaked_tokens = []

    # A builder exception after allocating/tagging its scene must still be
    # discovered and cleaned, even though no scene was returned.
    def raise_from_builder(timeline, camera, settings):
        partial = bpy.data.scenes.new("__rtl_render__")
        partial[OWNER_PROP] = "failed-builder-token"
        leaked_tokens.append(partial[OWNER_PROP])
        raise RuntimeError("intentional builder failure")

    controller.create_render_scene = raise_from_builder
    try:
        assert controller.start_render(original_scene, {}) is False
    finally:
        controller.create_render_scene = original_create
    assert not any(
        scene.get(OWNER_PROP) == "failed-builder-token" for scene in bpy.data.scenes
    )

    # Lock-interface is enabled before pre-baking/render invocation, and an
    # exception at that stage removes the exact owned scene as well.
    created = {}
    observed = []

    def return_scene(timeline, camera, settings):
        temp = bpy.data.scenes.new("__rtl_render__")
        temp[OWNER_PROP] = "failed-prebake-token"
        created["scene"] = temp
        return temp

    def fail_prebake(timeline, obj_name_map):
        observed.append(created["scene"].render.use_lock_interface)
        raise RuntimeError("intentional pre-bake failure")

    controller.create_render_scene = return_scene
    controller._pre_bake_meshes = fail_prebake
    try:
        assert controller.start_render(original_scene, {}) is False
    finally:
        controller.create_render_scene = original_create
        controller._pre_bake_meshes = original_prebake

    assert observed == [True]
    assert not any(
        scene.get(OWNER_PROP) == "failed-prebake-token" for scene in bpy.data.scenes
    )
    assert user_scene in bpy.data.scenes[:]
    controller.cleanup_render()

    # Blocking success must clean up even if Blender's completion handler was
    # displaced and therefore never scheduled its timer.
    def return_success_scene(timeline, camera, settings):
        temp = bpy.data.scenes.new("__rtl_render__")
        temp[OWNER_PROP] = "handler-free-success-token"
        return temp

    invoked = []

    def finish_without_handler(scene_name):
        invoked.append(scene_name)
        return {"FINISHED"}

    controller.create_render_scene = return_success_scene
    controller._pre_bake_meshes = lambda timeline, obj_name_map: None
    controller._invoke_animation_render = finish_without_handler
    try:
        assert controller.start_render(original_scene, {}) is True
    finally:
        controller.create_render_scene = original_create
        controller._pre_bake_meshes = original_prebake
        controller._invoke_animation_render = original_invoke
    assert invoked
    assert not controller.render_active()
    assert not any(
        scene.get(OWNER_PROP) == "handler-free-success-token"
        for scene in bpy.data.scenes
    )
    assert _handler_count("frame_change_pre", controller._frame_handler) == 0

    # File/path operators must not replace the frame-handler state while a
    # render owns it, even if the current context is the temporary scene.
    loaded_before = rendering.get_state()
    controller._is_rendering = True
    try:
        assert not panel.RENDER_TIMELAPSE_OT_load_recording.poll(bpy.context)
        assert not panel.RENDER_TIMELAPSE_OT_unload_recording.poll(bpy.context)
        assert not panel.RENDER_TIMELAPSE_OT_render_timelapse.poll(bpy.context)
        panel._auto_reload_recording(None, bpy.context)
        assert rendering.get_state()["data"] is loaded_before["data"]
        assert controller.load_and_preview("/does/not/exist.json") is None
        assert rendering.get_state()["data"] is loaded_before["data"]
    finally:
        controller._is_rendering = False
    rendering.clear_loaded()


def run_scene_builder_integration(original_scene):
    state = rendering.get_state()
    assert state is not None
    render_scene = create_render_scene(
        state["timeline"],
        state["camera"],
        {
            "show_vertices": True,
            "show_edges": True,
            "show_faces": True,
            "dynamic_primitives": True,
            "vertex_primitive": "ICOSPHERE",
            "icosphere_subdivisions": 3,
            "world_mode": "CUSTOM",
            "world_color": [0.1, 0.2, 0.3, 1.0],
            "world_strength": 0.7,
        },
    )
    assert render_scene is not None
    assert render_scene.get(OWNER_PROP)
    background = next(
        node for node in render_scene.world.node_tree.nodes
        if node.type == "BACKGROUND"
    )
    assert all(
        abs(actual - expected) < 1e-6
        for actual, expected in zip(
            background.inputs["Color"].default_value,
            (0.1, 0.2, 0.3, 1.0),
        )
    )
    assert abs(background.inputs["Strength"].default_value - 0.7) < 1e-6
    ico_nodes = [
        node
        for obj in render_scene.objects
        for modifier in obj.modifiers
        if modifier.type == "NODES" and modifier.node_group is not None
        for node in modifier.node_group.nodes
        if node.bl_idname == "GeometryNodeMeshIcoSphere"
    ]
    assert ico_nodes
    assert all(
        node.inputs["Subdivisions"].default_value == 3
        for node in ico_nodes
    )
    compare_nodes = [
        node
        for obj in render_scene.objects
        for modifier in obj.modifiers
        if modifier.type == "NODES" and modifier.node_group is not None
        for node in modifier.node_group.nodes
        if node.bl_idname == "FunctionNodeCompare"
    ]
    assert compare_nodes
    assert all(node.inputs["B"].default_value == 0 for node in compare_nodes)
    assert all(
        any(link.to_socket == node.inputs["A"] for link in node.id_data.links)
        for node in compare_nodes
    )
    obj_name_map = rendering.get_state()["obj_name_map"]
    assert "tracked" in obj_name_map
    assert controller._adopt_owned_scene(render_scene, original_scene, None)
    controller._pre_bake_meshes(state["timeline"], obj_name_map)

    last_action_frame = max(
        [1]
        + [int(item.get("frame", 0)) for item in state["timeline"]]
        + [int(item.get("frame", 0)) for item in state["camera"]]
    )
    assert render_scene.frame_end == (
        last_action_frame + final_hold_frames(render_scene.render.fps)
    )
    tracked = obj_name_map["tracked"]

    def final_signature():
        background = active_world_background(render_scene.world)
        assert background is not None
        world_color = background.inputs["Color"].default_value
        world_strength = background.inputs["Strength"].default_value
        return (
            bool(tracked.hide_render),
            tuple(round(value, 6) for row in tracked.matrix_world for value in row),
            tuple(
                tuple(round(value, 6) for value in vertex.co)
                for vertex in tracked.data.vertices
            ),
            tuple(round(value, 6) for value in world_color),
            round(float(world_strength), 6),
        )

    render_scene.frame_current = last_action_frame
    controller._frame_handler(render_scene)
    completed_state = final_signature()
    render_scene.frame_current = render_scene.frame_end
    controller._frame_handler(render_scene)
    assert final_signature() == completed_state

    render_scene.frame_current = 6
    controller._frame_handler(render_scene)
    assert obj_name_map["tracked"].hide_render is True
    controller.cleanup_render()


def run_fallback_camera_framing_checks():
    """Recorded camera hierarchy carriers must not enlarge model bounds."""
    model_mesh = _mesh_state(
        [
            (-1, -1, -1),
            (1, -1, -1),
            (1, 1, -1),
            (-1, 1, -1),
            (-1, -1, 1),
            (1, -1, 1),
            (1, 1, 1),
            (-1, 1, 1),
        ],
        [
            (0, 1), (1, 2), (2, 3), (3, 0),
            (4, 5), (5, 6), (6, 7), (7, 4),
            (0, 4), (1, 5), (2, 6), (3, 7),
        ],
        [
            (0, 1, 2, 3),
            (4, 7, 6, 5),
            (0, 4, 5, 1),
            (1, 5, 6, 2),
            (2, 6, 7, 3),
            (4, 0, 3, 7),
        ],
        "fallback-camera-cube",
        weights=range(8),
    )
    model = {
        "name": "Fallback Model",
        "data_type": "MESH",
        "mesh": model_mesh,
        "material_slots": [],
        "location": [0, 0, 0],
        "rotation_quaternion": [1, 0, 0, 0],
        "scale": [1, 1, 1],
        "visible_render": True,
        "visible_viewport": True,
    }
    settings = {
        "show_vertices": False,
        "show_edges": False,
        "show_faces": True,
    }
    baseline_timeline = [{
        "id": 0,
        "start_frame": 0,
        "frame": 0,
        "scene": {},
        "objects": {"model": model},
    }]
    baseline_scene = create_render_scene(baseline_timeline, [], settings)
    assert baseline_scene is not None and baseline_scene.camera is not None
    baseline_location = baseline_scene.camera.location.copy()
    baseline_rotation = baseline_scene.camera.rotation_euler.to_quaternion()

    far_rig = {
        "name": "Recorded Camera Rig",
        "data_type": "EMPTY",
        "location": [750, 0, 0],
        "rotation_quaternion": [1, 0, 0, 0],
        "scale": [1, 1, 1],
        "visible_render": True,
        "visible_viewport": True,
    }
    recorded_camera = {
        "name": "Recorded Scene Camera",
        "data_type": "CAMERA",
        "parent": "camera_rig",
        "location": [250, 0, 0],
        "rotation_quaternion": [1, 0, 0, 0],
        "scale": [1, 1, 1],
        "visible_render": True,
        "visible_viewport": True,
    }
    carrier_timeline = [{
        "id": 0,
        "start_frame": 0,
        "frame": 0,
        "scene": {},
        "objects": {
            "model": model,
            "camera_rig": far_rig,
            "recorded_camera": recorded_camera,
        },
    }]

    try:
        carrier_scene = create_render_scene(carrier_timeline, [], settings)
        assert carrier_scene is not None and carrier_scene.camera is not None
        camera_carrier = carrier_scene.objects["Recorded Scene Camera"]
        rig_carrier = carrier_scene.objects["Recorded Camera Rig"]

        assert camera_carrier.type == "EMPTY"
        assert camera_carrier.parent == rig_carrier
        assert camera_carrier is not carrier_scene.camera
        assert abs(rig_carrier.location.x - 750.0) < 1e-6
        assert abs(camera_carrier.location.x - 250.0) < 1e-6

        actual_location = carrier_scene.camera.location
        actual_rotation = carrier_scene.camera.rotation_euler.to_quaternion()
        assert all(
            abs(actual - expected) < 1e-6
            for actual, expected in zip(actual_location, baseline_location)
        ), (tuple(actual_location), tuple(baseline_location))
        assert abs(abs(actual_rotation.dot(baseline_rotation)) - 1.0) < 1e-6
    finally:
        cleanup_render_scene()


def _light_state(light_type, color, energy, *, visible=True, use_shadow=True):
    return {
        "data_type": "LIGHT",
        "visible_render": visible,
        "visible_viewport": visible,
        "light": {
            "light_type": light_type,
            "color": list(color),
            "energy": energy,
            "use_shadow": use_shadow,
            "shadow_soft_size": 0.25 if light_type == "POINT" else 0.5,
        },
    }


def _world_state(color, strength):
    return {
        "world": {
            "color": list(color),
            "background_color": list(color),
            "background_strength": strength,
            "use_nodes": True,
        }
    }


def run_light_world_transition_checks(original_scene):
    token = "light-world-transition-regression"
    render_scene = bpy.data.scenes.new("__rtl_render__")
    render_scene[OWNER_PROP] = token
    render_scene["_render_timelapse_world_mode"] = "RECORDED"

    world = bpy.data.worlds.new("TransitionRegressionWorld")
    world[OWNER_PROP] = token
    world.use_nodes = True
    render_scene.world = world
    background = next(
        node for node in world.node_tree.nodes if node.type == "BACKGROUND"
    )

    main_data = bpy.data.lights.new("TransitionMainData", "POINT")
    main_data[OWNER_PROP] = token
    main = bpy.data.objects.new("TransitionMain", main_data)
    main[OWNER_PROP] = token
    render_scene.collection.objects.link(main)

    born_data = bpy.data.lights.new("TransitionBornData", "POINT")
    born_data[OWNER_PROP] = token
    born = bpy.data.objects.new("TransitionBorn", born_data)
    born[OWNER_PROP] = token
    render_scene.collection.objects.link(born)

    main_a = _light_state("POINT", (1.0, 0.0, 0.0), 100.0)
    main_b = _light_state(
        "POINT", (0.0, 0.0, 1.0), 300.0, use_shadow=False
    )
    main_c = _light_state("AREA", (0.0, 1.0, 0.0), 400.0)
    main_hidden = _light_state(
        "AREA", (0.0, 1.0, 0.0), 400.0, visible=False
    )
    born_state = _light_state("POINT", (1.0, 1.0, 1.0), 60.0)
    timeline = [
        {
            "id": 0,
            "start_frame": 0,
            "frame": 0,
            "scene": _world_state((1.0, 0.0, 0.0, 1.0), 1.0),
            "objects": {"main": main_a},
        },
        {
            "id": 1,
            "start_frame": 2,
            "frame": 6,
            "scene": _world_state((0.0, 0.0, 1.0, 1.0), 3.0),
            "objects": {"main": main_b, "born": born_state},
        },
        {
            "id": 2,
            "start_frame": 8,
            "frame": 10,
            "scene": _world_state((0.0, 1.0, 0.0, 1.0), 5.0),
            "objects": {"main": main_c, "born": born_state},
        },
        {
            "id": 3,
            "start_frame": 12,
            "frame": 14,
            "scene": _world_state((0.0, 1.0, 0.0, 1.0), 5.0),
            "objects": {
                "main": main_hidden,
                "born_removed": True,
            },
        },
    ]

    rendering.set_loaded(
        {"materials": {}, "assets": {}},
        timeline,
        [],
        [],
        {},
        original_scene,
    )
    object_map = {"main": main, "born": born}
    rendering.set_obj_name_map(object_map)
    assert controller._adopt_owned_scene(render_scene, original_scene, None)
    controller._pre_bake_meshes(timeline, object_map)
    transition = controller._light_transition_objects["main"]
    background = active_world_background(render_scene.world)
    assert background is not None

    def visible_light_state(obj):
        if obj.hide_render:
            return {"hidden": True}
        return {
            "hidden": False,
            "type": obj.data.type,
            "energy": round(float(obj.data.energy), 6),
            "color": tuple(round(float(value), 6) for value in obj.data.color),
            "shadow": bool(obj.data.use_shadow),
        }

    def transition_signature():
        return {
            "main": visible_light_state(main),
            "born": visible_light_state(born),
            "secondary": visible_light_state(transition),
            "world_color": tuple(
                round(float(value), 6)
                for value in background.inputs["Color"].default_value
            ),
            "world_strength": round(
                float(background.inputs["Strength"].default_value), 6,
            ),
        }

    # Halfway through a compatible light and World transition, continuous
    # fields interpolate while the boolean shadow setting remains at source.
    render_scene.frame_current = 4
    controller._frame_handler(render_scene)
    assert main.data.type == "POINT"
    assert abs(main.data.energy - 200.0) < 1e-6
    assert all(
        abs(actual - expected) < 1e-6
        for actual, expected in zip(main.data.color, (0.5, 0.0, 0.5))
    )
    assert main.data.use_shadow is True
    assert abs(born.data.energy - 30.0) < 1e-6
    assert born.hide_render is False
    assert all(
        abs(actual - expected) < 1e-6
        for actual, expected in zip(
            background.inputs["Color"].default_value,
            (0.5, 0.0, 0.5, 1.0),
        )
    )
    assert abs(background.inputs["Strength"].default_value - 2.0) < 1e-6
    compatible_midpoint = transition_signature()

    render_scene.frame_current = 6
    controller._frame_handler(render_scene)
    assert abs(main.data.energy - 300.0) < 1e-6
    assert main.data.use_shadow is False

    # POINT and AREA are discrete types. Their lighting energy is crossfaded
    # through a preallocated second light instead of switching mid-block.
    render_scene.frame_current = 9
    controller._frame_handler(render_scene)
    assert main.data.type == "POINT"
    assert abs(main.data.energy - 150.0) < 1e-6
    assert transition.data.type == "AREA"
    assert abs(transition.data.energy - 200.0) < 1e-6
    assert transition.hide_render is False
    type_midpoint = transition_signature()

    render_scene.frame_current = 10
    controller._frame_handler(render_scene)
    assert main.data.type == "AREA"
    assert abs(main.data.energy - 400.0) < 1e-6
    assert transition.hide_render is True

    # Render visibility and removal fade energy, then use exact hidden states
    # at the target frame.
    render_scene.frame_current = 13
    controller._frame_handler(render_scene)
    assert abs(main.data.energy - 200.0) < 1e-6
    assert main.hide_render is False
    assert abs(born.data.energy - 30.0) < 1e-6
    assert born.hide_render is False

    render_scene.frame_current = 14
    controller._frame_handler(render_scene)
    assert main.hide_render is True
    assert born.hide_render is True

    # Terminal states must not leak into earlier frames when the timeline is
    # scrubbed backwards, including the secondary light used for type changes.
    render_scene.frame_current = 9
    controller._frame_handler(render_scene)
    assert transition_signature() == type_midpoint

    render_scene.frame_current = 4
    controller._frame_handler(render_scene)
    assert transition_signature() == compatible_midpoint

    render_scene.frame_current = 0
    controller._frame_handler(render_scene)
    initial = transition_signature()
    assert initial["main"] == {
        "hidden": False,
        "type": "POINT",
        "energy": 100.0,
        "color": (1.0, 0.0, 0.0),
        "shadow": True,
    }
    assert initial["born"] == {"hidden": True}
    assert initial["secondary"] == {"hidden": True}
    assert initial["world_color"] == (1.0, 0.0, 0.0, 1.0)
    assert initial["world_strength"] == 1.0

    render_scene.frame_current = 9
    controller._frame_handler(render_scene)
    assert transition_signature() == type_midpoint
    controller.cleanup_render()


def run_parent_transition_checks(original_scene):
    identity = [
        [1.0, 0.0, 0.0, 0.0],
        [0.0, 1.0, 0.0, 0.0],
        [0.0, 0.0, 1.0, 0.0],
        [0.0, 0.0, 0.0, 1.0],
    ]
    keep_transform_inverse = [row[:] for row in identity]
    keep_transform_inverse[0][3] = -2.0

    def object_state(
        location,
        *,
        parent=None,
        parent_inverse=None,
        world_x=0.0,
    ):
        world = [row[:] for row in identity]
        world[0][3] = world_x
        return {
            "data_type": "EMPTY",
            "location": list(location),
            "rotation_quaternion": [1.0, 0.0, 0.0, 0.0],
            "scale": [1.0, 1.0, 1.0],
            "parent": parent,
            "matrix_parent_inverse": [
                row[:] for row in (parent_inverse or identity)
            ],
            "matrix_world": world,
            "visible_render": True,
            "visible_viewport": True,
        }

    timeline = [
        {
            "id": 0,
            "start_frame": 0,
            "frame": 0,
            "objects": {
                "left": object_state((0.0, 0.0, 0.0), world_x=0.0),
                "right": object_state((10.0, 0.0, 0.0), world_x=10.0),
                "child": object_state(
                    (3.0, 0.0, 0.0),
                    parent="left",
                    parent_inverse=keep_transform_inverse,
                    world_x=1.0,
                ),
                "inverse_child": object_state(
                    (3.0, 0.0, 0.0), parent="left", world_x=3.0,
                ),
                "grandchild": object_state(
                    (1.0, 0.0, 0.0), parent="child", world_x=2.0,
                ),
            },
        },
        {
            "id": 1,
            "start_frame": 2,
            "frame": 6,
            "objects": {
                "left": object_state((0.0, 0.0, 0.0), world_x=0.0),
                "right": object_state((10.0, 0.0, 0.0), world_x=10.0),
                "child": object_state(
                    (-3.0, 0.0, 0.0),
                    parent="right",
                    parent_inverse=keep_transform_inverse,
                    world_x=5.0,
                ),
                "inverse_child": object_state(
                    (7.0, 0.0, 0.0),
                    parent="left",
                    parent_inverse=keep_transform_inverse,
                    world_x=5.0,
                ),
                "grandchild": object_state(
                    (1.0, 0.0, 0.0), parent="child", world_x=6.0,
                ),
            },
        },
    ]
    rendering.set_loaded(
        {"materials": {}, "assets": {}},
        timeline,
        [],
        [],
        {},
        original_scene,
    )
    try:
        render_scene = create_render_scene(timeline, [], {})
        assert render_scene is not None
        object_map = rendering.get_state()["obj_name_map"]
        assert controller._adopt_owned_scene(
            render_scene, original_scene, None,
        )
        controller._pre_bake_meshes(timeline, object_map)

        render_scene.frame_set(4)
        controller._frame_handler(render_scene)
        child = object_map["child"]
        inverse_child = object_map["inverse_child"]
        grandchild = object_map["grandchild"]
        assert child.parent is None
        assert abs(child.matrix_world.translation.x - 3.0) < 1e-6
        assert inverse_child.parent is None
        assert abs(inverse_child.matrix_world.translation.x - 4.0) < 1e-6
        assert grandchild.parent is None
        assert abs(grandchild.matrix_world.translation.x - 4.0) < 1e-6

        # The post handler is the safeguard against dependency evaluation
        # overwriting the unparented world-space interpolation.
        disturbed = child.matrix_world.copy()
        disturbed[0][3] = 99.0
        child.matrix_world = disturbed
        disturbed = grandchild.matrix_world.copy()
        disturbed[0][3] = 100.0
        grandchild.matrix_world = disturbed
        controller._parent_frame_handler(render_scene)
        assert abs(child.matrix_world.translation.x - 3.0) < 1e-6
        assert abs(grandchild.matrix_world.translation.x - 4.0) < 1e-6

        render_scene.frame_set(6)
        controller._frame_handler(render_scene)
        assert child.parent == object_map["right"]
        assert abs(child.matrix_world.translation.x - 5.0) < 1e-6, (
            tuple(child.location),
            tuple(child.matrix_world.translation),
            tuple(object_map["right"].matrix_world.translation),
        )
        assert grandchild.parent == child
        assert abs(grandchild.matrix_world.translation.x - 6.0) < 1e-6
        assert abs(child.matrix_parent_inverse[0][3] + 2.0) < 1e-6
        assert inverse_child.parent == object_map["left"]
        assert abs(inverse_child.matrix_parent_inverse[0][3] + 2.0) < 1e-6
        assert abs(inverse_child.matrix_world.translation.x - 5.0) < 1e-6

        # Revisit the transition and both endpoints after the target hierarchy
        # has already been realized. Parent identity and world motion must be
        # independent of callback order.
        render_scene.frame_set(4)
        controller._frame_handler(render_scene)
        controller._parent_frame_handler(render_scene)
        assert child.parent is None
        assert abs(child.matrix_world.translation.x - 3.0) < 1e-6
        assert inverse_child.parent is None
        assert abs(inverse_child.matrix_world.translation.x - 4.0) < 1e-6
        assert grandchild.parent is None
        assert abs(grandchild.matrix_world.translation.x - 4.0) < 1e-6

        render_scene.frame_set(0)
        controller._frame_handler(render_scene)
        controller._parent_frame_handler(render_scene)
        assert child.parent == object_map["left"]
        assert abs(child.matrix_parent_inverse[0][3] + 2.0) < 1e-6
        assert abs(child.matrix_world.translation.x - 1.0) < 1e-6
        assert inverse_child.parent == object_map["left"]
        assert abs(inverse_child.matrix_parent_inverse[0][3]) < 1e-6
        assert abs(inverse_child.matrix_world.translation.x - 3.0) < 1e-6
        assert grandchild.parent == child
        assert abs(grandchild.matrix_world.translation.x - 2.0) < 1e-6

        render_scene.frame_set(4)
        controller._frame_handler(render_scene)
        controller._parent_frame_handler(render_scene)
        assert abs(child.matrix_world.translation.x - 3.0) < 1e-6
        assert inverse_child.parent is None
        assert abs(inverse_child.matrix_world.translation.x - 4.0) < 1e-6
        assert abs(grandchild.matrix_world.translation.x - 4.0) < 1e-6
    finally:
        controller.cleanup_render()
        rendering.clear_loaded()


def run_workbench_dissolve_checks(original_scene):
    window = bpy.context.window
    previous_scene = window.scene if window is not None else None

    def dissolve(carrier):
        modifier = controller._workbench_dissolve_modifier(carrier)
        assert modifier is not None
        socket = controller._workbench_opacity_socket
        assert isinstance(socket, str) and socket
        return modifier, socket

    def evaluated_area(obj):
        graph = bpy.context.evaluated_depsgraph_get()
        graph.update()
        evaluated = obj.evaluated_get(graph)
        mesh = evaluated.to_mesh(preserve_all_data_layers=True, depsgraph=graph)
        try:
            return sum(float(polygon.area) for polygon in mesh.polygons)
        finally:
            evaluated.to_mesh_clear()

    material = bpy.data.materials.new("WorkbenchDissolveMaterial")
    source_mesh = _mesh_state(
        [(0, 0, 0), (1, 0, 0), (0, 1, 0)],
        [(0, 1), (1, 2), (2, 0)],
        [(0, 1, 2)],
        "workbench-triangle",
        weights=(0, 1, 2),
    )
    target_mesh = _mesh_state(
        [(0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0)],
        [(0, 1), (1, 2), (2, 3), (3, 0)],
        [(0, 1, 2, 3)],
        "workbench-square",
        weights=(0, 1, 2, 3),
    )
    timeline = [
        {
            "id": 0,
            "start_frame": 0,
            "frame": 0,
            "objects": {
                "mesh": _object_state(source_mesh, material.name),
            },
        },
        {
            "id": 1,
            "start_frame": 2,
            "frame": 6,
            "objects": {
                "mesh": _object_state(target_mesh, material.name),
            },
        },
    ]
    rendering.set_loaded(
        {"materials": {}, "assets": {}},
        timeline,
        [],
        [],
        {},
        original_scene,
    )
    try:
        render_scene = create_render_scene(
            timeline,
            [],
            {
                "render_engine": "BLENDER_WORKBENCH",
                "show_vertices": False,
                "show_edges": False,
                "show_faces": True,
            },
        )
        assert render_scene is not None
        object_map = rendering.get_state()["obj_name_map"]
        assert controller._adopt_owned_scene(
            render_scene, original_scene, None,
        )
        controller._pre_bake_meshes(timeline, object_map)
        if window is not None:
            window.scene = render_scene

        render_scene.frame_set(3)
        controller._frame_handler(render_scene)
        quarter = {}
        for carrier in _mesh_carriers(render_scene, "mesh").values():
            modifier, socket = dissolve(carrier)
            quarter[carrier.get(CARRIER_ROLE_PROP)] = (
                round(float(controller._geometry_nodes_input_value(
                    modifier, socket)), 6),
                round(evaluated_area(carrier), 6),
            )
        assert quarter["SOURCE"][0] == 1.0
        assert quarter["TARGET"][0] == 0.5

        render_scene.frame_set(4)
        controller._frame_handler(render_scene)

        midpoint = {}
        for carrier in _mesh_carriers(render_scene, "mesh").values():
            modifier, socket = dissolve(carrier)
            opacity = controller._geometry_nodes_input_value(modifier, socket)
            assert abs(opacity - carrier.color[3]) < 1e-6
            assert any(
                node.type == "SCALE_ELEMENTS" and node.domain == "FACE"
                for node in modifier.node_group.nodes
            )
            area = evaluated_area(carrier)
            assert area > 0.0
            midpoint[carrier.get(CARRIER_ROLE_PROP)] = (
                round(float(opacity), 6),
                round(area, 6),
            )
        assert midpoint["SOURCE"][0] == 1.0
        assert midpoint["TARGET"][0] == 1.0
        assert midpoint["TARGET"][1] > quarter["TARGET"][1]

        render_scene.frame_set(5)
        controller._frame_handler(render_scene)
        late = {}
        for carrier in _mesh_carriers(render_scene, "mesh").values():
            modifier, socket = dissolve(carrier)
            late[carrier.get(CARRIER_ROLE_PROP)] = (
                round(float(controller._geometry_nodes_input_value(
                    modifier, socket)), 6),
                round(evaluated_area(carrier), 6),
            )
        assert late["SOURCE"][0] == 0.5
        assert late["TARGET"][0] == 1.0
        assert late["SOURCE"][1] < midpoint["SOURCE"][1]

        render_scene.frame_set(0)
        controller._frame_handler(render_scene)
        source = _mesh_carriers(render_scene, "mesh")["SOURCE"]
        assert round(evaluated_area(source), 6) == midpoint["SOURCE"][1]

        render_scene.frame_set(4)
        controller._frame_handler(render_scene)
        scrubbed_midpoint = {}
        for carrier in _mesh_carriers(render_scene, "mesh").values():
            modifier, socket = dissolve(carrier)
            scrubbed_midpoint[carrier.get(CARRIER_ROLE_PROP)] = (
                round(float(controller._geometry_nodes_input_value(
                    modifier, socket)), 6),
                round(evaluated_area(carrier), 6),
            )
        assert scrubbed_midpoint == midpoint
    finally:
        if window is not None and previous_scene is not None:
            window.scene = previous_scene
        controller.cleanup_render()
        rendering.clear_loaded()
        try:
            bpy.data.materials.remove(material)
        except ReferenceError:
            pass


def run_mesh_transition_carrier_checks(original_scene):
    """Exercise crossfades through creation, removal, and discrete changes."""
    red = bpy.data.materials.new("CarrierTransitionRed")
    red.diffuse_color = (0.9, 0.1, 0.05, 1.0)
    blue = bpy.data.materials.new("CarrierTransitionBlue")
    blue.diffuse_color = (0.05, 0.2, 0.9, 1.0)

    square_vertices = [
        (0, 0, 0),
        (1, 0, 0),
        (1, 1, 0),
        (0, 1, 0),
    ]
    square_edges = [(0, 1), (1, 2), (2, 3), (3, 0)]
    square_faces = [(0, 1, 2, 3)]
    triangle_vertices = [(0, 0, 0), (1, 0, 0), (0.5, 1, 0)]
    triangle_edges = [(0, 1), (1, 2), (2, 0)]
    triangle_faces = [(0, 1, 2)]

    def square():
        return _mesh_state(
            square_vertices,
            square_edges,
            square_faces,
            "carrier-square",
            weights=(0, 1, 2, 3),
        )

    triangle = _mesh_state(
        triangle_vertices,
        triangle_edges,
        triangle_faces,
        "carrier-triangle",
        weights=(4, 5, 6),
    )
    timeline = [
        {
            "id": 101,
            "start_frame": 0,
            "frame": 0,
            "objects": {
                "removed": _object_state(square(), red.name),
                "visibility": _object_state(square(), red.name),
                "material": _object_state(square(), red.name),
                "topology": _object_state(square(), red.name),
            },
        },
        {
            "id": 202,
            "start_frame": 2,
            "frame": 6,
            "objects": {
                "removed_removed": True,
                "created": _object_state(triangle, blue.name),
                "visibility": _object_state(
                    square(), red.name, visible=False,
                ),
                "material": _object_state(square(), blue.name),
                "topology": _object_state(triangle, red.name),
            },
        },
    ]
    keys = ("created", "removed", "visibility", "material", "topology")
    rendering.set_loaded(
        {"materials": {}, "assets": {}},
        timeline,
        [],
        [],
        {},
        original_scene,
    )
    try:
        render_scene = create_render_scene(
            timeline,
            [],
            {
                "show_vertices": False,
                "show_edges": False,
                "show_faces": True,
                "dynamic_primitives": False,
                "world_mode": "CUSTOM",
            },
        )
        assert render_scene is not None
        obj_name_map = rendering.get_state()["obj_name_map"]
        assert set(keys).issubset(obj_name_map)
        assert controller._adopt_owned_scene(
            render_scene, original_scene, None,
        )
        controller._pre_bake_meshes(timeline, obj_name_map)

        def evaluate(frame):
            render_scene.frame_set(frame)
            controller._frame_handler(render_scene)
            return _carrier_signature(render_scene, keys)

        initial = evaluate(0)
        for key in ("removed", "visibility", "material", "topology"):
            assert initial[(key, "SOURCE")]["alpha"] == 1.0
            assert initial[(key, "SOURCE")]["hidden"] is False
            assert initial[(key, "TARGET")]["alpha"] == 0.0
            assert initial[(key, "TARGET")]["hidden"] is True
        for role in ("SOURCE", "TARGET"):
            assert initial[("created", role)]["alpha"] == 0.0
            assert initial[("created", role)]["hidden"] is True

        quarter = evaluate(3)
        assert quarter[("material", "SOURCE")]["alpha"] == 1.0
        assert quarter[("material", "TARGET")]["alpha"] == 0.5
        assert quarter[("topology", "SOURCE")]["alpha"] == 1.0
        assert quarter[("topology", "TARGET")]["alpha"] == 0.5
        assert quarter[("created", "TARGET")]["alpha"] == 0.15625
        assert quarter[("removed", "SOURCE")]["alpha"] == 0.84375
        assert quarter[("visibility", "SOURCE")]["alpha"] == 0.84375

        midpoint = evaluate(4)
        assert midpoint[("material", "SOURCE")]["alpha"] == 1.0
        assert midpoint[("material", "TARGET")]["alpha"] == 1.0
        assert midpoint[("topology", "SOURCE")]["alpha"] == 1.0
        assert midpoint[("topology", "TARGET")]["alpha"] == 1.0
        for key in ("material", "topology"):
            assert midpoint[(key, "SOURCE")]["hidden"] is False
            assert midpoint[(key, "TARGET")]["hidden"] is False
        assert midpoint[("created", "SOURCE")]["alpha"] == 0.0
        assert midpoint[("created", "TARGET")]["alpha"] == 0.5
        assert midpoint[("removed", "SOURCE")]["alpha"] == 0.5
        assert midpoint[("removed", "TARGET")]["alpha"] == 0.0
        assert midpoint[("visibility", "SOURCE")]["alpha"] == 0.5
        assert midpoint[("visibility", "TARGET")]["alpha"] == 0.0

        expected_square_edges = tuple(sorted(
            tuple(sorted(edge)) for edge in square_edges
        ))
        expected_triangle_edges = tuple(sorted(
            tuple(sorted(edge)) for edge in triangle_edges
        ))
        assert midpoint[("topology", "SOURCE")]["edges"] == expected_square_edges
        assert midpoint[("topology", "TARGET")]["edges"] == expected_triangle_edges
        assert midpoint[("material", "SOURCE")]["material"] == (0.9, 0.1, 0.05)
        assert midpoint[("material", "TARGET")]["material"] == (0.05, 0.2, 0.9)

        endpoint = evaluate(6)
        for key in ("created", "material", "topology"):
            assert endpoint[(key, "SOURCE")]["alpha"] == 1.0
            assert endpoint[(key, "SOURCE")]["hidden"] is False
            assert endpoint[(key, "TARGET")]["alpha"] == 0.0
            assert endpoint[(key, "TARGET")]["hidden"] is True
        for key in ("removed", "visibility"):
            for role in ("SOURCE", "TARGET"):
                assert endpoint[(key, role)]["alpha"] == 0.0
                assert endpoint[(key, role)]["hidden"] is True
        assert endpoint[("topology", "SOURCE")]["edges"] == expected_triangle_edges
        assert endpoint[("material", "SOURCE")]["material"] == (0.05, 0.2, 0.9)

        # Callback order must not affect carriers. This models timeline
        # scrubbing after the target state has already been displayed.
        assert evaluate(4) == midpoint
        scrubbed_initial = evaluate(0)
        assert scrubbed_initial == initial, (scrubbed_initial, initial)
        assert evaluate(4) == midpoint
        assert evaluate(6) == endpoint
    finally:
        controller.cleanup_render()
        rendering.clear_loaded()
        for material in (red, blue):
            try:
                bpy.data.materials.remove(material)
            except ReferenceError:
                pass


def run_applied_transform_surface_checks(original_scene):
    """Applying object scale must not move an unchanged world-space mesh."""
    material = bpy.data.materials.new("AppliedTransformMaterial")
    source_vertices = [
        (0.5, -0.2, 0.0),
        (1.5, -0.2, 0.0),
        (0.5, 0.2, 1.0),
    ]
    target_vertices = [(-x, y, z) for x, y, z in source_vertices]
    edges = [(0, 1), (1, 2), (2, 0)]
    source_mesh = _mesh_state(
        source_vertices,
        edges,
        [(0, 1, 2)],
        "negative-object-scale",
        weights=(0, 1, 2),
    )
    target_mesh = _mesh_state(
        target_vertices,
        edges,
        [(2, 1, 0)],
        "applied-negative-scale",
        weights=(0, 1, 2),
    )
    mirrored_matrix = [
        [-1.0, 0.0, 0.0, 0.0],
        [0.0, 1.0, 0.0, 0.0],
        [0.0, 0.0, 1.0, 0.0],
        [0.0, 0.0, 0.0, 1.0],
    ]
    identity_matrix = [
        [1.0, 0.0, 0.0, 0.0],
        [0.0, 1.0, 0.0, 0.0],
        [0.0, 0.0, 1.0, 0.0],
        [0.0, 0.0, 0.0, 1.0],
    ]

    duplicate_state = _object_state(source_mesh, material.name)
    duplicate_state.update({
        "location": [0.0, 0.0, 0.0],
        "rotation_quaternion": [1.0, 0.0, 0.0, 0.0],
        "scale": [1.0, 1.0, 1.0],
        "matrix_world": identity_matrix,
    })
    mirror_state = _object_state(source_mesh, material.name)
    mirror_state.update({
        "location": [0.0, 0.0, 0.0],
        "rotation_quaternion": [1.0, 0.0, 0.0, 0.0],
        "scale": [-1.0, 1.0, 1.0],
        "matrix_world": mirrored_matrix,
    })
    applied_state = _object_state(target_mesh, material.name)
    applied_state.update({
        "location": [0.0, 0.0, 0.0],
        "rotation_quaternion": [1.0, 0.0, 0.0, 0.0],
        "scale": [1.0, 1.0, 1.0],
        "matrix_world": identity_matrix,
    })
    timeline = [
        {
            "id": 0,
            "start_frame": 0,
            "frame": 0,
            "objects": {"fin": duplicate_state},
        },
        {
            "id": 1,
            "start_frame": 2,
            "frame": 6,
            "objects": {"fin": mirror_state},
        },
        {
            "id": 2,
            "start_frame": 8,
            "frame": 12,
            "objects": {"fin": applied_state},
        },
    ]
    rendering.set_loaded(
        {"materials": {}, "assets": {}},
        timeline,
        [],
        [],
        {},
        original_scene,
    )

    def world_vertices(obj):
        return tuple(
            tuple(round(value, 6) for value in obj.matrix_world @ vertex.co)
            for vertex in obj.data.vertices
        )

    def face_vertices(obj):
        return tuple(obj.data.polygons[0].vertices)

    try:
        render_scene = create_render_scene(
            timeline,
            [],
            {
                "show_vertices": False,
                "show_edges": False,
                "show_faces": True,
            },
        )
        assert render_scene is not None
        object_map = rendering.get_state()["obj_name_map"]
        assert controller._adopt_owned_scene(render_scene, original_scene, None)
        controller._pre_bake_meshes(timeline, object_map)
        assert not controller._rebased_surface_is_stationary(
            duplicate_state,
            mirror_state,
            0,
            1,
            "fin",
        )
        assert controller._rebased_surface_is_stationary(
            mirror_state,
            applied_state,
            1,
            2,
            "fin",
        )

        render_scene.frame_set(4)
        controller._frame_handler(render_scene)
        carriers = _mesh_carriers(render_scene, "fin")
        source = carriers["SOURCE"]
        target = carriers["TARGET"]
        assert face_vertices(source) == (0, 1, 2)
        assert face_vertices(target) == (2, 1, 0)
        assert target.constraints["rtl_follow_source"].mute is False

        render_scene.frame_set(6)
        controller._frame_handler(render_scene)
        assert round(float(source.matrix_world[0][0]), 6) == -1.0
        assert face_vertices(source) == (2, 1, 0)
        assert target.constraints["rtl_follow_source"].mute is False

        render_scene.frame_set(10)
        controller._frame_handler(render_scene)
        assert round(float(source.matrix_world[0][0]), 6) == -1.0
        assert round(float(target.matrix_world[0][0]), 6) == 1.0
        assert face_vertices(source) == (2, 1, 0)
        assert face_vertices(target) == (2, 1, 0)
        assert world_vertices(source) == world_vertices(target)
        assert target.constraints["rtl_follow_source"].mute is True

        render_scene.frame_set(12)
        controller._frame_handler(render_scene)
        assert round(float(source.matrix_world[0][0]), 6) == 1.0
        assert world_vertices(source) == tuple(target_vertices)
        assert target.constraints["rtl_follow_source"].mute is False

        render_scene.frame_set(10)
        controller._frame_handler(render_scene)
        assert world_vertices(source) == world_vertices(target)
    finally:
        controller.cleanup_render()
        rendering.clear_loaded()
        try:
            bpy.data.materials.remove(material)
        except ReferenceError:
            pass


def run_applied_rotation_surface_checks(original_scene):
    """Applying rotation must keep an unchanged world-space mesh still."""
    material = bpy.data.materials.new("AppliedRotationMaterial")
    source_vertices = [
        (0.5, -0.2, 0.0),
        (1.5, -0.2, 0.0),
        (0.5, 0.2, 1.0),
    ]
    target_vertices = [(-x, -y, z) for x, y, z in source_vertices]
    edges = [(0, 1), (1, 2), (2, 0)]
    source_mesh = _mesh_state(
        source_vertices,
        edges,
        [(0, 1, 2)],
        "rotated-object",
        weights=(0, 1, 2),
    )
    target_mesh = _mesh_state(
        target_vertices,
        edges,
        [(0, 1, 2)],
        "applied-rotation",
        weights=(0, 1, 2),
    )
    rotated_matrix = [
        [-1.0, 0.0, 0.0, 0.0],
        [0.0, -1.0, 0.0, 0.0],
        [0.0, 0.0, 1.0, 0.0],
        [0.0, 0.0, 0.0, 1.0],
    ]
    identity_matrix = [
        [1.0, 0.0, 0.0, 0.0],
        [0.0, 1.0, 0.0, 0.0],
        [0.0, 0.0, 1.0, 0.0],
        [0.0, 0.0, 0.0, 1.0],
    ]

    rotated_state = _object_state(source_mesh, material.name)
    rotated_state.update({
        "location": [0.0, 0.0, 0.0],
        "rotation_quaternion": [0.0, 0.0, 0.0, 1.0],
        "scale": [1.0, 1.0, 1.0],
        "matrix_world": rotated_matrix,
    })
    applied_state = _object_state(target_mesh, material.name)
    applied_state.update({
        "location": [0.0, 0.0, 0.0],
        "rotation_quaternion": [1.0, 0.0, 0.0, 0.0],
        "scale": [1.0, 1.0, 1.0],
        "matrix_world": identity_matrix,
    })
    timeline = [
        {
            "id": 0,
            "start_frame": 0,
            "frame": 0,
            "objects": {"fin": rotated_state},
        },
        {
            "id": 1,
            "start_frame": 2,
            "frame": 6,
            "objects": {"fin": applied_state},
        },
    ]
    rendering.set_loaded(
        {"materials": {}, "assets": {}},
        timeline,
        [],
        [],
        {},
        original_scene,
    )

    def world_vertices(obj):
        return tuple(
            tuple(round(value, 6) for value in obj.matrix_world @ vertex.co)
            for vertex in obj.data.vertices
        )

    try:
        render_scene = create_render_scene(
            timeline,
            [],
            {
                "show_vertices": False,
                "show_edges": False,
                "show_faces": True,
            },
        )
        assert render_scene is not None
        object_map = rendering.get_state()["obj_name_map"]
        assert controller._adopt_owned_scene(render_scene, original_scene, None)
        controller._pre_bake_meshes(timeline, object_map)
        assert controller._rebased_surface_is_stationary(
            rotated_state,
            applied_state,
            0,
            1,
            "fin",
        )
        assert not controller._can_morph_mesh(
            rotated_state,
            applied_state,
            0,
            1,
            "fin",
        )
        assert not controller._is_visual_noop_rebase(
            rotated_state,
            applied_state,
            0,
            1,
            "fin",
        )
        assert controller._surface_replacement_changes(
            rotated_state,
            applied_state,
            0,
            1,
            "fin",
        )

        render_scene.frame_set(4)
        controller._frame_handler(render_scene)
        carriers = _mesh_carriers(render_scene, "fin")
        source = carriers["SOURCE"]
        target = carriers["TARGET"]
        assert source.color[3] == 1.0
        assert target.color[3] == 1.0
        assert target.constraints["rtl_follow_source"].mute is True
        assert world_vertices(source) == world_vertices(target)
        assert world_vertices(source) == tuple(target_vertices)

        render_scene.frame_set(6)
        controller._frame_handler(render_scene)
        assert world_vertices(source) == tuple(target_vertices)
        assert target.constraints["rtl_follow_source"].mute is False

        render_scene.frame_set(4)
        controller._frame_handler(render_scene)
        assert world_vertices(source) == world_vertices(target)
    finally:
        controller.cleanup_render()
        rendering.clear_loaded()
        try:
            bpy.data.materials.remove(material)
        except ReferenceError:
            pass


def run_applied_nonuniform_transform_surface_checks(original_scene):
    """A transform rebase must never expose its jumping target carrier."""
    material = bpy.data.materials.new("AppliedNonuniformTransformMaterial")
    source_vertices = [
        (-1.0, -1.0, 0.0),
        (1.0, -1.0, 0.0),
        (-1.0, 1.0, 0.0),
        (-1.0, -1.0, 0.24),
        (1.0, -1.0, 0.24),
        (-1.0, 1.0, 0.24),
    ]
    edges = [
        (0, 1), (1, 2), (2, 0),
        (3, 4), (4, 5), (5, 3),
        (0, 3), (1, 4), (2, 5),
    ]
    faces = [
        (0, 2, 1),
        (3, 4, 5),
        (0, 1, 4, 3),
        (1, 2, 5, 4),
        (2, 0, 3, 5),
    ]
    source_matrix = [
        [0.4596194, 0.0, 0.7071068, 1.0],
        [0.4596194, 0.0, -0.7071068, 0.0],
        [0.0, 0.75, 0.0, 0.95],
        [0.0, 0.0, 0.0, 1.0],
    ]
    identity_matrix = [
        [1.0, 0.0, 0.0, 0.0],
        [0.0, 1.0, 0.0, 0.0],
        [0.0, 0.0, 1.0, 0.0],
        [0.0, 0.0, 0.0, 1.0],
    ]

    def transformed(vertex):
        x, y, z = vertex
        return [
            round(row[0] * x + row[1] * y + row[2] * z + row[3], 6)
            for row in source_matrix[:3]
        ]

    target_vertices = [transformed(vertex) for vertex in source_vertices]
    source_mesh = _mesh_state(
        source_vertices,
        edges,
        faces,
        "applied-all-transforms",
        weights=range(6),
    )
    target_mesh = _mesh_state(
        target_vertices,
        edges,
        faces,
        "applied-all-transforms",
        weights=range(6),
    )
    source_state = _object_state(source_mesh, material.name)
    source_state.update({
        "location": [1.0, 0.0, 0.95],
        "rotation_quaternion": [0.6532815, 0.6532815, 0.2705981, 0.2705981],
        "scale": [0.65, 0.75, 1.0],
        "matrix_world": source_matrix,
    })
    target_state = _object_state(target_mesh, material.name)
    target_state.update({
        "location": [0.0, 0.0, 0.0],
        "rotation_quaternion": [1.0, 0.0, 0.0, 0.0],
        "scale": [1.0, 1.0, 1.0],
        "matrix_world": identity_matrix,
    })
    timeline = [
        {
            "id": 35,
            "start_frame": 0,
            "frame": 0,
            "objects": {"fin": source_state},
        },
        {
            "id": 36,
            "start_frame": 2,
            "frame": 6,
            "objects": {"fin": target_state},
        },
    ]
    rendering.set_loaded(
        {"materials": {}, "assets": {}},
        timeline,
        [],
        [],
        {},
        original_scene,
    )

    def world_vertices(obj):
        return tuple(
            tuple(round(value, 6) for value in obj.matrix_world @ vertex.co)
            for vertex in obj.data.vertices
        )

    expected = tuple(tuple(vertex) for vertex in target_vertices)
    try:
        render_scene = create_render_scene(
            timeline,
            [],
            {
                "show_vertices": False,
                "show_edges": False,
                "show_faces": True,
            },
        )
        assert render_scene is not None
        object_map = rendering.get_state()["obj_name_map"]
        assert controller._adopt_owned_scene(render_scene, original_scene, None)
        controller._pre_bake_meshes(timeline, object_map)
        assert controller._is_visual_noop_rebase(
            source_state,
            target_state,
            35,
            36,
            "fin",
        )

        for frame in (2, 4, 5):
            render_scene.frame_set(frame)
            controller._frame_handler(render_scene)
            carriers = _mesh_carriers(render_scene, "fin")
            source = carriers["SOURCE"]
            target = carriers["TARGET"]
            assert world_vertices(source) == expected
            assert source.color[3] == 1.0
            assert source.hide_render is False
            assert target.color[3] == 0.0
            assert target.hide_render is True
            assert target.constraints["rtl_follow_source"].mute is True
            if frame == 4:
                # Match Blender's render-time order: object F-curves can
                # overwrite frame_change_pre before frame_change_post runs.
                source.matrix_world = identity_matrix
                assert world_vertices(source) != expected
                controller._parent_frame_handler(render_scene)
                assert world_vertices(source) == expected

        render_scene.frame_set(6)
        controller._frame_handler(render_scene)
        carriers = _mesh_carriers(render_scene, "fin")
        assert world_vertices(carriers["SOURCE"]) == expected
        assert carriers["TARGET"].hide_render is True
    finally:
        controller.cleanup_render()
        rendering.clear_loaded()
        try:
            bpy.data.materials.remove(material)
        except ReferenceError:
            pass


def run_material_slot_transition_checks(original_scene):
    """Crossfade mixed DATA/OBJECT slots, including a recorded empty slot."""
    red = bpy.data.materials.new("SlotTransitionRed")
    red.diffuse_color = (0.9, 0.1, 0.05, 1.0)
    blue = bpy.data.materials.new("SlotTransitionBlue")
    blue.diffuse_color = (0.05, 0.2, 0.9, 1.0)
    green = bpy.data.materials.new("SlotTransitionGreen")
    green.diffuse_color = (0.1, 0.8, 0.2, 1.0)

    vertices = [
        (0, 0, 0),
        (1, 0, 0),
        (0, 1, 0),
        (2, 0, 0),
        (3, 0, 0),
        (2, 1, 0),
    ]
    edges = [
        (0, 1), (1, 2), (2, 0),
        (3, 4), (4, 5), (5, 3),
    ]
    faces = [(0, 1, 2), (3, 4, 5)]

    def mesh_state():
        mesh = _mesh_state(
            vertices,
            edges,
            faces,
            "two-face-material-slots",
            weights=(0, 1, 2, 3, 4, 5),
        )
        mesh["face_material_indices"] = [0, 1]
        return mesh

    def object_state(mesh, slots):
        return {
            "mesh": mesh,
            "material_slots": slots,
            "visible_render": True,
            "visible_viewport": True,
        }

    source_slots = [
        {"name": red.name, "link": "DATA"},
        {"name": blue.name, "link": "OBJECT"},
    ]
    target_slots = [
        {"name": green.name, "link": "OBJECT"},
        {"name": None, "link": "DATA"},
    ]
    timeline = [
        {
            "id": 301,
            "start_frame": 0,
            "frame": 0,
            "objects": {"slotted": object_state(mesh_state(), source_slots)},
        },
        {
            "id": 302,
            "start_frame": 2,
            "frame": 6,
            "objects": {"slotted": object_state(mesh_state(), target_slots)},
        },
    ]
    rendering.set_loaded(
        {"materials": {}, "assets": {}},
        timeline,
        [],
        [],
        {},
        original_scene,
    )
    marker = "_render_timelapse_opacity_wrapper"
    try:
        render_scene = create_render_scene(
            timeline,
            [],
            {
                "show_vertices": False,
                "show_edges": False,
                "show_faces": True,
                "dynamic_primitives": False,
            },
        )
        assert render_scene is not None
        object_map = rendering.get_state()["obj_name_map"]
        assert controller._adopt_owned_scene(
            render_scene, original_scene, None,
        )
        controller._pre_bake_meshes(timeline, object_map)
        token = render_scene.get(OWNER_PROP)

        def slot_signature(obj):
            slots = []
            for slot in obj.material_slots:
                material = slot.material
                slots.append((
                    slot.link,
                    (
                        tuple(round(float(value), 5)
                              for value in material.diffuse_color[:3])
                        if material is not None else None
                    ),
                ))
                if material is not None:
                    assert material.get(OWNER_PROP) == token
                    assert material.get(marker) == token
                    assert material.surface_render_method == "DITHERED"
            return (
                round(float(obj.color[3]), 6),
                bool(obj.hide_render),
                tuple(slots),
                tuple(polygon.material_index for polygon in obj.data.polygons),
            )

        def evaluate(frame):
            render_scene.frame_set(frame)
            controller._frame_handler(render_scene)
            carriers = _mesh_carriers(render_scene, "slotted")
            return {
                role: slot_signature(obj)
                for role, obj in carriers.items()
            }

        initial = evaluate(0)
        assert initial["SOURCE"] == (
            1.0,
            False,
            (
                ("DATA", (0.9, 0.1, 0.05)),
                ("OBJECT", (0.05, 0.2, 0.9)),
            ),
            (0, 1),
        )

        midpoint = evaluate(4)
        assert midpoint["SOURCE"] == (
            1.0,
            False,
            (
                ("DATA", (0.9, 0.1, 0.05)),
                ("OBJECT", (0.05, 0.2, 0.9)),
            ),
            (0, 1),
        )
        assert midpoint["TARGET"] == (
            1.0,
            False,
            (
                ("OBJECT", (0.1, 0.8, 0.2)),
                ("DATA", None),
            ),
            (0, 1),
        )

        endpoint = evaluate(6)
        assert endpoint["SOURCE"] == (
            1.0,
            False,
            (
                ("OBJECT", (0.1, 0.8, 0.2)),
                ("DATA", None),
            ),
            (0, 1),
        )
        assert endpoint["TARGET"][0:2] == (0.0, True)

        assert evaluate(4) == midpoint
        assert evaluate(0) == initial
        assert evaluate(4) == midpoint
        assert evaluate(6) == endpoint
        for material in (red, blue, green):
            assert material.get(OWNER_PROP) is None
            assert material.get(marker) is None
    finally:
        controller.cleanup_render()
        rendering.clear_loaded()
        for material in (red, blue, green):
            try:
                bpy.data.materials.remove(material)
            except ReferenceError:
                pass


def run_volume_material_opacity_checks(original_scene):
    """Require a real Object Info alpha path before marking a wrapper done."""
    token = "volume-material-opacity-regression"
    render_scene = bpy.data.scenes.new("__rtl_render__")
    render_scene[OWNER_PROP] = token
    assert controller._adopt_owned_scene(
        render_scene, original_scene, None,
    )

    volume = bpy.data.materials.new("TransitionVolumeOnly")
    volume[OWNER_PROP] = token
    volume.use_nodes = True
    volume.node_tree.nodes.clear()
    output = volume.node_tree.nodes.new("ShaderNodeOutputMaterial")
    shader = volume.node_tree.nodes.new("ShaderNodeVolumePrincipled")
    shader.inputs["Density"].default_value = 0.75
    volume.node_tree.links.new(
        shader.outputs["Volume"], output.inputs["Volume"],
    )

    empty = bpy.data.materials.new("TransitionUnlinked")
    empty[OWNER_PROP] = token
    empty.use_nodes = True
    empty.node_tree.nodes.clear()
    empty.node_tree.nodes.new("ShaderNodeOutputMaterial")

    marker = "_render_timelapse_opacity_wrapper"

    def depends_on_object_alpha(socket, visited=None):
        visited = set() if visited is None else visited
        for link in socket.links:
            source = link.from_socket
            node = source.node
            key = node.as_pointer()
            if key in visited:
                continue
            visited.add(key)
            if node.type == "OBJECT_INFO" and source.name == "Alpha":
                return True
            if any(
                depends_on_object_alpha(item, visited)
                for item in node.inputs
                if item.is_linked
            ):
                return True
        return False

    try:
        controller._wrap_material_opacity(volume)
        assert output.inputs["Volume"].is_linked
        assert depends_on_object_alpha(output.inputs["Volume"])
        assert volume.get(marker) == token

        controller._wrap_material_opacity(empty)
        assert empty.get(marker) is None
        assert not any(
            node.type == "OBJECT_INFO" for node in empty.node_tree.nodes
        )
    finally:
        controller.cleanup_render()


def run_live_preview_checks(original_scene):
    wrong_suffix = Path(bpy.app.tempdir) / "timelapse.mov"
    assert Path(panel._normalise_mp4_output_path(wrong_suffix)) == (
        wrong_suffix.with_suffix(".mp4")
    )
    default_output = Path(panel._normalise_mp4_output_path(""))
    assert default_output.parent == Path(preferences.default_output_directory())
    assert default_output.name.startswith("rendering_")
    assert default_output.suffix == ".mp4"
    assert controller.preview_frame_count({
        "timeline": [{"frame": 0}],
        "camera": [],
    }) == 26
    assert controller.preview_frame_count({
        "timeline": [{"frame": 0}],
        "camera": [],
    }, fps=30, final_hold_seconds=0.5) == 17
    data = {
        "version": "0.1",
        "addon": "render_timelapse",
        "state_tree": {
            "current_id": 2,
            "nodes": [
                {
                    "id": 0, "parent_id": None, "child_ids": [1], "t": 0.0,
                    "scene": {"mode": "OBJECT"}, "objects": {},
                },
                {
                    "id": 1, "parent_id": 0, "child_ids": [2], "t": 1.0,
                    "scene": {"frame": 1}, "objects": {},
                },
                {
                    "id": 2, "parent_id": 1, "child_ids": [], "t": 2.0,
                    "scene": {"frame": 2}, "objects": {},
                },
            ],
        },
        "viewport": [
            {
                "id": 0, "t": 0.0, "state": 0,
                "loc": [0, 0, 0], "rot": [1, 0, 0, 0],
                "dist": 5.0, "persp": "PERSP", "lens": 50.0,
            },
            {"id": 1, "t": 1.5, "state": 1, "loc": [3, 0, 0]},
        ],
    }
    timeline = controller.loader.build_active_timeline(data)
    panel.register()
    try:
        icon_items = bpy.types.UILayout.bl_rna.functions[
            "operator"
        ].parameters["icon"].enum_items
        assert icon_items.get("PREFERENCES") is not None
        assert panel._RENDER_PROGRESS_POLL_INTERVAL <= 1.0 / 60.0

        original_scene.rtl_camera_approximation = 0.1
        original_scene.rtl_viewport_anim_length = 3
        original_scene.rtl_viewport_easing = 10.0
        original_scene.rtl_state_anim_length = 2
        original_scene.rtl_world_mode = "CUSTOM"
        original_scene.rtl_icosphere_subdivisions = 4
        assert preferences.apply_builtin_defaults(original_scene)
        assert original_scene.rtl_camera_approximation == 0.75
        assert original_scene.rtl_viewport_anim_length == 24
        assert original_scene.rtl_viewport_easing == 50.0
        assert original_scene.rtl_state_anim_length == 8
        assert original_scene.rtl_world_mode == "RECORDED"
        assert original_scene.rtl_icosphere_subdivisions == 1
        assert preferences.icosphere_geometry_counts(1) == (12, 30, 20)
        assert preferences.icosphere_geometry_counts(3) == (162, 480, 320)
        original_scene.rtl_camera_smoothness = 0.0
        camera_kwargs = panel._camera_kwargs(original_scene)
        assert camera_kwargs["camera_smoothness"] == 1.0
        assert camera_kwargs["viewport_easing"] == 50.0

        from render_timelapse.rendering import render_job

        previous_job = render_job._active_job
        previous_progress = render_job._last_progress
        try:
            render_job._active_job = SimpleNamespace(snapshot={
                "stage": "completed",
                "job_id": "dismiss-regression",
            })
            assert bpy.ops.render_timelapse.dismiss_render_status() == {"FINISHED"}
            assert panel._hidden_render_status == (
                "dismiss-regression",
                "completed",
            )
        finally:
            render_job._active_job = previous_job
            render_job._last_progress = previous_progress
            panel._hidden_render_status = None

        original_update = render_job.update
        original_is_active = render_job.is_active
        original_tag_redraw = panel._tag_view3d_redraw
        redraws = []
        try:
            render_job.update = lambda: {
                "stage": "running",
                "completed": 1,
                "total": 4,
                "updated_at": 1.0,
                "job_id": "progress-timer-regression",
            }
            render_job.is_active = lambda refresh=False: True
            panel._tag_view3d_redraw = lambda: redraws.append("all")
            area = SimpleNamespace(
                tag_redraw=lambda: redraws.append("context"))
            operator = SimpleNamespace(
                _timer=object(),
                _job_id="progress-timer-regression",
                _progress_token=None,
            )
            # Blender 5.2 Event RNA has no `timer` attribute. A normal TIMER
            # event must still poll progress and request a sidebar redraw.
            result = panel.RENDER_TIMELAPSE_OT_render_timelapse.modal(
                operator,
                SimpleNamespace(area=area),
                SimpleNamespace(type="TIMER"),
            )
            assert result == {"RUNNING_MODAL"}
            assert operator._progress_token == ("running", 1, 4, 1.0)
            assert redraws == ["context", "all"]
        finally:
            render_job.update = original_update
            render_job.is_active = original_is_active
            panel._tag_view3d_redraw = original_tag_redraw

        original_scene.rtl_render_res_x = 640
        original_scene.rtl_render_res_y = 480
        panel._apply_recorded_render_settings(original_scene, {
            "timeline": [{
                "scene": {
                    "resolution": [1280, 720, 50],
                    "render_engine": "BLENDER_EEVEE",
                },
            }],
        })
        assert original_scene.rtl_render_res_x == 1280
        assert original_scene.rtl_render_res_y == 720

        stale_scene = bpy.data.scenes.new("StaleRecordingOwner")
        rendering.set_loaded(
            data,
            timeline,
            data["viewport"],
            [],
            {},
            stale_scene,
        )
        bpy.data.scenes.remove(stale_scene)
        original_path = original_scene.rtl_recording_path
        try:
            original_scene.rtl_recording_path = ""
            panel._auto_reload_recording(original_scene, bpy.context)
            assert rendering.get_state() is None
        finally:
            original_scene.rtl_recording_path = original_path

        rendering.set_loaded(
            data,
            timeline,
            data["viewport"],
            [],
            {},
            original_scene,
        )
        other_scene = bpy.data.scenes.new("PreviewOtherScene")
        try:
            assert panel._settings_scene(
                SimpleNamespace(scene=other_scene)
            ) is original_scene
        finally:
            bpy.data.scenes.remove(other_scene)

        def apply_scheduled_preview():
            assert bpy.app.timers.is_registered(panel._refresh_timing_preview_timer)
            # In interactive Blender, returning None removes the timer after
            # this call. The background test drives that event-loop step.
            bpy.app.timers.unregister(panel._refresh_timing_preview_timer)
            assert panel._refresh_timing_preview_timer() is None
            assert not bpy.app.timers.is_registered(panel._refresh_timing_preview_timer)
            state = rendering.get_state()
            assert state is not None
            return controller.preview_frame_count(state)

        original_scene.rtl_camera_mode = "SMOOTH"
        apply_scheduled_preview()
        original_scene.rtl_camera_mode = "DIRECT"
        direct_frames = apply_scheduled_preview()
        assert direct_frames == 29

        original_scene.rtl_state_anim_length = 2
        original_scene.rtl_viewport_anim_length = 3
        original_scene.rtl_adaptive_timing = False
        original_scene.rtl_camera_mode = "SMOOTH"
        short_frames = apply_scheduled_preview()

        original_scene.rtl_state_anim_length = 8
        original_scene.rtl_viewport_anim_length = 9
        long_frames = apply_scheduled_preview()
        assert short_frames < long_frames
    finally:
        rendering.clear_loaded()
        panel.unregister()


def run_recorded_world_graph_checks(original_scene):
    """Rebuild portable Environment/Sky states and scrub graph boundaries."""
    with tempfile.TemporaryDirectory(prefix="rtl-world-regression-") as tmp:
        root = Path(tmp)
        image_path = root / "recorded_environment.png"
        original_image = bpy.data.images.new(
            "RecordedWorldEnvironment",
            width=2,
            height=1,
        )
        original_image.generated_color = (0.15, 0.35, 0.8, 1.0)
        original_image.filepath_raw = str(image_path)
        original_image.file_format = "PNG"
        original_image.save()
        original_image.colorspace_settings.name = "Non-Color"

        asset = {
            "original": str(image_path),
            "copied": image_path.name,
            "hash": "recorded-world-image-v1",
            "source": "GENERATED",
        }
        environment_source = {
            "type": "ENVIRONMENT",
            "image": original_image.name_full,
            "image_colorspace": "Non-Color",
            "projection": "MIRROR_BALL",
            "interpolation": "Closest",
            "image_asset": dict(asset),
        }

        def world_state(source, strength, color=(0.05, 0.05, 0.05, 1.0)):
            values = {
                "color": list(color[:3]),
                "use_nodes": True,
                "background_strength": strength,
                "background_source": dict(source),
            }
            if source.get("type") == "COLOR":
                values["background_color"] = list(color)
            return {"world": values}

        sky_source = {
            "type": "SKY",
            "sky_type": "PREETHAM",
            "sun_direction": [0.2, 0.3, 0.9],
            "turbidity": 4.2,
            "ground_albedo": 0.31,
        }
        sky_source_2 = {
            "type": "SKY",
            "sky_type": "PREETHAM",
            "sun_direction": [0.6, 0.5, 0.7],
            "turbidity": 6.2,
            "ground_albedo": 0.51,
        }
        color_source = {"type": "COLOR"}
        timeline = [
            {
                "id": 0,
                "start_frame": 0,
                "frame": 0,
                "scene": world_state(environment_source, 1.0),
                "objects": {},
            },
            {
                "id": 1,
                "start_frame": 2,
                "frame": 6,
                "scene": world_state(environment_source, 3.0),
                "objects": {},
            },
            {
                "id": 2,
                "start_frame": 8,
                "frame": 10,
                "scene": world_state(sky_source, 5.0),
                "objects": {},
            },
            {
                "id": 3,
                "start_frame": 12,
                "frame": 14,
                "scene": world_state(sky_source_2, 7.0),
                "objects": {},
            },
            {
                "id": 4,
                "start_frame": 16,
                "frame": 18,
                "scene": world_state(
                    color_source,
                    2.0,
                    (0.4, 0.15, 0.05, 1.0),
                ),
                "objects": {},
            },
        ]
        data = {
            "materials": {},
            "assets": {original_image.name_full: dict(asset)},
        }
        rendering.set_loaded(
            data,
            timeline,
            [],
            [],
            {},
            original_scene,
            recording_path=str(root / "recording.json"),
        )
        try:
            render_scene = create_render_scene(
                timeline,
                [],
                {
                    "world_mode": "RECORDED",
                    "show_vertices": False,
                    "show_edges": False,
                    "show_faces": False,
                },
            )
            assert render_scene is not None
            assert controller._adopt_owned_scene(
                render_scene,
                original_scene,
                None,
            )
            controller._pre_bake_meshes(timeline, {})

            background = active_world_background(render_scene.world)
            assert background is not None
            environment = background.inputs["Color"].links[0].from_node
            assert environment.type == "TEX_ENVIRONMENT"
            assert environment.projection == "MIRROR_BALL"
            assert environment.interpolation == "Closest"
            assert environment.image is not None
            assert environment.image != original_image
            assert environment.image.get(OWNER_PROP) == render_scene.get(OWNER_PROP)
            assert Path(bpy.path.abspath(environment.image.filepath)) == image_path
            assert environment.image.colorspace_settings.name == "Non-Color"

            render_scene.frame_current = 4
            controller._frame_handler(render_scene)
            background = active_world_background(render_scene.world)
            assert background.inputs["Color"].links[0].from_node.type == (
                "TEX_ENVIRONMENT"
            )
            assert abs(background.inputs["Strength"].default_value - 2.0) < 1e-6

            # Different graphs hold the source through the transition and swap
            # exactly at the target state boundary.
            render_scene.frame_current = 9
            controller._frame_handler(render_scene)
            background = active_world_background(render_scene.world)
            assert background.inputs["Color"].links[0].from_node.type == (
                "TEX_ENVIRONMENT"
            )
            assert abs(background.inputs["Strength"].default_value - 3.0) < 1e-6

            render_scene.frame_current = 10
            controller._frame_handler(render_scene)
            background = active_world_background(render_scene.world)
            sky = background.inputs["Color"].links[0].from_node
            assert sky.type == "TEX_SKY"
            assert sky.sky_type == "PREETHAM"
            assert all(
                abs(actual - expected) < 1e-6
                for actual, expected in zip(
                    sky.sun_direction,
                    (0.2, 0.3, 0.9),
                )
            )
            assert abs(sky.turbidity - 4.2) < 1e-6
            assert abs(sky.ground_albedo - 0.31) < 1e-6

            render_scene.frame_current = 13
            controller._frame_handler(render_scene)
            background = active_world_background(render_scene.world)
            sky = background.inputs["Color"].links[0].from_node
            assert sky.type == "TEX_SKY"
            assert all(
                abs(actual - expected) < 1e-6
                for actual, expected in zip(
                    sky.sun_direction,
                    (0.4, 0.4, 0.8),
                )
            )
            assert abs(sky.turbidity - 5.2) < 1e-6
            assert abs(sky.ground_albedo - 0.41) < 1e-6
            assert abs(background.inputs["Strength"].default_value - 6.0) < 1e-6

            render_scene.frame_current = 18
            controller._frame_handler(render_scene)
            background = active_world_background(render_scene.world)
            assert not background.inputs["Color"].is_linked
            assert tuple(round(value, 6) for value in background.inputs[
                "Color"
            ].default_value) == (0.4, 0.15, 0.05, 1.0)

            render_scene.frame_current = 4
            controller._frame_handler(render_scene)
            background = active_world_background(render_scene.world)
            environment = background.inputs["Color"].links[0].from_node
            assert environment.type == "TEX_ENVIRONMENT"
            assert abs(background.inputs["Strength"].default_value - 2.0) < 1e-6
            assert original_image.get(OWNER_PROP) is None
        finally:
            controller.cleanup_render()
            if original_image.name in bpy.data.images:
                bpy.data.images.remove(original_image)


if __name__ == "__main__":
    original, collision = run_playback_and_cleanup_checks()
    run_scene_builder_integration(original)
    run_fallback_camera_framing_checks()
    run_light_world_transition_checks(original)
    run_recorded_world_graph_checks(original)
    run_failed_start_checks(original, collision)
    run_parent_transition_checks(original)
    run_workbench_dissolve_checks(original)
    run_mesh_transition_carrier_checks(original)
    run_applied_transform_surface_checks(original)
    run_applied_rotation_surface_checks(original)
    run_applied_nonuniform_transform_surface_checks(original)
    run_material_slot_transition_checks(original)
    run_volume_material_opacity_checks(original)
    run_live_preview_checks(original)
    print("controller regression: PASS")
