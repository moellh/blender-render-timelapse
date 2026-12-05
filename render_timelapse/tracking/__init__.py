"""Bootstrap and own the complete tracking lifecycle.

Depsgraph is the primary trigger for state-tree nodes.  Viewport sampling,
periodic persistence, undo/redo navigation, and file-load cleanup live here so
that enabling, reloading, and disabling the extension remain idempotent.
"""

from __future__ import annotations

import os
import threading

import bpy
from bpy.app.handlers import persistent

from . import depsgraph, recorder, undo_redo, viewport
from ..log import get_logger


_logger = get_logger()
_enabled = False

_HANDLER_MARKER = "_render_timelapse_handler"
_TIMER_REGISTRY_KEY = "_render_timelapse_timer_functions"
_DRAW_REGISTRY_KEY = "_render_timelapse_viewport_draw_handler"
_TEMP_RENDER_SCENE = "__rtl_render__"

# Exposed for diagnostics/tests and kept current by the install/remove helpers.
_registered_handlers: dict[str, object] = {}


# Persistent application handlers
@persistent
def _depsgraph_update_post(scene, graph):
    if not _enabled:
        return
    try:
        depsgraph._depsgraph_callback(scene, graph)
    except Exception:
        _logger.exception("Unhandled depsgraph tracking failure")


@persistent
def _load_pre(_filepath):
    """Finish active persistence before Blender invalidates current RNA."""
    if not _enabled:
        return
    viewport._reset_viewport_context()
    _stop_and_join_recording("blend-file load")


@persistent
def _load_post(_filepath):
    """Re-establish runtime hooks after a blend-file has been loaded."""
    if not _enabled:
        return
    rec = recorder.get_recorder()
    rec.state_tree.is_restoring = False
    rec._prev_view_matrix = None
    viewport._reset_viewport_context()
    _install_handlers()
    _ensure_timers()
    _ensure_draw_handler()


def _handler_specs():
    """Return handler-list, function, key, and pre-refactor identity tuples."""
    return (
        (
            "depsgraph_update_post",
            _depsgraph_update_post,
            "depsgraph_update_post",
            {("render_timelapse.tracking.depsgraph", "_depsgraph_callback")},
        ),
        (
            "undo_pre",
            undo_redo._undo_pre_callback,
            "undo_pre",
            {("render_timelapse.tracking.undo_redo", "_undo_pre_callback")},
        ),
        (
            "undo_post",
            undo_redo._undo_post_callback,
            "undo_post",
            {("render_timelapse.tracking.undo_redo", "_undo_post_callback")},
        ),
        (
            "redo_pre",
            undo_redo._redo_pre_callback,
            "redo_pre",
            {("render_timelapse.tracking.undo_redo", "_redo_pre_callback")},
        ),
        (
            "redo_post",
            undo_redo._redo_post_callback,
            "redo_post",
            {("render_timelapse.tracking.undo_redo", "_redo_post_callback")},
        ),
        ("load_pre", _load_pre, "load_pre", set()),
        ("load_post", _load_post, "load_post", set()),
    )


def _function_identity(function):
    return (
        getattr(function, "__module__", ""),
        getattr(function, "__name__", ""),
    )


def _is_our_handler(candidate, function, key, legacy_identities):
    if candidate is function:
        return True
    if getattr(candidate, _HANDLER_MARKER, None) == key:
        return True
    identities = set(legacy_identities)
    identities.add(_function_identity(function))
    candidate_identity = _function_identity(candidate)
    if candidate_identity in identities:
        return True
    # Installed extensions are namespaced as bl_ext.<repository>.<package>.
    return any(
        candidate_identity[0].endswith(module_name)
        and candidate_identity[1] == function_name
        for module_name, function_name in identities
    )


