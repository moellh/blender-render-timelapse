"""
Viewport draw handler that records significant camera changes.

Large changes: >=10° rotation, perspective toggle, or distance-dependent
thresholds for zoom (1%) and location (0.1% of view distance) →
recorded immediately in the draw callback.

A separate 0.5s timer catches slow drift: records a sample
whenever the viewport differs from the last recorded entry.
"""
import math
import time

import bpy
from ..log import get_logger
from .recorder import get_recorder

_logger = get_logger()

_ROT_DEG = 10.0        # minimum rotation for immediate capture
# Distance and location thresholds are relative to the current view distance
# (computed per-check from last_dist, not constants)

# RNA area/region objects may be invalidated by workspace and file changes, so
# keep pointer values and resolve them against the current windows each time.
_last_viewport_key = None
_previous_matrix_viewport_key = None
_debug_log_times = {}


def _pointer(value):
    if value is None:
        return 0
    try:
        return value.as_pointer()
    except (AttributeError, ReferenceError, RuntimeError):
        return 0


def _log_debug_failure(label, exc):
    """Log recurring draw/timer failures without flooding the log file."""
    key = (label, type(exc).__name__, str(exc))
    now = time.monotonic()
    if now - _debug_log_times.get(key, 0.0) >= 5.0:
        _debug_log_times[key] = now
        _logger.debug("%s: %s", label, exc, exc_info=True)


def _reset_viewport_context():
    """Forget area pointers invalidated by a workspace or blend-file load."""
    global _last_viewport_key, _previous_matrix_viewport_key
    _last_viewport_key = None
    _previous_matrix_viewport_key = None


def _remember_viewport(window, screen, area, region_3d):
    global _last_viewport_key
    _last_viewport_key = (
        _pointer(window),
        _pointer(screen),
        _pointer(area),
        _pointer(region_3d),
    )


def _area_region_3d(area, preferred_pointer=0):
    """Return a valid RegionView3D for an area, including quad-view areas."""
    try:
        if area is None or area.type != 'VIEW_3D':
            return None
        space = area.spaces.active
        candidates = []
        quadviews = getattr(space, "region_quadviews", None)
        if quadviews:
            candidates.extend(quadviews)
        region_3d = getattr(space, "region_3d", None)
        if region_3d is not None:
            candidates.append(region_3d)
        if preferred_pointer:
            for candidate in candidates:
                if _pointer(candidate) == preferred_pointer:
                    return candidate
        return candidates[0] if candidates else None
    except (AttributeError, ReferenceError, RuntimeError) as exc:
        _log_debug_failure("Cannot inspect a 3D viewport area", exc)
        return None


def _iter_windows():
    """Yield current windows, or nothing in background mode."""
    try:
        manager = bpy.context.window_manager
        if manager is not None:
            yield from tuple(manager.windows)
    except (AttributeError, ReferenceError, RuntimeError) as exc:
        _log_debug_failure("Cannot enumerate Blender windows", exc)


def _select_viewport():
    """Select the active, most recently drawn, or first available VIEW_3D."""
    context = bpy.context

    # During a draw callback this identifies the exact area and quad-view
    # region being drawn, which is the best indication of recent use.
    try:
        area = context.area
        if area is not None and area.type == 'VIEW_3D':
            region_3d = getattr(context, "region_data", None)
            if region_3d is None:
                region_3d = _area_region_3d(area)
            if region_3d is not None:
                return context.window, context.screen, area, region_3d
    except (AttributeError, ReferenceError, RuntimeError) as exc:
        _log_debug_failure("Cannot use the active 3D viewport", exc)

    remembered = _last_viewport_key
    windows = tuple(_iter_windows())
    if remembered is not None:
        window_pointer, screen_pointer, area_pointer, region_pointer = remembered
        for window in windows:
            try:
                screen = window.screen
                if window_pointer and _pointer(window) != window_pointer:
                    continue
                if screen_pointer and _pointer(screen) != screen_pointer:
                    continue
                for area in screen.areas:
                    if _pointer(area) != area_pointer:
                        continue
                    region_3d = _area_region_3d(area, region_pointer)
                    if region_3d is not None:
                        return window, screen, area, region_3d
            except (AttributeError, ReferenceError, RuntimeError) as exc:
                _log_debug_failure("Cannot resolve the last 3D viewport", exc)

    # Prefer the current screen, then consider other Blender windows.
    try:
        current_screen = context.screen
    except (AttributeError, ReferenceError, RuntimeError):
        current_screen = None
    screens = []
    if current_screen is not None:
        screens.append((getattr(context, "window", None), current_screen))
    for window in windows:
        try:
            screen = window.screen
        except (AttributeError, ReferenceError, RuntimeError) as exc:
            _log_debug_failure("Cannot inspect a Blender window", exc)
            continue
        if all(_pointer(screen) != _pointer(item[1]) for item in screens):
            screens.append((window, screen))

    for window, screen in screens:
        try:
            for area in screen.areas:
                region_3d = _area_region_3d(area)
                if region_3d is not None:
                    return window, screen, area, region_3d
        except (AttributeError, ReferenceError, RuntimeError) as exc:
            _log_debug_failure("Cannot scan a screen for 3D viewports", exc)
    return None


def _quaternion_angle(q1, q2):
    """Angle (radians) between two quaternions [w,x,y,z]."""
    if q1 == q2:
        return 0.0
    n1 = math.sqrt(q1[0]**2 + q1[1]**2 + q1[2]**2 + q1[3]**2)
    n2 = math.sqrt(q2[0]**2 + q2[1]**2 + q2[2]**2 + q2[3]**2)
    if n1 == 0 or n2 == 0:
        return 0.0
    dot = (q1[0] * q2[0] + q1[1] * q2[1] + q1[2] * q2[2] + q1[3] * q2[3]) / (n1 * n2)
    dot = max(-1.0, min(1.0, dot))
    return 2.0 * math.acos(abs(dot))


