"""
Camera interpolation modes for viewport-to-camera conversion.

Each mode takes a list of viewport entries and produces camera keyframes:

    Input entry:  {"id": N, "t": float, "state": int or None,
                   "loc": [x,y,z] or None, "loc_ref": int or None,
                   "rot": [w,x,y,z] or None, "rot_ref": int or None,
                   "dist": float or None, "dist_ref": int or None,
                   "persp": str or None, "persp_ref": int or None,
                   "lens": float or None, "lens_ref": int or None}

    Output frame: {"frame": int, "loc": [x,y,z], "rot": [w,x,y,z],
                   "dist": float, "persp": str, "lens": float}

Modes:
  - direct: 1 keyframe per viewport/state event, no extra interpolation.
  - smooth: segmented Catmull-Rom interpolation with optional adaptive timing.
"""
import math
from typing import Optional

from ..log import get_logger

_logger = get_logger()


# Entry resolution

_VIEW_FIELDS = (
    ("loc", "loc_ref"),
    ("rot", "rot_ref"),
    ("dist", "dist_ref"),
    ("persp", "persp_ref"),
    ("lens", "lens_ref"),
)


def _entry_index(entry: dict, entries: list[dict]) -> Optional[int]:
    """Return *entry*'s position, preferring identity over duplicate equality."""
    for index, candidate in enumerate(entries):
        if candidate is entry:
            return index

    entry_id = entry.get("id")
    if entry_id is not None:
        for index, candidate in enumerate(entries):
            if candidate.get("id") == entry_id:
                return index
    return None


def _build_id_index(entries: list[dict]) -> dict:
    """Build a tolerant viewport-ID lookup (first duplicate wins)."""
    result = {}
    for index, entry in enumerate(entries):
        entry_id = entry.get("id")
        try:
            if entry_id is not None and entry_id not in result:
                result[entry_id] = index
        except TypeError:
            # Malformed, unhashable IDs cannot be referenced and are ignored.
            continue
    return result


def _ref_index(ref, entries: list[dict], id_index: dict) -> Optional[int]:
    """Resolve a legacy reference by viewport ID, with index fallback."""
    try:
        target = id_index.get(ref)
    except TypeError:
        target = None
    if target is not None:
        return target
    if isinstance(ref, int) and not isinstance(ref, bool) and 0 <= ref < len(entries):
        return ref
    return None


def _resolve_entry_at(index: int, entries: list[dict], field: str,
                      ref_field: str, id_index: dict, cache: dict,
                      visiting: set):
    """Resolve one field with explicit refs and backward inheritance.

    Legacy recordings wrote ``*_ref`` fields. The current compact format
    omits unchanged fields, so the immediately preceding sample becomes the
    implicit reference. Explicit refs take precedence, and a per-field
    visiting set makes malformed cycles terminate without recursion errors.
    """
    key = (index, field)
    if key in cache:
        return cache[key]
    if key in visiting or not (0 <= index < len(entries)):
        return None

    visiting.add(key)
    entry = entries[index]
    value = entry.get(field)
    if value is not None:
        result = value
    else:
        result = None
        ref = entry.get(ref_field)
        if ref is not None:
            target = _ref_index(ref, entries, id_index)
            if target is not None:
                result = _resolve_entry_at(
                    target, entries, field, ref_field,
                    id_index, cache, visiting,
                )

        # Compact implicit inheritance, also a safe fallback for a broken
        # legacy reference.
        if result is None and index > 0:
            result = _resolve_entry_at(
                index - 1, entries, field, ref_field,
                id_index, cache, visiting,
            )

    visiting.remove(key)
    cache[key] = result
    return result


def _resolve_entry(entry: dict, entries: list[dict],
                   field: str, ref_field: str):
    """Resolve a viewport field while retaining the original helper API."""
    index = _entry_index(entry, entries)
    working_entries = entries
    if index is None:
        # This is mainly useful to callers resolving an entry before appending
        # it. Treat all supplied entries as its chronological predecessors.
        working_entries = [*entries, entry]
        index = len(working_entries) - 1
    return _resolve_entry_at(
        index,
        working_entries,
        field,
        ref_field,
        _build_id_index(working_entries),
        {},
        set(),
    )


