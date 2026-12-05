"""
Build a temporary render scene from an expanded timeline.

Creates a new .blend scene ("__rtl_render__") with:
- Objects matching the initial recording state
- Camera + target rig with keyframes from viewport data
- Geometry Nodes modifiers for vertex/edge visualization
- Scene settings (resolution, frame range, engine) from recording metadata
"""
import copy
import json
import math
import os
import uuid
from typing import Any, Optional

import bpy
from mathutils import Euler, Matrix, Quaternion, Vector

from ..log import get_logger
from ..materials import build_material, load_recorded_image

_logger = get_logger()

RENDER_SCENE_NAME = "__rtl_render__"
DEFAULT_FINAL_HOLD_SECONDS = 1.0
_OWNER_PROP = "_render_timelapse_owner"
_OWNER_BASE_PROP = "_render_timelapse_base_scene"
_FACE_FALLBACK_PROP = "_render_timelapse_face_fallback"


def final_hold_frames(
    fps: Any,
    seconds: Any = DEFAULT_FINAL_HOLD_SECONDS,
) -> int:
    """Return a safe whole-frame hold for the completed result."""
    try:
        fps_value = float(fps)
        seconds_value = float(seconds)
    except (TypeError, ValueError, OverflowError):
        return 0
    if not math.isfinite(fps_value) or not math.isfinite(seconds_value):
        return 0
    return max(0, int(round(max(0.0, fps_value) * max(0.0, seconds_value))))


def _mark_owned(datablock: Any, token: str) -> Any:
    """Tag an ID created or appended solely for a render scene."""
    if datablock is None:
        return None
    try:
        datablock[_OWNER_PROP] = token
    except (AttributeError, TypeError, ReferenceError):
        pass
    return datablock


def _is_owned(datablock: Any, token: Optional[str] = None) -> bool:
    try:
        owner = datablock.get(_OWNER_PROP)
    except (AttributeError, TypeError, ReferenceError):
        return False
    return bool(owner) and (token is None or owner == token)


def _mark_owned_animation(datablock: Any, token: str) -> None:
    try:
        animation = datablock.animation_data
        action = animation.action if animation else None
    except (AttributeError, ReferenceError):
        return
    if action is not None:
        _mark_owned(action, token)


def _recording_context(settings: dict) -> tuple[dict, str]:
    """Return raw recording data and directory from the public render state."""
    try:
        from . import get_state
        render_state = get_state() or {}
    except ImportError:
        render_state = {}

    recording = settings.get("recording_data")
    if recording is None:
        recording = render_state.get("data")
    recording = recording if isinstance(recording, dict) else {}

    recording_dir = settings.get("recording_dir")
    if recording_dir is None:
        recording_dir = render_state.get("recording_dir")
    if not recording_dir:
        try:
            from . import loader
            recording_dir = loader.get_recording_dir()
        except (AttributeError, ImportError):
            recording_dir = ""
    return recording, os.path.abspath(recording_dir or ".")


# Main entry point
def create_render_scene(
    timeline: list[dict],
    camera_frames: list[dict],
    settings: dict,
) -> Optional[bpy.types.Scene]:
    """Create the temporary render scene with objects and camera.

    Args:
        timeline:      expanded active-path states from loader.
        camera_frames: camera keyframes from camera_modes.
        settings:      dict with user settings (overrides for resolution,
                       engine, fps, show_vertices, show_edges, etc.)

    Returns:
        The created scene, or None on failure.
    """
    if not timeline:
        _logger.error("Empty timeline")
        return None

    # Remove only scenes from our own previous render. A user's scene may
    # legitimately be named ``__rtl_render__`` and must never be touched.
    cleanup_render_scene(clean_datablocks=True)

    requested_name = settings.get("scene_name", RENDER_SCENE_NAME)
    token = uuid.uuid4().hex
    scene = _mark_owned(bpy.data.scenes.new(requested_name), token)
    scene[_OWNER_BASE_PROP] = requested_name
    _logger.info("Created temp scene '%s'", scene.name)

    recording, recording_dir = _recording_context(settings)

    # Scene settings
    initial = timeline[0]
    _apply_scene_settings(
        scene,
        initial,
        settings,
        token,
        assets=recording.get("assets", {}),
        recording_dir=recording_dir,
    )

    # Objects from the initial state
    obj_name_map = _build_objects(
        scene,
        initial,
        timeline,
        materials=recording.get("materials", {}),
        assets=recording.get("assets", {}),
        recording_dir=recording_dir,
        owner_token=token,
    )

    # Store name map in module state for frame handler access
    from . import set_obj_name_map
    set_obj_name_map(obj_name_map)

    # Camera rig
    if camera_frames:
        scene.camera = _build_camera_rig(scene, camera_frames, token)
    else:
        scene.camera = _build_fallback_camera(scene, obj_name_map, token)

    # Geometry Nodes primitive setup
    show_vert = settings.get("show_vertices", True)
    show_edges = settings.get("show_edges", True)
    show_faces = settings.get("show_faces", True)
    dyn_prim = settings.get("dynamic_primitives", True)
    vert_prim = settings.get("vertex_primitive", 'ICOSPHERE')
    try:
        ico_subdivisions = int(settings.get("icosphere_subdivisions", 1))
    except (TypeError, ValueError):
        ico_subdivisions = 1
    ico_subdivisions = max(1, min(5, ico_subdivisions))
    
    vert_size = settings.get("vertex_size", 0.05)
    vert_color = settings.get("vertex_color", (1.0, 0.5, 0.0, 1.0))
    vert_emission = settings.get("vertex_emission", 0.5)
    
    edge_color = settings.get("edge_color", (0.3, 0.6, 1.0, 1.0))
    edge_emission = settings.get("edge_emission", 0.3)
    edge_thickness = settings.get("edge_thickness", 0.01)
    
    face_color = settings.get("face_color", (0.8, 0.8, 0.8, 1.0))
    face_emission = settings.get("face_emission", 0.0)
    
    _add_primitives(
        scene,
        show_vert,
        show_edges,
        show_faces,
        dyn_prim,
        vert_prim,
        ico_subdivisions,
        vertex_size=vert_size,
        vertex_color=vert_color,
        vertex_emission=vert_emission,
        edge_color=edge_color,
        edge_emission=edge_emission,
        edge_thickness=edge_thickness,
        face_color=face_color,
        face_emission=face_emission,
        owner_token=token,
    )

    # Object transform keyframes
    _keyframe_object_transforms(scene, timeline, obj_name_map, token)

    # Frame range
    max_state_frame = max(
        (int(state.get("frame", index)) for index, state in enumerate(timeline)),
        default=0,
    )
    max_camera_frame = max(
        (int(frame.get("frame", 0)) for frame in camera_frames),
        default=0,
    )
    scene.frame_start = 0
    last_action_frame = max(1, max_state_frame, max_camera_frame)
    hold_frames = final_hold_frames(
        scene.render.fps,
        settings.get("final_hold_seconds", DEFAULT_FINAL_HOLD_SECONDS),
    )
    scene.frame_end = last_action_frame + hold_frames

    _logger.info("Scene ready: %d objects, frames %d-%d",
                 len(scene.objects), scene.frame_start, scene.frame_end)
    return scene


# Scene settings
_WORLD_GRAPH_PROP = "_render_timelapse_world_graph"
_SKY_TEXTURE_FIELDS = (
    "sky_type",
    "sun_disc",
    "sun_size",
    "sun_intensity",
    "sun_elevation",
    "sun_rotation",
    "altitude",
    "air_density",
    "aerosol_density",
    "ozone_density",
    "sun_direction",
    "turbidity",
    "ground_albedo",
)