def _vec3_dist(a, b):
    dx = a[0] - b[0]
    dy = a[1] - b[1]
    dz = a[2] - b[2]
    return math.sqrt(dx * dx + dy * dy + dz * dz)


def _get_viewport_state():
    """Return (loc, rot, dist, persp, lens, view_matrix) or None."""
    selected = _select_viewport()
    if selected is None:
        return None
    window, screen, area, rv3d = selected
    _remember_viewport(window, screen, area, rv3d)
    try:
        loc = [round(v, 4) for v in rv3d.view_location]
        rot = [round(v, 4) for v in rv3d.view_rotation]
        dist = round(rv3d.view_distance, 4)
        persp = rv3d.view_perspective
        space = area.spaces.active
        lens = float(space.lens)
        if persp == 'CAMERA':
            camera = getattr(space, "camera", None) or getattr(
                bpy.context.scene, "camera", None)
            if camera is not None and getattr(camera, "type", None) == 'CAMERA':
                lens = float(camera.data.lens)
        lens = round(lens, 4)
        vm = rv3d.view_matrix.copy()
        return (loc, rot, dist, persp, lens, vm)
    except (AttributeError, ReferenceError, RuntimeError, TypeError) as exc:
        _log_debug_failure("Cannot read 3D viewport state", exc)
        return None


def _record(recorder, loc, rot, dist, persp, lens):
    """Append a viewport entry without changing any prior entry."""
    state_id = recorder.state_tree.current_id
    recorder.viewport.add(time.time(), state_id, loc, rot, dist, persp, lens)


def _differs_from_last(loc, rot, dist, persp, lens, last):
    if last is None:
        return True
    last_loc, last_rot, last_dist, last_persp, last_lens = last
    return (
        persp != last_persp
        or abs(dist - last_dist) > 0.001
        or _vec3_dist(loc, last_loc) > 0.001
        or _quaternion_angle(rot, last_rot) > 0.01
        or abs(lens - last_lens) > 0.001
    )


def capture_final_viewport(recorder):
    """Sample once on Stop so a final navigation/FOV change is never debounced."""
    if not recorder.recording:
        return False
    state = _get_viewport_state()
    if state is None:
        return False
    loc, rot, dist, persp, lens, view_matrix = state
    recorder._prev_view_matrix = view_matrix
    if not _differs_from_last(
            loc, rot, dist, persp, lens, recorder.viewport.last_resolved()):
        return False
    _record(recorder, loc, rot, dist, persp, lens)
    return True


# Draw handler (immediate large changes)
def _viewport_draw_callback():
    """POST_VIEW draw handler: record only significant camera changes."""
    global _previous_matrix_viewport_key
    recorder = get_recorder()
    if not recorder.recording:
        return

    try:
        vp = _get_viewport_state()
        if vp is None:
            return

        loc, rot, dist, persp, lens, vm = vp

        # A different area has a different matrix even when the user did not
        # navigate. Establish its baseline and let the periodic sampler record
        # the switch if this is genuinely the most recently used viewport.
        if (
            recorder._prev_view_matrix is None
            or _previous_matrix_viewport_key != _last_viewport_key
        ):
            recorder._prev_view_matrix = vm
            _previous_matrix_viewport_key = _last_viewport_key
            return

        last = recorder.viewport.last_resolved()
        if vm == recorder._prev_view_matrix:
            # Focal length changes the projection matrix, not view_matrix.
            if last is not None and abs(lens - last[4]) > 0.001:
                _record(recorder, loc, rot, dist, persp, lens)
            return
        recorder._prev_view_matrix = vm

        if last is None:
            _record(recorder, loc, rot, dist, persp, lens)
            return

        last_loc, last_rot, last_dist, last_persp, last_lens = last

        # Relative thresholds: scale with view distance
        zoom_thresh = max(0.01, abs(last_dist) * 0.01) if last_dist else 0.01
        loc_thresh = max(0.01, abs(last_dist) * 0.01) if last_dist else 0.01

        if persp != last_persp:
            _record(recorder, loc, rot, dist, persp, lens)
        elif abs(dist - last_dist) > zoom_thresh:
            _record(recorder, loc, rot, dist, persp, lens)
        elif _vec3_dist(loc, last_loc) > loc_thresh:
            _record(recorder, loc, rot, dist, persp, lens)
        elif _quaternion_angle(rot, last_rot) >= math.radians(_ROT_DEG):
            _record(recorder, loc, rot, dist, persp, lens)
        elif abs(lens - last_lens) > 0.001:
            _record(recorder, loc, rot, dist, persp, lens)
        # The timer handles smaller changes.

    except (AttributeError, ReferenceError, RuntimeError, TypeError, ValueError) as exc:
        _log_debug_failure("Viewport draw capture failed", exc)


# Periodic timer (slow drift / small accumulations)
def _viewport_periodic():
    """Timer: record viewport state if it differs from the last entry (any difference)."""
    recorder = get_recorder()
    if not recorder.recording:
        return 0.5

    try:
        vp = _get_viewport_state()
        if vp is None:
            return 0.1

        loc, rot, dist, persp, lens, _ = vp
        last = recorder.viewport.last_resolved()
        if _differs_from_last(loc, rot, dist, persp, lens, last):
            _record(recorder, loc, rot, dist, persp, lens)

    except (AttributeError, ReferenceError, RuntimeError, TypeError, ValueError) as exc:
        _log_debug_failure("Periodic viewport capture failed", exc)

    return 0.1