def resolve_viewport_entry(entry: dict, entries: list[dict]) -> dict:
    """Resolve one viewport entry to concrete compatibility-safe values."""
    index = _entry_index(entry, entries)
    if index is None:
        index = len(entries)
    result = {
        "id": entry.get("id", index),
        "t": entry.get("t", 0.0),
        "state": entry.get("state"),
        "loc": _resolve_entry(entry, entries, "loc", "loc_ref"),
        "rot": _resolve_entry(entry, entries, "rot", "rot_ref"),
        "dist": _resolve_entry(entry, entries, "dist", "dist_ref"),
        "persp": _resolve_entry(entry, entries, "persp", "persp_ref"),
        "lens": _resolve_entry(entry, entries, "lens", "lens_ref"),
    }
    if result["lens"] is None:
        result["lens"] = 50.0
    return result


def _resolve_viewport_entries(entries: list[dict]) -> list[dict]:
    """Resolve all samples with a shared cache, avoiding quadratic ref walks."""
    id_index = _build_id_index(entries)
    cache = {}
    resolved = []
    for index, entry in enumerate(entries):
        item = {
            "id": entry.get("id", index),
            "t": entry.get("t", 0.0),
            "state": entry.get("state"),
        }
        for field, ref_field in _VIEW_FIELDS:
            item[field] = _resolve_entry_at(
                index, entries, field, ref_field,
                id_index, cache, set(),
            )
        if item["lens"] is None:
            item["lens"] = 50.0
        resolved.append(item)
    return resolved


def _is_complete_view(entry: dict) -> bool:
    """Return whether a sample has everything needed to position a camera."""
    return all(entry.get(field) is not None for field, _ in _VIEW_FIELDS)


def _filter_active_viewport_entries(resolved: list[dict],
                                    timeline: list[dict]) -> list[dict]:
    """Drop samples attached exclusively to abandoned state-tree branches.

    Unlinked samples are retained because older recordings and viewport-only
    events may not carry a state ID. The first complete sample is also kept as
    a camera baseline even for a damaged recording whose root ID is missing.
    With no usable timeline IDs there is no branch information, so all samples
    remain available.
    """
    active_ids = set()
    for state in timeline:
        if not isinstance(state, dict) or "id" not in state:
            continue
        try:
            active_ids.add(state["id"])
        except TypeError:
            continue
    if not active_ids:
        return list(resolved)

    initial_index = next(
        (index for index, entry in enumerate(resolved) if _is_complete_view(entry)),
        None,
    )
    filtered = []
    for index, entry in enumerate(resolved):
        state_id = entry.get("state")
        try:
            is_active = state_id in active_ids
        except TypeError:
            is_active = False
        if index == initial_index or state_id is None or is_active:
            filtered.append(entry)
    return filtered


# Math helpers
def _vec3_sub(a, b):
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _vec3_len(v):
    return math.sqrt(v[0] ** 2 + v[1] ** 2 + v[2] ** 2)


def _vec3_lerp(a, b, t):
    return (a[0] + (b[0] - a[0]) * t,
            a[1] + (b[1] - a[1]) * t,
            a[2] + (b[2] - a[2]) * t)


def _quat_dot(q1, q2):
    return q1[0] * q2[0] + q1[1] * q2[1] + q1[2] * q2[2] + q1[3] * q2[3]


