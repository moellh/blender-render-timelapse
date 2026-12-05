"""Interactive state history, branching navigation, and viewport previews.

The history panel uses the recorder's existing state tree. A state button
restores the tracked Blender scene, while the image button changes only the
persistent preview. Blender sidebar layouts do not expose reliable pointer
hover callbacks. The selected row and the lowest visible scrolled row drive
the persistent preview instead.
"""

from __future__ import annotations

import os
from typing import Any, Optional

import bpy
from bpy.app.handlers import persistent
from mathutils import Matrix

from .log import get_logger


_logger = get_logger()
_registered = False
_syncing = False
_active_source_key = None
_branch_choices: dict[tuple[Any, int], int] = {}
_loaded_current_ids: dict[Any, int] = {}
_pending_previews: list[tuple[Any, int]] = []
_preview_capture_failures: dict[tuple[int, int], int] = {}
_preview_collection = None
_preview_icon_paths: dict[str, str] = {}
_draw_handle = None
_capture_in_progress = False
_drawn_tail_candidates: dict[int, tuple[int, int]] = {}
_visible_tails: dict[int, int] = {}
_pending_visible_tails: dict[int, int] = {}
_last_live_current: dict[int, tuple[Any, Any]] = {}

_DRAW_REGISTRY_KEY = "_render_timelapse_history_draw_handler"
_HISTORY_KEY_PROP = "_render_timelapse_history_key"
_HISTORY_OWNER_PROP = "_render_timelapse_history_owner"
_HISTORY_CREATED_PROP = "_render_timelapse_history_created"
_TEMP_RENDER_SCENE = "__rtl_render__"
_THUMBNAIL_MAX_WIDTH = 960
_THUMBNAIL_MAX_HEIGHT = 720
_THUMBNAIL_JPEG_QUALITY = 72
_MAX_PREVIEW_CAPTURE_FAILURES = 12
_PREVIEW_UI_UNIT = 20.0
_PREVIEW_MAX_LOGICAL_WIDTH = 720.0
_PREVIEW_HORIZONTAL_INSET = 20.0


def _node_value(node: Any, name: str, default=None):
    if isinstance(node, dict):
        return node.get(name, default)
    return getattr(node, name, default)


def _node_id(node: Any) -> Optional[int]:
    value = _node_value(node, "id")
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _history_source() -> Optional[dict]:
    """Return the live recorder or the currently loaded recording."""
    from .tracking.recorder import get_recorder

    recorder = get_recorder()
    if (
        recorder.recording
        or recorder._compressing
        or recorder._completion_pending
    ):
        return _live_source(recorder)

    try:
        from .rendering import get_state

        loaded = get_state()
    except (ImportError, ReferenceError, RuntimeError):
        loaded = None
    data = loaded.get("data") if loaded else None
    tree = data.get("state_tree") if isinstance(data, dict) else None
    nodes = tree.get("nodes") if isinstance(tree, dict) else None
    if isinstance(nodes, list) and nodes:
        path = loaded.get("recording_path", "")
        key = (
            "loaded",
            os.path.abspath(path) if path else id(data),
            data.get("save_time"),
        )
        default_current = tree.get("current_id")
        current = _loaded_current_ids.get(key, default_current)
        return _make_source(
            kind="loaded",
            key=key,
            nodes=nodes,
            current_id=current,
            start_time=data.get("start_time", 0.0),
            data=data,
            recorder=None,
            recording_dir=loaded.get("recording_dir", ""),
        )

    if recorder.state_tree.nodes:
        return _live_source(recorder)
    return None


def _live_source(recorder) -> dict:
    key = ("live", id(recorder.state_tree), recorder.start_time)
    return _make_source(
        kind="live",
        key=key,
        nodes=recorder.state_tree.nodes,
        current_id=recorder.state_tree.current_id,
        start_time=recorder.start_time,
        data=None,
        recorder=recorder,
        recording_dir=os.path.dirname(recorder.output_path or recorder.data_dir),
    )


def _make_source(
    *,
    kind: str,
    key: Any,
    nodes: list,
    current_id: Any,
    start_time: float,
    data: Optional[dict],
    recorder: Any,
    recording_dir: str,
) -> dict:
    node_map = {
        node_id: node
        for node in nodes
        if (node_id := _node_id(node)) is not None
    }
    children: dict[int, list[int]] = {node_id: [] for node_id in node_map}
    for node_id, node in node_map.items():
        parent = _node_value(node, "parent_id")
        if parent in children and node_id not in children[parent]:
            children[parent].append(node_id)
    for node_id, node in node_map.items():
        for child in _node_value(node, "child_ids", ()) or ():
            if child in node_map and child not in children[node_id]:
                children[node_id].append(child)
    return {
        "kind": kind,
        "key": key,
        "nodes": nodes,
        "node_map": node_map,
        "children": children,
        "current_id": current_id,
        "start_time": start_time,
        "data": data,
        "recorder": recorder,
        "recording_dir": os.path.abspath(recording_dir or "."),
    }


def _is_descendant(source: dict, ancestor_id: int, node_id: Any) -> bool:
    visited = set()
    while node_id in source["node_map"] and node_id not in visited:
        if node_id == ancestor_id:
            return True
        visited.add(node_id)
        node_id = _node_value(source["node_map"][node_id], "parent_id")
    return False


def visible_branch(source: dict) -> list[int]:
    """Return the selected root to leaf path for a history source."""
    node_map = source["node_map"]
    if not node_map:
        return []
    roots = sorted(
        node_id
        for node_id, node in node_map.items()
        if _node_value(node, "parent_id") not in node_map
    )
    if not roots:
        return []
    current_id = source.get("current_id")
    root = next(
        (item for item in roots if _is_descendant(source, item, current_id)),
        roots[0],
    )
    path = []
    visited = set()
    node_id = root
    while node_id in node_map and node_id not in visited:
        visited.add(node_id)
        path.append(node_id)
        children = source["children"].get(node_id, [])
        if not children:
            break
        selected = _branch_choices.get((source["key"], node_id))
        if selected not in children:
            selected = next(
                (
                    child
                    for child in children
                    if _is_descendant(source, child, current_id)
                ),
                children[-1],
            )
        node_id = selected
    return path


def _format_time(node: Any, source: dict) -> str:
    try:
        elapsed = max(
            0.0,
            float(_node_value(node, "timestamp", _node_value(node, "t", 0.0)))
            - float(source.get("start_time") or 0.0),
        )
    except (TypeError, ValueError):
        elapsed = 0.0
    minutes, seconds = divmod(elapsed, 60.0)
    if minutes >= 1.0:
        return f"{int(minutes):02d}:{seconds:04.1f}"
    return f"{seconds:04.1f}s"


