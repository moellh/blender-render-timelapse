"""Pure tests for viewport resolution and camera timeline generation."""

from __future__ import annotations

import importlib.util
import logging
import math
from pathlib import Path
import sys
import types

import pytest


def _load_camera_modes():
    """Load camera_modes without importing the Blender-dependent add-on root."""
    namespace = "_render_timelapse_camera_tests"
    package = types.ModuleType(namespace)
    package.__path__ = []
    rendering = types.ModuleType(f"{namespace}.rendering")
    rendering.__path__ = []
    log = types.ModuleType(f"{namespace}.log")
    log.get_logger = lambda: logging.getLogger(namespace)

    sys.modules[namespace] = package
    sys.modules[f"{namespace}.rendering"] = rendering
    sys.modules[f"{namespace}.log"] = log

    path = (
        Path(__file__).resolve().parents[1]
        / "render_timelapse"
        / "rendering"
        / "camera_modes.py"
    )
    name = f"{namespace}.rendering.camera_modes"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


camera = _load_camera_modes()


def _view(
    entry_id: int,
    timestamp: float,
    *,
    state=0,
    loc=(0.0, 0.0, 0.0),
    rot=(1.0, 0.0, 0.0, 0.0),
    dist=5.0,
    persp="PERSP",
    lens=50.0,
):
    result = {
        "id": entry_id,
        "t": timestamp,
        "loc": list(loc),
        "rot": list(rot),
        "dist": dist,
        "persp": persp,
        "lens": lens,
    }
    if state is not None:
        result["state"] = state
    return result


def _norm(quaternion):
    return math.sqrt(sum(value * value for value in quaternion))


def test_slerp_has_normalized_endpoints_and_correct_midpoint():
    q1 = (2.0, 0.0, 0.0, 0.0)
    q2 = (math.sqrt(2.0), 0.0, 0.0, math.sqrt(2.0))

    assert camera._quat_slerp(q1, q2, 0.0) == pytest.approx((1.0, 0.0, 0.0, 0.0))
    assert camera._quat_slerp(q1, q2, 1.0) == pytest.approx(
        (math.sqrt(0.5), 0.0, 0.0, math.sqrt(0.5))
    )
    assert camera._quat_slerp(q1, q2, 0.5) == pytest.approx(
        (math.cos(math.pi / 8.0), 0.0, 0.0, math.sin(math.pi / 8.0))
    )


def test_slerp_near_parallel_is_finite_normalized_and_stable():
    result = camera._quat_slerp(
        (1.0, 0.0, 0.0, 0.0),
        (1.0, 1e-9, 0.0, 0.0),
        0.5,
    )

    assert all(math.isfinite(value) for value in result)
    assert _norm(result) == pytest.approx(1.0)
    assert 0.0 < result[1] < 1e-9


def test_compact_omissions_and_legacy_refs_resolve_by_id_or_index():
    entries = [
        _view(10, 0.0, loc=(1.0, 2.0, 3.0), dist=7.0),
        {
            "id": 20,
            "t": 1.0,
            "state": 0,
            "rot": [math.sqrt(0.5), 0.0, 0.0, math.sqrt(0.5)],
        },
        {
            "id": 30,
            "t": 2.0,
            "state": 0,
            "loc_ref": 10,       # legacy reference by ID
            "rot_ref": 20,
            "dist_ref": 0,       # legacy reference by list index
            # persp omitted using compact implicit inheritance
        },
    ]

    resolved = camera._resolve_viewport_entries(entries)
    assert resolved[1]["loc"] == [1.0, 2.0, 3.0]
    assert resolved[1]["dist"] == 7.0
    assert resolved[2]["loc"] == [1.0, 2.0, 3.0]
    assert resolved[2]["rot"] == entries[1]["rot"]
    assert resolved[2]["dist"] == 7.0
    assert resolved[2]["persp"] == "PERSP"


def test_reference_cycles_terminate_without_recursion_error():
    entries = [
        {"id": 7, "t": 0.0, "loc_ref": 8},
        {"id": 8, "t": 1.0, "loc_ref": 7},
    ]

    assert camera.resolve_viewport_entry(entries[0], entries)["loc"] is None
    assert camera.resolve_viewport_entry(entries[1], entries)["loc"] is None


def test_active_branch_filter_keeps_baseline_and_unlinked_samples():
    entries = [
        _view(0, 0.0, state=99, loc=(0.0, 0.0, 0.0)),  # damaged root link
        _view(1, 1.0, state=1, loc=(10.0, 0.0, 0.0)),  # abandoned branch
        {
            "id": 2,
            "t": 2.0,
            "state": 2,
            # Compact omission inherits loc from the chronological sample above.
            "rot": [1.0, 0.0, 0.0, 0.0],
        },
        _view(3, 3.0, state=None, loc=(20.0, 0.0, 0.0)),
    ]
    timeline = [{"id": 0}, {"id": 2}]

    resolved = camera._resolve_viewport_entries(entries)
    filtered = camera._filter_active_viewport_entries(resolved, timeline)

    assert [entry["id"] for entry in filtered] == [0, 2, 3]
    assert filtered[1]["loc"] == [10.0, 0.0, 0.0]


