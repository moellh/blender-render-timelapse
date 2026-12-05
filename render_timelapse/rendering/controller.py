"""Render lifecycle and deterministic playback of recorded mesh states.

Everything needed by a frame handler is allocated before rendering starts.
During playback the handler only swaps mesh datablocks or writes coordinates
into a preallocated interpolation mesh.
"""
from __future__ import annotations

from typing import Any, Optional

import bpy  # type: ignore[import-not-found]
from mathutils import Euler, Matrix, Quaternion, Vector  # type: ignore[import-not-found]

from ..log import get_logger
from ..materials import build_material
from . import (
    camera_modes,
    get_state,
    loader,
    set_loaded,
    set_obj_name_map,
    set_owned_scene,
)
from .scene import (
    DEFAULT_FINAL_HOLD_SECONDS,
    active_world_background,
    apply_light_probe_state,
    apply_light_state,
    apply_recorded_world_state,
    create_render_scene,
    final_hold_frames,
    recorded_world_graph_signature,
)


_logger = get_logger()
_OWNER_PROP = "_render_timelapse_owner"

# Render lifecycle state.
_is_rendering = False
_is_busy = False
_is_cleaning = False
_handler_registered = False
_cleanup_scheduled = False
_HANDLER_FUNCS: dict[Any, str] = {}

# Exact identity of the scene created for the current render.  A scene name is
# not an ownership boundary: Blender can suffix it, and a user may already own
# the requested name.
_owned_scene: Optional[bpy.types.Scene] = None
_owned_scene_pointer = 0
_owned_scene_name = ""
_owned_scene_token = ""
_original_window: Any = None
_original_window_scene: Optional[bpy.types.Scene] = None

# Meshes are keyed by target state id.  Every valid mesh state, including an
# empty one, has an immutable baked datablock.  Same-topology transitions also
# have a preallocated scratch mesh keyed by their target state.
_baked_meshes: dict[Any, dict[str, bpy.types.Mesh]] = {}
_interpolation_meshes: dict[tuple[Any, str], bpy.types.Mesh] = {}
_interpolation_bindings: dict[tuple[Any, str], list[tuple[str, Any]]] = {}
_mesh_states: dict[Any, dict[str, dict]] = {}
_material_bindings: dict[Any, dict[str, list[tuple[str, Any]]]] = {}
_resolved_object_states: list[dict[str, dict]] = []
_mesh_carriers: dict[str, bpy.types.Object] = {}
_rebased_surface_cache: dict[tuple[Any, Any, str], bool] = {}

# Materials/images rebuilt from content-addressed recording data are shared by
# all baked meshes belonging to a render.
_material_cache: dict[str, bpy.types.Material] = {}
_image_cache: dict[str, bpy.types.Image] = {}
_recorded_worlds: dict[str, bpy.types.World] = {}

_BASE_PROP = "_render_timelapse_base"
_TRANSITION_ROLE_PROP = "_render_timelapse_transition_role"
_TRANSITION_OPACITY_PROP = "_render_timelapse_transition_opacity"
_FACE_FALLBACK_PROP = "_render_timelapse_face_fallback"
_SOURCE_ROLE = "SOURCE"
_TARGET_ROLE = "TARGET"
_workbench_dissolve_group: Any = None
_workbench_opacity_socket = ""

# Blender light types are enums, so a POINT-to-AREA change cannot be
# interpolated on one datablock.  Only those transitions get a second,
# preallocated light object whose energy is crossfaded with the primary.
_light_transition_objects: dict[str, bpy.types.Object] = {}

_INTERPOLATED_LIGHT_FIELDS = {
    "color",
    "energy",
    "temperature",
    "specular_factor",
    "diffuse_factor",
    "transmission_factor",
    "volume_factor",
    "cutoff_distance",
    "exposure",
    "shadow_soft_size",
    "angle",
    "spot_size",
    "spot_blend",
    "size",
    "size_y",
    "spread",
    "shadow_buffer_clip_start",
    "shadow_filter_radius",
    "shadow_jitter_overblur",
    "shadow_cascade_max_distance",
    "shadow_cascade_exponent",
    "shadow_cascade_fade",
}


def render_active() -> bool:
    """Return whether render setup, rendering, or deferred cleanup owns state."""
    return bool(_is_busy or _is_rendering or _cleanup_scheduled or _is_cleaning)


# ---------------------------------------------------------------------------
# Public API

def load_and_preview(
    filepath: str,
    camera_mode: str = "smooth",
    camera_kwargs: Optional[dict] = None,
    orig_scene: Any = None,
) -> Optional[dict]:
    """Load a recording and compute its timeline/camera preview data."""
    global _is_busy
    if render_active():
        _logger.warning("Render pipeline is busy")
        return None
    _is_busy = True
    try:
        data = loader.load_recording(filepath)
        if data is None:
            return None
        timeline = loader.build_active_timeline(data)
        if not timeline:
            return None
        viewport_entries = data.get("viewport", [])
        camera_data = camera_modes.compute_camera_keyframes(
            viewport_entries,
            timeline,
            camera_mode,
            **(camera_kwargs or {}),
        )
        meta = {
            "start_time": data.get("start_time"),
            "save_time": data.get("save_time"),
            "total_state_nodes": data.get("total_state_nodes"),
            "total_viewport_entries": data.get("total_viewport_entries"),
            "addon": data.get("addon"),
            "version": data.get("version"),
        }
        set_loaded(
            data,
            timeline,
            viewport_entries,
            camera_data,
            meta,
            orig_scene,
            recording_path=filepath,
        )
        return get_state()
    finally:
        _is_busy = False


def refresh_preview(
    camera_mode: str,
    camera_kwargs: Optional[dict] = None,
) -> Optional[dict]:
    """Recompute camera timing from the already loaded recording.

    UI timing controls call this instead of reading and decompressing the
    recording again. Camera generation annotates timeline states with frame
    numbers, so rebuilding the active timeline also prevents stale mutations
    from a previous mode or slider value.
    """
    global _is_busy
    if render_active():
        return None
    state = get_state()
    if state is None:
        return None

    _is_busy = True
    try:
        data = state["data"]
        timeline = loader.build_active_timeline(data)
        if not timeline:
            return None
        viewport_entries = data.get("viewport", [])
        camera_data = camera_modes.compute_camera_keyframes(
            viewport_entries,
            timeline,
            camera_mode,
            **(camera_kwargs or {}),
        )
        set_loaded(
            data,
            timeline,
            viewport_entries,
            camera_data,
            state.get("meta", {}),
            state.get("orig_scene"),
            recording_path=state.get("recording_path", ""),
            quiet=True,
        )
        return get_state()
    finally:
        _is_busy = False


def preview_frame_count(
    state: Optional[dict] = None,
    *,
    fps: Any = 24,
    final_hold_seconds: Any = DEFAULT_FINAL_HOLD_SECONDS,
) -> int:
    """Return the inclusive output-frame count for a loaded preview."""
    state = get_state() if state is None else state
    if not state or not state.get("timeline"):
        return 0

    end_frame = 0
    for index, item in enumerate(state.get("timeline", [])):
        value = item.get("frame", item.get("start_frame", index))
        try:
            end_frame = max(end_frame, int(value))
        except (TypeError, ValueError, OverflowError):
            end_frame = max(end_frame, index)
    for item in state.get("camera", []) or []:
        try:
            end_frame = max(end_frame, int(item.get("frame", 0)))
        except (TypeError, ValueError, OverflowError):
            continue
    # Timelapse output is H.264 video. Scene construction intentionally keeps
    # even a degenerate recording at frames 0-1 so Blender opens the encoder.
    return max(2, end_frame + 1) + final_hold_frames(
        fps,
        final_hold_seconds,
    )


def _invoke_animation_render(scene_name: str):
    """Invoke Blender's blocking animation renderer (a test seam)."""
    return bpy.ops.render.render(
        "EXEC_DEFAULT",
        animation=True,
        write_still=False,
        scene=scene_name,
    )


def start_render(scene: bpy.types.Scene, settings: dict) -> bool:
    """Build the temporary scene and run a blocking animation render.

    Blender's UI render job runs frame-change handlers on its worker thread.
    This add-on must swap topology/material state in that handler, and those RNA
    writes enqueue window-manager notifiers. Running synchronously keeps the
    handler and notifier queue on one thread and avoids native UI corruption.
    """
    global _is_rendering, _is_busy

    state = get_state()
    if state is None:
        _logger.error("No recording loaded")
        return False
    if render_active():
        _logger.warning("Render pipeline is busy")
        return False

    _is_busy = True
    window = getattr(bpy.context, "window", None)
    try:
        original_scene = window.scene if window is not None else scene
    except (AttributeError, ReferenceError):
        original_scene = scene
    scene_pointers = {_id_pointer(item) for item in bpy.data.scenes}

    try:
        rtl_scene = create_render_scene(
            state["timeline"],
            state["camera"],
            settings,
        )
        if rtl_scene is None:
            leaked = _find_new_owned_scene(scene_pointers)
            if leaked is not None:
                _adopt_owned_scene(leaked, original_scene, window)
            cleanup_render()
            return False

        if not _adopt_owned_scene(rtl_scene, original_scene, window):
            raise RuntimeError("render scene is missing its ownership tag")

        # Prevent UI/depsgraph edits from racing a render handler.
        rtl_scene.render.use_lock_interface = True

        current_state = get_state() or state
        obj_name_map = current_state.get("obj_name_map", {})
        _pre_bake_meshes(state["timeline"], obj_name_map)
        _register_handlers()

        if window is not None:
            window.scene = rtl_scene

        _is_rendering = True
        result = _invoke_animation_render(rtl_scene.name)
        if result and "CANCELLED" in result:
            raise RuntimeError("Blender cancelled the render invocation")

        # A blocking render cannot rely on the event loop servicing a deferred
        # completion timer. Clean up unconditionally: this also covers a
        # displaced completion handler or a failed timer registration.
        cleanup_render()

        _logger.info("Render completed -> %s", settings.get("output_path", "//"))
        return True
    except Exception:
        _logger.exception("Failed to start render")
        if _owned_scene is None:
            leaked = _find_new_owned_scene(scene_pointers)
            if leaked is not None:
                _adopt_owned_scene(leaked, original_scene, window)
        cleanup_render()
        return False
    finally:
        _is_busy = False