def _state_label(node: Any, source: dict) -> str:
    node_id = _node_id(node)
    if _node_value(node, "parent_id") is None:
        return f"State {node_id}  Initial  {_format_time(node, source)}"
    scene_changes = _node_value(node, "scene", {}) or {}
    object_changes = _node_value(node, "objects", {}) or {}
    labels = []
    if object_changes:
        removed = sum(
            1 for name in object_changes if str(name).endswith("_removed"))
        changed = len(object_changes) - removed
        if changed:
            labels.append(f"{changed} object" + ("s" if changed != 1 else ""))
        if removed:
            labels.append(f"{removed} removed")
    if scene_changes:
        labels.append("scene")
    summary = ", ".join(labels) if labels else "state"
    return f"State {node_id}  {summary}  {_format_time(node, source)}"


def _scene_pointer(scene) -> int:
    try:
        return scene.as_pointer()
    except (AttributeError, ReferenceError, RuntimeError):
        return 0


def sync_scene(scene) -> bool:
    """Synchronize one scene's UIList with the selected history branch."""
    global _syncing, _active_source_key
    if scene is None or not hasattr(scene, "rtl_history_items"):
        return False
    source = _history_source()
    path = visible_branch(source) if source else []
    source_key = source["key"] if source else None
    current = source.get("current_id") if source else None
    desired = [
        (node_id, _state_label(source["node_map"][node_id], source))
        for node_id in path
    ]
    existing = [
        (item.node_id, item.label)
        for item in scene.rtl_history_items
    ]
    source_changed = source_key != _active_source_key
    scene_pointer = _scene_pointer(scene)
    live_recording = bool(
        source
        and source["kind"] == "live"
        and source["recorder"].recording
    )
    live_position = (source_key, current)
    follow_live = bool(
        live_recording
        and current in path
        and _last_live_current.get(scene_pointer) != live_position
    )
    if live_recording:
        _last_live_current[scene_pointer] = live_position
    else:
        _last_live_current.pop(scene_pointer, None)
    preview_changed = (
        follow_live and scene.rtl_history_preview_id != current
    )
    selected_id = (
        current if follow_live else scene.rtl_history_preview_id
    )
    desired_index = path.index(selected_id) if selected_id in path else 0
    index_changed = scene.rtl_history_index != desired_index
    if (
        existing == desired
        and not source_changed
        and not preview_changed
        and not index_changed
    ):
        return False

    _syncing = True
    try:
        if existing != desired:
            scene.rtl_history_items.clear()
            for node_id, label in desired:
                item = scene.rtl_history_items.add()
                item.node_id = node_id
                item.label = label
        if follow_live:
            scene.rtl_history_preview_id = int(current)
        elif source_changed or scene.rtl_history_preview_id not in path:
            scene.rtl_history_preview_id = (
                int(current) if current in path else (path[0] if path else -1)
            )
        selected_id = scene.rtl_history_preview_id
        scene.rtl_history_index = (
            path.index(selected_id) if selected_id in path else 0
        )
        _active_source_key = source_key
    finally:
        _syncing = False
    return True


def _history_index_changed(scene, _context):
    if _syncing:
        return
    index = int(getattr(scene, "rtl_history_index", -1))
    items = getattr(scene, "rtl_history_items", ())
    if 0 <= index < len(items):
        scene.rtl_history_preview_id = items[index].node_id


def _tag_view3d_redraws() -> None:
    try:
        manager = bpy.context.window_manager
        windows = tuple(manager.windows) if manager is not None else ()
        for window in windows:
            screen = window.screen
            if screen is None:
                continue
            for area in screen.areas:
                if area.type == "VIEW_3D":
                    area.tag_redraw()
    except (AttributeError, ReferenceError, RuntimeError):
        pass


def reset_session(recorder=None) -> None:
    """Drop runtime previews when a new recording session begins."""
    global _active_source_key
    if recorder is None:
        _pending_previews.clear()
        _preview_capture_failures.clear()
    else:
        _pending_previews[:] = [
            entry for entry in _pending_previews if entry[0] is not recorder
        ]
        recorder_key = id(recorder)
        for key in tuple(_preview_capture_failures):
            if key[0] == recorder_key:
                _preview_capture_failures.pop(key, None)
        recorder._history_preview_event.set()
    _active_source_key = None
    _drawn_tail_candidates.clear()
    _visible_tails.clear()
    _pending_visible_tails.clear()
    _last_live_current.clear()
    _clear_preview_icons()
    _tag_view3d_redraws()


def _can_capture_previews() -> bool:
    if bpy.app.background:
        return False
    try:
        manager = bpy.context.window_manager
        return any(
            area.type == "VIEW_3D"
            for window in tuple(manager.windows) if manager is not None
            for area in window.screen.areas
        )
    except (AttributeError, ReferenceError, RuntimeError):
        return False


def queue_state_preview(recorder, node_id: int) -> None:
    """Capture one state now or queue it until a GPU context is available."""
    if (
        not recorder.recording
        or recorder.state_tree.is_restoring
    ):
        return
    # A newly recorded branch becomes the active History path even in
    # background mode, where no thumbnail can be captured.
    _select_branch_to_node(_live_source(recorder), int(node_id))
    if not _can_capture_previews():
        return
    entry = (recorder, int(node_id))
    # Once a newer state exists, an uncaptured older state can no longer be
    # represented honestly by the live viewport. Leave its preview empty
    # instead of attaching a misleading image of the newer scene.
    discarded = [
        pending
        for pending in _pending_previews
        if pending[0] is recorder and pending != entry
    ]
    _pending_previews[:] = [
        pending
        for pending in _pending_previews
        if pending[0] is not recorder or pending == entry
    ]
    for _discarded_recorder, discarded_id in discarded:
        _preview_capture_failures.pop((id(recorder), discarded_id), None)
    if entry not in _pending_previews:
        _pending_previews.append(entry)
        recorder._history_preview_event.clear()
    # State commits run on Blender's main thread after dependency-graph work
    # has settled. Capture immediately so a later state cannot be mistaken
    # for this node when several edits happen between UI timer ticks.
    _capture_draw_callback()
    _tag_view3d_redraws()