def test_smooth_mode_animates_perspective_only_changes():
    entries = [
        _view(0, 0.0, persp="PERSP"),
        {"id": 1, "t": 1.0, "state": 0, "persp": "ORTHO"},
    ]
    timeline = [{"id": 0, "timestamp": 0.0}]

    frames = camera.compute_camera_keyframes(
        entries,
        timeline,
        "smooth",
        viewport_anim_length=6,
    )

    assert frames[0]["persp"] == "PERSP"
    assert frames[-1]["persp"] == "ORTHO"
    assert frames[-1]["frame"] == 6
    assert all(_norm(frame["rot"]) == pytest.approx(1.0) for frame in frames)


def test_viewport_lens_is_inherited_and_smoothly_interpolated():
    entries = [
        _view(0, 0.0, lens=24.0),
        {"id": 1, "t": 1.0, "state": 0, "lens": 85.0},
    ]
    resolved = camera._resolve_viewport_entries(entries)
    assert resolved[1]["loc"] == resolved[0]["loc"]
    assert resolved[1]["lens"] == 85.0

    frames = camera.compute_camera_keyframes(
        entries,
        [{"id": 0, "timestamp": 0.0}],
        "smooth",
        viewport_anim_length=4,
    )
    assert frames[0]["lens"] == pytest.approx(24.0)
    assert frames[-1]["lens"] == pytest.approx(85.0)
    assert frames[2]["lens"] == pytest.approx(54.5)


def test_corner_smoothing_uses_points_from_adjacent_viewport_blocks():
    entries = [
        _view(0, 0.0, state=0, loc=(0.0, 0.0, 0.0)),
        _view(1, 1.0, state=0, loc=(1.0, 0.0, 0.0)),
        _view(2, 2.0, state=1, loc=(1.0, 1.0, 0.0)),
    ]
    timeline = [
        {"id": 0, "timestamp": 0.0, "objects": {}},
        {"id": 1, "timestamp": 2.0, "objects": {}},
        {"id": 2, "timestamp": 4.0, "objects": {}},
    ]

    linear = camera.compute_camera_keyframes(
        entries,
        timeline,
        "smooth",
        state_anim_length=1,
        viewport_anim_length=4,
        camera_smoothness=0.0,
        camera_approximation=1.0,
    )
    smooth = camera.compute_camera_keyframes(
        entries,
        timeline,
        "smooth",
        state_anim_length=1,
        viewport_anim_length=4,
        camera_smoothness=1.0,
        camera_approximation=1.0,
    )

    linear_by_frame = {item["frame"]: item for item in linear}
    smooth_by_frame = {item["frame"]: item for item in smooth}
    assert linear_by_frame[2]["loc"][1] == pytest.approx(0.0)
    assert smooth_by_frame[2]["loc"][1] < 0.0
    assert linear_by_frame[7]["loc"][0] == pytest.approx(1.0)
    assert smooth_by_frame[7]["loc"][0] > 1.0


def test_viewport_easing_slows_on_both_sides_of_state_holds():
    entries = [
        _view(0, 0.0, state=0, loc=(0.0, 0.0, 0.0)),
        _view(1, 1.0, state=0, loc=(10.0, 0.0, 0.0)),
        _view(2, 2.0, state=1, loc=(20.0, 0.0, 0.0)),
    ]
    timeline = [
        {"id": 0, "timestamp": 0.0, "objects": {}},
        {"id": 1, "timestamp": 2.0, "objects": {}},
    ]

    frames = camera.compute_camera_keyframes(
        entries,
        timeline,
        "smooth",
        state_anim_length=2,
        viewport_anim_length=8,
        viewport_easing=50.0,
        camera_smoothness=0.0,
        camera_approximation=0.0,
    )
    by_frame = {item["frame"]: item for item in frames}

    assert timeline[1]["start_frame"] == 8
    assert timeline[1]["frame"] == 10
    assert by_frame[0]["loc"][0] == pytest.approx(0.0)
    assert by_frame[8]["loc"][0] == pytest.approx(10.0)
    assert by_frame[10]["loc"][0] == pytest.approx(10.0)
    assert by_frame[18]["loc"][0] == pytest.approx(20.0)

    first_step = by_frame[1]["loc"][0] - by_frame[0]["loc"][0]
    middle_step = by_frame[4]["loc"][0] - by_frame[3]["loc"][0]
    last_step = by_frame[8]["loc"][0] - by_frame[7]["loc"][0]
    resumed_step = by_frame[11]["loc"][0] - by_frame[10]["loc"][0]
    assert first_step < middle_step
    assert last_step < middle_step
    assert resumed_step < middle_step