def _quat_normalize(q, fallback=(1.0, 0.0, 0.0, 0.0)):
    """Return a finite unit quaternion, using *fallback* for zero input."""
    try:
        values = tuple(float(q[index]) for index in range(4))
        norm = math.sqrt(sum(value * value for value in values))
    except (IndexError, TypeError, ValueError, OverflowError):
        values = ()
        norm = 0.0
    if norm > 1e-12 and math.isfinite(norm):
        return tuple(value / norm for value in values)

    try:
        fallback_values = tuple(float(fallback[index]) for index in range(4))
        fallback_norm = math.sqrt(sum(value * value for value in fallback_values))
    except (IndexError, TypeError, ValueError, OverflowError):
        fallback_values = (1.0, 0.0, 0.0, 0.0)
        fallback_norm = 1.0
    if fallback_norm <= 1e-12 or not math.isfinite(fallback_norm):
        return (1.0, 0.0, 0.0, 0.0)
    return tuple(value / fallback_norm for value in fallback_values)


def _quat_slerp(q1, q2, t):
    """Shortest-path normalized SLERP for ``[w, x, y, z]`` quaternions.

    Exact endpoints preserve the caller's normalized representation. Nearly
    parallel inputs use normalized linear interpolation to avoid division by a
    very small sine while remaining continuous and finite.
    """
    q1_norm = _quat_normalize(q1)
    q2_norm = _quat_normalize(q2, fallback=q1_norm)
    try:
        amount = float(t)
    except (TypeError, ValueError):
        amount = 0.0
    if not math.isfinite(amount):
        amount = 0.0
    amount = max(0.0, min(1.0, amount))
    if amount <= 0.0:
        return q1_norm
    if amount >= 1.0:
        return q2_norm

    dot = max(-1.0, min(1.0, _quat_dot(q1_norm, q2_norm)))
    q2_short = q2_norm
    if dot < 0.0:
        dot = -dot
        q2_short = tuple(-value for value in q2_norm)

    if dot > 0.9995:
        blended = tuple(
            q1_norm[index] + amount * (q2_short[index] - q1_norm[index])
            for index in range(4)
        )
        return _quat_normalize(blended, fallback=q1_norm)

    theta = math.acos(max(-1.0, min(1.0, dot)))
    sin_theta = math.sin(theta)
    if abs(sin_theta) <= 1e-12:
        return q1_norm
    weight_1 = math.sin((1.0 - amount) * theta) / sin_theta
    weight_2 = math.sin(amount * theta) / sin_theta
    blended = tuple(
        weight_1 * q1_norm[index] + weight_2 * q2_short[index]
        for index in range(4)
    )
    return _quat_normalize(blended, fallback=q1_norm)


def _quat_angle(q1, q2):
    """Return the shortest physical rotation angle between two quaternions."""
    a = _quat_normalize(q1)
    b = _quat_normalize(q2, fallback=a)
    dot = max(-1.0, min(1.0, abs(_quat_dot(a, b))))
    return 2.0 * math.acos(dot)


def _lerp_scalar(a, b, t):
    return a + (b - a) * t


def _finite_float(value, default=0.0):
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return result if math.isfinite(result) else default


def _clamp(value, lower, upper):
    return max(lower, min(upper, value))


def _ease_viewport_progress(progress: float, easing_percent: float) -> float:
    """Remap camera-block progress to ease into and out of state holds.

    ``easing_percent`` is the total percentage of the block reserved for
    easing, split evenly between acceleration and deceleration. The remaining
    middle section travels at a constant speed. Zero retains the historical
    linear timing, while 100 uses half the block for each easing ramp.
    """
    progress = _clamp(_finite_float(progress), 0.0, 1.0)
    easing = _clamp(_finite_float(easing_percent, 50.0), 0.0, 100.0) / 100.0
    ramp = easing * 0.5
    if ramp <= 1e-12:
        return progress

    # Integrate a trapezoidal velocity curve and normalize its area to one.
    peak_speed = 1.0 / (1.0 - ramp)
    if progress < ramp:
        return peak_speed * progress * progress / (2.0 * ramp)
    if progress > 1.0 - ramp:
        remaining = 1.0 - progress
        return 1.0 - peak_speed * remaining * remaining / (2.0 * ramp)
    return peak_speed * (progress - ramp * 0.5)