def cleanup_render(clean_datablocks: bool = True):
    """Idempotently remove only resources owned by this exact render."""
    global _is_rendering, _is_cleaning, _cleanup_scheduled
    global _owned_scene, _owned_scene_pointer, _owned_scene_name
    global _owned_scene_token, _original_window, _original_window_scene

    if _is_cleaning:
        return
    _is_cleaning = True
    try:
        _cancel_deferred_cleanup()
        _unregister_handlers()

        _recover_owned_scene_from_state()
        scene_ref = _owned_scene
        scene_token = _owned_scene_token
        owns_live_scene = _is_exact_owned_scene(scene_ref)

        # A Window must stop referencing a scene before that scene is removed.
        if owns_live_scene:
            _restore_original_window_scene(scene_ref)
            _delete_exact_owned_scene(scene_ref, scene_token, clean_datablocks)

        # Some transition objects and baked meshes may already be gone with
        # the temporary scene.
        _remove_mesh_carriers()
        _remove_light_transition_objects()
        _remove_baked_meshes()
        _resolved_object_states.clear()
        _mesh_states.clear()
        _material_bindings.clear()
        _rebased_surface_cache.clear()
        _material_cache.clear()
        _image_cache.clear()
        _recorded_worlds.clear()

        _is_rendering = False
        _cleanup_scheduled = False
        _owned_scene = None
        _owned_scene_pointer = 0
        _owned_scene_name = ""
        _owned_scene_token = ""
        _original_window = None
        _original_window_scene = None
        set_owned_scene(None)
        set_obj_name_map({})

    finally:
        _is_cleaning = False


# ---------------------------------------------------------------------------
# Exact scene ownership and lifecycle helpers

def _id_pointer(datablock: Any) -> int:
    try:
        return int(datablock.as_pointer())
    except (AttributeError, ReferenceError, TypeError):
        return 0


def _id_is_live(datablock: Any, collection: Any) -> bool:
    pointer = _id_pointer(datablock)
    if not pointer:
        return False
    for item in collection:
        if _id_pointer(item) == pointer:
            return True
    return False


def _owner_token(datablock: Any) -> str:
    try:
        value = datablock.get(_OWNER_PROP, "")
    except (AttributeError, ReferenceError, TypeError):
        return ""
    return value if isinstance(value, str) else ""


def _mark_owned(datablock: Any) -> Any:
    if datablock is not None and _owned_scene_token:
        try:
            datablock[_OWNER_PROP] = _owned_scene_token
        except (AttributeError, ReferenceError, TypeError):
            pass
    return datablock


def _adopt_owned_scene(
    render_scene: Any,
    original_scene: Any = None,
    window: Any = None,
) -> bool:
    """Track a builder-created scene by pointer, actual name, and UUID tag."""
    global _owned_scene, _owned_scene_pointer, _owned_scene_name
    global _owned_scene_token, _original_window, _original_window_scene

    token = _owner_token(render_scene)
    pointer = _id_pointer(render_scene)
    if not token or not pointer or not _id_is_live(render_scene, bpy.data.scenes):
        return False
    _owned_scene = render_scene
    _owned_scene_pointer = pointer
    _owned_scene_name = render_scene.name
    _owned_scene_token = token
    _original_window = window
    _original_window_scene = original_scene
    set_owned_scene(render_scene)
    return True


def _find_new_owned_scene(existing_pointers: set[int]):
    for candidate in reversed(list(bpy.data.scenes)):
        if _id_pointer(candidate) not in existing_pointers and _owner_token(candidate):
            return candidate
    return None


def _recover_owned_scene_from_state() -> None:
    """Recover exact scene identity after a module reload during rendering."""
    if _owned_scene_pointer:
        return
    state = get_state() or {}
    candidate = state.get("owned_scene")
    if candidate is None:
        return
    _adopt_owned_scene(candidate, state.get("orig_scene"), None)


def _is_exact_owned_scene(scene: Any) -> bool:
    _recover_owned_scene_from_state()
    if scene is None or not _owned_scene_pointer or not _owned_scene_token:
        return False
    if _id_pointer(scene) != _owned_scene_pointer:
        return False
    if not _id_is_live(scene, bpy.data.scenes):
        return False
    return _owner_token(scene) == _owned_scene_token


def _same_id(left: Any, right: Any) -> bool:
    pointer = _id_pointer(left)
    return bool(pointer) and pointer == _id_pointer(right)


def _restore_original_window_scene(render_scene: bpy.types.Scene) -> None:
    original = _original_window_scene
    if (
        not _id_is_live(original, bpy.data.scenes)
        or _same_id(original, render_scene)
        or _owner_token(original)
    ):
        original = next(
            (candidate for candidate in bpy.data.scenes
             if not _same_id(candidate, render_scene) and not _owner_token(candidate)),
            None,
        )
    if original is None:
        original = bpy.data.scenes.new("Scene")

    try:
        windows = list(bpy.context.window_manager.windows)
    except (AttributeError, ReferenceError):
        windows = []

    # Restore the exact window changed by start_render first.
    if _original_window is not None and original is not None:
        try:
            if _same_id(_original_window.scene, render_scene):
                _original_window.scene = original
        except (AttributeError, ReferenceError):
            pass

    # A temp scene can also be selected in another window while rendering.
    for window in windows:
        try:
            if _same_id(window.scene, render_scene) and original is not None:
                window.scene = original
        except (AttributeError, ReferenceError):
            continue


def _remove_id(collection: Any, datablock: Any) -> None:
    if not _id_is_live(datablock, collection):
        return
    try:
        collection.remove(datablock, do_unlink=True)
    except TypeError:
        try:
            collection.remove(datablock)
        except (ReferenceError, RuntimeError, ValueError):
            pass
    except (ReferenceError, RuntimeError, ValueError):
        pass