def test_zero_viewport_easing_retains_linear_timing_and_clamps_inputs():
    assert camera._ease_viewport_progress(0.25, 0.0) == pytest.approx(0.25)
    assert camera._ease_viewport_progress(-1.0, 50.0) == pytest.approx(0.0)
    assert camera._ease_viewport_progress(2.0, 50.0) == pytest.approx(1.0)
    assert camera._ease_viewport_progress(0.25, -10.0) == pytest.approx(0.25)
    assert camera._ease_viewport_progress(0.25, 200.0) == pytest.approx(0.125)

    frames = camera.compute_camera_keyframes(
        [
            _view(0, 0.0, loc=(0.0, 0.0, 0.0)),
            _view(1, 1.0, loc=(8.0, 0.0, 0.0)),
        ],
        [{"id": 0, "timestamp": 0.0, "objects": {}}],
        "smooth",
        viewport_anim_length=8,
        viewport_easing=0.0,
        camera_smoothness=0.0,
        camera_approximation=0.0,
    )
    assert [item["loc"][0] for item in frames] == pytest.approx(
        list(range(9))
    )


def test_adaptive_timing_is_opt_in_bounded_and_deterministic():
    low_motion = [
        _view(0, 0.0, loc=(0.0, 0.0, 0.0)),
        _view(1, 0.2, loc=(0.1, 0.0, 0.0)),
    ]
    dense_far_motion = [
        _view(index, index * 0.2, loc=(index * 2.0, 0.0, 0.0))
        for index in range(13)
    ]

    legacy = camera.compute_camera_keyframes(
        low_motion,
        [{"id": 0, "timestamp": 0.0}],
        "smooth",
        viewport_anim_length=20,
    )
    low = camera.compute_camera_keyframes(
        low_motion,
        [{"id": 0, "timestamp": 0.0}],
        "smooth",
        viewport_anim_length=20,
        adaptive_timing=True,
        adaptive_min_frames=6,
        adaptive_max_frames=36,
    )
    high_a = camera.compute_camera_keyframes(
        dense_far_motion,
        [{"id": 0, "timestamp": 0.0}],
        "smooth",
        viewport_anim_length=20,
        adaptive_timing=True,
        min_viewport_anim_length=6,
        max_viewport_anim_length=36,
    )
    high_b = camera.compute_camera_keyframes(
        dense_far_motion,
        [{"id": 0, "timestamp": 0.0}],
        "smooth",
        viewport_anim_length=20,
        adaptive_timing=True,
        adaptive_min_frames=6,
        adaptive_max_frames=36,
    )

    assert legacy[-1]["frame"] == 20
    assert 6 <= low[-1]["frame"] <= 36
    assert low[-1]["frame"] < high_a[-1]["frame"] <= 36
    assert high_a == high_b


def test_adaptive_density_distance_and_time_each_affect_duration():
    def duration(points, *, density=0.0, distance=0.0, elapsed=0.0):
        return camera._adaptive_block_length(
            points,
            20,
            enabled=True,
            minimum=2,
            maximum=80,
            density_weight=density,
            distance_weight=distance,
            time_weight=elapsed,
        )

    sparse = [_view(0, 0.0), _view(1, 2.0, loc=(1.0, 0.0, 0.0))]
    dense = [
        _view(index, index * 0.25, loc=(index / 8.0, 0.0, 0.0))
        for index in range(9)
    ]
    near = [_view(0, 0.0), _view(1, 2.0, loc=(0.1, 0.0, 0.0))]
    far = [_view(0, 0.0), _view(1, 2.0, loc=(40.0, 0.0, 0.0))]
    quick = [_view(0, 0.0), _view(1, 0.25, loc=(1.0, 0.0, 0.0))]
    long = [_view(0, 0.0), _view(1, 8.0, loc=(1.0, 0.0, 0.0))]

    assert duration(sparse, density=1.0) < duration(dense, density=1.0)
    assert duration(near, distance=1.0) < duration(far, distance=1.0)
    assert duration(quick, elapsed=1.0) < duration(long, elapsed=1.0)


def test_direct_mode_tolerates_smooth_only_kwargs():
    timeline = [{"id": 0, "timestamp": 0.0}]
    frames = camera.compute_camera_keyframes(
        [_view(0, 0.0)],
        timeline,
        "direct",
        adaptive_timing=True,
        camera_smoothness=0.25,
    )

    assert frames
    assert frames[-1]["loc"] == [0.0, 0.0, 0.0]


def test_adaptive_state_timing_scales_with_visual_change():
    base = {
        "objects": {
            "Cube": {
                "location": [0, 0, 0],
                "mesh": {"topology_hash": "same", "vertices": [[0, 0, 0]]},
            }
        }
    }
    small = {
        "objects": {
            "Cube": {
                "location": [0.1, 0, 0],
                "mesh": {"topology_hash": "same", "vertices": [[0, 0, 0]]},
            }
        }
    }
    large = {
        "objects": {
            "Cube": {
                "location": [2, 0, 0],
                "mesh": {"topology_hash": "new", "vertices": [[0, 0, 0], [1, 0, 0]]},
                "material_slots": [{"snapshot": "new-material"}],
            },
            "Sphere": {"location": [0, 0, 0]},
        }
    }

    fixed = camera._adaptive_state_length(base, large, 10, enabled=False)
    small_duration = camera._adaptive_state_length(base, small, 10, enabled=True)
    large_duration = camera._adaptive_state_length(base, large, 10, enabled=True)
    assert fixed == 10
    assert 6 <= small_duration < large_duration <= 30
