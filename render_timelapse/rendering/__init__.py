"""
Rendering state shared while rebuilding a recording as a timelapse.

Provides:
- recording state access (loaded data, timeline, viewport entries)
- Scene-bootstrapping into temp scene with camera, objects, GN primitives
- frame_change_pre handler for on-the-fly mesh topology updates during render
"""
import os

from ..log import get_logger

_logger = get_logger()

# Module-level recording state
_loaded_data = None       # parsed JSON dict (raw)
_timeline_states = []     # expanded active-path states
_viewport_entries = []    # viewport array from JSON
_camera_data = None       # computed camera keyframes (list of dicts)
_orig_scene = None        # user's original scene (for UI during render)
_obj_name_map = {}        # {timeline_name: bpy.types.Object}, safe across Blender renames
_recording_path = ""
_owned_scene = None

RECORD_META = {}          # metadata from JSON (start_time, save_time, ...)
RENDER_SCENE_NAME = "__rtl_render__"


def get_state():
    """Return dict with loaded rendering state, or None if nothing loaded."""
    if _loaded_data is None:
        return None
    return {
        "timeline": _timeline_states,
        "viewport": _viewport_entries,
        "camera": _camera_data,
        "meta": RECORD_META,
        "n_states": len(_timeline_states),
        "n_viewport": len(_viewport_entries),
        "orig_scene": _orig_scene,
        "obj_name_map": _obj_name_map,
        "data": _loaded_data,
        "assets": _loaded_data.get("assets", {}) if _loaded_data else {},
        "materials": _loaded_data.get("materials", {}) if _loaded_data else {},
        "recording_path": _recording_path,
        "recording_dir": os.path.dirname(_recording_path) if _recording_path else "",
        "owned_scene": _owned_scene,
    }


def set_loaded(data, timeline, viewport, camera_data, meta, orig_scene=None,
               recording_path="", *, quiet=False):
    global _loaded_data, _timeline_states, _viewport_entries, _camera_data
    global RECORD_META, _orig_scene, _recording_path
    _loaded_data = data
    _timeline_states = timeline
    _viewport_entries = viewport
    _camera_data = camera_data
    RECORD_META = meta
    _orig_scene = orig_scene
    _recording_path = recording_path
    if not quiet:
        _logger.info("Recording loaded: %d states, %d viewport entries",
                     len(timeline), len(viewport))


def set_obj_name_map(name_map: dict):
    global _obj_name_map
    _obj_name_map = name_map


def set_owned_scene(scene):
    global _owned_scene
    _owned_scene = scene


def clear_loaded():
    global _loaded_data, _timeline_states, _viewport_entries, _camera_data
    global RECORD_META, _obj_name_map, _orig_scene, _recording_path, _owned_scene
    _loaded_data = None
    _timeline_states = []
    _viewport_entries = []
    _camera_data = None
    RECORD_META = {}
    _obj_name_map = {}
    _orig_scene = None
    _recording_path = ""
    _owned_scene = None


def register():
    """Register the rendering module. Frame handlers are registered lazily."""
    from . import render_job

    render_job.register()
    _logger.debug("Rendering module registered")


def unregister():
    from . import render_job
    from .controller import cleanup_render

    render_job.unregister()
    cleanup_render(clean_datablocks=True)
    _logger.debug("Rendering module unregistered")