def _world_color(value: Any) -> tuple[float, float, float, float]:
    if isinstance(value, (list, tuple)) and len(value) in {3, 4}:
        try:
            result = tuple(float(component) for component in value)
            return result + (1.0,) if len(result) == 3 else result
        except (TypeError, ValueError):
            pass
    return (0.05, 0.05, 0.05, 1.0)


def _world_strength(value: Any) -> float:
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return 0.3


def _world_source(world_data: dict) -> dict:
    source = world_data.get("background_source")
    return source if isinstance(source, dict) else {"type": "COLOR"}


def recorded_world_graph_signature(world_data: Any) -> str:
    """Identify the discrete graph while excluding interpolated inputs."""
    values = world_data if isinstance(world_data, dict) else {}
    source = _world_source(values)
    source_type = str(source.get("type", "COLOR")).upper()
    if source_type == "SKY":
        source = {
            "type": "SKY",
            "sky_type": source.get("sky_type", "MULTIPLE_SCATTERING"),
            "sun_disc": bool(source.get("sun_disc", True)),
        }
    elif source_type == "COLOR":
        source = {"type": "COLOR"}
    payload = {
        "use_nodes": bool(values.get("use_nodes", True)),
        "background_source": source,
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def active_world_background(world: Any):
    """Return the Background directly linked to the active World Output."""
    tree = getattr(world, "node_tree", None)
    if tree is None or not getattr(world, "use_nodes", False):
        return None
    outputs = [node for node in tree.nodes if node.type == "OUTPUT_WORLD"]
    output = next(
        (node for node in outputs if getattr(node, "is_active_output", False)),
        outputs[0] if outputs else None,
    )
    if output is None:
        return None
    surface = output.inputs.get("Surface")
    if surface is None or not surface.is_linked:
        return None
    source = surface.links[0].from_node
    return source if source.type == "BACKGROUND" else None


def _world_image_assets(image_name: str, source: dict, assets: Any) -> dict:
    table = dict(assets) if isinstance(assets, dict) else {}
    historical = source.get("image_asset")
    if not isinstance(historical, dict):
        return table
    entry = copy.deepcopy(historical)
    fallback = table.get(image_name)
    if isinstance(fallback, dict) and fallback != historical:
        entry["_fallback"] = copy.deepcopy(fallback)
    table[image_name] = entry
    return table


def apply_recorded_world_state(
    world: bpy.types.World,
    world_data: Any,
    *,
    assets: Any = None,
    recording_dir: str = "",
    owner_token: str = "",
    image_cache: Optional[dict[str, bpy.types.Image]] = None,
):
    """Build the supported recorded World graph without touching user IDs."""
    values = dict(world_data) if isinstance(world_data, dict) else {}
    color = _world_color(
        values.get("background_color") or values.get("color"),
    )
    world.color = color[:3]
    signature = recorded_world_graph_signature(values)
    try:
        if world.get(_WORLD_GRAPH_PROP) == signature:
            background = active_world_background(world)
            _apply_recorded_world_inputs(background, values)
            return background
    except (AttributeError, ReferenceError, TypeError):
        pass

    use_nodes = bool(values.get("use_nodes", True))
    world.use_nodes = use_nodes
    if not use_nodes or world.node_tree is None:
        world[_WORLD_GRAPH_PROP] = signature
        return None

    tree = world.node_tree
    tree.nodes.clear()
    output = tree.nodes.new("ShaderNodeOutputWorld")
    background = tree.nodes.new("ShaderNodeBackground")
    background.inputs["Color"].default_value = color
    background.inputs["Strength"].default_value = _world_strength(
        values.get("background_strength", 0.3),
    )
    tree.links.new(background.outputs["Background"], output.inputs["Surface"])

    source = _world_source(values)
    source_type = str(source.get("type", "COLOR")).upper()
    if source_type == "ENVIRONMENT":
        environment = tree.nodes.new("ShaderNodeTexEnvironment")
        for name in ("projection", "interpolation"):
            if name in source:
                try:
                    setattr(environment, name, source[name])
                except (AttributeError, TypeError, ValueError):
                    pass
        image_name = source.get("image")
        if isinstance(image_name, str) and image_name:
            image = load_recorded_image(
                image_name,
                assets=_world_image_assets(image_name, source, assets),
                recording_dir=recording_dir,
                image_cache=image_cache,
                own=(
                    (lambda datablock: _mark_owned(datablock, owner_token))
                    if owner_token else None
                ),
                cache_namespace=f"world:{signature}",
            )
            if image is not None:
                environment.image = image
                colorspace = source.get("image_colorspace")
                if isinstance(colorspace, str) and colorspace:
                    try:
                        image.colorspace_settings.name = colorspace
                    except (TypeError, ValueError):
                        pass
            else:
                _logger.warning(
                    "Could not load recorded World image '%s'",
                    image_name,
                )
        tree.links.new(
            environment.outputs["Color"],
            background.inputs["Color"],
        )
    elif source_type == "SKY":
        sky = tree.nodes.new("ShaderNodeTexSky")
        for name in _SKY_TEXTURE_FIELDS:
            if name not in source or not hasattr(sky, name):
                continue
            try:
                setattr(sky, name, source[name])
            except (AttributeError, RuntimeError, TypeError, ValueError):
                continue
        tree.links.new(sky.outputs["Color"], background.inputs["Color"])

    world[_WORLD_GRAPH_PROP] = signature
    return background


def _apply_recorded_world_inputs(background: Any, values: dict) -> None:
    """Apply values that may change without changing the World node graph."""
    if background is None:
        return

    color = _world_color(
        values.get("background_color") or values.get("color"),
    )
    color_input = background.inputs.get("Color")
    if color_input is not None and not color_input.is_linked:
        color_input.default_value = color
    strength_input = background.inputs.get("Strength")
    if strength_input is not None:
        strength_input.default_value = _world_strength(
            values.get("background_strength", 0.3),
        )

    source = _world_source(values)
    if (
        str(source.get("type", "COLOR")).upper() != "SKY"
        or color_input is None
        or not color_input.is_linked
    ):
        return
    sky = color_input.links[0].from_node
    if sky.type != "TEX_SKY":
        return
    for name in _SKY_TEXTURE_FIELDS:
        if name not in source or not hasattr(sky, name):
            continue
        try:
            setattr(sky, name, source[name])
        except (AttributeError, RuntimeError, TypeError, ValueError):
            continue


def _apply_scene_settings(
    scene: bpy.types.Scene,
    initial_state: dict,
    settings: dict,
    owner_token: str,
    *,
    assets: Any = None,
    recording_dir: str = "",
):
    """Apply render settings from recorded state + user overrides."""
    sdata = initial_state.get("scene", {})

    # Frame rate
    fps = settings.get("fps", 24)
    scene.render.fps = fps
    scene.render.fps_base = 1.0

    # Resolution
    res = sdata.get("resolution")
    if res and len(res) == 3:
        scene.render.resolution_x = settings.get("resolution_x", res[0])
        scene.render.resolution_y = settings.get("resolution_y", res[1])
        scene.render.resolution_percentage = settings.get(
            "resolution_percentage", res[2])
    else:
        scene.render.resolution_x = settings.get("resolution_x", 1920)
        scene.render.resolution_y = settings.get("resolution_y", 1080)
        scene.render.resolution_percentage = 100

    # Render engine
    engine = settings.get("render_engine", sdata.get("render_engine", "BLENDER_EEVEE"))
    scene.render.engine = engine

    # Own the world instead of reusing or mutating one from the user's file.
    world = _mark_owned(
        bpy.data.worlds.new(f"__rtl_{owner_token[:8]}_world"), owner_token)
    scene.world = world

    recorded_world = sdata.get("world")
    recorded_world = dict(recorded_world) if isinstance(recorded_world, dict) else {}
    if "color" not in recorded_world and sdata.get("world_color") is not None:
        recorded_world["color"] = sdata["world_color"]
    world_mode = str(settings.get("world_mode", "RECORDED")).upper()
    if world_mode not in {"RECORDED", "CUSTOM", "ENVIRONMENT"}:
        world_mode = "RECORDED"
    scene["_render_timelapse_world_mode"] = world_mode

    if world_mode == "RECORDED":
        background_color = _world_color(
            recorded_world.get("background_color")
            or recorded_world.get("color"),
        )
        background_strength = _world_strength(
            recorded_world.get("background_strength", 0.3),
        )
    else:
        background_color = _world_color(settings.get("world_color"))
        background_strength = _world_strength(settings.get("world_strength", 0.3))
    world.color = background_color[:3]

    # Eevee settings
    if engine == 'BLENDER_EEVEE':
        try:
            scene.eevee.use_shadows = True
            scene.eevee.use_gtao = True
            scene.eevee.gtao_distance = 2.0
            scene.eevee.gtao_factor = 0.5
            scene.eevee.use_sss = False
            scene.eevee.use_volumetric_shadows = False
            # Enable raytracing for proper shadow rendering
            scene.eevee.use_raytracing = True
        except Exception:
            pass

    if world_mode == "RECORDED":
        apply_recorded_world_state(
            world,
            recorded_world,
            assets=assets,
            recording_dir=recording_dir,
            owner_token=owner_token,
            image_cache={},
        )
    else:
        world.use_nodes = True
        world_tree = world.node_tree
        if world_tree is not None:
            world_tree.nodes.clear()
            output = world_tree.nodes.new("ShaderNodeOutputWorld")
            background = world_tree.nodes.new("ShaderNodeBackground")
            background.inputs["Color"].default_value = background_color
            background.inputs["Strength"].default_value = background_strength
            world_tree.links.new(
                background.outputs["Background"],
                output.inputs["Surface"],
            )

        if world_mode == "ENVIRONMENT" and world_tree is not None:
            image_path = os.fspath(settings.get("world_environment_path", "") or "")
            try:
                if not os.path.isfile(image_path):
                    raise FileNotFoundError(image_path or "no file selected")
                image = _mark_owned(
                    bpy.data.images.load(image_path, check_existing=False),
                    owner_token,
                )
                environment = world_tree.nodes.new("ShaderNodeTexEnvironment")
                environment.image = image
                world_tree.links.new(
                    environment.outputs["Color"],
                    background.inputs["Color"],
                )
            except (OSError, RuntimeError, TypeError, ValueError) as exc:
                _logger.warning("Could not load environment map '%s': %s", image_path, exc)

    # Output settings
    out_path = settings.get("output_path", "")
    if out_path:
        scene.render.filepath = out_path

    # Blender 5.1 uses media_type='VIDEO' for video output.
    frame_count = (scene.frame_end - scene.frame_start + 1)
    if frame_count > 1:
        scene.render.image_settings.media_type = 'VIDEO'
        scene.render.ffmpeg.format = 'MPEG4'
        scene.render.ffmpeg.codec = 'H264'


# Object construction
def _first_object_states(timeline: list[dict]) -> dict[str, dict]:
    """Collect first appearances in deterministic timeline/insertion order."""
    first: dict[str, dict] = {}
    for state in timeline:
        for key, obj_state in (state.get("objects") or {}).items():
            if key.endswith("_removed") or not isinstance(obj_state, dict):
                continue
            first.setdefault(key, obj_state)
    return first


def _resolve_timeline_key(
    value: Any,
    name_map: dict[str, bpy.types.Object],
    display_aliases: dict[str, str],
) -> Optional[str]:
    if not isinstance(value, str):
        return None
    if value in name_map:
        return value
    alias = display_aliases.get(value)
    return alias if alias in name_map else None


def _build_objects(
    scene: bpy.types.Scene,
    initial_state: dict,
    timeline: list[dict],
    *,
    materials: Optional[dict] = None,
    assets: Optional[dict] = None,
    recording_dir: str = "",
    owner_token: Optional[str] = None,
) -> dict:
    """Build the union of timeline objects, keyed by stable recording IDs."""
    token = owner_token or scene.get(_OWNER_PROP) or uuid.uuid4().hex
    _mark_owned(scene, token)
    materials = materials or {}
    assets = assets or {}
    first_states = _first_object_states(timeline)
    initial_objects = initial_state.get("objects") or {}
    initial_keys = {
        key for key, value in initial_objects.items()
        if not key.endswith("_removed") and isinstance(value, dict)
    }

    name_map: dict[str, bpy.types.Object] = {}
    display_aliases: dict[str, str] = {}
    material_cache: dict[str, bpy.types.Material] = {}
    image_cache: dict[str, bpy.types.Image] = {}

    for timeline_key, obj_state in first_states.items():
        display_name = str(obj_state.get("name") or timeline_key)
        display_aliases.setdefault(display_name, timeline_key)
        obj = _create_object(
            scene,
            timeline_key,
            obj_state,
            display_name=display_name,
            material_library=materials,
            assets=assets,
            recording_dir=recording_dir,
            material_cache=material_cache,
            image_cache=image_cache,
            owner_token=token,
        )
        if obj is None:
            continue
        name_map[timeline_key] = obj
        if timeline_key not in initial_keys:
            obj.hide_render = True
            obj.hide_viewport = True

    # Parent and object-pointer modifier relationships require every stable key
    # to exist first. Legacy parent values were display names, so aliases remain.
    for timeline_key, obj_state in first_states.items():
        obj = name_map.get(timeline_key)
        if obj is None:
            continue
        parent_key = _resolve_timeline_key(
            obj_state.get("parent"), name_map, display_aliases)
        if parent_key is not None and parent_key != timeline_key:
            obj.parent = name_map[parent_key]
        parent_inverse = obj_state.get("matrix_parent_inverse")
        if isinstance(parent_inverse, (list, tuple)) and len(parent_inverse) == 4:
            try:
                obj.matrix_parent_inverse = Matrix(parent_inverse)
            except (TypeError, ValueError):
                pass

        if not obj_state.get("mesh_is_evaluated", False):
            modifiers = obj_state.get("modifiers") or []
            if modifiers:
                _apply_modifiers(obj, modifiers, name_map, display_aliases)

    if not name_map:
        _logger.warning("No reconstructable objects in timeline")
    return name_map


def _slot_reference(slot: Any) -> tuple[Optional[str], Optional[str], Optional[dict]]:
    """Return (content id, legacy display name, inline entry)."""
    if isinstance(slot, str):
        return slot, slot, None
    if not isinstance(slot, dict):
        return None, None, None

    nested = slot.get("material")
    if isinstance(nested, dict):
        return _slot_reference(nested)
    if isinstance(nested, str):
        return nested, slot.get("name"), None

    identity = next((
        slot.get(key) for key in (
            "id", "ref", "hash", "digest", "snapshot_id", "snapshot")
        if isinstance(slot.get(key), str)
    ), None)
    display_name = slot.get("name") or slot.get("datablock")
    inline = slot if (
        isinstance(slot.get("snapshot"), dict)
        or "library" in slot
        or ("datablock" in slot and identity is None)
    ) else None
    return identity, display_name, inline


def _legacy_material_copy(
    name: str,
    cache: dict[str, bpy.types.Material],
    token: str,
) -> bpy.types.Material:
    cache_key = f"legacy:{name}"
    if cache_key in cache:
        return cache[cache_key]
    source = bpy.data.materials.get(name)
    if source is not None and not _is_owned(source):
        material = source.copy()
        material.name = f"__rtl_{token[:8]}_{name}"
    else:
        material = bpy.data.materials.new(f"__rtl_{token[:8]}_{name}")
        material.use_nodes = True
    _mark_owned(material, token)
    cache[cache_key] = material
    return material


def _material_for_slot(
    slot: Any,
    index: int,
    material_library: dict,
    assets: dict,
    recording_dir: str,
    material_cache: dict[str, bpy.types.Material],
    image_cache: dict[str, bpy.types.Image],
    token: str,
) -> Optional[bpy.types.Material]:
    identity, legacy_name, inline = _slot_reference(slot)
    entry = material_library.get(identity) if identity else None
    if entry is None and inline is not None:
        entry = inline
        identity = identity or f"inline_{index}_{token[:8]}"
    if isinstance(entry, dict) and identity:
        return build_material(
            identity,
            entry,
            assets=assets,
            recording_dir=recording_dir,
            material_cache=material_cache,
            image_cache=image_cache,
            own=lambda datablock: _mark_owned(datablock, token),
        )
    if legacy_name:
        return _legacy_material_copy(legacy_name, material_cache, token)
    return None


def _mesh_material_indices(mesh_data: dict) -> Optional[list]:
    for key in ("material_indices", "face_material_indices", "polygon_material_indices"):
        value = mesh_data.get(key)
        if isinstance(value, list):
            return value
    return None


def _restore_face_material_indices(mesh: bpy.types.Mesh, mesh_data: dict) -> None:
    indices = _mesh_material_indices(mesh_data)
    if indices is None:
        return
    slot_count = len(mesh.materials)
    for polygon, value in zip(mesh.polygons, indices):
        try:
            index = max(0, int(value))
        except (TypeError, ValueError):
            index = 0
        polygon.material_index = min(index, slot_count - 1) if slot_count else 0


def _assign_attribute_value(item: Any, property_name: str, value: Any) -> None:
    try:
        setattr(item, property_name, value)
    except (AttributeError, TypeError, ValueError):
        if isinstance(value, list):
            try:
                setattr(item, property_name, tuple(value))
            except (AttributeError, TypeError, ValueError):
                pass


def _restore_mesh_layers(mesh: bpy.types.Mesh, mesh_data: dict) -> None:
    """Restore shading-relevant loop data captured with evaluated geometry."""
    for polygon, smooth in zip(mesh.polygons, mesh_data.get("face_smooth", [])):
        polygon.use_smooth = bool(smooth)

    for name, values in (mesh_data.get("uv_data") or {}).items():
        try:
            layer = mesh.uv_layers.new(name=name)
        except (RuntimeError, TypeError, ValueError):
            continue
        for loop, value in zip(layer.data, values):
            _assign_attribute_value(loop, "uv", value)

    for name, encoded in (mesh_data.get("color_data") or {}).items():
        try:
            attribute = mesh.color_attributes.new(
                name=name,
                type=encoded.get("data_type", "FLOAT_COLOR"),
                domain=encoded.get("domain", "CORNER"),
            )
        except (RuntimeError, TypeError, ValueError):
            continue
        for item, value in zip(attribute.data, encoded.get("values", [])):
            _assign_attribute_value(item, "color", value)

    for encoded in mesh_data.get("attributes", []):
        if not isinstance(encoded, dict):
            continue
        try:
            attribute = mesh.attributes.new(
                name=encoded["name"],
                type=encoded["data_type"],
                domain=encoded["domain"],
            )
        except (KeyError, RuntimeError, TypeError, ValueError):
            continue
        property_name = encoded.get("property", "value")
        for item, value in zip(attribute.data, encoded.get("values", [])):
            _assign_attribute_value(item, property_name, value)


_LIGHT_FIELDS = (
    "color", "energy", "use_shadow", "use_temperature", "temperature",
    "specular_factor", "diffuse_factor", "transmission_factor", "volume_factor",
    "use_custom_distance", "cutoff_distance", "exposure", "normalize",
    "shadow_soft_size", "use_soft_falloff", "angle", "spot_size",
    "spot_blend", "use_square", "show_cone", "shape", "size", "size_y",
    "spread", "shadow_buffer_clip_start", "shadow_filter_radius",
    "shadow_maximum_resolution", "use_shadow_jitter", "shadow_jitter_overblur",
    "use_absolute_resolution", "shadow_cascade_max_distance",
    "shadow_cascade_count", "shadow_cascade_exponent", "shadow_cascade_fade",
)

_LIGHT_PROBE_FIELDS = (
    "clip_start", "clip_end", "show_clip", "show_influence",
    "influence_distance", "visibility_buffer_bias", "visibility_bleed_bias",
    "visibility_blur", "invert_visibility_collection", "show_data",
    "use_data_display", "data_display_size", "influence_type", "falloff",
    "use_custom_parallax", "show_parallax", "parallax_type",
    "parallax_distance", "bake_samples", "capture_distance",
    "capture_emission", "capture_indirect", "capture_world", "clamp_direct",
    "clamp_indirect", "dilation_radius", "dilation_threshold", "escape_bias",
    "facing_bias", "intensity", "normal_bias", "resolution_x", "resolution_y",
    "resolution_z", "surface_bias", "surfel_density", "validity_threshold",
    "view_bias",
)


def apply_light_state(data: Any, values: dict) -> None:
    """Apply common and subtype-specific Blender Light settings."""
    light_type = values.get("light_type")
    if light_type is not None:
        try:
            data.type = light_type
        except (AttributeError, TypeError, ValueError):
            pass
    for attribute in _LIGHT_FIELDS:
        if attribute not in values or not hasattr(data, attribute):
            continue
        try:
            setattr(data, attribute, values[attribute])
        except (AttributeError, TypeError, ValueError):
            pass


def apply_light_probe_state(data: Any, values: dict) -> None:
    """Apply settings shared by Blender 5.1 light-probe subtypes."""
    for attribute in _LIGHT_PROBE_FIELDS:
        if attribute not in values or not hasattr(data, attribute):
            continue
        try:
            setattr(data, attribute, values[attribute])
        except (AttributeError, TypeError, ValueError):
            pass


def _create_object(
    scene: bpy.types.Scene,
    timeline_key: str,
    obj_state: dict,
    *,
    display_name: Optional[str] = None,
    material_library: Optional[dict] = None,
    assets: Optional[dict] = None,
    recording_dir: str = "",
    material_cache: Optional[dict[str, bpy.types.Material]] = None,
    image_cache: Optional[dict[str, bpy.types.Image]] = None,
    owner_token: Optional[str] = None,
) -> Optional[bpy.types.Object]:
    """Create one owned object. Relationships are applied in a second pass."""
    token = owner_token or scene.get(_OWNER_PROP) or uuid.uuid4().hex
    name = display_name or str(obj_state.get("name") or timeline_key)
    data_type = obj_state.get("data_type", "EMPTY")
    mesh_data = obj_state.get("mesh")
    data: Any = None

    # A baked snapshot is authoritative even when the source was CURVE or had
    # Geometry Nodes. An empty snapshot still needs an empty Mesh datablock.
    if isinstance(mesh_data, dict):
        data = _mark_owned(
            bpy.data.meshes.new(f"__rtl_{token[:8]}_{name}_mesh"), token)
        data.from_pydata(
            mesh_data.get("vertices") or [],
            mesh_data.get("edges") or [],
            mesh_data.get("faces") or [],
        )
        data.update()
        data.validate()
        _restore_mesh_layers(data, mesh_data)
    elif data_type == "CAMERA":
        # The rendered view comes from recorded viewport samples. A scene
        # camera is retained only as an empty transform carrier for parenting.
        data = None
    elif data_type == "LIGHT":
        light_info = obj_state.get("light") or {}
        data = _mark_owned(
            bpy.data.lights.new(
                f"__rtl_{token[:8]}_{name}_light",
                type=light_info.get("light_type", "POINT"),
            ),
            token,
        )
        apply_light_state(data, light_info)
    elif data_type == "LIGHT_PROBE":
        probe_info = obj_state.get("light_probe") or {}
        probe_type = probe_info.get("probe_type", "SPHERE")
        try:
            data = _mark_owned(
                bpy.data.lightprobes.new(
                    f"__rtl_{token[:8]}_{name}_probe", type=probe_type),
                token,
            )
        except (TypeError, ValueError):
            data = _mark_owned(
                bpy.data.lightprobes.new(
                    f"__rtl_{token[:8]}_{name}_probe", type="SPHERE"),
                token,
            )
        apply_light_probe_state(data, probe_info)

    obj = _mark_owned(bpy.data.objects.new(name, data), token)
    obj[_OWNER_BASE_PROP] = timeline_key
    if data is None:
        obj.empty_display_size = 0.1
    scene.collection.objects.link(obj)
    _set_obj_transforms(obj, obj_state)
    _set_obj_visibility(obj, obj_state)

    if data is not None and hasattr(data, "materials"):
        material_library = material_library or {}
        assets = assets or {}
        material_cache = material_cache if material_cache is not None else {}
        image_cache = image_cache if image_cache is not None else {}
        slots = obj_state.get("material_slots")
        if slots is None:
            slots = []
        for index, slot in enumerate(slots):
            material = _material_for_slot(
                slot,
                index,
                material_library,
                assets,
                recording_dir,
                material_cache,
                image_cache,
                token,
            )
            link = slot.get("link", "DATA") if isinstance(slot, dict) else "DATA"
            data.materials.append(None if link == "OBJECT" else material)
            if link == "OBJECT" and index < len(obj.material_slots):
                obj.material_slots[index].link = "OBJECT"
                obj.material_slots[index].material = material
        if isinstance(mesh_data, dict):
            _restore_face_material_indices(data, mesh_data)
    return obj


_EULER_ROTATION_MODES = {'XYZ', 'XZY', 'YXZ', 'YZX', 'ZXY', 'ZYX'}


def _state_rotation_quaternion(state: dict) -> Optional[Quaternion]:
    """Return a canonical local rotation, including legacy Euler recordings."""
    values = state.get("rotation_quaternion")
    if isinstance(values, (list, tuple)) and len(values) == 4:
        try:
            quaternion = Quaternion(values)
            if quaternion.magnitude > 0.0:
                quaternion.normalize()
                return quaternion
        except (TypeError, ValueError):
            pass

    rotation = state.get("rotation")
    if not isinstance(rotation, (list, tuple)) or len(rotation) != 3:
        return None
    mode = state.get("rotation_mode", "XYZ")
    if mode not in _EULER_ROTATION_MODES:
        # Earlier development files stored only the derived Euler value.
        # for quaternion/axis-angle objects. XYZ is the only recoverable basis.
        mode = "XYZ"
    try:
        quaternion = Euler(rotation, mode).to_quaternion()
        quaternion.normalize()
        return quaternion
    except (TypeError, ValueError):
        return None


def _set_obj_transforms(obj: bpy.types.Object, state: dict):
    loc = state.get("location")
    if loc:
        obj.location = loc
    quaternion = _state_rotation_quaternion(state)
    if quaternion is not None:
        obj.rotation_mode = 'QUATERNION'
        obj.rotation_quaternion = quaternion
    scl = state.get("scale")
    if scl:
        obj.scale = scl


def _set_obj_visibility(obj: bpy.types.Object, state: dict):
    vv = state.get("visible_viewport")
    if vv is not None:
        obj.hide_viewport = not vv
    vr = state.get("visible_render")
    if vr is not None:
        obj.hide_render = not vr
    vs = state.get("visible_select")
    if vs is not None:
        obj.hide_select = not vs


def _apply_modifiers(
    obj: bpy.types.Object,
    mods: list[dict],
    name_map: Optional[dict[str, bpy.types.Object]] = None,
    display_aliases: Optional[dict[str, str]] = None,
):
    name_map = name_map or {}
    display_aliases = display_aliases or {}
    for md in mods:
        mname = md.get("name", "rtl_mod")
        mtype = md.get("type", "")
        if mtype not in {
            'SUBSURF', 'MIRROR', 'ARRAY', 'BEVEL', 'SOLIDIFY',
            'SCREW', 'WELD', 'DECIMATE',
        }:
            continue
        mod = obj.modifiers.new(name=mname, type=mtype)
        mod.show_viewport = md.get("show_viewport", True)
        mod.show_render = md.get("show_render", True)

        if mtype == 'SUBSURF':
            mod.levels = md.get("levels", 1)
            mod.render_levels = md.get("render_levels", 2)
        elif mtype == 'MIRROR':
            mod.use_axis = md.get("use_axis", [True, True, True])
            mo = md.get("mirror_object")
            if mo:
                mirror_key = _resolve_timeline_key(mo, name_map, display_aliases)
                mirror_ob = name_map.get(mirror_key) if mirror_key else None
                if mirror_ob:
                    mod.mirror_object = mirror_ob
        elif mtype == 'ARRAY':
            mod.count = md.get("count", 2)
            off = md.get("relative_offset")
            if off:
                mod.relative_offset_displace = off
        elif mtype == 'BEVEL':
            mod.width = md.get("width", 0.01)
            mod.segments = md.get("segments", 1)
        elif mtype == 'SOLIDIFY':
            mod.thickness = md.get("thickness", 0.01)
            mod.offset = md.get("offset", -1.0)
        elif mtype == 'SCREW':
            mod.steps = md.get("steps", 16)
            mod.render_steps = md.get("render_steps", 16)
        elif mtype == 'WELD':
            mod.merge_threshold = md.get("merge_threshold", 0.001)
        elif mtype == 'DECIMATE':
            mod.ratio = md.get("ratio", 0.5)


# Camera rig
def _build_camera_rig(
    scene: bpy.types.Scene,
    frames: list[dict],
    owner_token: Optional[str] = None,
) -> bpy.types.Object:
    """Build roll-preserving cameras with marker-based projection switching.

    ``Camera.type`` is an enum and cannot be animated.  Blender's native
    camera-switch timeline markers provide exact ORTHO/PERSP transitions while
    scrubbing and rendering, so one owned camera is built for each projection
    used by the recording.  Each receives the same transform animation.
    """
    token = owner_token or scene.get(_OWNER_PROP) or uuid.uuid4().hex

    def projection(frame: dict) -> str:
        return 'ORTHO' if frame.get("persp") == "ORTHO" else 'PERSP'

    projections = []
    for frame in frames:
        value = projection(frame)
        if value not in projections:
            projections.append(value)
    if not projections:
        projections = ['PERSP']

    # Keep the recorded view centre available in the scene for inspection,
    # without a Track-To constraint that would discard viewport camera roll.
    target = _mark_owned(bpy.data.objects.new("rtl_target", None), token)
    scene.collection.objects.link(target)

    cameras: dict[str, bpy.types.Object] = {}
    for value in projections:
        suffix = value.lower()
        cam_data = _mark_owned(
            bpy.data.cameras.new(f"rtl_cam_{suffix}_data"), token)
        cam_data.type = value
        cam = _mark_owned(
            bpy.data.objects.new(f"rtl_camera_{suffix}", cam_data), token)
        cam.rotation_mode = 'QUATERNION'
        scene.collection.objects.link(cam)
        cameras[value] = cam

    previous_quat: Optional[Quaternion] = None
    for frm in frames:
        frame_n = frm["frame"]
        loc = frm.get("loc", [0, 0, 0])
        rot = frm.get("rot", [1, 0, 0, 0])
        dist = frm.get("dist", 10.0)
        lens = max(1.0, float(frm.get("lens", 50.0)))

        quat = Quaternion(rot)  # (w, x, y, z)
        quat.normalize()
        # Quaternions q and -q represent the same rotation.  Choose a
        # continuous sign so interpolation never takes an unnecessary turn.
        if previous_quat is not None and quat.dot(previous_quat) < 0.0:
            quat = Quaternion(tuple(-component for component in quat))
        previous_quat = quat.copy()

        # RegionView3D.view_rotation rotates view axes into world space.
        # Applying it directly to the camera retains the recorded roll. Its
        # local -Z remains the viewing direction and +Y remains camera-up.
        offset = quat @ Vector((0.0, 0.0, dist))
        cam_pos = Vector(loc) + offset
        for value, cam in cameras.items():
            cam.location = cam_pos
            cam.rotation_quaternion = quat
            cam.keyframe_insert("location", frame=frame_n)
            cam.keyframe_insert("rotation_quaternion", frame=frame_n)
            cam.data.lens = lens
            cam.data.keyframe_insert("lens", frame=frame_n)
            if value == 'ORTHO':
                # The recording currently contains view_distance, not the
                # viewport's orthographic extents/projection matrix. Twice the
                # distance is the closest context-free approximation. Retain
                # small zoom values instead of imposing an arbitrary 1m floor.
                cam.data.ortho_scale = max(1e-6, abs(dist) * 2.0)
                cam.data.keyframe_insert("ortho_scale", frame=frame_n)

        target.location = loc
        target.keyframe_insert("location", frame=frame_n)

    initial_projection = projection(frames[0]) if frames else projections[0]
    active_camera = cameras[initial_projection]
    scene.camera = active_camera

    projection_frames: list[dict[str, Any]] = []
    previous_projection: Optional[str] = None
    for frm in frames:
        value = projection(frm)
        if value == previous_projection:
            continue
        frame_n = int(frm["frame"])
        marker = scene.timeline_markers.new(
            f"rtl_projection_{value.lower()}_{frame_n}", frame=frame_n)
        marker.camera = cameras[value]
        projection_frames.append({"frame": frame_n, "persp": value})
        previous_projection = value

    scene["_render_timelapse_projection_frames"] = json.dumps(
        projection_frames, separators=(",", ":"))

    _mark_owned_animation(target, token)
    for cam in cameras.values():
        _mark_owned_animation(cam, token)
        _mark_owned_animation(cam.data, token)
    _logger.debug(
        "Camera rig: %d keyframes, %d projection camera(s)",
        len(frames),
        len(cameras),
    )
    return active_camera


def _build_fallback_camera(scene, obj_name_map, owner_token):
    """Create a deterministic fitted camera when viewport samples are absent."""
    points = []
    for obj in obj_name_map.values():
        # Fit the reconstructed model, not non-rendering transform carriers.
        # Recorded scene cameras are EMPTY objects because viewport samples own
        # the timelapse view, but the empty must remain available for parenting.
        # Lights, probes, and ordinary hierarchy empties likewise have no model
        # bounds of their own. A mesh child still contributes its world-space
        # bounds, including every inherited parent transform.
        if obj.type != 'MESH':
            continue
        try:
            points.extend(obj.matrix_world @ Vector(corner) for corner in obj.bound_box)
        except (AttributeError, ReferenceError, TypeError):
            try:
                points.append(obj.matrix_world.translation.copy())
            except (AttributeError, ReferenceError):
                continue
    if points:
        minimum = Vector((
            min(point.x for point in points),
            min(point.y for point in points),
            min(point.z for point in points),
        ))
        maximum = Vector((
            max(point.x for point in points),
            max(point.y for point in points),
            max(point.z for point in points),
        ))
        centre = (minimum + maximum) * 0.5
        radius = max(0.5, (maximum - minimum).length * 0.5)
    else:
        centre = Vector((0.0, 0.0, 0.0))
        radius = 2.0

    data = _mark_owned(
        bpy.data.cameras.new(f"rtl_cam_fallback_{owner_token[:8]}"),
        owner_token,
    )
    camera = _mark_owned(
        bpy.data.objects.new("rtl_camera_fallback", data), owner_token)
    scene.collection.objects.link(camera)
    camera.location = centre + Vector((radius * 1.8, -radius * 1.8, radius * 1.4))
    camera.rotation_euler = (
        centre - camera.location).to_track_quat('-Z', 'Y').to_euler()
    data.lens = 50.0
    _logger.warning(
        "Recording has no viewport samples. Using a fitted fallback camera")
    return camera


# Primitives (GN vertex visualization + Wireframe edge vis)
def _add_primitives(
    scene: bpy.types.Scene,
    show_vertices: bool,
    show_edges: bool,
    show_faces: bool,
    dynamic_primitives: bool,
    vertex_primitive: str,
    icosphere_subdivisions: int,
    vertex_size: float,
    vertex_color: tuple,
    vertex_emission: float,
    edge_color: tuple,
    edge_emission: float,
    edge_thickness: float,
    face_color: tuple,
    face_emission: float,
    owner_token: Optional[str] = None,
):
    """Add primitive visualization geometry nodes to every mesh object in the scene."""
    mesh_objects = [obj for obj in scene.objects if obj.type == 'MESH']
    if not mesh_objects:
        return
    token = owner_token or scene.get(_OWNER_PROP) or uuid.uuid4().hex
    gn_group, vert_mat, edge_mat, face_mat = _create_primitives_gn_group(
        f"__rtl_{token[:8]}_primitives",
        show_vertices,
        show_edges,
        show_faces,
        dynamic_primitives,
        vertex_primitive,
        icosphere_subdivisions,
        vertex_size,
        vertex_color,
        vertex_emission,
        edge_color,
        edge_emission,
        edge_thickness,
        face_color,
        face_emission,
        token,
    )

    for obj in mesh_objects:
        # Add unified GN modifier
        gn = obj.modifiers.new(name="rtl_primitives", type='NODES')
        gn.node_group = gn_group

        # Recorded slots and polygon indices stay untouched. Only meshes with
        # no actual recorded material receive the configured face fallback.
        if show_faces and face_mat is not None and not any(
                slot.material for slot in obj.material_slots):
            fallback_index = len(obj.data.materials)
            obj.data.materials.append(face_mat)
            for polygon in obj.data.polygons:
                polygon.material_index = fallback_index


def _create_primitives_gn_group(
    name: str,
    show_vertices: bool,
    show_edges: bool,
    show_faces: bool,
    dynamic_primitives: bool,
    vertex_primitive: str,
    icosphere_subdivisions: int,
    vertex_size: float,
    vertex_color: tuple,
    vertex_emission: float,
    edge_color: tuple,
    edge_emission: float,
    edge_thickness: float,
    face_color: tuple,
    face_emission: float,
    owner_token: Optional[str] = None,
):
    token = owner_token or uuid.uuid4().hex
    group = _mark_owned(bpy.data.node_groups.new(name, 'GeometryNodeTree'), token)
    
    group.interface.new_socket("Geometry", in_out='INPUT', socket_type='NodeSocketGeometry')
    group.interface.new_socket("Geometry", in_out='OUTPUT', socket_type='NodeSocketGeometry')
    
    inp = group.nodes.new('NodeGroupInput')
    inp.location = (-800, 0)
    out = group.nodes.new('NodeGroupOutput')
    out.location = (800, 0)
    
    join = group.nodes.new('GeometryNodeJoinGeometry')
    join.location = (600, 0)
    group.links.new(join.outputs['Geometry'], out.inputs['Geometry'])

    vert_mat = (
        _create_emission_material("vertex", vertex_color, vertex_emission, token)
        if show_vertices else None
    )
    edge_mat = (
        _create_emission_material("edge", edge_color, edge_emission, token)
        if show_edges else None
    )
    face_mat = (
        _create_emission_material("face", face_color, face_emission, token)
        if show_faces else None
    )
    if face_mat is not None:
        face_mat[_FACE_FALLBACK_PROP] = True

    # 1. Faces Branch
    if show_faces:
        # Preserve the mesh's recorded material slots and polygon indices.
        group.links.new(inp.outputs['Geometry'], join.inputs['Geometry'])
        
    # 2. Edges Branch
    if show_edges:
        m2c = group.nodes.new('GeometryNodeMeshToCurve')
        m2c.location = (-400, 200)
        
        if dynamic_primitives:
            en = group.nodes.new('GeometryNodeInputMeshEdgeNeighbors')
            en.location = (-800, 300)
            comp = group.nodes.new('FunctionNodeCompare')
            comp.data_type = 'INT'
            comp.operation = 'EQUAL'
            comp.inputs['B'].default_value = 0
            comp.location = (-600, 300)
            group.links.new(en.outputs['Face Count'], comp.inputs['A'])
            group.links.new(comp.outputs['Result'], m2c.inputs['Selection'])
            
        c2m = group.nodes.new('GeometryNodeCurveToMesh')
        c2m.location = (-200, 200)
        circle = group.nodes.new('GeometryNodeCurvePrimitiveCircle')
        circle.location = (-400, 100)
        circle.inputs['Radius'].default_value = edge_thickness / 2.0
        
        set_mat_e = group.nodes.new('GeometryNodeSetMaterial')
        set_mat_e.location = (0, 200)
        set_mat_e.inputs['Material'].default_value = edge_mat
        
        group.links.new(inp.outputs['Geometry'], m2c.inputs['Mesh'])
        group.links.new(m2c.outputs['Curve'], c2m.inputs['Curve'])
        group.links.new(circle.outputs['Curve'], c2m.inputs['Profile Curve'])
        group.links.new(c2m.outputs['Mesh'], set_mat_e.inputs['Geometry'])
        group.links.new(set_mat_e.outputs['Geometry'], join.inputs['Geometry'])

    # 3. Vertices Branch
    if show_vertices:
        m2p = group.nodes.new('GeometryNodeMeshToPoints')
        m2p.location = (-400, -200)
        
        if dynamic_primitives:
            vn = group.nodes.new('GeometryNodeInputMeshVertexNeighbors')
            vn.location = (-800, -300)
            comp_v = group.nodes.new('FunctionNodeCompare')
            comp_v.data_type = 'INT'
            comp_v.operation = 'EQUAL'
            comp_v.inputs['B'].default_value = 0
            comp_v.location = (-600, -300)
            group.links.new(vn.outputs['Face Count'], comp_v.inputs['A'])
            group.links.new(comp_v.outputs['Result'], m2p.inputs['Selection'])

        set_mat_v = group.nodes.new('GeometryNodeSetMaterial')
        set_mat_v.location = (400, -200)
        set_mat_v.inputs['Material'].default_value = vert_mat

        group.links.new(inp.outputs['Geometry'], m2p.inputs['Mesh'])

        if vertex_primitive == 'POINT':
            m2p.inputs['Radius'].default_value = vertex_size
            group.links.new(m2p.outputs['Points'], set_mat_v.inputs['Geometry'])
        else:
            iop = group.nodes.new('GeometryNodeInstanceOnPoints')
            iop.location = (-100, -200)
            ri = group.nodes.new('GeometryNodeRealizeInstances')
            ri.location = (100, -200)
            
            if vertex_primitive == 'ICOSPHERE':
                prim = group.nodes.new('GeometryNodeMeshIcoSphere')
                prim.inputs['Radius'].default_value = vertex_size
                prim.inputs['Subdivisions'].default_value = icosphere_subdivisions
                prim.location = (-300, -400)
            else:
                prim = group.nodes.new('GeometryNodeMeshCube')
                diameter = vertex_size * 2
                prim.inputs['Size'].default_value = (
                    diameter, diameter, diameter,
                )
                prim.location = (-300, -400)
            
            group.links.new(m2p.outputs['Points'], iop.inputs['Points'])
            group.links.new(prim.outputs['Mesh'], iop.inputs['Instance'])
            group.links.new(iop.outputs['Instances'], ri.inputs['Geometry'])
            group.links.new(ri.outputs['Geometry'], set_mat_v.inputs['Geometry'])
            
        group.links.new(set_mat_v.outputs['Geometry'], join.inputs['Geometry'])

    return group, vert_mat, edge_mat, face_mat


def _create_emission_material(name, color, strength, owner_token):
    mat = _mark_owned(
        bpy.data.materials.new(f"__rtl_{owner_token[:8]}_{name}_mat"),
        owner_token,
    )
    mat.use_nodes = True
    nt = mat.node_tree
    nt.nodes.clear()
    
    bsdf = nt.nodes.new('ShaderNodeBsdfPrincipled')
    bsdf.inputs['Base Color'].default_value = color
    # In Blender 4.0+, Emission Color and Emission Strength are separate
    if 'Emission Color' in bsdf.inputs:
        bsdf.inputs['Emission Color'].default_value = color
    else:
        bsdf.inputs['Emission'].default_value = color
        
    if 'Emission Strength' in bsdf.inputs:
        bsdf.inputs['Emission Strength'].default_value = strength

    out_mat = nt.nodes.new('ShaderNodeOutputMaterial')
    nt.links.new(bsdf.outputs['BSDF'], out_mat.inputs['Surface'])
    return mat



# Object transform keyframes
def _keyframe_object_transforms(scene: bpy.types.Scene, timeline: list[dict],
                                obj_name_map: dict,
                                owner_token: Optional[str] = None):
    """Keyframe object transforms per state node.

    This handles location, rotation, and scale. The frame handler owns visual
    state such as visibility and mesh transitions.

    Args:
        scene: the render scene.
        timeline: expanded timeline states.
        obj_name_map: {timeline_name: bpy.types.Object} from _build_objects.
    """
    token = owner_token or scene.get(_OWNER_PROP) or uuid.uuid4().hex

    # Track previous values per object
    prev: dict[str, dict] = {}
    emitted_rotations: dict[str, Quaternion] = {}
    
    # Track how many objects we actually keyframed for logging
    keyframed_objs = set()

    # Objects added later have no prior transform state.
    initial_objects = timeline[0].get("objects", {}) if timeline else {}
    initial_names = {k for k in initial_objects if not k.endswith("_removed")}

    for name in obj_name_map:
        if name not in initial_names:
            prev[name] = {"visible_render": False, "visible_viewport": False}

    for state in timeline:
        start_frame, frame = _state_frame(state["id"], timeline)
        objects = state.get("objects", {})

        for obj_name, obj_state in objects.items():
            if obj_name.endswith("_removed"):
                base_name = obj_name[:-8]
                if base_name in prev:
                    prev[base_name]["visible_viewport"] = False
                    prev[base_name]["visible_render"] = False
                continue
                
            if not isinstance(obj_state, dict):
                continue

            obj = obj_name_map.get(obj_name)
            if obj is None:
                continue

            prev_state = prev.get(obj_name, {})

            # Transform (state keys → object attribute names)
            for attr_key, obj_attr in [("location", "location"),
                                       ("scale", "scale")]:
                val = obj_state.get(attr_key)
                if val is not None and val != prev_state.get(attr_key):
                    # Hold the old transform through the camera-only block.
                    if start_frame > 0 and start_frame < frame:
                        prev_val = prev_state.get(attr_key)
                        if prev_val is not None:
                            setattr(obj, obj_attr, prev_val)
                            obj.keyframe_insert(obj_attr, frame=start_frame)
                            
                    # Insert new value at frame (it will interpolate from start_frame to frame)
                    setattr(obj, obj_attr, val)
                    obj.keyframe_insert(obj_attr, frame=frame)
                    keyframed_objs.add(obj_name)

            # Keyframe a canonical quaternion so every Euler order, quaternion,
            # axis-angle mode, and mid-recording mode change keeps its actual
            # orientation. Quaternion signs are aligned for the short arc.
            rotation = _state_rotation_quaternion(obj_state)
            previous_rotation = emitted_rotations.get(obj_name)
            if previous_rotation is None:
                previous_rotation = _state_rotation_quaternion(prev_state)
            if rotation is not None:
                if previous_rotation is not None and rotation.dot(previous_rotation) < 0:
                    rotation.negate()
                rotation_key = tuple(round(value, 7) for value in rotation)
                previous_key = (
                    tuple(round(value, 7) for value in previous_rotation)
                    if previous_rotation is not None else None
                )
                if rotation_key != previous_key:
                    obj.rotation_mode = 'QUATERNION'
                    if start_frame > 0 and start_frame < frame and previous_rotation is not None:
                        obj.rotation_quaternion = previous_rotation
                        obj.keyframe_insert("rotation_quaternion", frame=start_frame)
                    obj.rotation_quaternion = rotation
                    obj.keyframe_insert("rotation_quaternion", frame=frame)
                    keyframed_objs.add(obj_name)
                # Keep the sign actually emitted to the F-curves. The raw next
                # state may use the opposite, equivalent quaternion hemisphere.
                emitted_rotations[obj_name] = rotation.copy()

            vis_sel = obj_state.get("visible_select")
            if vis_sel is not None and vis_sel != prev_state.get("visible_select"):
                obj.hide_select = not vis_sel

            # Merge current state into prev
            new_prev = dict(prev_state)
            new_prev.update(obj_state)
            prev[obj_name] = new_prev

    for obj in obj_name_map.values():
        _mark_owned_animation(obj, token)
    _logger.info("Keyframed transforms for %d objects", len(keyframed_objs))


def _state_frame(state_id: int, timeline: list[dict]) -> tuple[int, int]:
    """Map state ID to (start_frame, end_frame)."""
    for i, s in enumerate(timeline):
        if s["id"] == state_id:
            return s.get("start_frame", i), s.get("frame", i)
    return 0, 0


# Cleanup
def cleanup_render_scene(scene_name: str = RENDER_SCENE_NAME,
                         clean_datablocks: bool = True):
    """Delete every scene/datablock explicitly owned by this renderer.

    ``scene_name`` remains for controller compatibility. The ownership tag,
    not a globally collidable name, decides what may be deleted.
    """
    owned_scenes = [scene for scene in bpy.data.scenes if _is_owned(scene)]
    if not owned_scenes and not clean_datablocks:
        return

    # Never leave a window pointing at a scene that is about to be removed.
    safe_scene = next((scene for scene in bpy.data.scenes if not _is_owned(scene)), None)
    if safe_scene is None and owned_scenes:
        safe_scene = bpy.data.scenes.new("Scene")
    try:
        windows = list(bpy.context.window_manager.windows)
    except (AttributeError, ReferenceError):
        windows = []
    for window in windows:
        try:
            if _is_owned(window.scene) and safe_scene is not None:
                window.scene = safe_scene
        except ReferenceError:
            continue

    # Objects must be unlinked first. This also catches an owned object that a
    # failed render left outside its original temporary scene.
    for obj in list(bpy.data.objects):
        if _is_owned(obj):
            _remove_id(bpy.data.objects, obj)

    cleaned_names = []
    for scene in owned_scenes:
        cleaned_names.append(scene.name)
        _remove_id(bpy.data.scenes, scene)

    if clean_datablocks:
        # Dependency order: users first, referenced data afterwards.
        for collection_name in (
            "actions",
            "collections",
            "meshes",
            "cameras",
            "lights",
            "lightprobes",
            "curves",
            "fonts",
            "metaballs",
            "lattices",
            "armatures",
            "grease_pencils",
            "grease_pencils_v3",
            "hair_curves",
            "pointclouds",
            "speakers",
            "volumes",
            "materials",
            "worlds",
            "node_groups",
            "texts",
            "textures",
            "images",
        ):
            collection = getattr(bpy.data, collection_name, None)
            if collection is None:
                continue
            for datablock in list(collection):
                if _is_owned(datablock):
                    _remove_id(collection, datablock)

    try:
        from . import set_obj_name_map
        set_obj_name_map({})
    except ImportError:
        pass
    if cleaned_names:
        _logger.info("Cleaned up owned render scene(s): %s", cleaned_names)


def _remove_id(collection: Any, datablock: Any) -> None:
    try:
        collection.remove(datablock, do_unlink=True)
    except TypeError:
        try:
            collection.remove(datablock)
        except (ReferenceError, RuntimeError, ValueError):
            pass
    except (ReferenceError, RuntimeError, ValueError):
        pass


def _delete_scene_and_datablocks(scene: bpy.types.Scene,
                                 with_datablocks: bool = True):
    """Compatibility helper that refuses to delete unowned user scenes."""
    if not _is_owned(scene):
        _logger.warning("Refusing to delete unowned scene '%s'", scene.name)
        return
    cleanup_render_scene(
        scene.get(_OWNER_BASE_PROP, RENDER_SCENE_NAME),
        clean_datablocks=with_datablocks,
    )