def _thumbnail_pixels(buffer, width: int, height: int):
    """Return a centered square crop suitable for Blender's square icon UI."""
    crop_size = max(1, min(width, height))
    crop_x = max(0, (width - crop_size) // 2)
    crop_y = max(0, (height - crop_size) // 2)
    target_size = max(1, min(
        crop_size,
        _THUMBNAIL_MAX_WIDTH,
        _THUMBNAIL_MAX_HEIGHT,
    ))
    try:
        buffer.dimensions = width * height * 4
    except (AttributeError, TypeError, ValueError):
        pass
    if width == height == target_size:
        values = buffer.to_list() if hasattr(buffer, "to_list") else buffer
        return (
            target_size,
            target_size,
            [float(value) / 255.0 for value in values],
        )
    pixels = [0.0] * (target_size * target_size * 4)
    out = 0
    for target_y in range(target_size):
        source_y = crop_y + min(
            crop_size - 1,
            int(target_y * crop_size / target_size),
        )
        for target_x in range(target_size):
            source_x = crop_x + min(
                crop_size - 1,
                int(target_x * crop_size / target_size),
            )
            source = (source_y * width + source_x) * 4
            for channel in range(4):
                pixels[out] = float(buffer[source + channel]) / 255.0
                out += 1
    return target_size, target_size, pixels


def _preview_viewport():
    """Return the most recently used viewport and its drawable region."""
    from .tracking import viewport as viewport_tracking

    selected = viewport_tracking._select_viewport()
    if selected is None:
        raise RuntimeError("3D viewport context is unavailable")
    window, _screen, area, region_data = selected
    space = area.spaces.active
    regions = [region for region in area.regions if region.type == "WINDOW"]
    if not regions:
        raise RuntimeError("3D viewport region is unavailable")
    region = max(regions, key=lambda item: item.width * item.height)
    scene = getattr(window, "scene", None) or bpy.context.scene
    view_layer = getattr(window, "view_layer", None) or bpy.context.view_layer
    return scene, view_layer, space, region, region_data


def _clean_viewport_buffer(viewport, width: int, height: int):
    """Draw the current 3D view without overlays into an offscreen buffer."""
    import gpu

    scene, view_layer, space, region, region_data = viewport

    overlay = getattr(space, "overlay", None)
    shading = getattr(space, "shading", None)
    show_overlays = getattr(overlay, "show_overlays", None)
    show_gizmo = getattr(space, "show_gizmo", None)
    shading_type = getattr(shading, "type", None)
    material_shading = False
    offscreen = gpu.types.GPUOffScreen(width, height)
    try:
        if show_overlays is not None:
            overlay.show_overlays = False
        if show_gizmo is not None:
            space.show_gizmo = False
        if shading_type is not None:
            try:
                shading.type = "MATERIAL"
                material_shading = True
            except (AttributeError, RuntimeError, TypeError, ValueError):
                pass
        with offscreen.bind():
            offscreen.draw_view3d(
                scene,
                view_layer,
                space,
                region,
                region_data.view_matrix,
                region_data.window_matrix,
                do_color_management=True,
                draw_background=True,
            )
            framebuffer = gpu.state.active_framebuffer_get()
            return framebuffer.read_color(
                0, 0, width, height, 4, 0, "UBYTE")
    finally:
        if show_overlays is not None:
            overlay.show_overlays = show_overlays
        if show_gizmo is not None:
            space.show_gizmo = show_gizmo
        if material_shading:
            try:
                shading.type = shading_type
            except (AttributeError, ReferenceError, RuntimeError, TypeError):
                pass
        offscreen.free()


def _save_viewport_thumbnail(filepath: str) -> None:
    viewport = _preview_viewport()
    region = viewport[3]
    source_width = int(getattr(region, "width", 0))
    source_height = int(getattr(region, "height", 0))
    if source_width < 2 or source_height < 2:
        raise RuntimeError("3D viewport region is unavailable")
    scale = min(
        _THUMBNAIL_MAX_WIDTH / source_width,
        _THUMBNAIL_MAX_HEIGHT / source_height,
    )
    thumb_width = max(2, int(round(source_width * scale)))
    thumb_height = max(2, int(round(source_height * scale)))
    buffer = _clean_viewport_buffer(viewport, thumb_width, thumb_height)
    image_width, image_height, pixels = _thumbnail_pixels(
        buffer, thumb_width, thumb_height)
    os.makedirs(os.path.dirname(filepath), exist_ok=True)
    image = bpy.data.images.new(
        "__rtl_history_capture__",
        width=image_width,
        height=image_height,
        alpha=False,
        float_buffer=False,
    )
    try:
        try:
            image.colorspace_settings.name = "sRGB"
        except (TypeError, ValueError):
            pass
        image.pixels.foreach_set(pixels)
        image.filepath_raw = filepath
        image.file_format = "JPEG"
        image.save(
            filepath=filepath,
            quality=_THUMBNAIL_JPEG_QUALITY,
            save_copy=True,
        )
    finally:
        bpy.data.images.remove(image)


def _preview_relative_path(recorder, node_id: int) -> tuple[str, str]:
    directory = recorder._previews_dir or os.path.join(
        recorder.data_dir, "previews")
    absolute = os.path.join(directory, f"state_{node_id:06d}.jpg")
    base = os.path.dirname(recorder.output_path) or recorder.data_dir
    return absolute, os.path.relpath(absolute, base)


def _finish_pending_preview(recorder, node_id: int) -> None:
    """Remove one capture request and release finalization when appropriate."""
    try:
        _pending_previews.remove((recorder, node_id))
    except ValueError:
        pass
    _preview_capture_failures.pop((id(recorder), node_id), None)
    if not any(entry[0] is recorder for entry in _pending_previews):
        recorder._history_preview_event.set()


def _capture_draw_callback() -> None:
    """Capture one queued state from a timer with a valid GPU context."""
    global _capture_in_progress
    if not _pending_previews:
        return
    if _capture_in_progress:
        return
    pending = None
    for recorder, node_id in list(_pending_previews):
        if recorder.state_tree.is_restoring:
            continue
        node = recorder.state_tree._find_node(node_id)
        if node is None:
            _finish_pending_preview(recorder, node_id)
            continue
        pending = (recorder, node_id, node)
        break
    if pending is None:
        return

    recorder, node_id, node = pending
    filepath, relative = _preview_relative_path(recorder, node_id)
    previous_restoring = recorder.state_tree.is_restoring
    try:
        _capture_in_progress = True
        # Creating and saving the temporary Blender Image can notify the
        # dependency graph. It is a UI artifact, not a recorded scene edit.
        recorder.state_tree.is_restoring = True
        _save_viewport_thumbnail(filepath)
        recorder._track_recording_file(filepath)
        node.preview = relative
        _invalidate_preview_icon(filepath)
        _finish_pending_preview(recorder, node_id)
        # Keep capture work bounded. A timer call handles the next queued
        # state if an earlier GPU-context failure left more than one pending.
        _tag_view3d_redraws()
    except (OSError, RuntimeError, SystemError, TypeError, ValueError):
        key = (id(recorder), node_id)
        failures = _preview_capture_failures.get(key, 0) + 1
        _preview_capture_failures[key] = failures
        if failures >= _MAX_PREVIEW_CAPTURE_FAILURES:
            _logger.warning(
                "Giving up viewport preview for state %d after %d attempts",
                node_id,
                failures,
            )
            _finish_pending_preview(recorder, node_id)
        else:
            _logger.debug("Viewport history capture failed", exc_info=True)
    finally:
        recorder.state_tree.is_restoring = previous_restoring
        _capture_in_progress = False


def _preview_path(source: dict, node: Any) -> str:
    value = _node_value(node, "preview")
    if not isinstance(value, str) or not value:
        return ""
    if os.path.isabs(value):
        return value
    return os.path.abspath(os.path.join(source["recording_dir"], value))


def _ensure_preview_collection():
    global _preview_collection
    if _preview_collection is None:
        import bpy.utils.previews

        _preview_collection = bpy.utils.previews.new()
    return _preview_collection


def _invalidate_preview_icon(filepath: str) -> None:
    collection = _preview_collection
    key = os.path.abspath(filepath)
    if collection is not None and key in collection:
        try:
            del collection[key]
        except KeyError:
            pass
    _preview_icon_paths.pop(key, None)


def _preview_icon_id(source: dict, node: Any) -> int:
    filepath = _preview_path(source, node)
    if not filepath or not os.path.isfile(filepath):
        return 0
    key = os.path.abspath(filepath)
    collection = _ensure_preview_collection()
    if key not in collection:
        try:
            collection.load(key, key, "IMAGE")
            _preview_icon_paths[key] = key
        except (KeyError, OSError, RuntimeError):
            return 0
    try:
        return int(collection[key].icon_id)
    except (KeyError, ReferenceError, RuntimeError):
        return 0


def _preview_display_scale(region_width: int, ui_scale: float) -> float:
    """Return an icon scale that fits the preview in the sidebar."""
    ui_scale = max(0.25, float(ui_scale))
    available_width = max(
        80.0,
        min(
            _PREVIEW_MAX_LOGICAL_WIDTH,
            float(region_width) / ui_scale - _PREVIEW_HORIZONTAL_INSET,
        ),
    )
    return available_width / _PREVIEW_UI_UNIT


def _clear_preview_icons() -> None:
    global _preview_collection
    if _preview_collection is not None:
        try:
            import bpy.utils.previews

            bpy.utils.previews.remove(_preview_collection)
        except (KeyError, RuntimeError):
            pass
    _preview_collection = None
    _preview_icon_paths.clear()


def _render_pipeline_active() -> bool:
    try:
        from .rendering import render_job
        from .rendering.controller import render_active

        return render_active() or render_job.is_active()
    except (ImportError, ReferenceError, RuntimeError):
        return False


def _resolved_state(source: dict, node_id: int) -> tuple[dict, dict]:
    if source["kind"] == "live":
        tree = source["recorder"].state_tree
        scene = tree._resolve_prev_scene(node_id)
        objects = tree._resolve_prev_objects(node_id)
        return (
            dict(scene),
            {
                name: dict(values)
                for name, values in objects.items()
                if isinstance(values, dict)
            },
        )

    from .rendering import loader

    data = source["data"]
    data_view = dict(data)
    tree_view = dict(data.get("state_tree") or {})
    tree_view["current_id"] = node_id
    data_view["state_tree"] = tree_view
    previous_dir = loader._recording_dir
    try:
        loader._recording_dir = source["recording_dir"]
        timeline = loader.build_active_timeline(data_view)
    finally:
        loader._recording_dir = previous_dir
    if not timeline or timeline[-1].get("id") != node_id:
        raise RuntimeError(f"Could not resolve state {node_id}")
    state = timeline[-1]
    objects = {
        key: value
        for key, value in (state.get("objects") or {}).items()
        if not key.endswith("_removed") and isinstance(value, dict)
    }
    return dict(state.get("scene") or {}), {
        name: dict(values) for name, values in objects.items()
    }


def _mark_history_owned(datablock: Any) -> Any:
    try:
        datablock[_HISTORY_OWNER_PROP] = True
    except (AttributeError, ReferenceError, TypeError):
        pass
    return datablock


def _is_history_owned(datablock: Any) -> bool:
    try:
        return bool(datablock.get(_HISTORY_OWNER_PROP))
    except (AttributeError, ReferenceError, TypeError):
        return False


def _expected_object_type(state: dict) -> str:
    if isinstance(state.get("mesh"), dict):
        return "MESH"
    data_type = str(state.get("data_type") or "EMPTY")
    if data_type in {"LIGHT", "LIGHT_PROBE", "CAMERA", "EMPTY"}:
        return data_type
    return data_type


def _object_matches_state(obj, state: dict) -> bool:
    expected = _expected_object_type(state)
    if expected == "EMPTY":
        return obj.data is None
    return obj.type == expected


def _live_objects_by_key(scene, source: dict, object_states: dict) -> dict:
    result = {}
    recorder = source.get("recorder")
    uid_keys = dict(getattr(recorder, "_object_keys_by_uid", {}))
    for obj in scene.objects:
        try:
            key = obj.get(_HISTORY_KEY_PROP)
        except (AttributeError, ReferenceError, TypeError):
            key = None
        if key not in object_states:
            key = uid_keys.get(int(obj.session_uid))
        if key in object_states and key not in result:
            result[key] = obj

    aliases: dict[tuple[str, str], list[str]] = {}
    for key, state in object_states.items():
        aliases.setdefault(
            (str(state.get("name") or key), _expected_object_type(state)),
            [],
        ).append(key)
    for obj in scene.objects:
        if obj in result.values():
            continue
        candidates = aliases.get((obj.name_full, obj.type), [])
        candidates = [key for key in candidates if key not in result]
        if len(candidates) == 1:
            result[candidates[0]] = obj
    return result


def _new_object_data(state: dict, key: str):
    expected = _expected_object_type(state)
    name = str(state.get("data_name") or f"{key}Data")
    if expected == "MESH":
        return _mark_history_owned(bpy.data.meshes.new(name))
    if expected == "LIGHT":
        light = state.get("light") or {}
        return _mark_history_owned(bpy.data.lights.new(
            name, type=light.get("light_type", "POINT")))
    if expected == "LIGHT_PROBE":
        probe = state.get("light_probe") or {}
        probe_type = probe.get("probe_type", "SPHERE")
        try:
            return _mark_history_owned(
                bpy.data.lightprobes.new(name, type=probe_type))
        except (TypeError, ValueError):
            return _mark_history_owned(
                bpy.data.lightprobes.new(name, type="SPHERE"))
    if expected == "CAMERA":
        return _mark_history_owned(bpy.data.cameras.new(name))
    return None


def _create_live_object(scene, key: str, state: dict):
    name = str(state.get("name") or key)
    obj = bpy.data.objects.new(name, _new_object_data(state, key))
    obj[_HISTORY_KEY_PROP] = key
    obj[_HISTORY_CREATED_PROP] = True
    scene.collection.objects.link(obj)
    return obj


def _set_object_mesh(obj, state: dict, key: str) -> None:
    from .rendering.scene import _restore_mesh_layers

    mesh_state = state.get("mesh")
    if not isinstance(mesh_state, dict):
        return
    mesh = _mark_history_owned(bpy.data.meshes.new(
        str(state.get("data_name") or f"{key}Mesh")))
    mesh.from_pydata(
        mesh_state.get("vertices") or [],
        mesh_state.get("edges") or [],
        mesh_state.get("faces") or [],
    )
    mesh.update()
    mesh.validate()
    _restore_mesh_layers(mesh, mesh_state)
    obj.data = mesh


def _material_from_slot(
    slot: Any,
    materials: dict,
    assets: dict,
    recording_dir: str,
    material_cache: dict,
    image_cache: dict,
):
    from .materials import build_material

    if not isinstance(slot, dict):
        if isinstance(slot, str):
            return bpy.data.materials.get(slot)
        return None
    identity = next((
        slot.get(name)
        for name in ("snapshot", "id", "ref", "hash", "digest")
        if isinstance(slot.get(name), str)
    ), None)
    entry = materials.get(identity) if identity else None
    if isinstance(entry, dict) and identity:
        return build_material(
            identity,
            entry,
            assets=assets,
            recording_dir=recording_dir,
            material_cache=material_cache,
            image_cache=image_cache,
            own=_mark_history_owned,
        )
    name = slot.get("name") or slot.get("datablock")
    return bpy.data.materials.get(name) if isinstance(name, str) else None


def _set_object_materials(
    obj,
    state: dict,
    source: dict,
    material_cache: dict,
    image_cache: dict,
) -> None:
    from .rendering.scene import _restore_face_material_indices

    data = obj.data
    if data is None or not hasattr(data, "materials"):
        return
    data.materials.clear()
    slots = state.get("material_slots") or []
    raw = source.get("data") or {}
    materials = (
        raw.get("materials", {})
        if source["kind"] == "loaded"
        else source["recorder"]._material_library
    )
    assets = (
        raw.get("assets", {})
        if source["kind"] == "loaded"
        else source["recorder"]._assets
    )
    for index, slot in enumerate(slots):
        material = _material_from_slot(
            slot,
            materials,
            assets,
            source["recording_dir"],
            material_cache,
            image_cache,
        )
        link = slot.get("link", "DATA") if isinstance(slot, dict) else "DATA"
        data.materials.append(None if link == "OBJECT" else material)
        if link == "OBJECT" and index < len(obj.material_slots):
            obj.material_slots[index].link = "OBJECT"
            obj.material_slots[index].material = material
    mesh_state = state.get("mesh")
    if isinstance(mesh_state, dict) and obj.type == "MESH":
        _restore_face_material_indices(obj.data, mesh_state)


def _set_object_state(
    obj,
    key: str,
    state: dict,
    source: dict,
    material_cache: dict,
    image_cache: dict,
) -> None:
    from .rendering.scene import (
        _set_obj_transforms,
        _set_obj_visibility,
        apply_light_probe_state,
        apply_light_state,
    )

    obj[_HISTORY_KEY_PROP] = key
    obj.name = str(state.get("name") or key)
    if isinstance(state.get("mesh"), dict):
        _set_object_mesh(obj, state, key)
    elif obj.type == "LIGHT":
        if obj.data.users > 1:
            obj.data = _mark_history_owned(obj.data.copy())
        apply_light_state(obj.data, state.get("light") or {})
    elif obj.type == "LIGHT_PROBE":
        if obj.data.users > 1:
            obj.data = _mark_history_owned(obj.data.copy())
        apply_light_probe_state(obj.data, state.get("light_probe") or {})
    _set_obj_transforms(obj, state)
    _set_obj_visibility(obj, state)
    _set_object_materials(
        obj, state, source, material_cache, image_cache)
    for modifier in tuple(obj.modifiers):
        obj.modifiers.remove(modifier)


def _set_object_modifiers(objects: dict, states: dict) -> None:
    from .rendering.scene import _apply_modifiers

    display_aliases = {
        str(state.get("name") or key): key
        for key, state in states.items()
    }
    for key, obj in objects.items():
        state = states[key]
        if state.get("mesh_is_evaluated", False):
            continue
        _apply_modifiers(
            obj,
            state.get("modifiers") or [],
            objects,
            display_aliases,
        )


def _collection_in_scene(scene, collection) -> bool:
    if collection == scene.collection:
        return True
    stack = list(scene.collection.children)
    visited = set()
    while stack:
        item = stack.pop()
        pointer = item.as_pointer()
        if pointer in visited:
            continue
        if item == collection:
            return True
        visited.add(pointer)
        stack.extend(item.children)
    return False


def _set_object_collections(scene, obj, state: dict) -> None:
    names = [
        str(name) for name in (state.get("collections") or []) if name
    ]
    desired = []
    for name in names:
        collection = bpy.data.collections.get(name)
        if collection is None:
            collection = bpy.data.collections.new(name)
        if not _collection_in_scene(scene, collection):
            scene.collection.children.link(collection)
        desired.append(collection)
    if not desired:
        desired = [scene.collection]
    for collection in tuple(obj.users_collection):
        if collection not in desired:
            collection.objects.unlink(obj)
    for collection in desired:
        if obj.name not in collection.objects:
            collection.objects.link(obj)


def _set_parent_relationships(objects: dict, states: dict) -> None:
    for obj in objects.values():
        obj.parent = None
    for key, obj in objects.items():
        state = states[key]
        parent = objects.get(state.get("parent"))
        if parent is not None and parent is not obj:
            obj.parent = parent
        inverse = state.get("matrix_parent_inverse")
        if isinstance(inverse, (list, tuple)) and len(inverse) == 4:
            try:
                obj.matrix_parent_inverse = Matrix(inverse)
            except (TypeError, ValueError):
                pass
    for key, obj in objects.items():
        matrix = states[key].get("matrix_world")
        if isinstance(matrix, (list, tuple)) and len(matrix) == 4:
            try:
                obj.matrix_world = Matrix(matrix)
            except (TypeError, ValueError):
                pass


def _apply_scene_state(scene, values: dict, source: dict) -> None:
    cursor = values.get("cursor")
    if isinstance(cursor, (list, tuple)) and len(cursor) == 3:
        scene.cursor.location = cursor
    if values.get("frame") is not None:
        scene.frame_set(int(values["frame"]))
    resolution = values.get("resolution")
    if isinstance(resolution, (list, tuple)) and len(resolution) == 3:
        scene.render.resolution_x = int(resolution[0])
        scene.render.resolution_y = int(resolution[1])
        scene.render.resolution_percentage = int(resolution[2])
    engine = values.get("render_engine")
    if isinstance(engine, str):
        try:
            scene.render.engine = engine
        except (TypeError, ValueError):
            pass

    world_state = values.get("world")
    if not isinstance(world_state, dict):
        color = values.get("world_color")
        if scene.world is not None and isinstance(color, (list, tuple)):
            scene.world.color = color[:3]
        return
    from .rendering.scene import apply_recorded_world_state

    if scene.world is None:
        scene.world = _mark_history_owned(bpy.data.worlds.new("History World"))
    elif scene.world.users > 1:
        scene.world = _mark_history_owned(scene.world.copy())
    raw = source.get("data") or {}
    assets = (
        raw.get("assets", {})
        if source["kind"] == "loaded"
        else source["recorder"]._assets
    )
    images = {}
    background = apply_recorded_world_state(
        scene.world,
        world_state,
        assets=assets,
        recording_dir=source["recording_dir"],
        image_cache=images,
    )
    for image in images.values():
        _mark_history_owned(image)
    if background is not None:
        color = world_state.get("background_color") or world_state.get("color")
        if isinstance(color, (list, tuple)) and len(color) in {3, 4}:
            background.inputs["Color"].default_value = (
                tuple(color) + (1.0,) if len(color) == 3 else color)
        if world_state.get("background_strength") is not None:
            background.inputs["Strength"].default_value = max(
                0.0, float(world_state["background_strength"]))


def _set_selection_and_mode(context, objects: dict, scene_state: dict) -> None:
    for obj in context.scene.objects:
        try:
            obj.select_set(False)
        except (ReferenceError, RuntimeError):
            pass
    for key in scene_state.get("selected_objects") or []:
        obj = objects.get(key)
        if obj is not None and not obj.hide_select:
            obj.select_set(True)
    active = objects.get(scene_state.get("active_object"))
    context.view_layer.objects.active = active
    if active is None:
        return
    mode = str(scene_state.get("mode") or "OBJECT")
    mode_map = {
        "EDIT_MESH": "EDIT",
        "EDIT_CURVE": "EDIT",
        "EDIT_SURFACE": "EDIT",
        "EDIT_TEXT": "EDIT",
        "EDIT_ARMATURE": "EDIT",
        "SCULPT": "SCULPT",
        "PAINT_VERTEX": "VERTEX_PAINT",
        "PAINT_WEIGHT": "WEIGHT_PAINT",
        "PAINT_TEXTURE": "TEXTURE_PAINT",
        "POSE": "POSE",
    }
    requested = mode_map.get(mode, "OBJECT")
    if requested != "OBJECT":
        try:
            bpy.ops.object.mode_set(mode=requested)
        except RuntimeError:
            _logger.debug("Could not restore mode %s", mode)


def _remove_unused_history_data() -> None:
    for collection_name in (
        "materials",
        "meshes",
        "cameras",
        "lights",
        "lightprobes",
        "node_groups",
        "images",
        "worlds",
    ):
        collection = getattr(bpy.data, collection_name, None)
        if collection is None:
            continue
        for datablock in list(collection):
            try:
                unused = datablock.users == 0
            except (AttributeError, ReferenceError):
                unused = False
            if not unused or not _is_history_owned(datablock):
                continue
            try:
                collection.remove(datablock)
            except (ReferenceError, RuntimeError, TypeError, ValueError):
                pass


def _prepare_restore(recorder) -> None:
    if recorder is None or not recorder.recording:
        return
    from .tracking import depsgraph, undo_redo

    refresh = getattr(depsgraph, "refresh_pending_edit_geometry", None)
    if callable(refresh):
        refresh()
    recorder._flush_edit_pending()
    pending_capture = bool(
        getattr(depsgraph, "_pending_updates", None)
        or getattr(depsgraph, "_pending_scene_update", False)
        or getattr(depsgraph, "_sculpt_capture_queue", None)
        or getattr(depsgraph, "_dyntopo_pending", None)
    )
    if pending_capture:
        depsgraph.process_pending_updates(force=True)
    undo_redo._clear_pending_depsgraph_work()


def _finish_history_restore(recorder, token: int) -> None:
    """Release a live restore guard after Blender has evaluated its changes."""
    if getattr(recorder, "_history_restore_guard_token", None) != token:
        return None
    tree = recorder.state_tree
    try:
        # History restoration replaces meshes, materials, selection, and mode.
        # Force their delayed dependency-graph notifications to run while the
        # recorder still identifies them as restoration work.
        graph = bpy.context.evaluated_depsgraph_get()
        graph.update()
    except (AttributeError, ReferenceError, RuntimeError):
        pass
    finally:
        from .tracking import undo_redo

        undo_redo._clear_pending_depsgraph_work()
        tree.is_restoring = False
        recorder._history_restore_guard_token = None
    return None


def _defer_history_restore_release(recorder) -> int:
    """Keep capture suppressed until the next event-loop evaluation pass."""
    previous = getattr(recorder, "_history_restore_guard_serial", 0)
    token = int(previous) + 1
    recorder._history_restore_guard_serial = token
    recorder._history_restore_guard_token = token

    def release():
        return _finish_history_restore(recorder, token)

    try:
        bpy.app.timers.register(release, first_interval=0.0)
    except (ReferenceError, RuntimeError, ValueError):
        _finish_history_restore(recorder, token)
    return token


def _validate_restore_scene_ownership(scene) -> None:
    """Reject a restore that would mutate objects shared by other scenes."""
    shared = []
    for obj in scene.objects:
        try:
            other_scenes = [owner for owner in obj.users_scene if owner != scene]
        except (AttributeError, ReferenceError):
            other_scenes = []
        if other_scenes:
            shared.append(obj.name_full)
    if shared:
        names = ", ".join(shared[:3])
        if len(shared) > 3:
            names += f" and {len(shared) - 3} more"
        raise RuntimeError(
            "History restore cannot safely change objects linked to multiple "
            f"scenes: {names}"
        )


def restore_state(context, source: dict, node_id: int) -> None:
    """Restore one full recorded state into the user's Blender scene."""
    recorder = source.get("recorder")
    _prepare_restore(recorder)
    scene_values, object_states = _resolved_state(source, node_id)
    tree = recorder.state_tree if recorder is not None else None
    previous_restoring = bool(tree.is_restoring) if tree is not None else False
    if tree is not None:
        tree.is_restoring = True
    restored = False
    try:
        scene = context.scene
        _validate_restore_scene_ownership(scene)
        active = context.object
        if active is not None and active.mode != "OBJECT":
            try:
                bpy.ops.object.mode_set(mode="OBJECT")
            except RuntimeError:
                pass

        live = _live_objects_by_key(scene, source, object_states)
        for key, obj in list(live.items()):
            if not _object_matches_state(obj, object_states[key]):
                bpy.data.objects.remove(obj, do_unlink=True)
                live.pop(key, None)
        retained = set(live.values())
        for obj in tuple(scene.objects):
            if obj not in retained:
                bpy.data.objects.remove(obj, do_unlink=True)

        for key, state in object_states.items():
            if key not in live:
                live[key] = _create_live_object(scene, key, state)

        material_cache = {}
        image_cache = {}
        for key, state in object_states.items():
            obj = live[key]
            _set_object_state(
                obj,
                key,
                state,
                source,
                material_cache,
                image_cache,
            )
            _set_object_collections(scene, obj, state)
        _set_object_modifiers(live, object_states)
        _set_parent_relationships(live, object_states)
        _apply_scene_state(scene, scene_values, source)
        context.view_layer.update()
        _set_selection_and_mode(context, live, scene_values)

        if tree is not None:
            tree.navigate_to(node_id, clear_redo=True)
            recorder._known_object_keys = set(object_states)
            recorder._object_keys_by_uid = {
                int(obj.session_uid): key for key, obj in live.items()
            }
            recorder._object_display_names.update({
                key: obj.name_full for key, obj in live.items()
            })
            from .tracking import undo_redo

            undo_redo._clear_pending_depsgraph_work()
        else:
            _loaded_current_ids[source["key"]] = node_id
        _remove_unused_history_data()
        restored = True
    finally:
        if tree is not None:
            owned_guard = getattr(
                recorder, "_history_restore_guard_token", None) is not None
            if (
                restored
                and recorder.recording
                and (not previous_restoring or owned_guard)
            ):
                _defer_history_restore_release(recorder)
            else:
                tree.is_restoring = previous_restoring


class RENDER_TIMELAPSE_PG_history_item(bpy.types.PropertyGroup):
    node_id: bpy.props.IntProperty(default=-1)
    label: bpy.props.StringProperty(default="State")


class RENDER_TIMELAPSE_UL_history(bpy.types.UIList):
    def draw_item(
        self,
        context,
        layout,
        _data,
        item,
        _icon,
        _active_data,
        _active_propname,
        index,
        _flt_flag,
    ):
        scene_pointer = _scene_pointer(context.scene)
        candidate = _drawn_tail_candidates.get(scene_pointer)
        if candidate is None or index > candidate[0]:
            _drawn_tail_candidates[scene_pointer] = (index, item.node_id)

        source = _history_source()
        node = source["node_map"].get(item.node_id) if source else None
        if node is None:
            layout.label(text=item.label, icon="QUESTION")
            return
        current = source.get("current_id") == item.node_id
        preview = context.scene.rtl_history_preview_id == item.node_id
        row = layout.row(align=True)
        restore = row.operator(
            "render_timelapse.restore_history_state",
            text=item.label,
            icon="RADIOBUT_ON" if current else "RADIOBUT_OFF",
            depress=current,
        )
        restore.node_id = item.node_id
        select = row.operator(
            "render_timelapse.preview_history_state",
            text="",
            icon="IMAGE_DATA" if preview else "HIDE_OFF",
            depress=preview,
        )
        select.node_id = item.node_id

        children = source["children"].get(item.node_id, [])
        if len(children) > 1:
            selected = _branch_choices.get((source["key"], item.node_id))
            if selected not in children:
                selected = next(
                    (
                        child
                        for child in children
                        if _is_descendant(
                            source, child, source.get("current_id"))
                    ),
                    children[-1],
                )
            selected_index = children.index(selected)
            row.label(text=f"{selected_index + 1}/{len(children)}")
            previous = row.operator(
                "render_timelapse.switch_history_branch",
                text="",
                icon="TRIA_LEFT",
            )
            previous.parent_id = item.node_id
            previous.direction = -1
            following = row.operator(
                "render_timelapse.switch_history_branch",
                text="",
                icon="TRIA_RIGHT",
            )
            following.parent_id = item.node_id
            following.direction = 1


class RENDER_TIMELAPSE_OT_preview_history_state(bpy.types.Operator):
    bl_idname = "render_timelapse.preview_history_state"
    bl_label = "Preview History State"
    bl_description = "Show this state's viewport image without restoring it"

    node_id: bpy.props.IntProperty(default=-1)

    def execute(self, context):
        source = _history_source()
        if source is None or self.node_id not in source["node_map"]:
            self.report({"WARNING"}, "History state is no longer available")
            return {"CANCELLED"}
        context.scene.rtl_history_preview_id = self.node_id
        path = visible_branch(source)
        if self.node_id in path:
            context.scene.rtl_history_index = path.index(self.node_id)
        _tag_view3d_redraws()
        return {"FINISHED"}


class RENDER_TIMELAPSE_OT_restore_history_state(bpy.types.Operator):
    bl_idname = "render_timelapse.restore_history_state"
    bl_label = "Restore History State"
    bl_description = "Restore the tracked Blender scene to this recorded state"

    node_id: bpy.props.IntProperty(default=-1)

    @classmethod
    def poll(cls, _context):
        source = _history_source()
        return source is not None and not _render_pipeline_active()

    def execute(self, context):
        source = _history_source()
        if source is None or self.node_id not in source["node_map"]:
            self.report({"ERROR"}, "History state is no longer available")
            return {"CANCELLED"}
        try:
            restore_state(context, source, self.node_id)
        except Exception as exc:
            _logger.exception("Could not restore history state %d", self.node_id)
            self.report({"ERROR"}, f"Could not restore state: {exc}")
            return {"CANCELLED"}
        _select_branch_to_node(source, self.node_id)
        context.scene.rtl_history_preview_id = self.node_id
        sync_scene(context.scene)
        _tag_view3d_redraws()
        self.report({"INFO"}, f"Restored recorded state {self.node_id}")
        return {"FINISHED"}


def _select_branch_to_node(source: dict, node_id: int) -> None:
    current = node_id
    visited = set()
    while current in source["node_map"] and current not in visited:
        visited.add(current)
        parent = _node_value(source["node_map"][current], "parent_id")
        if parent in source["node_map"]:
            _branch_choices[(source["key"], parent)] = current
        current = parent


class RENDER_TIMELAPSE_OT_switch_history_branch(bpy.types.Operator):
    bl_idname = "render_timelapse.switch_history_branch"
    bl_label = "Switch History Branch"
    bl_description = "Show another recorded future without changing the scene"

    parent_id: bpy.props.IntProperty(default=-1)
    direction: bpy.props.IntProperty(default=1)

    def execute(self, context):
        source = _history_source()
        if source is None:
            return {"CANCELLED"}
        children = source["children"].get(self.parent_id, [])
        if len(children) < 2:
            return {"CANCELLED"}
        key = (source["key"], self.parent_id)
        selected = _branch_choices.get(key)
        if selected not in children:
            selected = children[-1]
        index = (children.index(selected) + self.direction) % len(children)
        _branch_choices[key] = children[index]
        path = visible_branch(source)
        if context.scene.rtl_history_preview_id not in path:
            context.scene.rtl_history_preview_id = children[index]
        sync_scene(context.scene)
        _tag_view3d_redraws()
        return {"FINISHED"}


class RENDER_TIMELAPSE_PT_history(bpy.types.Panel):
    bl_category = "Render Timelapse"
    bl_label = "History"
    bl_idname = "RENDER_TIMELAPSE_PT_history"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_order = 1

    def draw(self, context):
        layout = self.layout
        if layout is None:
            return
        source = _history_source()
        if source is None:
            layout.label(text="No recorded states yet", icon="INFO")
            return

        status = layout.row()
        status.label(
            text=(
                "Live recording"
                if source["kind"] == "live"
                else "Loaded recording"
            ),
            icon="REC" if source["kind"] == "live" else "FILE_TICK",
        )
        status.label(text=f"{len(source['node_map'])} states")
        scene_pointer = _scene_pointer(context.scene)
        _drawn_tail_candidates.pop(scene_pointer, None)
        layout.template_list(
            "RENDER_TIMELAPSE_UL_history",
            "",
            context.scene,
            "rtl_history_items",
            context.scene,
            "rtl_history_index",
            rows=6,
        )
        candidate = _drawn_tail_candidates.get(scene_pointer)
        if candidate is not None:
            tail_id = candidate[1]
            if _visible_tails.get(scene_pointer) != tail_id:
                _visible_tails[scene_pointer] = tail_id
                _pending_visible_tails[scene_pointer] = tail_id
        preview_id = context.scene.rtl_history_preview_id
        node = source["node_map"].get(preview_id)
        if node is None:
            layout.label(text="Select a state preview")
            return
        layout.label(text=f"Preview of state {preview_id}", icon="IMAGE_DATA")
        icon_id = _preview_icon_id(source, node)
        if icon_id:
            region_width = max(1, int(getattr(context.region, "width", 1)))
            try:
                ui_scale = max(
                    0.25, float(context.preferences.system.ui_scale))
            except (AttributeError, TypeError, ValueError):
                ui_scale = 1.0
            scale = _preview_display_scale(region_width, ui_scale)
            image_row = layout.row(align=True)
            image_row.alignment = "CENTER"
            image_row.template_icon(icon_value=icon_id, scale=scale)
        else:
            layout.label(text="Preview unavailable", icon="QUESTION")
            if source["kind"] == "loaded":
                layout.label(text="This recording may predate history images.")


def _history_timer():
    if not _registered:
        return None
    try:
        _capture_draw_callback()
        manager = bpy.context.window_manager
        windows = tuple(manager.windows) if manager is not None else ()
        seen = set()
        for window in windows:
            scene = window.scene
            pointer = _scene_pointer(scene)
            if not pointer or pointer in seen or scene.name == _TEMP_RENDER_SCENE:
                continue
            seen.add(pointer)
            changed = sync_scene(scene)
            source = _history_source()
            preview_tail = _pending_visible_tails.pop(pointer, None)
            if preview_tail is not None and source is not None:
                path = visible_branch(source)
                if preview_tail in path:
                    scene.rtl_history_preview_id = preview_tail
                    scene.rtl_history_index = path.index(preview_tail)
                    changed = True
            if changed:
                _tag_view3d_redraws()
    except (AttributeError, ReferenceError, RuntimeError):
        _logger.debug("Could not synchronize History UI", exc_info=True)
    return 0.35


def _remove_draw_handler() -> None:
    global _draw_handle
    entry = bpy.app.driver_namespace.pop(_DRAW_REGISTRY_KEY, None)
    registry_handle = entry[0] if isinstance(entry, tuple) and entry else None
    handles = []
    for handle in (_draw_handle, registry_handle):
        if handle is not None and all(handle is not value for value in handles):
            handles.append(handle)
    for handle in handles:
        try:
            bpy.types.SpaceView3D.draw_handler_remove(handle, "WINDOW")
        except (ReferenceError, RuntimeError, ValueError):
            pass
    _draw_handle = None


def _ensure_draw_handler() -> None:
    # GPUOffScreen.draw_view3d cannot run from inside a viewport draw callback.
    # The History timer owns captures and can use the current window's GPU
    # context without nesting another draw.
    _remove_draw_handler()


@persistent
def _history_load_post(_filepath):
    reset_session()
    _ensure_draw_handler()
    _ensure_timer()


def _ensure_timer() -> None:
    try:
        if not bpy.app.timers.is_registered(_history_timer):
            bpy.app.timers.register(
                _history_timer,
                first_interval=0.35,
                persistent=True,
            )
    except (ReferenceError, RuntimeError, ValueError):
        pass


def _remove_timer() -> None:
    try:
        if bpy.app.timers.is_registered(_history_timer):
            bpy.app.timers.unregister(_history_timer)
    except (ReferenceError, RuntimeError, ValueError):
        pass


def _install_load_handler() -> None:
    for candidate in tuple(bpy.app.handlers.load_post):
        if candidate is _history_load_post or (
            getattr(candidate, "__name__", "") == "_history_load_post"
            and getattr(candidate, "__module__", "").endswith("history_ui")
        ):
            try:
                bpy.app.handlers.load_post.remove(candidate)
            except ValueError:
                pass
    bpy.app.handlers.load_post.append(_history_load_post)


def _remove_load_handler() -> None:
    for candidate in tuple(bpy.app.handlers.load_post):
        if candidate is _history_load_post or (
            getattr(candidate, "__name__", "") == "_history_load_post"
            and getattr(candidate, "__module__", "").endswith("history_ui")
        ):
            try:
                bpy.app.handlers.load_post.remove(candidate)
            except ValueError:
                pass


_classes = (
    RENDER_TIMELAPSE_PG_history_item,
    RENDER_TIMELAPSE_UL_history,
    RENDER_TIMELAPSE_OT_preview_history_state,
    RENDER_TIMELAPSE_OT_restore_history_state,
    RENDER_TIMELAPSE_OT_switch_history_branch,
    RENDER_TIMELAPSE_PT_history,
)


def register() -> None:
    global _registered
    if _registered:
        return
    for cls in _classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.rtl_history_items = bpy.props.CollectionProperty(
        type=RENDER_TIMELAPSE_PG_history_item)
    bpy.types.Scene.rtl_history_index = bpy.props.IntProperty(
        default=0, update=_history_index_changed)
    bpy.types.Scene.rtl_history_preview_id = bpy.props.IntProperty(default=-1)
    _registered = True
    _install_load_handler()
    _ensure_draw_handler()
    _ensure_timer()
    _logger.debug("History module registered")


def unregister() -> None:
    global _registered, _active_source_key
    if not _registered:
        return
    _registered = False
    _remove_timer()
    _remove_load_handler()
    _remove_draw_handler()
    reset_session()
    for name in (
        "rtl_history_preview_id",
        "rtl_history_index",
        "rtl_history_items",
    ):
        if hasattr(bpy.types.Scene, name):
            delattr(bpy.types.Scene, name)
    for cls in reversed(_classes):
        bpy.utils.unregister_class(cls)
    _branch_choices.clear()
    _loaded_current_ids.clear()
    _active_source_key = None
    _logger.debug("History module unregistered")
