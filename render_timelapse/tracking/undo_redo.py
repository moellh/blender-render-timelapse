"""
Undo and redo handlers navigate the state tree without creating nodes.

Sets is_restoring flag during operation to suppress depsgraph node creation.
"""
import bpy
from bpy.app.handlers import persistent

from ..log import get_logger
from . import depsgraph
from .recorder import get_recorder

_logger = get_logger()


def _flush_pending_work(recorder):
    """Commit the live state before Blender replaces it during undo/redo."""
    # The depsgraph recorder uses a trailing-edge debounce.  Undo can arrive
    # before that quiet period expires, while the edited RNA values are still
    # available only in the pre callback.  Drain every deferred queue before
    # is_restoring suppresses recorder writes.
    depsgraph.process_dyntopo_pending()
    depsgraph.process_sculpt_capture()
    depsgraph.process_pending_updates(force=True)

    # Processing the depsgraph work above may have populated the Edit-mode
    # gesture buffer, so refresh and flush it afterwards.
    refresh = getattr(depsgraph, "refresh_pending_edit_geometry", None)
    if callable(refresh):
        refresh()
    recorder._flush_edit_pending()


def _clear_pending_depsgraph_work():
    """Discard work queued for the history state that is being left."""
    pending = getattr(depsgraph, "_pending_updates", None)
    if pending is not None and hasattr(pending, "clear"):
        pending.clear()
    if hasattr(depsgraph, "_pending_scene_update"):
        depsgraph._pending_scene_update = False
    if hasattr(depsgraph, "_sculpt_stroke_seen_active"):
        depsgraph._sculpt_stroke_seen_active = False
    if hasattr(depsgraph, "_processing_sculpt_capture"):
        depsgraph._processing_sculpt_capture = False
    for name in ("_sculpt_capture_queue", "_dyntopo_pending"):
        queue = getattr(depsgraph, name, None)
        if queue is not None and hasattr(queue, "clear"):
            queue.clear()


def _synchronize_known_objects(recorder):
    scene = bpy.context.scene
    recorder._known_object_keys = {
        recorder.object_key(obj)
        for obj in scene.objects
    } if scene is not None else set()


@persistent
def _undo_pre_callback(_scene):
    recorder = get_recorder()
    if not recorder.recording:
        return
    try:
        _flush_pending_work(recorder)
        _clear_pending_depsgraph_work()
    except Exception:
        _logger.exception("Could not prepare recorder for undo")
    recorder.state_tree.is_restoring = True


@persistent
def _undo_post_callback(_scene):
    recorder = get_recorder()
    try:
        if recorder.recording:
            candidates = recorder.undo_candidates()
            all_candidates = candidates + [
                node.id for node in recorder.state_tree.nodes
                if node.id not in candidates
            ]
            target = recorder.match_live_history_node(all_candidates)
            if target is None and len(candidates) > 1:
                _logger.warning(
                    "Could not exactly match restored undo state. Using nearest node")
            if target is not None and target not in candidates:
                recorder.state_tree.navigate_to(target, clear_redo=True)
            else:
                recorder.state_tree.on_undo(target)
            _synchronize_known_objects(recorder)
    except Exception:
        _logger.exception("Undo state-tree navigation failed")
    finally:
        # A recording may have been stopped between the pre/post callbacks.
        _clear_pending_depsgraph_work()
        recorder.state_tree.is_restoring = False


@persistent
def _redo_pre_callback(_scene):
    recorder = get_recorder()
    if not recorder.recording:
        return
    try:
        _flush_pending_work(recorder)
        _clear_pending_depsgraph_work()
    except Exception:
        _logger.exception("Could not prepare recorder for redo")
    recorder.state_tree.is_restoring = True


@persistent
def _redo_post_callback(_scene):
    recorder = get_recorder()
    try:
        if recorder.recording:
            candidates = recorder.state_tree.redo_candidates()
            all_candidates = candidates + [
                node.id for node in recorder.state_tree.nodes
                if node.id not in candidates
            ]
            target = recorder.match_live_history_node(all_candidates)
            if target is None and len(candidates) > 1:
                _logger.warning(
                    "Could not exactly match restored redo state. Using nearest node")
            if target is not None and target not in candidates:
                recorder.state_tree.navigate_to(target, clear_redo=True)
            else:
                recorder.state_tree.on_redo(target)
            _synchronize_known_objects(recorder)
    except Exception:
        _logger.exception("Redo state-tree navigation failed")
    finally:
        _clear_pending_depsgraph_work()
        recorder.state_tree.is_restoring = False
