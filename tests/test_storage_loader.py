"""Portable recording I/O and schema-expansion tests."""

from __future__ import annotations

import importlib.util
import logging
import math
from pathlib import Path
import sys
import types

import pytest


ROOT = Path(__file__).resolve().parents[1]


def _load_storage(name="_rtl_storage_tests.storage"):
    spec = importlib.util.spec_from_file_location(
        name, ROOT / "render_timelapse" / "storage.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


storage = _load_storage()


def _load_loader():
    namespace = "_render_timelapse_loader_tests"
    package = types.ModuleType(namespace)
    package.__path__ = []
    rendering = types.ModuleType(f"{namespace}.rendering")
    rendering.__path__ = []
    log = types.ModuleType(f"{namespace}.log")
    log.get_logger = lambda: logging.getLogger(namespace)
    sys.modules.update({
        namespace: package,
        f"{namespace}.rendering": rendering,
        f"{namespace}.log": log,
        f"{namespace}.storage": storage,
    })
    path = ROOT / "render_timelapse" / "rendering" / "loader.py"
    name = f"{namespace}.rendering.loader"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


loader = _load_loader()


@pytest.mark.parametrize("suffix", [".json", ".json.gz", ".json.zst"])
def test_atomic_json_round_trip_and_failed_write_preserves_old_file(tmp_path, suffix):
    if suffix == ".json.zst" and not storage.zstd_available():
        pytest.skip("Zstandard unavailable in this interpreter")
    path = tmp_path / f"recording{suffix}"
    original = {"unicode": "Süß", "values": [1, 2, 3]}
    storage.write_json(path, original, compression_level=1)
    assert storage.read_json(path) == original

    with pytest.raises(ValueError):
        storage.write_json(path, {"invalid": math.nan}, compression_level=1)
    assert storage.read_json(path) == original
    assert not (tmp_path / f"recording{suffix}.tmp").exists()


def test_current_compact_path_expands_deltas_sidecars_and_tombstones(tmp_path):
    sidecar = tmp_path / "mesh.json.gz"
    mesh = {
        "vertices": [[0, 0, 0]], "edges": [], "faces": [],
        "verts_count": 1, "edges_count": 0, "faces_count": 0,
    }
    storage.write_json(sidecar, [mesh], compact=True)
    data = {
        "version": "0.1",
        "addon": "render_timelapse",
        "state_tree": {
            "current_id": 2,
            "nodes": [
                {
                    "id": 0, "parent_id": None, "child_ids": [1], "t": 0.0,
                    "scene": {"active_object": "A"},
                    "objects": {"A": {
                        "name": "Visible A", "location": [0, 0, 0],
                        "mesh": {"file": sidecar.name, "idx": 0},
                    }},
                },
                {
                    "id": 1, "parent_id": 0, "child_ids": [2], "t": 1.0,
                    "scene": {"active_object": None},
                    "objects": {"A": {"location": [2, 0, 0]}},
                },
                {
                    "id": 2, "parent_id": 1, "child_ids": [], "t": 2.0,
                    "objects": {"A_removed": True},
                },
            ],
        },
        "viewport": [],
    }
    recording = tmp_path / "recording.json.zst"
    if not storage.zstd_available():
        recording = tmp_path / "recording.json.gz"
    storage.write_json(recording, data)

    loaded = loader.load_recording(str(recording))
    assert loaded is not None
    timeline = loader.build_active_timeline(loaded)
    assert timeline[0]["objects"]["A"]["mesh"] == mesh
    assert timeline[1]["scene"]["active_object"] is None
    assert timeline[1]["objects"]["A"]["name"] == "Visible A"
    assert timeline[1]["objects"]["A"]["location"] == [2, 0, 0]
    assert timeline[2]["objects"] == {"A_removed": True}


@pytest.mark.parametrize("version", ["0.2", "0.1.0", "9.0"])
def test_unsupported_versions_are_rejected(tmp_path, version):
    path = tmp_path / f"unsupported-{version}.json"
    storage.write_json(path, {
        "version": version,
        "addon": "render_timelapse",
        "state_tree": {"current_id": None, "nodes": []},
    })
    assert loader.load_recording(str(path)) is None


def test_parent_cycle_is_rejected_without_hanging():
    cyclic = {
        "version": "0.1", "addon": "render_timelapse",
        "state_tree": {
            "current_id": 1,
            "nodes": [
                {"id": 0, "parent_id": 1, "child_ids": [1]},
                {"id": 1, "parent_id": 0, "child_ids": [0]},
            ],
        },
    }
    assert loader.build_active_timeline(cyclic) == []


@pytest.mark.parametrize("version", [None, "1.0", "1.7"])
def test_legacy_object_and_field_refs_remain_loadable(version):
    data = {
        "addon": "render_timelapse",
        "state_tree": {
            "current_id": 1,
            "nodes": [
                {
                    "id": 0, "parent_id": None, "child_ids": [1], "t": 0.0,
                    "scene": {"mode": "OBJECT"},
                    "objects": {"A": {
                        "location": [0, 0, 0], "data_type": "EMPTY",
                    }},
                },
                {
                    "id": 1, "parent_id": 0, "child_ids": [], "t": 1.0,
                    "scene": {"mode_ref": 0},
                    "objects": {"A": 0},
                },
            ],
        },
    }
    if version is not None:
        data["version"] = version
    assert loader._validate_recording(data) is None
    timeline = loader.build_active_timeline(data)
    assert timeline[-1]["scene"]["mode"] == "OBJECT"
    assert timeline[-1]["objects"]["A"]["location"] == [0, 0, 0]


@pytest.mark.parametrize("version", ["2.0", "2.8"])
def test_transitional_compact_2x_recordings_remain_loadable(version):
    data = {
        "version": version,
        "addon": "render_timelapse",
        "state_tree": {
            "current_id": 1,
            "nodes": [
                {
                    "id": 0,
                    "parent_id": None,
                    "child_ids": [1],
                    "objects": {
                        "A": {"name": "A", "location": [0, 0, 0]},
                    },
                },
                {
                    "id": 1,
                    "parent_id": 0,
                    "child_ids": [],
                    "objects": {"A": {"location": [2, 0, 0]}},
                },
            ],
        },
    }
    assert loader._validate_recording(data) is None
    timeline = loader.build_active_timeline(data)
    assert timeline[-1]["objects"]["A"] == {
        "name": "A",
        "location": [2, 0, 0],
    }


def test_malformed_legacy_object_and_mesh_reference_cycles_terminate():
    object_cycle = {
        "version": "1.0", "addon": "render_timelapse",
        "state_tree": {
            "current_id": 1,
            "nodes": [
                {"id": 0, "parent_id": None, "child_ids": [1],
                 "objects": {"A": 1}},
                {"id": 1, "parent_id": 0, "child_ids": [],
                 "objects": {"A": 0}},
            ],
        },
    }
    timeline = loader.build_active_timeline(object_cycle)
    assert timeline and "A" not in timeline[-1]["objects"]

    mesh_cycle = {
        "version": "1.0", "addon": "render_timelapse",
        "state_tree": {
            "current_id": 1,
            "nodes": [
                {"id": 0, "parent_id": None, "child_ids": [1],
                 "objects": {"A": {"mesh": {
                     "vertices_ref": 1, "vertices_changed": []}}}},
                {"id": 1, "parent_id": 0, "child_ids": [],
                 "objects": {"A": {"mesh": {
                     "vertices_ref": 0, "vertices_changed": []}}}},
            ],
        },
    }
    timeline = loader.build_active_timeline(mesh_cycle)
    assert timeline[-1]["objects"]["A"]["mesh"]["vertices_ref"] in {0, 1}