def _camera_changed(first: dict, second: dict) -> bool:
    """Return whether two complete samples describe visible camera motion."""
    return (
        first.get("persp") != second.get("persp")
        or abs(_finite_float(second.get("dist"))
               - _finite_float(first.get("dist"))) > 0.001
        or _vec3_len(_vec3_sub(second["loc"], first["loc"])) > 0.001
        or _quat_angle(first["rot"], second["rot"]) > 0.01
        or abs(_finite_float(second.get("lens"), 50.0)
               - _finite_float(first.get("lens"), 50.0)) > 0.001
    )


def _camera_path_distance(points: list[dict]) -> float:
    """Estimate camera travel including orbit, zoom, rotation, and view mode."""
    total = 0.0
    for first, second in zip(points, points[1:]):
        location = _vec3_len(_vec3_sub(second["loc"], first["loc"]))
        zoom = abs(_finite_float(second.get("dist"))
                   - _finite_float(first.get("dist")))
        view_scale = max(
            1.0,
            (abs(_finite_float(first.get("dist")))
             + abs(_finite_float(second.get("dist")))) * 0.5,
        )
        rotation = _quat_angle(first["rot"], second["rot"]) * view_scale
        perspective = 1.0 if first.get("persp") != second.get("persp") else 0.0
        focal = abs(_finite_float(second.get("lens"), 50.0)
                    - _finite_float(first.get("lens"), 50.0)) / 50.0
        total += location + zoom + rotation + perspective + focal
    return total