def _install_handlers():
    for list_name, function, key, legacy_identities in _handler_specs():
        setattr(function, _HANDLER_MARKER, key)
        handlers = getattr(bpy.app.handlers, list_name)
        installed = False
        for candidate in tuple(handlers):
            if not _is_our_handler(candidate, function, key, legacy_identities):
                continue
            if candidate is function and not installed:
                installed = True
                continue
            try:
                handlers.remove(candidate)
            except ValueError:
                pass
        if not installed:
            handlers.append(function)
        _registered_handlers[key] = function


def _remove_handlers():
    for list_name, function, key, legacy_identities in _handler_specs():
        handlers = getattr(bpy.app.handlers, list_name, None)
        if handlers is None:
            continue
        for candidate in tuple(handlers):
            if _is_our_handler(candidate, function, key, legacy_identities):
                try:
                    handlers.remove(candidate)
                except ValueError:
                    pass
    _registered_handlers.clear()


# Timers
def _timer_specs():
    return (
        ("save", _save_timer, 5.0),
        ("viewport", viewport._viewport_periodic, 1.0),
        ("ui", _ui_redraw_timer, 0.5),
    )


def _timer_registry():
    namespace = bpy.app.driver_namespace
    registry = namespace.get(_TIMER_REGISTRY_KEY)
    if not isinstance(registry, dict):
        registry = {}
        namespace[_TIMER_REGISTRY_KEY] = registry
    return registry


def _unregister_timer(function):
    if function is None:
        return
    try:
        if bpy.app.timers.is_registered(function):
            bpy.app.timers.unregister(function)
    except (ReferenceError, RuntimeError, ValueError) as exc:
        _logger.debug("Could not unregister timer %r: %s", function, exc)


def _ensure_timers():
    registry = _timer_registry()
    for key, function, first_interval in _timer_specs():
        previous = registry.get(key)
        if previous is not None and previous is not function:
            _unregister_timer(previous)
        try:
            registered = bpy.app.timers.is_registered(function)
        except (ReferenceError, RuntimeError, ValueError):
            registered = False
        if not registered:
            bpy.app.timers.register(
                function,
                first_interval=first_interval,
                persistent=True,
            )
        registry[key] = function


def _remove_timers():
    registry = _timer_registry()
    functions = list(registry.values())
    functions.extend(function for _key, function, _interval in _timer_specs())
    seen = set()
    for function in functions:
        if function in seen:
            continue
        seen.add(function)
        _unregister_timer(function)
    registry.clear()


def _save_timer():
    if not _enabled:
        return None
    rec = recorder.get_recorder()
    if rec.recording:
        try:
            rec._save_to_file()
        except Exception:
            _logger.exception("Periodic recording save failed")
    try:
        return max(0.1, float(rec.save_interval))
    except (TypeError, ValueError):
        return 5.0


def _process_pending_depsgraph_work():
    for name in ("process_pending_updates", "process_dyntopo_pending"):
        function = getattr(depsgraph, name, None)
        if not callable(function):
            continue
        try:
            function()
        except Exception:
            _logger.exception("Deferred depsgraph task %s failed", name)


def _valid_non_temp_scene(scene, *, require_recording_path=False):
    try:
        if scene is None or scene.name == _TEMP_RENDER_SCENE:
            return False
        if bpy.data.scenes.get(scene.name) is not scene:
            return False
        if require_recording_path and not hasattr(scene, "rtl_recording_path"):
            return False
        return True
    except (AttributeError, ReferenceError, RuntimeError):
        return False


def _recording_path_scene():
    candidates = []
    try:
        from ..rendering import get_state

        state = get_state()
        if state:
            candidates.append(state.get("orig_scene"))
    except (ImportError, ReferenceError, RuntimeError):
        pass
    try:
        if bpy.context.window is not None:
            candidates.append(bpy.context.window.scene)
    except (AttributeError, ReferenceError, RuntimeError):
        pass
    try:
        candidates.append(bpy.context.scene)
    except (AttributeError, ReferenceError, RuntimeError):
        pass
    candidates.extend(tuple(bpy.data.scenes))

    seen = set()
    for scene in candidates:
        pointer = 0
        try:
            pointer = scene.as_pointer() if scene is not None else 0
        except (AttributeError, ReferenceError, RuntimeError):
            pass
        if pointer and pointer in seen:
            continue
        if pointer:
            seen.add(pointer)
        if _valid_non_temp_scene(scene, require_recording_path=True):
            return scene
    return None