def _delete_exact_owned_scene(
    render_scene: bpy.types.Scene,
    token: str,
    clean_datablocks: bool,
) -> None:
    """Delete IDs carrying this render's unguessable token, never by name."""
    if not token or not _is_exact_owned_scene(render_scene):
        return

    for obj in list(bpy.data.objects):
        if _owner_token(obj) == token:
            _remove_id(bpy.data.objects, obj)
    _remove_id(bpy.data.scenes, render_scene)

    if not clean_datablocks:
        return
    for collection_name in (
        "actions",
        "armatures",
        "collections",
        "meshes",
        "cameras",
        "lights",
        "lightprobes",
        "curves",
        "fonts",
        "metaballs",
        "lattices",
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
            if _owner_token(datablock) == token:
                _remove_id(collection, datablock)


# ---------------------------------------------------------------------------
# Pre-baking

def _reset_recorded_world_cache() -> None:
    current = _owned_scene.world if _is_exact_owned_scene(_owned_scene) else None
    seen = set()
    for world in _recorded_worlds.values():
        pointer = _id_pointer(world)
        if not pointer or pointer in seen:
            continue
        seen.add(pointer)
        if not _same_id(world, current):
            _remove_id(bpy.data.worlds, world)
    _recorded_worlds.clear()


def _prepare_recorded_worlds(timeline: list[dict]) -> None:
    """Allocate every recorded World graph before frame handlers run."""
    scene = _owned_scene
    if (
        not _is_exact_owned_scene(scene)
        or scene is None
        or scene.world is None
        or scene.get("_render_timelapse_world_mode") != "RECORDED"
    ):
        return
    state = get_state() or {}
    assets = state.get("assets") or {}
    recording_dir = state.get("recording_dir") or loader.get_recording_dir()
    first_signature = None

    for entry in timeline:
        world_data = _world_data(entry)
        signature = recorded_world_graph_signature(world_data)
        if signature in _recorded_worlds:
            continue
        first_signature = first_signature or signature
        world = scene.world if not _recorded_worlds else _mark_owned(
            bpy.data.worlds.new(
                f"__rtl_{_owned_scene_token[:8]}_world_{len(_recorded_worlds)}"
            )
        )
        try:
            apply_recorded_world_state(
                world,
                world_data,
                assets=assets,
                recording_dir=recording_dir,
                owner_token=_owned_scene_token,
                image_cache=_image_cache,
            )
            _recorded_worlds[signature] = world
        except (
            AttributeError,
            ReferenceError,
            RuntimeError,
            TypeError,
            ValueError,
        ) as exc:
            _logger.warning("Could not prepare recorded World graph: %s", exc)
            if not _same_id(world, scene.world):
                _remove_id(bpy.data.worlds, world)

    initial = _recorded_worlds.get(first_signature)
    if initial is not None:
        scene.world = initial


def _pre_bake_meshes(timeline: list[dict], obj_name_map: dict) -> None:
    """Bake all mesh states and transition scratch meshes before rendering."""
    _remove_mesh_carriers()
    _remove_baked_meshes()
    _reset_recorded_world_cache()
    _mesh_states.clear()
    _material_bindings.clear()
    _resolved_object_states.clear()
    _rebased_surface_cache.clear()
    _material_cache.clear()
    _image_cache.clear()
    _prepare_recorded_worlds(timeline)

    resolved = _resolve_timeline_objects(timeline)
    _resolved_object_states.extend(resolved)
    for index in range(1, len(timeline)):
        source_id = timeline[index - 1].get("id", index - 1)
        target_id = timeline[index].get("id", index)
        source_objects = resolved[index - 1]
        target_objects = resolved[index]
        for timeline_name in source_objects.keys() & target_objects.keys():
            source_state = source_objects[timeline_name]
            target_state = target_objects[timeline_name]
            if (
                not isinstance(source_state.get("mesh"), dict)
                or not isinstance(target_state.get("mesh"), dict)
                or source_state.get("matrix_world")
                == target_state.get("matrix_world")
            ):
                continue
            _rebased_surface_is_stationary(
                source_state,
                target_state,
                source_id,
                target_id,
                timeline_name,
            )
    _seed_material_cache(obj_name_map)
    _prepare_light_transition_objects(resolved, obj_name_map)

    previous_mesh_states: dict[str, dict] = {}
    previous_baked: dict[str, bpy.types.Mesh] = {}
    previous_bindings: dict[str, list[tuple[str, Any]]] = {}

    for index, state_entry in enumerate(timeline):
        state_id = state_entry.get("id", index)
        state_meshes: dict[str, bpy.types.Mesh] = {}
        state_mesh_data: dict[str, dict] = {}
        state_material_bindings: dict[str, list[tuple[str, Any]]] = {}

        for timeline_name, obj_state in resolved[index].items():
            obj = obj_name_map.get(timeline_name)
            if not _is_valid_obj(obj):
                continue
            assert obj is not None
            if obj.type != "MESH":
                continue
            mesh_state = obj_state.get("mesh")
            if not isinstance(mesh_state, dict) or "vertices" not in mesh_state:
                continue

            baked_result = _bake_mesh_state(
                timeline_name,
                state_id,
                mesh_state,
                obj_state,
                obj,
            )
            if baked_result is None:
                continue
            baked, bindings = baked_result
            state_meshes[timeline_name] = baked
            state_mesh_data[timeline_name] = mesh_state
            state_material_bindings[timeline_name] = bindings

            previous_state = previous_mesh_states.get(timeline_name)
            source_baked = previous_baked.get(timeline_name)
            if (
                previous_state is not None
                and source_baked is not None
                and _same_topology(previous_state, mesh_state)
            ):
                scratch = source_baked.copy()
                scratch.name = f"_rtl_i_{timeline_name}_{state_id}"
                _mark_owned(scratch)
                _interpolation_meshes[(state_id, timeline_name)] = scratch
                _interpolation_bindings[(state_id, timeline_name)] = list(
                    previous_bindings.get(timeline_name, []),
                )

        _baked_meshes[state_id] = state_meshes
        _mesh_states[state_id] = state_mesh_data
        _material_bindings[state_id] = state_material_bindings
        previous_mesh_states = state_mesh_data
        previous_baked = state_meshes
        previous_bindings = state_material_bindings

    _prepare_transition_materials()
    _create_mesh_carriers(obj_name_map)


def _resolve_timeline_objects(timeline: list[dict]) -> list[dict[str, dict]]:
    """Return independent cumulative object dictionaries for every state."""
    current: dict[str, dict] = {}
    result: list[dict[str, dict]] = []
    for entry in timeline:
        objects = entry.get("objects") or {}
        for key, value in objects.items():
            if key.endswith("_removed") and value:
                current.pop(key[:-8], None)
        for key, value in objects.items():
            if key.endswith("_removed") or not isinstance(value, dict):
                continue
            merged = dict(current.get(key, {}))
            merged.update(value)
            current[key] = merged
        result.append({name: dict(value) for name, value in current.items()})
    return result


def _light_type(state: Optional[dict]) -> Optional[str]:
    if not isinstance(state, dict):
        return None
    values = state.get("light")
    if not isinstance(values, dict):
        return None
    value = values.get("light_type")
    return value if isinstance(value, str) else None


def _state_visible(state: Optional[dict], field: str) -> bool:
    return bool(isinstance(state, dict) and state.get(field, True))


def _needs_light_transition_object(
    states: list[dict[str, dict]],
    timeline_name: str,
) -> bool:
    for source_objects, target_objects in zip(states, states[1:]):
        source = source_objects.get(timeline_name)
        target = target_objects.get(timeline_name)
        if not (
            _state_visible(source, "visible_render")
            and _state_visible(target, "visible_render")
        ):
            continue
        source_type = _light_type(source)
        target_type = _light_type(target)
        if source_type and target_type and source_type != target_type:
            return True
    return False


def _remove_light_transition_objects() -> None:
    for obj in list(_light_transition_objects.values()):
        data = None
        try:
            data = obj.data
        except (AttributeError, ReferenceError):
            pass
        _remove_id(bpy.data.objects, obj)
        if data is not None:
            _remove_id(bpy.data.lights, data)
    _light_transition_objects.clear()


def _prepare_light_transition_objects(
    states: list[dict[str, dict]],
    obj_name_map: dict,
) -> None:
    """Allocate the second light needed for visible enum-type changes."""
    _remove_light_transition_objects()
    if not _owned_scene_token or not _is_exact_owned_scene(_owned_scene):
        return

    assert _owned_scene is not None
    for timeline_name, obj in obj_name_map.items():
        if (
            not _is_valid_obj(obj)
            or obj.type != "LIGHT"
            or not _needs_light_transition_object(states, timeline_name)
        ):
            continue
        try:
            data = _mark_owned(obj.data.copy())
            transition = _mark_owned(
                bpy.data.objects.new(f"_rtl_light_transition_{timeline_name}", data)
            )
            transition.parent = obj
            transition.location = (0.0, 0.0, 0.0)
            transition.rotation_mode = 'QUATERNION'
            transition.rotation_quaternion = (1.0, 0.0, 0.0, 0.0)
            transition.scale = (1.0, 1.0, 1.0)
            transition.hide_render = True
            transition.hide_viewport = True
            _owned_scene.collection.objects.link(transition)
            _light_transition_objects[timeline_name] = transition
        except (AttributeError, ReferenceError, RuntimeError, TypeError, ValueError) as exc:
            _logger.warning(
                "Could not prepare light transition for '%s': %s",
                timeline_name,
                exc,
            )


def _bake_mesh_state(
    timeline_name: str,
    state_id: Any,
    mesh_state: dict,
    obj_state: dict,
    obj: bpy.types.Object,
):
    vertices = mesh_state.get("vertices")
    if not isinstance(vertices, (list, tuple)):
        return None
    edges = mesh_state.get("edges") or []
    faces = mesh_state.get("faces") or []
    if _world_orientation(obj_state) < 0:
        faces = [tuple(reversed(face)) for face in faces]
    mesh = bpy.data.meshes.new(f"_rtl_b_{timeline_name}_{state_id}")
    _mark_owned(mesh)
    try:
        # Empty vertex/edge/face lists are a real recorded mesh state.
        mesh.from_pydata(vertices, edges, faces)
        mesh.update()
        mesh.validate()
        bindings = _material_bindings_for_state(obj_state, obj)
        _apply_material_slots(mesh, bindings)
        _apply_mesh_attributes(mesh, mesh_state)
        mesh.update()
        return mesh, bindings
    except Exception as exc:
        _logger.warning(
            "Could not pre-bake mesh '%s' at state %s: %s",
            timeline_name,
            state_id,
            exc,
        )
        _remove_id(bpy.data.meshes, mesh)
        return None


def _topology_parts(mesh_state: dict) -> tuple:
    vertices = mesh_state.get("vertices") or []
    edges = tuple(tuple(int(index) for index in edge) for edge in (mesh_state.get("edges") or []))
    faces = tuple(tuple(int(index) for index in face) for face in (mesh_state.get("faces") or []))
    return len(vertices), edges, faces


def _same_topology(left: dict, right: dict) -> bool:
    """Compare the recorded hash when available, otherwise exact connectivity."""
    left_vertex_count = len(left.get("vertices") or [])
    right_vertex_count = len(right.get("vertices") or [])
    if left_vertex_count != right_vertex_count:
        return False
    left_hash = left.get("topology_hash")
    right_hash = right.get("topology_hash")
    if isinstance(left_hash, str) and left_hash and isinstance(right_hash, str) and right_hash:
        return left_hash == right_hash
    return _topology_parts(left) == _topology_parts(right)


def _seed_material_cache(obj_name_map: dict) -> None:
    state = get_state() or {}
    library = state.get("materials") or {}
    if not library:
        return
    for obj in obj_name_map.values():
        if not _is_valid_obj(obj) or obj.type != "MESH":
            continue
        for slot in obj.material_slots:
            material = slot.material
            if material is None:
                continue
            for snapshot_id in library:
                if material.name.startswith(f"__rtl_{snapshot_id}_"):
                    _material_cache[snapshot_id] = material


def _slot_snapshot_id(slot: Any) -> Optional[str]:
    if not isinstance(slot, dict):
        return None
    for key in ("snapshot", "snapshot_id", "digest", "hash", "ref", "id"):
        value = slot.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _resolve_material(slot: Any, existing: list[Any]):
    if slot is None:
        return None
    if isinstance(slot, str):
        return next(
            (material for material in existing
             if material is not None and (
                 material.name in {slot, slot.rsplit("/", 1)[-1]}
                 or material.name.endswith(f"_{slot}")
             )),
            bpy.data.materials.get(slot),
        )
    if not isinstance(slot, dict):
        return None

    snapshot_id = _slot_snapshot_id(slot)
    if snapshot_id in _material_cache:
        return _material_cache[snapshot_id]

    state = get_state() or {}
    library = state.get("materials") or {}
    entry = library.get(snapshot_id) if snapshot_id else None
    inline_snapshot = slot.get("snapshot") if isinstance(slot.get("snapshot"), dict) else None
    if entry is None and inline_snapshot is not None:
        entry = inline_snapshot
    if snapshot_id and isinstance(entry, dict):
        try:
            return build_material(
                snapshot_id,
                entry,
                assets=state.get("assets") or {},
                recording_dir=state.get("recording_dir") or loader.get_recording_dir(),
                material_cache=_material_cache,
                image_cache=_image_cache,
                own=_mark_owned,
            )
        except Exception as exc:
            _logger.warning("Could not rebuild material '%s': %s", snapshot_id, exc)

    name = slot.get("name") or slot.get("datablock")
    if isinstance(name, str):
        for material in existing:
            if material is not None and (
                material.name == name or material.name.endswith(f"_{name}")
            ):
                return material
        return bpy.data.materials.get(name)
    return None


def _material_bindings_for_state(
    obj_state: dict,
    obj: bpy.types.Object,
) -> list[tuple[str, Any]]:
    existing = [slot.material for slot in obj.material_slots]
    slots = obj_state.get("material_slots")
    if slots is None:
        return [("DATA", _owned_material(material)) for material in existing]
    if not isinstance(slots, (list, tuple)):
        return []
    bindings = []
    for slot in slots:
        link = str(slot.get("link", "DATA")) if isinstance(slot, dict) else "DATA"
        if link not in {"DATA", "OBJECT"}:
            link = "DATA"
        material = (
            slot
            if isinstance(slot, bpy.types.Material)
            else _resolve_material(slot, existing)
        )
        material = _owned_material(material)
        bindings.append((link, material))
    return bindings


def _owned_material(material: Any):
    """Return a render-owned material without changing a user's datablock."""
    if material is None or not isinstance(material, bpy.types.Material):
        return material
    if _owner_token(material) == _owned_scene_token:
        return material

    cache_key = f"live:{_id_pointer(material)}"
    cached = _material_cache.get(cache_key)
    if cached is not None and _id_is_live(cached, bpy.data.materials):
        return cached

    try:
        copy = material.copy()
        copy.name = f"__rtl_{_owned_scene_token[:8]}_{material.name}"
        _mark_owned(copy)
        _material_cache[cache_key] = copy
        return copy
    except (AttributeError, ReferenceError, RuntimeError):
        return material


def _apply_material_slots(
    mesh: bpy.types.Mesh,
    bindings: list[tuple[str, Any]],
) -> None:
    mesh.materials.clear()
    for link, material in bindings:
        try:
            mesh.materials.append(None if link == "OBJECT" else material)
        except TypeError:
            # Blender versions that reject None cannot represent an empty slot
            # on Mesh.materials.  Later valid slots still remain deterministic.
            if material is not None:
                raise


def _apply_object_material_bindings(
    obj: bpy.types.Object,
    state_id: Any,
    timeline_name: str,
) -> None:
    bindings = _material_bindings.get(state_id, {}).get(timeline_name, [])
    for index, (link, material) in enumerate(bindings):
        if index >= len(obj.material_slots):
            break
        try:
            slot = obj.material_slots[index]
            slot.link = link
            if link == "OBJECT":
                slot.material = material
        except (AttributeError, ReferenceError, RuntimeError, TypeError, ValueError):
            continue


def _prepare_transition_materials() -> None:
    """Give every render material a per-object opacity input."""
    owned_materials = [
        material for material in bpy.data.materials
        if _owner_token(material) == _owned_scene_token
    ]
    face_fallback = next(
        (
            material for material in owned_materials
            if material.get(_FACE_FALLBACK_PROP) is True
        ),
        None,
    )

    if face_fallback is not None:
        for state_id, meshes in _baked_meshes.items():
            for timeline_name, mesh in meshes.items():
                bindings = _material_bindings.get(state_id, {}).get(
                    timeline_name, [],
                )
                if not any(material is not None for _link, material in bindings):
                    mesh.materials.clear()
                    mesh.materials.append(face_fallback)
                    for polygon in mesh.polygons:
                        polygon.material_index = 0
        for key, mesh in _interpolation_meshes.items():
            bindings = _interpolation_bindings.get(key, [])
            if not any(material is not None for _link, material in bindings):
                mesh.materials.clear()
                mesh.materials.append(face_fallback)
                for polygon in mesh.polygons:
                    polygon.material_index = 0

    for material in owned_materials:
        _wrap_material_opacity(material)


def _wrap_material_opacity(material: bpy.types.Material) -> None:
    """Multiply a material's complete surface shader by Object Info alpha."""
    marker = "_render_timelapse_opacity_wrapper"
    try:
        if material.get(marker) == _owned_scene_token:
            return
    except (AttributeError, ReferenceError):
        return

    try:
        had_nodes = bool(material.use_nodes)
        material.use_nodes = True
        tree = material.node_tree
        if tree is None:
            return

        outputs = [node for node in tree.nodes if node.type == "OUTPUT_MATERIAL"]
        if not outputs:
            outputs = [tree.nodes.new("ShaderNodeOutputMaterial")]

        wrapped = False
        for output in outputs:
            surface = output.inputs.get("Surface")
            source_socket = (
                surface.links[0].from_socket
                if surface is not None and surface.is_linked
                else None
            )
            if source_socket is not None or not had_nodes:
                if (
                    not had_nodes
                    and source_socket is not None
                    and source_socket.node.type == "BSDF_PRINCIPLED"
                ):
                    _set_principled_from_material(source_socket.node, material)
                if source_socket is None:
                    shader = tree.nodes.new("ShaderNodeBsdfPrincipled")
                    shader.name = "rtl_transition_surface"
                    _set_principled_from_material(shader, material)
                    source_socket = shader.outputs.get("BSDF")

                for link in list(surface.links):
                    tree.links.remove(link)
                transparent = tree.nodes.new("ShaderNodeBsdfTransparent")
                transparent.name = "rtl_transition_transparent"
                mix = tree.nodes.new("ShaderNodeMixShader")
                mix.name = "rtl_transition_surface_mix"
                object_info = tree.nodes.new("ShaderNodeObjectInfo")
                object_info.name = "rtl_transition_surface_object_info"
                tree.links.new(object_info.outputs["Alpha"], mix.inputs[0])
                tree.links.new(transparent.outputs[0], mix.inputs[1])
                tree.links.new(source_socket, mix.inputs[2])
                tree.links.new(mix.outputs[0], surface)
                wrapped = True

            volume = output.inputs.get("Volume")
            volume_socket = (
                volume.links[0].from_socket
                if volume is not None and volume.is_linked
                else None
            )
            if volume_socket is not None:
                for link in list(volume.links):
                    tree.links.remove(link)
                empty = tree.nodes.new("ShaderNodeVolumePrincipled")
                empty.name = "rtl_transition_empty_volume"
                empty.inputs["Density"].default_value = 0.0
                mix = tree.nodes.new("ShaderNodeMixShader")
                mix.name = "rtl_transition_volume_mix"
                object_info = tree.nodes.new("ShaderNodeObjectInfo")
                object_info.name = "rtl_transition_volume_object_info"
                tree.links.new(object_info.outputs["Alpha"], mix.inputs[0])
                tree.links.new(empty.outputs["Volume"], mix.inputs[1])
                tree.links.new(volume_socket, mix.inputs[2])
                tree.links.new(mix.outputs[0], volume)
                wrapped = True

        if not wrapped:
            return

        # Dithered transparency writes depth, so a material at opacity 1 stays
        # genuinely opaque. Discrete surface replacements are staged below so
        # the depth-writing source still reveals the target gradually.
        for method in ("DITHERED", "BLENDED"):
            try:
                material.surface_render_method = method
                break
            except (AttributeError, TypeError, ValueError):
                continue
        material[marker] = _owned_scene_token
    except (AttributeError, ReferenceError, RuntimeError, TypeError, ValueError) as exc:
        _logger.warning("Could not add transition opacity to '%s': %s", material.name, exc)


def _set_principled_from_material(node: Any, material: bpy.types.Material) -> None:
    color = tuple(material.diffuse_color)
    base_color = node.inputs.get("Base Color")
    if base_color is not None:
        base_color.default_value = color
    alpha = node.inputs.get("Alpha")
    if alpha is not None and len(color) > 3:
        alpha.default_value = color[3]
    metallic = node.inputs.get("Metallic")
    if metallic is not None:
        metallic.default_value = float(material.metallic)
    roughness = node.inputs.get("Roughness")
    if roughness is not None:
        roughness.default_value = float(material.roughness)


def _create_mesh_carriers(obj_name_map: dict) -> None:
    """Create one target carrier beside every reconstructed mesh object."""
    scene = _owned_scene
    if scene is None or not _is_exact_owned_scene(scene):
        return
    dissolve = _workbench_dissolve_setup(scene)

    for timeline_name, source in obj_name_map.items():
        if not _is_valid_obj(source) or source.type != "MESH":
            continue
        source[_BASE_PROP] = timeline_name
        source[_TRANSITION_ROLE_PROP] = _SOURCE_ROLE
        if dissolve is not None:
            _add_workbench_dissolve(source, *dissolve)
        _set_transition_opacity(source, 1.0, True, True)

        target = None
        try:
            target = _mark_owned(source.copy())
            target.name = f"_rtl_target_{timeline_name}"
            target.animation_data_clear()
            for constraint in list(target.constraints):
                target.constraints.remove(constraint)
            target.parent = None
            target.matrix_parent_inverse = Matrix.Identity(4)
            target.matrix_world = source.matrix_world.copy()
            follow = target.constraints.new(type="COPY_TRANSFORMS")
            follow.name = "rtl_follow_source"
            follow.target = source
            target[_BASE_PROP] = timeline_name
            target[_TRANSITION_ROLE_PROP] = _TARGET_ROLE
            scene.collection.objects.link(target)
            _set_transition_opacity(target, 0.0, False, False)
            _mesh_carriers[timeline_name] = target
        except (AttributeError, ReferenceError, RuntimeError, TypeError, ValueError) as exc:
            if target is not None:
                _remove_id(bpy.data.objects, target)
            _logger.warning("Could not create transition carrier for '%s': %s", timeline_name, exc)


def _set_transition_opacity(
    obj: bpy.types.Object,
    opacity: float,
    render_visible: bool,
    viewport_visible: bool,
) -> None:
    opacity = max(0.0, min(1.0, float(opacity))) if render_visible else 0.0
    try:
        color = tuple(obj.color)
        obj.color = (color[0], color[1], color[2], opacity)
        obj[_TRANSITION_OPACITY_PROP] = opacity
        obj.hide_render = opacity <= 1e-6
        obj.hide_viewport = not viewport_visible or opacity <= 1e-6
        modifier = _workbench_dissolve_modifier(obj)
        socket = _workbench_opacity_socket
        if modifier is not None and isinstance(socket, str) and socket:
            _set_geometry_nodes_input(modifier, socket, opacity)
            obj.update_tag(refresh={"DATA"})
    except (
        AttributeError,
        ReferenceError,
        RuntimeError,
        TypeError,
        ValueError,
    ):
        pass


def _remove_mesh_carriers() -> None:
    for carrier in list(_mesh_carriers.values()):
        _remove_id(bpy.data.objects, carrier)
    _mesh_carriers.clear()


def _workbench_dissolve_setup(scene: bpy.types.Scene):
    """Build a deterministic geometry dissolve for Workbench renders."""
    global _workbench_dissolve_group, _workbench_opacity_socket
    if scene.render.engine != "BLENDER_WORKBENCH":
        return None
    if (
        _workbench_dissolve_group is not None
        and _id_is_live(_workbench_dissolve_group, bpy.data.node_groups)
        and _workbench_opacity_socket
    ):
        return _workbench_dissolve_group, _workbench_opacity_socket

    try:
        group = bpy.data.node_groups.new(
            f"_rtl_dissolve_{_owned_scene_token[:8]}",
            "GeometryNodeTree",
        )
        _mark_owned(group)
        group.interface.new_socket(
            "Geometry", in_out="INPUT", socket_type="NodeSocketGeometry",
        )
        opacity_socket = group.interface.new_socket(
            "Opacity", in_out="INPUT", socket_type="NodeSocketFloat",
        )
        opacity_socket.default_value = 1.0
        opacity_socket.min_value = 0.0
        opacity_socket.max_value = 1.0
        group.interface.new_socket(
            "Geometry", in_out="OUTPUT", socket_type="NodeSocketGeometry",
        )

        group_input = group.nodes.new("NodeGroupInput")
        group_output = group.nodes.new("NodeGroupOutput")
        scale = group.nodes.new("GeometryNodeScaleElements")
        scale.domain = "FACE"

        group.links.new(group_input.outputs["Geometry"], scale.inputs["Geometry"])
        group.links.new(group_input.outputs["Opacity"], scale.inputs["Scale"])
        group.links.new(scale.outputs["Geometry"], group_output.inputs["Geometry"])

        _workbench_dissolve_group = group
        _workbench_opacity_socket = opacity_socket.identifier
        return group, opacity_socket.identifier
    except (AttributeError, ReferenceError, RuntimeError, TypeError, ValueError) as exc:
        _logger.warning("Could not create Workbench dissolve: %s", exc)
        return None


def _add_workbench_dissolve(
    obj: bpy.types.Object,
    group: Any,
    opacity_socket: str,
) -> None:
    try:
        modifier = _workbench_dissolve_modifier(obj)
        if modifier is None:
            modifier = obj.modifiers.new("rtl_transition_dissolve", "NODES")
        modifier.node_group = group
        _set_geometry_nodes_input(
            modifier,
            opacity_socket,
            float(obj.get(_TRANSITION_OPACITY_PROP, 1.0)),
        )
    except (AttributeError, ReferenceError, RuntimeError, TypeError, ValueError) as exc:
        _logger.warning("Could not add Workbench dissolve to '%s': %s", obj.name, exc)


def _workbench_dissolve_modifier(obj: bpy.types.Object):
    """Return our Geometry Nodes dissolve without modifier ID properties."""
    group = _workbench_dissolve_group
    if group is None:
        return None
    for modifier in obj.modifiers:
        try:
            if modifier.type == "NODES" and _same_id(modifier.node_group, group):
                return modifier
        except (AttributeError, ReferenceError, RuntimeError):
            continue
    return None


def _set_geometry_nodes_input(modifier: Any, identifier: str, value: Any) -> None:
    """Set a Geometry Nodes modifier input across Blender API generations."""
    try:
        inputs = modifier.properties.inputs
        socket = getattr(inputs, identifier)
        socket.value = value
        return
    except (AttributeError, ReferenceError, RuntimeError, TypeError, ValueError):
        pass
    modifier[identifier] = value


def _geometry_nodes_input_value(modifier: Any, identifier: str) -> Any:
    """Read a Geometry Nodes modifier input across Blender API generations."""
    try:
        return getattr(modifier.properties.inputs, identifier).value
    except (AttributeError, ReferenceError, RuntimeError, TypeError, ValueError):
        return modifier[identifier]


def _set_data_values(data: Any, prop: str, values: Any) -> None:
    if not isinstance(values, (list, tuple)):
        return
    for item, value in zip(data, values):
        try:
            setattr(item, prop, value)
        except (AttributeError, TypeError, ValueError):
            continue


def _ensure_attribute(mesh: bpy.types.Mesh, name: str, data_type: str, domain: str):
    existing = mesh.attributes.get(name)
    if existing is not None:
        if existing.data_type == data_type and existing.domain == domain:
            return existing
        try:
            mesh.attributes.remove(existing)
        except RuntimeError:
            return None
    try:
        return mesh.attributes.new(name=name, type=data_type, domain=domain)
    except (RuntimeError, TypeError, ValueError):
        return None


def _apply_mesh_attributes(mesh: bpy.types.Mesh, mesh_state: dict) -> None:
    """Restore polygon flags, UV/color layers, and generic attributes safely."""
    material_indices = next(
        (
            mesh_state[key]
            for key in (
                "face_material_indices",
                "material_indices",
                "polygon_material_indices",
            )
            if isinstance(mesh_state.get(key), list)
        ),
        [],
    )
    smooth_values = mesh_state.get("face_smooth") or []
    for polygon, index in zip(mesh.polygons, material_indices):
        try:
            value = max(0, int(index))
            polygon.material_index = (
                min(value, len(mesh.materials) - 1) if mesh.materials else 0
            )
        except (TypeError, ValueError):
            pass
    for polygon, smooth in zip(mesh.polygons, smooth_values):
        polygon.use_smooth = bool(smooth)

    uv_data = mesh_state.get("uv_data") or {}
    if isinstance(uv_data, dict):
        for name, values in uv_data.items():
            if not isinstance(name, str):
                continue
            layer = mesh.uv_layers.get(name) or mesh.uv_layers.new(name=name)
            _set_data_values(layer.data, "uv", values)

    color_data = mesh_state.get("color_data") or {}
    if isinstance(color_data, dict):
        for name, spec in color_data.items():
            if not isinstance(name, str) or not isinstance(spec, dict):
                continue
            attribute = _ensure_attribute(
                mesh,
                name,
                str(spec.get("data_type", "BYTE_COLOR")),
                str(spec.get("domain", "CORNER")),
            )
            if attribute is not None:
                _set_data_values(attribute.data, "color", spec.get("values") or [])

    attributes = mesh_state.get("attributes") or []
    if not isinstance(attributes, (list, tuple)):
        return
    for spec in attributes:
        if not isinstance(spec, dict) or not isinstance(spec.get("name"), str):
            continue
        attribute = _ensure_attribute(
            mesh,
            spec["name"],
            str(spec.get("data_type", "FLOAT")),
            str(spec.get("domain", "POINT")),
        )
        if attribute is None:
            continue
        prop: str = str(spec.get("property") or "")
        if prop not in {"value", "vector", "color"}:
            data_type = str(spec.get("data_type") or "")
            prop = {
                "FLOAT_VECTOR": "vector",
                "FLOAT2": "vector",
                "FLOAT_COLOR": "color",
                "BYTE_COLOR": "color",
            }.get(data_type, "value")
        _set_data_values(attribute.data, prop, spec.get("values") or [])


def _remove_baked_meshes() -> None:
    meshes: dict[int, bpy.types.Mesh] = {}
    for state_meshes in _baked_meshes.values():
        for mesh in state_meshes.values():
            if mesh is not None:
                meshes[_id_pointer(mesh)] = mesh
    for mesh in _interpolation_meshes.values():
        if mesh is not None:
            meshes[_id_pointer(mesh)] = mesh
    for mesh in meshes.values():
        try:
            _remove_id(bpy.data.meshes, mesh)
        except (ReferenceError, RuntimeError):
            pass
    _baked_meshes.clear()
    _interpolation_meshes.clear()
    _interpolation_bindings.clear()


# ---------------------------------------------------------------------------
# Frame evaluation

def _is_valid_obj(obj: Any) -> bool:
    return obj is not None and _id_is_live(obj, bpy.data.objects)


def _state_and_transition(frame: float, timeline: list[dict]) -> tuple[int, Optional[int], float]:
    active = _find_state_idx_for_frame(frame, [], timeline)
    for target in range(1, len(timeline)):
        start = float(timeline[target].get("start_frame", timeline[target].get("frame", target)))
        end = float(timeline[target].get("frame", target))
        if end > start and start <= frame < end:
            factor = max(0.0, min(1.0, (float(frame) - start) / (end - start)))
            return target - 1, target, factor
    return active, None, 0.0


def _lerp_number(source: Any, target: Any, factor: float) -> Optional[float]:
    if (
        isinstance(source, bool)
        or isinstance(target, bool)
        or not isinstance(source, (int, float))
        or not isinstance(target, (int, float))
    ):
        return None
    return float(source) + (float(target) - float(source)) * factor


def _lerp_sequence(source: Any, target: Any, factor: float) -> Optional[list[float]]:
    if not isinstance(source, (list, tuple)) or not isinstance(target, (list, tuple)):
        return None
    if len(source) != len(target):
        return None
    result = []
    for left, right in zip(source, target):
        value = _lerp_number(left, right, factor)
        if value is None:
            return None
        result.append(value)
    return result


def _interpolate_light_values(source: dict, target: dict, factor: float) -> dict:
    """Hold discrete properties and interpolate explicitly safe light fields."""
    factor = max(0.0, min(1.0, float(factor)))
    result = dict(source)
    for field in _INTERPOLATED_LIGHT_FIELDS:
        if field not in source or field not in target:
            continue
        value = _lerp_number(source[field], target[field], factor)
        if value is None:
            value = _lerp_sequence(source[field], target[field], factor)
        if value is not None:
            result[field] = value
    return result


def _light_values(state: Optional[dict]) -> dict:
    if not isinstance(state, dict):
        return {}
    values = state.get("light")
    return values if isinstance(values, dict) else {}


def _scaled_light_energy(data: Any, values: dict, scale: float) -> None:
    energy = values.get("energy", getattr(data, "energy", 0.0))
    try:
        data.energy = max(0.0, float(energy) * max(0.0, float(scale)))
    except (AttributeError, TypeError, ValueError):
        pass


def _hide_transition_light(transition: Any) -> None:
    if not _is_valid_obj(transition):
        return
    transition.hide_render = True
    transition.hide_viewport = True


def _apply_light_transition(
    obj: bpy.types.Object,
    transition: Any,
    source_state: Optional[dict],
    target_state: Optional[dict],
    factor: float,
    *,
    transitioning: bool,
) -> None:
    """Evaluate one light deterministically for the current state block."""
    factor = max(0.0, min(1.0, float(factor)))
    _hide_transition_light(transition)

    if not transitioning:
        if source_state is None:
            obj.hide_render = True
            obj.hide_viewport = True
            return
        values = _light_values(source_state)
        apply_light_state(obj.data, values)
        obj.hide_render = not _state_visible(source_state, "visible_render")
        obj.hide_viewport = not _state_visible(source_state, "visible_viewport")
        return

    source_render = _state_visible(source_state, "visible_render")
    target_render = _state_visible(target_state, "visible_render")
    source_viewport = _state_visible(source_state, "visible_viewport")
    target_viewport = _state_visible(target_state, "visible_viewport")
    source_values = _light_values(source_state)
    target_values = _light_values(target_state)
    source_type = source_values.get("light_type")
    target_type = target_values.get("light_type")

    if (
        source_render
        and target_render
        and source_type
        and target_type
        and source_type != target_type
        and _is_valid_obj(transition)
    ):
        apply_light_state(obj.data, source_values)
        _scaled_light_energy(obj.data, source_values, 1.0 - factor)
        obj.hide_render = False
        obj.hide_viewport = not (source_viewport or target_viewport)

        apply_light_state(transition.data, target_values)
        _scaled_light_energy(transition.data, target_values, factor)
        transition.hide_render = False
        transition.hide_viewport = not target_viewport
        return

    if source_render and target_render:
        if source_type == target_type and source_values and target_values:
            values = _interpolate_light_values(
                source_values,
                target_values,
                factor,
            )
        else:
            values = source_values or target_values
        energy_scale = 1.0
    elif source_render:
        values = source_values
        energy_scale = 1.0 - factor
    elif target_render:
        values = target_values
        energy_scale = factor
    else:
        values = source_values or target_values
        energy_scale = 0.0

    apply_light_state(obj.data, values)
    _scaled_light_energy(obj.data, values, energy_scale)
    obj.hide_render = not (source_render or target_render)
    obj.hide_viewport = not (source_viewport or target_viewport)


_INTERPOLATED_SKY_FIELDS = (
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


def _world_data(state_entry: Optional[dict]) -> dict:
    if not isinstance(state_entry, dict):
        return {}
    scene_state = state_entry.get("scene") or {}
    world_data = scene_state.get("world")
    values = dict(world_data) if isinstance(world_data, dict) else {}
    if "color" not in values and scene_state.get("world_color") is not None:
        values["color"] = scene_state["world_color"]
    return values


def _world_values(state_entry: Optional[dict]) -> tuple[Optional[list[float]], Optional[float]]:
    world_data = _world_data(state_entry)
    raw_color = (
        world_data.get("background_color")
        or world_data.get("color")
    )
    color = None
    if isinstance(raw_color, (list, tuple)) and len(raw_color) in {3, 4}:
        try:
            color = [float(value) for value in raw_color]
            if len(color) == 3:
                color.append(1.0)
        except (TypeError, ValueError):
            color = None
    strength = world_data.get("background_strength")
    try:
        strength = float(strength) if strength is not None else None
    except (TypeError, ValueError):
        strength = None
    return color, strength


def _apply_sky_transition(
    background: Any,
    source_world: dict,
    target_world: Optional[dict],
    factor: float,
) -> None:
    if background is None:
        return
    color_input = background.inputs.get("Color")
    if color_input is None or not color_input.is_linked:
        return
    sky = color_input.links[0].from_node
    if sky.type != "TEX_SKY":
        return
    source = source_world.get("background_source")
    target = (
        target_world.get("background_source")
        if isinstance(target_world, dict) else None
    )
    if not isinstance(source, dict) or source.get("type") != "SKY":
        return
    target = target if isinstance(target, dict) and target.get("type") == "SKY" else {}
    for name in _INTERPOLATED_SKY_FIELDS:
        if name not in source or not hasattr(sky, name):
            continue
        value = source[name]
        if name in target:
            interpolated = _lerp_number(value, target[name], factor)
            if interpolated is None:
                interpolated = _lerp_sequence(value, target[name], factor)
            if interpolated is not None:
                value = interpolated
        try:
            setattr(sky, name, value)
        except (AttributeError, RuntimeError, TypeError, ValueError):
            continue


def _apply_recorded_world_transition(
    scene: bpy.types.Scene,
    source_entry: dict,
    target_entry: Optional[dict],
    factor: float,
) -> None:
    if (
        scene.get("_render_timelapse_world_mode") != "RECORDED"
        or scene.world is None
    ):
        return
    source_world = _world_data(source_entry)
    target_world = _world_data(target_entry)
    signature = recorded_world_graph_signature(source_world)
    prepared = _recorded_worlds.get(signature)
    if prepared is None or not _id_is_live(prepared, bpy.data.worlds):
        _logger.warning("Recorded World graph was not prepared for this frame")
        return
    if not _same_id(scene.world, prepared):
        scene.world = prepared
    background = active_world_background(prepared)

    source_color, source_strength = _world_values(source_entry)
    compatible = (
        target_entry is not None
        and recorded_world_graph_signature(source_world)
        == recorded_world_graph_signature(target_world)
    )
    target_color, target_strength = (
        _world_values(target_entry) if compatible else (None, None)
    )
    color = source_color or target_color
    if source_color is not None and target_color is not None:
        color = _lerp_sequence(source_color, target_color, factor)
    strength = source_strength if source_strength is not None else target_strength
    if source_strength is not None and target_strength is not None:
        strength = _lerp_number(source_strength, target_strength, factor)
    if color is None and strength is None:
        return

    try:
        if color is not None:
            scene.world.color = color[:3]
        if background is None:
            background = active_world_background(scene.world)
        if background is not None:
            color_input = background.inputs.get('Color')
            if color is not None and color_input is not None and not color_input.is_linked:
                color_input.default_value = color
            if strength is not None:
                background.inputs['Strength'].default_value = max(0.0, strength)
            _apply_sky_transition(
                background,
                source_world,
                target_world if compatible else None,
                factor,
            )
    except (AttributeError, TypeError, ValueError):
        pass


def _smoothstep(factor: float) -> float:
    value = max(0.0, min(1.0, float(factor)))
    return value * value * (3.0 - 2.0 * value)


def _same_material_state(source_id: Any, target_id: Any, timeline_name: str) -> bool:
    source = _material_bindings.get(source_id, {}).get(timeline_name, [])
    target = _material_bindings.get(target_id, {}).get(timeline_name, [])
    if len(source) != len(target):
        return False
    return all(
        source_link == target_link
        and (
            source_material is target_material
            or (
                source_material is not None
                and target_material is not None
                and _same_id(source_material, target_material)
            )
        )
        for (source_link, source_material), (target_link, target_material)
        in zip(source, target)
    )


def _same_mesh_shading(source: dict, target: dict) -> bool:
    keys = (
        "face_material_indices",
        "material_indices",
        "polygon_material_indices",
        "face_smooth",
        "uv_data",
        "color_data",
        "attributes",
    )
    return all(source.get(key) == target.get(key) for key in keys)


def _world_orientation(state: Optional[dict]) -> int:
    """Return the sign of a recorded object's world-space determinant."""
    if not isinstance(state, dict):
        return 1
    matrix = _matrix_value(state.get("matrix_world"))
    if matrix is None:
        return 1
    try:
        return -1 if float(matrix.determinant()) < 0.0 else 1
    except (AttributeError, TypeError, ValueError):
        return 1


def _world_orientation_changes(
    source_state: Optional[dict],
    target_state: Optional[dict],
) -> bool:
    return _world_orientation(source_state) != _world_orientation(target_state)


def _can_morph_mesh(
    source_state: Optional[dict],
    target_state: Optional[dict],
    source_id: Any,
    target_id: Any,
    timeline_name: str,
) -> bool:
    if not (
        _state_visible(source_state, "visible_render")
        and _state_visible(target_state, "visible_render")
    ):
        return False
    source_mesh = source_state.get("mesh") if source_state else None
    target_mesh = target_state.get("mesh") if target_state else None
    return bool(
        isinstance(source_mesh, dict)
        and isinstance(target_mesh, dict)
        and not _world_orientation_changes(source_state, target_state)
        and not _rebased_surface_is_stationary(
            source_state,
            target_state,
            source_id,
            target_id,
            timeline_name,
        )
        and _same_topology(source_mesh, target_mesh)
        and _same_mesh_shading(source_mesh, target_mesh)
        and _same_material_state(source_id, target_id, timeline_name)
    )


def _topology_changes(
    source_state: Optional[dict],
    target_state: Optional[dict],
) -> bool:
    """Return whether two visible mesh states need different topology."""
    if not (
        _state_visible(source_state, "visible_render")
        and _state_visible(target_state, "visible_render")
    ):
        return False
    source_mesh = source_state.get("mesh") if source_state else None
    target_mesh = target_state.get("mesh") if target_state else None
    return bool(
        isinstance(source_mesh, dict)
        and isinstance(target_mesh, dict)
        and not _same_topology(source_mesh, target_mesh)
    )


def _surface_replacement_changes(
    source_state: Optional[dict],
    target_state: Optional[dict],
    source_id: Any,
    target_id: Any,
    timeline_name: str,
) -> bool:
    """Return whether a visible surface needs two opaque mesh carriers."""
    if not (
        _state_visible(source_state, "visible_render")
        and _state_visible(target_state, "visible_render")
    ):
        return False
    source_mesh = source_state.get("mesh") if source_state else None
    target_mesh = target_state.get("mesh") if target_state else None
    if not isinstance(source_mesh, dict) or not isinstance(target_mesh, dict):
        return False
    if _is_visual_noop_rebase(
        source_state,
        target_state,
        source_id,
        target_id,
        timeline_name,
    ):
        return False
    return bool(
        _rebased_surface_is_stationary(
            source_state,
            target_state,
            source_id,
            target_id,
            timeline_name,
        )
        or _world_orientation_changes(source_state, target_state)
        or _topology_changes(source_state, target_state)
        or not _same_mesh_shading(source_mesh, target_mesh)
        or not _same_material_state(source_id, target_id, timeline_name)
    )


def _is_visual_noop_rebase(
    source_state: Optional[dict],
    target_state: Optional[dict],
    source_id: Any,
    target_id: Any,
    timeline_name: str,
) -> bool:
    """Return whether Apply Transform only changed the mesh coordinate space."""
    if not (
        _state_visible(source_state, "visible_render")
        and _state_visible(target_state, "visible_render")
    ):
        return False
    source_mesh = source_state.get("mesh") if source_state else None
    target_mesh = target_state.get("mesh") if target_state else None
    return bool(
        isinstance(source_mesh, dict)
        and isinstance(target_mesh, dict)
        and not _world_orientation_changes(source_state, target_state)
        and _rebased_surface_is_stationary(
            source_state,
            target_state,
            source_id,
            target_id,
            timeline_name,
        )
        and _same_topology(source_mesh, target_mesh)
        and _same_mesh_shading(source_mesh, target_mesh)
        and _same_material_state(source_id, target_id, timeline_name)
    )


def _assign_baked_state(
    obj: bpy.types.Object,
    state_id: Any,
    timeline_name: str,
) -> bool:
    mesh = _baked_meshes.get(state_id, {}).get(timeline_name)
    if mesh is None:
        return False
    _assign_mesh(obj, mesh)
    _apply_object_material_bindings(obj, state_id, timeline_name)
    return True


def _evaluate_mesh_transition(
    source: bpy.types.Object,
    target: Any,
    timeline_name: str,
    source_state: Optional[dict],
    target_state: Optional[dict],
    source_id: Any,
    target_id: Optional[Any],
    factor: float,
) -> None:
    _position_mesh_carriers(
        source,
        target,
        timeline_name,
        source_state,
        target_state,
        source_id,
        target_id,
    )
    source_render = _state_visible(source_state, "visible_render")
    source_viewport = _state_visible(source_state, "visible_viewport")

    if target_id is None:
        assigned = _assign_baked_state(source, source_id, timeline_name)
        _set_transition_opacity(
            source,
            1.0,
            assigned and source_render,
            assigned and source_viewport,
        )
        if _is_valid_obj(target):
            if assigned:
                _assign_baked_state(target, source_id, timeline_name)
            _set_transition_opacity(target, 0.0, False, False)
        return

    target_render = _state_visible(target_state, "visible_render")
    target_viewport = _state_visible(target_state, "visible_viewport")
    opacity = _smoothstep(factor)
    if _is_visual_noop_rebase(
        source_state,
        target_state,
        source_id,
        target_id,
        timeline_name,
    ):
        # Applying location, rotation, or scale rebases local coordinates but
        # does not create a second visible surface. Keep the target hidden to
        # avoid overlapping copies with different object-space transforms.
        source_assigned = _assign_baked_state(source, source_id, timeline_name)
        _set_transition_opacity(
            source,
            1.0,
            source_assigned and source_render,
            source_assigned and source_viewport,
        )
        if _is_valid_obj(target):
            _set_transition_opacity(target, 0.0, False, False)
        return
    if _can_morph_mesh(
        source_state,
        target_state,
        source_id,
        target_id,
        timeline_name,
    ):
        source_mesh = source_state.get("mesh") if source_state else None
        target_mesh = target_state.get("mesh") if target_state else None
        scratch = _interpolation_meshes.get((target_id, timeline_name))
        if scratch is not None:
            _interpolate_vertices(scratch, source_mesh, target_mesh, factor)
            _assign_mesh(source, scratch)
            _apply_object_material_bindings(source, source_id, timeline_name)
            _set_transition_opacity(source, 1.0, True, source_viewport)
            if _is_valid_obj(target):
                _set_transition_opacity(target, 0.0, False, False)
            return

    source_opacity = 1.0 - opacity
    target_opacity = opacity
    if _surface_replacement_changes(
        source_state,
        target_state,
        source_id,
        target_id,
        timeline_name,
    ):
        # Keep the original surface solid while its replacement becomes
        # opaque. Only then dissolve the original. This covers topology,
        # material-slot, and mesh-shading changes without exposing interiors.
        target_opacity = _smoothstep(min(1.0, factor * 2.0))
        source_opacity = 1.0 - _smoothstep(max(0.0, factor * 2.0 - 1.0))

    source_assigned = _assign_baked_state(source, source_id, timeline_name)
    _set_transition_opacity(
        source,
        source_opacity,
        source_assigned and source_render,
        source_assigned and source_viewport,
    )
    if _is_valid_obj(target):
        target_assigned = _assign_baked_state(target, target_id, timeline_name)
        _set_transition_opacity(
            target,
            target_opacity,
            target_assigned and target_render,
            target_assigned and target_viewport,
        )


def _matrix_value(value: Any) -> Optional[Matrix]:
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        return None
    try:
        return Matrix(value)
    except (TypeError, ValueError):
        return None


def _rebased_surface_is_stationary(
    source_state: Optional[dict],
    target_state: Optional[dict],
    source_id: Any,
    target_id: Any,
    timeline_name: str,
) -> bool:
    """Detect an applied transform that leaves all mesh vertices in place."""
    if target_id is None:
        return False
    key = (source_id, target_id, timeline_name)
    cached = _rebased_surface_cache.get(key)
    if cached is not None:
        return cached

    result = False
    if isinstance(source_state, dict) and isinstance(target_state, dict):
        source_mesh = source_state.get("mesh")
        target_mesh = target_state.get("mesh")
        source_matrix = _matrix_value(source_state.get("matrix_world"))
        target_matrix = _matrix_value(target_state.get("matrix_world"))
        if (
            isinstance(source_mesh, dict)
            and isinstance(target_mesh, dict)
            and source_matrix is not None
            and target_matrix is not None
            and source_matrix != target_matrix
        ):
            source_vertices = source_mesh.get("vertices") or []
            target_vertices = target_mesh.get("vertices") or []
            if source_vertices and len(source_vertices) == len(target_vertices):
                try:
                    result = all(
                        (
                            source_matrix @ Vector(source_vertex)
                            - target_matrix @ Vector(target_vertex)
                        ).length_squared
                        <= 1.0e-10
                        for source_vertex, target_vertex in zip(
                            source_vertices,
                            target_vertices,
                        )
                    )
                except (TypeError, ValueError):
                    result = False

    _rebased_surface_cache[key] = result
    return result


def _position_mesh_carriers(
    source: bpy.types.Object,
    target: Any,
    timeline_name: str,
    source_state: Optional[dict],
    target_state: Optional[dict],
    source_id: Any,
    target_id: Any,
) -> None:
    """Keep applied-transform mesh revisions at their recorded world matrices."""
    if not _is_valid_obj(target):
        return
    follow = target.constraints.get("rtl_follow_source")
    matrix_changed = (
        isinstance(source_state, dict)
        and isinstance(target_state, dict)
        and source_state.get("matrix_world") != target_state.get("matrix_world")
    )
    stationary = bool(
        matrix_changed
        and _rebased_surface_is_stationary(
            source_state,
            target_state,
            source_id,
            target_id,
            timeline_name,
        )
    )
    try:
        if follow is not None:
            follow.mute = stationary
        if stationary:
            source_matrix = _matrix_value(source_state.get("matrix_world"))
            target_matrix = _matrix_value(target_state.get("matrix_world"))
            if source_matrix is not None and target_matrix is not None:
                source.matrix_world = source_matrix
                target.matrix_world = target_matrix
        else:
            target.matrix_world = source.matrix_world.copy()
    except (AttributeError, ReferenceError, RuntimeError, TypeError, ValueError):
        if follow is not None:
            try:
                follow.mute = False
            except (AttributeError, ReferenceError):
                pass


def _local_state_matrix(state: dict) -> Matrix:
    try:
        location = Vector(state.get("location", (0.0, 0.0, 0.0)))
    except (TypeError, ValueError):
        location = Vector((0.0, 0.0, 0.0))
    try:
        scale = Vector(state.get("scale", (1.0, 1.0, 1.0)))
    except (TypeError, ValueError):
        scale = Vector((1.0, 1.0, 1.0))
    values = state.get("rotation_quaternion")
    try:
        if isinstance(values, (list, tuple)) and len(values) == 4:
            rotation = Quaternion(values)
        else:
            euler_values = state.get("rotation", (0.0, 0.0, 0.0))
            mode = state.get("rotation_mode", "XYZ")
            if mode not in {"XYZ", "XZY", "YXZ", "YZX", "ZXY", "ZYX"}:
                mode = "XYZ"
            rotation = Euler(euler_values, mode).to_quaternion()
        rotation.normalize()
    except (TypeError, ValueError):
        rotation = Quaternion()
    return Matrix.LocRotScale(location, rotation, scale)


def _recorded_world_matrix(
    timeline_name: str,
    objects: dict[str, dict],
    cache: dict[str, Matrix],
    pending: Optional[set[str]] = None,
) -> Optional[Matrix]:
    if timeline_name in cache:
        return cache[timeline_name]
    state = objects.get(timeline_name)
    if state is None:
        return None
    direct = _matrix_value(state.get("matrix_world"))
    if direct is not None:
        cache[timeline_name] = direct
        return direct

    pending = set() if pending is None else pending
    if timeline_name in pending:
        return None
    pending.add(timeline_name)
    local = _local_state_matrix(state)
    parent_key = state.get("parent")
    parent_world = (
        _recorded_world_matrix(parent_key, objects, cache, pending)
        if isinstance(parent_key, str) else None
    )
    pending.discard(timeline_name)
    if parent_world is None:
        result = local
    else:
        parent_inverse = _matrix_value(state.get("matrix_parent_inverse"))
        result = parent_world @ (parent_inverse or Matrix.Identity(4)) @ local
    cache[timeline_name] = result
    return result


def _interpolate_world_matrix(source: Matrix, target: Matrix, factor: float) -> Matrix:
    source_location, source_rotation, source_scale = source.decompose()
    target_location, target_rotation, target_scale = target.decompose()
    if source_rotation.dot(target_rotation) < 0.0:
        target_rotation.negate()
    value = _smoothstep(factor)
    location = source_location.lerp(target_location, value)
    rotation = source_rotation.slerp(target_rotation, value)
    scale = source_scale.lerp(target_scale, value)
    return Matrix.LocRotScale(location, rotation, scale)


def _parent_chain_changed(
    timeline_name: str,
    source_objects: dict[str, dict],
    target_objects: dict[str, dict],
    visited: Optional[set[str]] = None,
) -> bool:
    source_state = source_objects.get(timeline_name)
    target_state = target_objects.get(timeline_name)
    if source_state is None or target_state is None:
        return False
    source_parent = source_state.get("parent")
    target_parent = target_state.get("parent")
    if source_parent != target_parent:
        return True
    if source_state.get("matrix_parent_inverse") != target_state.get(
        "matrix_parent_inverse",
    ):
        return True
    if not isinstance(source_parent, str):
        return False
    visited = set() if visited is None else visited
    if timeline_name in visited:
        return False
    visited.add(timeline_name)
    return _parent_chain_changed(
        source_parent,
        source_objects,
        target_objects,
        visited,
    )


def _apply_parent_transitions(
    obj_name_map: dict,
    source_objects: dict[str, dict],
    target_objects: Optional[dict[str, dict]],
    factor: float,
) -> None:
    if target_objects is None:
        return
    source_cache: dict[str, Matrix] = {}
    target_cache: dict[str, Matrix] = {}
    for timeline_name, obj in obj_name_map.items():
        if not _is_valid_obj(obj):
            continue
        source_state = source_objects.get(timeline_name)
        target_state = target_objects.get(timeline_name)
        if source_state is None or target_state is None:
            continue
        if not _parent_chain_changed(
            timeline_name,
            source_objects,
            target_objects,
        ):
            continue
        source_world = _recorded_world_matrix(
            timeline_name, source_objects, source_cache,
        )
        target_world = _recorded_world_matrix(
            timeline_name, target_objects, target_cache,
        )
        if source_world is None or target_world is None:
            continue
        try:
            obj.parent = None
            obj.matrix_parent_inverse = Matrix.Identity(4)
            obj.matrix_world = _interpolate_world_matrix(
                source_world, target_world, factor,
            )
        except (AttributeError, ReferenceError, RuntimeError, TypeError, ValueError):
            continue


@bpy.app.handlers.persistent
def _frame_handler(scene, depsgraph=None):
    """Evaluate visibility and mesh state deterministically for any frame."""
    state = get_state()
    if state is None or not _is_exact_owned_scene(scene):
        return
    timeline = state.get("timeline") or []
    if not timeline:
        return
    if len(_resolved_object_states) != len(timeline):
        return

    source_index, target_index, factor = _state_and_transition(
        scene.frame_current,
        timeline,
    )
    if source_index < 0 or source_index >= len(timeline):
        return
    obj_name_map = state.get("obj_name_map") or {}
    source_objects = _resolved_object_states[source_index]
    source_id = timeline[source_index].get("id", source_index)
    target_objects = (
        _resolved_object_states[target_index]
        if target_index is not None else None
    )

    for timeline_name, obj in obj_name_map.items():
        if not _is_valid_obj(obj):
            continue
        obj_state = source_objects.get(timeline_name)
        target_state = (
            target_objects.get(timeline_name)
            if target_objects is not None else None
        )
        if obj.type == 'LIGHT':
            relationship_state = obj_state or target_state
            if relationship_state is not None:
                parent_key = relationship_state.get("parent")
                parent = (
                    obj_name_map.get(parent_key)
                    if isinstance(parent_key, str) else None
                )
                if parent is not obj and (parent is None or _is_valid_obj(parent)):
                    obj.parent = parent
                    parent_inverse = relationship_state.get("matrix_parent_inverse")
                    if isinstance(parent_inverse, (list, tuple)) and len(parent_inverse) == 4:
                        try:
                            obj.matrix_parent_inverse = Matrix(parent_inverse)
                        except (TypeError, ValueError):
                            pass
            _apply_light_transition(
                obj,
                _light_transition_objects.get(timeline_name),
                obj_state,
                target_state,
                factor,
                transitioning=target_index is not None,
            )
            if target_index is None and obj_state is not None:
                recorded_world = _matrix_value(obj_state.get("matrix_world"))
                if recorded_world is not None:
                    try:
                        obj.matrix_world = recorded_world
                    except (
                        AttributeError,
                        ReferenceError,
                        RuntimeError,
                        TypeError,
                        ValueError,
                    ):
                        pass
            continue
        if obj_state is None and target_state is None:
            obj.hide_render = True
            obj.hide_viewport = True
            continue
        relationship_state = obj_state or target_state
        assert relationship_state is not None
        if obj.type != "MESH":
            obj.hide_render = not _state_visible(obj_state, "visible_render")
            obj.hide_viewport = not _state_visible(obj_state, "visible_viewport")
        parent_key = relationship_state.get("parent")
        parent = obj_name_map.get(parent_key) if isinstance(parent_key, str) else None
        if parent is not obj and (parent is None or _is_valid_obj(parent)):
            obj.parent = parent
            parent_inverse = relationship_state.get("matrix_parent_inverse")
            if isinstance(parent_inverse, (list, tuple)) and len(parent_inverse) == 4:
                try:
                    obj.matrix_parent_inverse = Matrix(parent_inverse)
                except (TypeError, ValueError):
                    pass
        if obj_state is not None:
            _apply_typed_object_state(obj, obj_state)
            if target_index is None:
                recorded_world = _matrix_value(obj_state.get("matrix_world"))
                if recorded_world is not None:
                    try:
                        obj.matrix_world = recorded_world
                    except (
                        AttributeError,
                        ReferenceError,
                        RuntimeError,
                        TypeError,
                        ValueError,
                    ):
                        pass

    target_id = (
        timeline[target_index].get("id", target_index)
        if target_index is not None else None
    )
    for timeline_name, obj in obj_name_map.items():
        if not _is_valid_obj(obj):
            continue
        assert obj is not None
        if obj.type != "MESH":
            continue
        obj_state = source_objects.get(timeline_name)
        target_state = (
            target_objects.get(timeline_name)
            if target_objects is not None else None
        )
        _evaluate_mesh_transition(
            obj,
            _mesh_carriers.get(timeline_name),
            timeline_name,
            obj_state,
            target_state,
            source_id,
            target_id,
            factor,
        )

    _apply_parent_transitions(
        obj_name_map,
        source_objects,
        target_objects,
        factor,
    )
    _apply_recorded_world_transition(
        scene,
        timeline[source_index],
        timeline[target_index] if target_index is not None else None,
        factor,
    )


@bpy.app.handlers.persistent
def _parent_frame_handler(scene, depsgraph=None):
    """Reapply renderer-owned world transforms after dependency evaluation."""
    state = get_state()
    if state is None or not _is_exact_owned_scene(scene):
        return
    timeline = state.get("timeline") or []
    if not timeline or len(_resolved_object_states) != len(timeline):
        return
    source_index, target_index, factor = _state_and_transition(
        scene.frame_current,
        timeline,
    )
    if target_index is None:
        return
    source_objects = _resolved_object_states[source_index]
    target_objects = _resolved_object_states[target_index]
    source_id = timeline[source_index].get("id", source_index)
    target_id = timeline[target_index].get("id", target_index)
    obj_name_map = state.get("obj_name_map") or {}
    _apply_parent_transitions(
        obj_name_map,
        source_objects,
        target_objects,
        factor,
    )
    # Blender evaluates object F-curves after frame_change_pre while rendering.
    # Apply Transform keyframes therefore overwrite the fixed source matrix set
    # by _frame_handler unless it is restored here, after dependency evaluation.
    for timeline_name, obj in obj_name_map.items():
        if not _is_valid_obj(obj) or obj.type != "MESH":
            continue
        source_state = source_objects.get(timeline_name)
        target_state = target_objects.get(timeline_name)
        if not _rebased_surface_is_stationary(
            source_state,
            target_state,
            source_id,
            target_id,
            timeline_name,
        ):
            continue
        _position_mesh_carriers(
            obj,
            _mesh_carriers.get(timeline_name),
            timeline_name,
            source_state,
            target_state,
            source_id,
            target_id,
        )


def _apply_typed_object_state(obj: bpy.types.Object, obj_state: dict) -> None:
    """Apply recorded non-mesh datablock settings at a state boundary."""
    if obj.type == 'LIGHT' and isinstance(obj_state.get("light"), dict):
        apply_light_state(obj.data, obj_state["light"])
    elif (
        obj.type == 'LIGHT_PROBE'
        and isinstance(obj_state.get("light_probe"), dict)
    ):
        apply_light_probe_state(obj.data, obj_state["light_probe"])


def _find_state_idx_for_frame(
    frame: float,
    camera_frames: list[dict],
    timeline: list[dict],
) -> int:
    """Find the last fully realized timeline state at ``frame``."""
    if not timeline:
        return -1
    active = 0
    for index, state in enumerate(timeline):
        if float(state.get("frame", index)) <= frame:
            active = index
        else:
            break
    return active


def _assign_mesh(obj: bpy.types.Object, mesh: bpy.types.Mesh) -> None:
    try:
        if not _same_id(obj.data, mesh):
            obj.data = mesh
    except (AttributeError, ReferenceError, RuntimeError) as exc:
        _logger.warning("Mesh swap failed for '%s': %s", obj.name, exc)


def _interpolate_vertices(
    mesh: bpy.types.Mesh,
    source: dict,
    target: dict,
    factor: float,
) -> None:
    left = source.get("vertices") or []
    right = target.get("vertices") or []
    if len(left) != len(right) or len(mesh.vertices) != len(left):
        return
    coordinates = [
        float(a) + (float(b) - float(a)) * factor
        for source_co, target_co in zip(left, right)
        for a, b in zip(source_co, target_co)
    ]
    try:
        mesh.vertices.foreach_set("co", coordinates)
        mesh.update()
    except (TypeError, ValueError, RuntimeError) as exc:
        _logger.warning("Vertex interpolation failed for '%s': %s", mesh.name, exc)


def _update_mesh(
    obj: bpy.types.Object,
    mesh_state: dict,
    timeline_name: str,
    state_id: Any,
) -> None:
    """Compatibility wrapper: select the immutable baked state mesh."""
    baked = _baked_meshes.get(state_id, {}).get(timeline_name)
    if baked is not None:
        _assign_mesh(obj, baked)
        _apply_object_material_bindings(obj, state_id, timeline_name)


# ---------------------------------------------------------------------------
# Handler/timer lifecycle

def _remove_matching_handler(handler_list: Any, function: Any) -> None:
    for candidate in list(handler_list):
        if candidate is function or (
            getattr(candidate, "__module__", None) == __name__
            and getattr(candidate, "__name__", None) == function.__name__
        ):
            try:
                handler_list.remove(candidate)
            except ValueError:
                pass


def _register_handlers() -> None:
    global _handler_registered
    specs = (
        ("frame_change_pre", _frame_handler),
        ("frame_change_post", _parent_frame_handler),
        ("render_complete", _render_complete_handler),
        ("render_cancel", _render_cancel_handler),
    )
    for handler_name, function in specs:
        handler_list = getattr(bpy.app.handlers, handler_name)
        _remove_matching_handler(handler_list, function)
        handler_list.append(function)
        _HANDLER_FUNCS[function] = handler_name
    _handler_registered = True


def _unregister_handlers() -> None:
    global _handler_registered
    specs = (
        ("frame_change_pre", _frame_handler),
        ("frame_change_post", _parent_frame_handler),
        ("render_complete", _render_complete_handler),
        ("render_cancel", _render_cancel_handler),
    )
    for handler_name, function in specs:
        _remove_matching_handler(getattr(bpy.app.handlers, handler_name), function)
    for function, handler_name in list(_HANDLER_FUNCS.items()):
        try:
            getattr(bpy.app.handlers, handler_name).remove(function)
        except ValueError:
            pass
    _HANDLER_FUNCS.clear()
    _handler_registered = False


def _cancel_deferred_cleanup() -> None:
    global _cleanup_scheduled
    try:
        if bpy.app.timers.is_registered(_deferred_cleanup):
            bpy.app.timers.unregister(_deferred_cleanup)
    except (AttributeError, ValueError, RuntimeError):
        pass
    _cleanup_scheduled = False


def _schedule_cleanup(scene: Any) -> None:
    global _cleanup_scheduled
    if _cleanup_scheduled or not _is_exact_owned_scene(scene):
        return
    try:
        if not bpy.app.timers.is_registered(_deferred_cleanup):
            bpy.app.timers.register(_deferred_cleanup, first_interval=0.0)
        _cleanup_scheduled = True
    except (AttributeError, ValueError, RuntimeError) as exc:
        _logger.warning("Could not defer render cleanup: %s", exc)


@bpy.app.handlers.persistent
def _render_complete_handler(scene, depsgraph=None):
    _schedule_cleanup(scene)


@bpy.app.handlers.persistent
def _render_cancel_handler(scene, depsgraph=None):
    _schedule_cleanup(scene)


def _deferred_cleanup():
    global _cleanup_scheduled
    _cleanup_scheduled = False
    cleanup_render()
    return None