def _adaptive_block_length(
    points: list[dict],
    base_length: int,
    *,
    enabled: bool = False,
    minimum: Optional[int] = None,
    maximum: Optional[int] = None,
    density_weight: float = 0.30,
    distance_weight: float = 0.45,
    time_weight: float = 0.25,
    reference_events: float = 4.0,
    reference_distance: float = 5.0,
    reference_seconds: float = 2.0,
) -> int:
    """Return a deterministic, bounded duration for one viewport block.

    ``base_length`` is preserved exactly while adaptive timing is disabled.
    When enabled, the duration scales with sample density, total camera travel,
    and recorded elapsed time. Each factor is independently capped so corrupt
    timestamps or extreme scenes cannot create unbounded frame ranges.
    """
    base = max(1, int(round(_finite_float(base_length, 20.0))))
    if not enabled:
        return base

    min_frames = max(
        1,
        int(round(_finite_float(
            minimum, max(1, base // 4),
        ))) if minimum is not None else max(1, base // 4),
    )
    max_frames = max(
        min_frames,
        int(round(_finite_float(
            maximum, base * 4,
        ))) if maximum is not None else base * 4,
    )

    if len(points) < 2:
        return min(max(base, min_frames), max_frames)

    elapsed = max(
        0.0,
        _finite_float(points[-1].get("t"))
        - _finite_float(points[0].get("t")),
    )
    transitions = max(1, len(points) - 1)

    ref_events = max(1e-6, _finite_float(reference_events, 4.0))
    ref_distance = max(1e-6, _finite_float(reference_distance, 5.0))
    ref_seconds = max(1e-6, _finite_float(reference_seconds, 2.0))
    # A quarter reference interval prevents same-timestamp bursts from
    # producing an infinite density while still rewarding dense sampling.
    observed_rate = transitions / max(elapsed, ref_seconds * 0.25)
    reference_rate = ref_events / ref_seconds

    density_scale = _clamp(observed_rate / reference_rate, 0.25, 4.0)
    distance_scale = _clamp(
        _camera_path_distance(points) / ref_distance, 0.25, 4.0,
    )
    time_scale = _clamp(elapsed / ref_seconds, 0.25, 4.0)

    weights = [
        max(0.0, _finite_float(density_weight, 0.30)),
        max(0.0, _finite_float(distance_weight, 0.45)),
        max(0.0, _finite_float(time_weight, 0.25)),
    ]
    weight_total = sum(weights)
    if weight_total <= 1e-12:
        scale = 1.0
    else:
        scale = (
            density_scale * weights[0]
            + distance_scale * weights[1]
            + time_scale * weights[2]
        ) / weight_total

    frames = int(math.floor(base * scale + 0.5))
    return max(min_frames, min(max_frames, frames))


def _adaptive_state_length(previous: dict, current: dict, base_length: int,
                           *, enabled: bool, minimum: Optional[int] = None,
                           maximum: Optional[int] = None) -> int:
    """Allocate more frames to visually larger object-state changes."""
    base = max(1, int(base_length))
    if not enabled:
        return base
    score = 0.0
    before = previous.get("objects", {})
    after = current.get("objects", {})
    before_names = {name for name in before if not name.endswith("_removed")}
    after_names = {name for name in after if not name.endswith("_removed")}
    score += 3.0 * len(before_names ^ after_names)
    score += 2.0 * sum(1 for name in after if name.endswith("_removed"))

    for name in before_names & after_names:
        old = before.get(name)
        new = after.get(name)
        if not isinstance(old, dict) or not isinstance(new, dict):
            continue
        if any(old.get(field) != new.get(field)
               for field in ("location", "rotation", "scale")):
            score += 0.75
        if old.get("material_slots") != new.get("material_slots"):
            score += 1.25
        if old.get("modifiers") != new.get("modifiers"):
            score += 1.5
        old_mesh = old.get("mesh")
        new_mesh = new.get("mesh")
        if isinstance(old_mesh, dict) and isinstance(new_mesh, dict):
            if old_mesh.get("topology_hash") != new_mesh.get("topology_hash"):
                score += 3.0
            elif old_mesh.get("vertices") != new_mesh.get("vertices"):
                old_vertices = old_mesh.get("vertices", [])
                new_vertices = new_mesh.get("vertices", [])
                if old_vertices and len(old_vertices) == len(new_vertices):
                    changed = sum(
                        first != second
                        for first, second in zip(old_vertices, new_vertices)
                    )
                    score += 0.5 + min(2.5, 3.0 * changed / len(old_vertices))
                else:
                    score += 1.0

    lower = max(1, int(minimum if minimum is not None else round(base * 0.6)))
    upper = max(lower, int(maximum if maximum is not None else round(base * 3.0)))
    scale = 0.7 + min(2.3, math.log1p(score) / math.log(4.0))
    return int(round(_clamp(base * scale, lower, upper)))


# Catmull-Rom spline helpers
def _catmull_rom(p0, p1, p2, p3, t):
    """Catmull-Rom interpolation at t ∈ [0,1] between p1 and p2."""
    t2 = t * t
    t3 = t2 * t
    return (
        0.5 * (2 * p1 + (-p0 + p2) * t +
               (2 * p0 - 5 * p1 + 4 * p2 - p3) * t2 +
               (-p0 + 3 * p1 - 3 * p2 + p3) * t3)
    )


def _vec3_catmull_rom(p0, p1, p2, p3, t):
    return tuple(_catmull_rom(p0[i], p1[i], p2[i], p3[i], t) for i in range(3))


def _quat_catmull_rom(p0, p1, p2, p3, t):
    """Smooth quaternion interpolation using Catmull-Rom on 4D vector, normalized."""
    p0 = _quat_normalize(p0)
    p1 = _quat_normalize(p1, fallback=p0)
    p2 = _quat_normalize(p2, fallback=p1)
    p3 = _quat_normalize(p3, fallback=p2)
    q0 = p0 if _quat_dot(p0, p1) >= 0 else (-p0[0], -p0[1], -p0[2], -p0[3])
    q2 = p2 if _quat_dot(p2, p1) >= 0 else (-p2[0], -p2[1], -p2[2], -p2[3])
    q3 = p3 if _quat_dot(p3, p1) >= 0 else (-p3[0], -p3[1], -p3[2], -p3[3])

    q = tuple(_catmull_rom(q0[i], p1[i], q2[i], q3[i], t) for i in range(4))
    return _quat_normalize(q, fallback=p1)


# Direct mode
def compute_direct(resolved: list[dict], timeline: list[dict], **_kwargs) -> list[dict]:
    """One keyframe per viewport/state entry in chronological order."""
    events = []
    for s in timeline:
        events.append({"type": "state", "t": s.get("timestamp", 0.0), "ref": s})
    for v in resolved:
        if not _is_complete_view(v):
            continue
        events.append({"type": "view", "t": v["t"], "ref": v})
        
    # Sort chronologically
    events.sort(key=lambda x: x["t"])
    
    # Find initial camera state
    last_v = None
    for ev in events:
        if ev["type"] == "view":
            last_v = ev["ref"]
            break
            
    frames: list[dict] = []
    for i, ev in enumerate(events):
        if ev["type"] == "state":
            ev["ref"]["frame"] = i
        elif ev["type"] == "view":
            last_v = ev["ref"]
            
        if last_v is not None:
            frames.append({
                "frame": i,
                "loc": last_v["loc"],
                "rot": last_v["rot"],
                "dist": last_v["dist"],
                "persp": last_v["persp"],
                "lens": last_v.get("lens", 50.0),
            })
            
    _logger.debug("Direct: %d frames total (%d camera)", len(events), len(frames))
    return frames


# Smooth mode (Catmull-Rom)
def compute_smooth(resolved: list[dict],
                   timeline: list[dict],
                   state_anim_length: int = 8,
                   viewport_anim_length: int = 24,
                   viewport_easing: float = 50.0,
                   camera_smoothness: float = 1.0,
                   camera_approximation: float = 0.75,
                   adaptive_timing: bool = False,
                   adaptive_min_frames: Optional[int] = None,
                   adaptive_max_frames: Optional[int] = None,
                   adaptive_density_weight: float = 0.30,
                   adaptive_distance_weight: float = 0.45,
                   adaptive_time_weight: float = 0.25,
                   adaptive_reference_events: float = 4.0,
                   adaptive_reference_distance: float = 5.0,
                   adaptive_reference_seconds: float = 2.0,
                   adaptive_state_min_frames: Optional[int] = None,
                   adaptive_state_max_frames: Optional[int] = None,
                   **kwargs) -> list[dict]:
    """Build alternating viewport and object-state animation blocks.

    Adaptive timing is opt-in so existing calls retain their fixed
    ``viewport_anim_length``. Alias kwargs are accepted for early callers that
    used ``min_viewport_anim_length``/``max_viewport_anim_length`` names.
    """
    if not timeline:
        return compute_direct(resolved, timeline, **kwargs)

    # Backward-compatible aliases used by prototypes and external callers.
    adaptive_timing = kwargs.get("adaptive", adaptive_timing)
    if adaptive_min_frames is None:
        for name in (
            "min_viewport_anim_length", "viewport_anim_length_min",
            "adaptive_min_length", "min_camera_frames",
        ):
            if name in kwargs:
                adaptive_min_frames = kwargs[name]
                break
    if adaptive_max_frames is None:
        for name in (
            "max_viewport_anim_length", "viewport_anim_length_max",
            "adaptive_max_length", "max_camera_frames",
        ):
            if name in kwargs:
                adaptive_max_frames = kwargs[name]
                break

    state_length = max(1, int(round(_finite_float(state_anim_length, 8.0))))
    view_length = max(1, int(round(_finite_float(viewport_anim_length, 24.0))))
    easing_percent = _clamp(
        _finite_float(viewport_easing, 50.0), 0.0, 100.0,
    )
    smoothness = _clamp(_finite_float(camera_smoothness, 1.0), 0.0, 1.0)
    approximation = _clamp(_finite_float(camera_approximation, 0.75), 0.0, 1.0)

    frames = []
    current_frame = 0

    # Process first state (instant realization at frame 0)
    timeline[0]["start_frame"] = 0
    timeline[0]["frame"] = 0
    
    # Start with a complete camera sample so malformed leading deltas cannot
    # make arithmetic in the interpolation loop fail.
    first_v = next((v for v in resolved if _is_complete_view(v)), None)
    last_cam = first_v
    complete_views = [view for view in resolved if _is_complete_view(view)]
    complete_positions = {
        id(view): index for index, view in enumerate(complete_views)
    }

    for i in range(len(timeline)):
        s_curr = timeline[i]

        # 1. Gather viewport entries between s_curr and s_next
        t_start = _finite_float(s_curr.get("timestamp", 0.0))
        t_end = (
            _finite_float(timeline[i + 1].get("timestamp", float("inf")), float("inf"))
            if i + 1 < len(timeline) else float("inf")
        )
        v_block = [
            v for v in resolved
            if _is_complete_view(v)
            and t_start <= _finite_float(v.get("t")) < t_end
        ]

        # 2. Viewport Animation Block
        if (
            v_block
            and last_cam is not None
            and any(_camera_changed(last_cam, view) for view in v_block)
        ):
            cam_start_frame = current_frame
            # The initial sample is also the first member of its timestamp
            # block. Avoid a synthetic duplicate segment and density event.
            v_pts = [last_cam] + [view for view in v_block if view is not last_cam]
            block_length = _adaptive_block_length(
                v_pts,
                view_length,
                enabled=bool(adaptive_timing),
                minimum=adaptive_min_frames,
                maximum=adaptive_max_frames,
                density_weight=adaptive_density_weight,
                distance_weight=adaptive_distance_weight,
                time_weight=adaptive_time_weight,
                reference_events=adaptive_reference_events,
                reference_distance=adaptive_reference_distance,
                reference_seconds=adaptive_reference_seconds,
            )
            cam_end_frame = current_frame + block_length
            first_position = complete_positions.get(id(v_pts[0]), 0)
            last_position = complete_positions.get(
                id(v_pts[-1]),
                len(complete_views) - 1,
            )
            previous_control = (
                complete_views[first_position - 1]
                if first_position > 0
                else v_pts[0]
            )
            next_control = (
                complete_views[last_position + 1]
                if last_position + 1 < len(complete_views)
                else v_pts[-1]
            )
            padded = [previous_control] + v_pts + [next_control]

            for f in range(cam_start_frame, cam_end_frame + 1):
                linear_progress = (f - cam_start_frame) / block_length
                t_norm = _ease_viewport_progress(
                    linear_progress, easing_percent,
                )
                num_segments = len(v_pts) - 1
                seg_float = t_norm * num_segments
                seg_idx = int(seg_float)
                if seg_idx >= num_segments:
                    seg_idx = num_segments - 1
                    t_seg = 1.0
                else:
                    t_seg = seg_float - seg_idx

                # Catmull-Rom points
                p0 = padded[seg_idx]
                p1 = padded[seg_idx + 1]
                p2 = padded[seg_idx + 2]
                p3 = padded[seg_idx + 3] if seg_idx + 3 < len(padded) else padded[-1]

                # Apply camera_smoothness (0.0 = linear, 1.0 = smooth spline)
                lin_loc = _vec3_lerp(p1["loc"], p2["loc"], t_seg)
                cr_loc = _vec3_catmull_rom(p0["loc"], p1["loc"], p2["loc"], p3["loc"], t_seg)
                loc_full = _vec3_lerp(lin_loc, cr_loc, smoothness)

                lin_rot = _quat_slerp(p1["rot"], p2["rot"], t_seg)
                cr_rot = _quat_catmull_rom(p0["rot"], p1["rot"], p2["rot"], p3["rot"], t_seg)
                rot_full = _quat_slerp(lin_rot, cr_rot, smoothness)

                dist_full = _lerp_scalar(p1["dist"], p2["dist"], t_seg)
                persp_full = p2["persp"] if t_seg >= 0.5 else p1["persp"]
                lens_full = _lerp_scalar(
                    p1.get("lens", 50.0), p2.get("lens", 50.0), t_seg)

                # Apply camera_approximation (0.0 = direct path, 1.0 = full path)
                loc_direct = _vec3_lerp(v_pts[0]["loc"], v_pts[-1]["loc"], t_norm)
                rot_direct = _quat_slerp(v_pts[0]["rot"], v_pts[-1]["rot"], t_norm)
                dist_direct = _lerp_scalar(v_pts[0]["dist"], v_pts[-1]["dist"], t_norm)
                persp_direct = v_pts[-1]["persp"] if t_norm >= 0.5 else v_pts[0]["persp"]
                lens_direct = _lerp_scalar(
                    v_pts[0].get("lens", 50.0),
                    v_pts[-1].get("lens", 50.0),
                    t_norm,
                )

                loc = _vec3_lerp(loc_direct, loc_full, approximation)
                rot = _quat_slerp(rot_direct, rot_full, approximation)
                dist = _lerp_scalar(dist_direct, dist_full, approximation)
                persp = persp_full if approximation >= 0.5 else persp_direct
                lens = _lerp_scalar(lens_direct, lens_full, approximation)

                frames.append({
                    "frame": f, "loc": loc, "rot": rot, "dist": dist,
                    "persp": persp, "lens": lens,
                })

            last_cam = v_block[-1]
            current_frame += block_length
        else:
            # Even an identical sample advances the recording timestamp used by
            # the next adaptive block.
            if v_block:
                last_cam = v_block[-1]
            if last_cam:
                frames.append({
                    "frame": current_frame,
                    "loc": last_cam["loc"], "rot": last_cam["rot"],
                    "dist": last_cam["dist"], "persp": last_cam["persp"],
                    "lens": last_cam.get("lens", 50.0),
                })

        # 3. State Animation Block (for the NEXT state)
        if i + 1 < len(timeline):
            s_next = timeline[i + 1]
            s_next["start_frame"] = current_frame
            current_frame += _adaptive_state_length(
                s_curr,
                s_next,
                state_length,
                enabled=bool(adaptive_timing),
                minimum=adaptive_state_min_frames,
                maximum=adaptive_state_max_frames,
            )
            s_next["frame"] = current_frame

            # Emit a holding camera keyframe at the end of the state animation
            if last_cam:
                frames.append({
                    "frame": current_frame,
                    "loc": last_cam["loc"], "rot": last_cam["rot"],
                    "dist": last_cam["dist"], "persp": last_cam["persp"],
                    "lens": last_cam.get("lens", 50.0),
                })

    _logger.debug(
        "Smooth block-based: %d camera keyframes, end frame %d",
        len(frames), current_frame,
    )
    return frames





# Mode dispatch
def compute_camera_keyframes(viewport_entries: list[dict],
                             timeline: list[dict],
                             mode: str = "smooth",
                             **kwargs) -> list[dict]:
    """Compute camera keyframes from viewport entries using the given mode.

    Args:
        viewport_entries: raw viewport array from JSON
        timeline:         the state timeline for interleaving in direct mode
        mode:             "direct" or "smooth"
        **kwargs:         passed to mode-specific function.

    Returns:
        list of {"frame": int, "loc": [...], "rot": [...], "dist": float, "persp": str}
    """
    # Resolve against the complete chronological stream first. An active
    # sample may legitimately inherit an omitted compact field from a sample later
    # filtered as belonging to an abandoned state branch.
    resolved = _resolve_viewport_entries(viewport_entries)
    resolved = _filter_active_viewport_entries(resolved, timeline)

    mode = str(mode).lower()
    if mode == "direct":
        return compute_direct(resolved, timeline, **kwargs)
    elif mode == "smooth":
        return compute_smooth(resolved, timeline, **kwargs)
    else:
        _logger.warning("Unknown camera mode '%s', falling back to smooth", mode)
        return compute_smooth(resolved, timeline, **kwargs)