def _consume_completed_output_path():
    rec = recorder.get_recorder()
    pending_path = rec.completed_output_path
    if not pending_path:
        return False
    scene = _recording_path_scene()
    if scene is None:
        return False
    if not os.path.isfile(pending_path):
        _logger.debug(
            "Finalized recording path does not exist yet: %s", pending_path)
        return False
    completed_path = rec.consume_completed_output_path()
    if not completed_path:
        return False
    try:
        scene.rtl_recording_path = completed_path
        _logger.info("Recording ready for rendering -> %s", completed_path)
        return True
    except (AttributeError, ReferenceError, RuntimeError, TypeError, ValueError):
        _logger.exception("Could not update the recording file selector")
        return False


def _tag_view3d_redraws():
    try:
        manager = bpy.context.window_manager
        windows = tuple(manager.windows) if manager is not None else ()
        for window in windows:
            screen = window.screen
            if screen is None:
                continue
            for area in screen.areas:
                if area.type == 'VIEW_3D':
                    area.tag_redraw()
    except (AttributeError, ReferenceError, RuntimeError) as exc:
        _logger.debug("Could not redraw Render Timelapse panels: %s", exc)


def _show_pending_size_warning(rec):
    """Present one queued stored-size warning from Blender's main thread."""
    if not rec.recording or bpy.app.background:
        return False
    pending = rec.pending_size_warning()
    if pending is None:
        return False
    session_stamp, size, _threshold_mb = pending

    try:
        manager = bpy.context.window_manager
        windows = tuple(manager.windows) if manager is not None else ()
        if not windows:
            return False
        current_window = getattr(bpy.context, "window", None)
        window = current_window if current_window in windows else windows[0]

        def draw(menu, _context):
            menu.layout.label(
                text=f"Stored files reached {size / 1024 / 1024:.1f}MB",
                icon="ERROR",
            )
            menu.layout.label(text="Recording continues")

        override = {"window": window}
        if window.screen is not None:
            override["screen"] = window.screen
        with bpy.context.temp_override(**override):
            manager.popup_menu(
                draw,
                title="Recording Size Warning",
                icon="ERROR",
            )
    except (AttributeError, ReferenceError, RuntimeError, TypeError, ValueError) as exc:
        # Keep the payload pending and retry on a later UI timer tick.
        _logger.debug("Could not show recording-size warning: %s", exc)
        return False

    rec.acknowledge_size_warning(session_stamp)
    return True


def _ui_redraw_timer():
    """Run deferred capture, publish completed output, and refresh the UI."""
    if not _enabled:
        return None
    rec = recorder.get_recorder()
    if rec.recording:
        try:
            edit_is_modal = getattr(
                depsgraph, "_edit_mesh_operation_is_modal", lambda: False
            )
            if not edit_is_modal():
                refresh = getattr(
                    depsgraph, "refresh_pending_edit_geometry", None
                )
                if callable(refresh):
                    refresh()
                rec.flush_idle_edits(timeout=0.2)
        except Exception:
            _logger.exception("Could not flush idle Edit-mode capture")
    _process_pending_depsgraph_work()
    completed = _consume_completed_output_path()
    _show_pending_size_warning(rec)
    if rec.recording or completed:
        _tag_view3d_redraws()
    return 0.5


# Viewport draw handler
def _draw_registry_entry():
    return bpy.app.driver_namespace.get(_DRAW_REGISTRY_KEY)


def _set_draw_registry_entry(value):
    if value is None:
        bpy.app.driver_namespace.pop(_DRAW_REGISTRY_KEY, None)
    else:
        bpy.app.driver_namespace[_DRAW_REGISTRY_KEY] = value


def _remove_draw_handle(handle):
    if handle is None:
        return True
    try:
        bpy.types.SpaceView3D.draw_handler_remove(handle, 'WINDOW')
        return True
    except (ReferenceError, RuntimeError, ValueError) as exc:
        _logger.debug("Could not remove viewport draw handler: %s", exc)
        return False


def _ensure_draw_handler(*, replace_stale=False):
    rec = recorder.get_recorder()
    entry = _draw_registry_entry()
    registry_handle = entry[0] if isinstance(entry, tuple) and entry else None
    registry_callback = entry[1] if isinstance(entry, tuple) and len(entry) > 1 else None
    handle = rec._viewport_draw_handle or registry_handle

    stale = registry_callback is not None and registry_callback is not viewport._viewport_draw_callback
    if handle is not None and (replace_stale or stale):
        if _remove_draw_handle(handle):
            handle = None
            rec._viewport_draw_handle = None
            _set_draw_registry_entry(None)

    # Draw handlers are unnecessary in background mode and some headless
    # builds have no usable GPU/region context for registering one.
    if handle is None and not bpy.app.background:
        try:
            handle = bpy.types.SpaceView3D.draw_handler_add(
                viewport._viewport_draw_callback,
                (),
                'WINDOW',
                'POST_VIEW',
            )
        except (ReferenceError, RuntimeError, TypeError, ValueError) as exc:
            _logger.debug("Viewport draw handler is unavailable: %s", exc)

    rec._viewport_draw_handle = handle
    if handle is not None:
        _set_draw_registry_entry((handle, viewport._viewport_draw_callback))


def _remove_draw_handler():
    rec = recorder.get_recorder()
    entry = _draw_registry_entry()
    registry_handle = entry[0] if isinstance(entry, tuple) and entry else None
    handles = []
    for handle in (rec._viewport_draw_handle, registry_handle):
        if handle is not None and all(handle is not item for item in handles):
            handles.append(handle)
    for handle in handles:
        _remove_draw_handle(handle)
    rec._viewport_draw_handle = None
    _set_draw_registry_entry(None)


# Recording/file-load shutdown
def _join_worker(rec, attribute, label):
    thread = getattr(rec, attribute, None)
    if thread is None or thread is threading.current_thread():
        return
    try:
        if thread.is_alive():
            _logger.info("Waiting for %s before continuing", label)
            thread.join()
    except (RuntimeError, TypeError):
        _logger.exception("Could not join %s", label)
    finally:
        if not thread.is_alive():
            setattr(rec, attribute, None)


def _stop_and_join_recording(reason):
    rec = recorder.get_recorder()
    if rec.recording:
        try:
            rec.stop()
            _logger.info("Recording stopped for %s", reason)
        except Exception:
            rec.recording = False
            _logger.exception("Could not finalize recording for %s", reason)

    _join_worker(rec, "_save_thread", "periodic recording save")
    _join_worker(rec, "_finalize_thread", "recording finalization")
    rec.recording = False
    rec.state_tree.is_restoring = False
    rec._prev_view_matrix = None
    rec._edit_pending.clear()
    finalizer = getattr(rec, "_finalize_thread", None)
    if finalizer is None or not finalizer.is_alive():
        rec._compressing = False


# Public lifecycle
def register():
    global _enabled
    was_enabled = _enabled
    _enabled = True
    _install_handlers()
    _ensure_timers()
    _ensure_draw_handler(replace_stale=not was_enabled)
    _logger.debug("Tracking module registered")


def unregister():
    global _enabled
    _enabled = False
    _remove_timers()
    _remove_handlers()
    _remove_draw_handler()
    _stop_and_join_recording("extension unregister")
    viewport._reset_viewport_context()
    _logger.debug("Tracking module unregistered")
