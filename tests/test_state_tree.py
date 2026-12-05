"""Pure regression tests for recording deltas and mesh patching."""

from __future__ import annotations

import importlib.util
import logging
from pathlib import Path
import sys
import threading
import types


def _load_recorder():
    namespace = "_render_timelapse_state_tests"
    package = types.ModuleType(namespace)
    package.__path__ = []
    tracking = types.ModuleType(f"{namespace}.tracking")
    tracking.__path__ = []
    log = types.ModuleType(f"{namespace}.log")
    log.get_logger = lambda: logging.getLogger(namespace)
    materials = types.ModuleType(f"{namespace}.materials")
    materials.serialize_material = lambda material: {}
    materials.snapshot_digest = lambda snapshot: "snapshot"
    storage = types.ModuleType(f"{namespace}.storage")
    storage.safe_sidecar_name = lambda name, identity, suffix: name + suffix
    storage.write_json = lambda *args, **kwargs: 0
    storage.stdlib_zstd_available = lambda: False
    bpy = types.ModuleType("bpy")

    sys.modules.update({
        namespace: package,
        f"{namespace}.tracking": tracking,
        f"{namespace}.log": log,
        f"{namespace}.materials": materials,
        f"{namespace}.storage": storage,
        "bpy": bpy,
    })
    path = (
        Path(__file__).resolve().parents[1]
        / "render_timelapse" / "tracking" / "recorder.py"
    )
    name = f"{namespace}.tracking.recorder"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


recorder = _load_recorder()


def _set_recording_bundle_paths(instance, root: Path, stamp="20260803_120000_000001"):
    instance.data_dir = str(root)
    instance._session_stamp = stamp
    instance._output_path = str(root / f"recording_{stamp}.json")
    instance._assets_dir = str(root / f"assets_{stamp}")
    instance._materials_dir = str(root / f"materials_{stamp}")
    instance._previews_dir = str(root / f"previews_{stamp}")


def test_recording_bundle_size_includes_every_session_output(tmp_path):
    instance = recorder.EventRecorder()
    _set_recording_bundle_paths(instance, tmp_path)

    files = {
        Path(instance._output_path): 11,
        Path(instance._output_path + ".gz"): 13,
        Path(instance._output_path + ".zst"): 17,
        Path(instance._assets_dir) / "abcdef" / "texture.png": 19,
        Path(instance._materials_dir) / "material.blend": 23,
        Path(instance._previews_dir) / "state_000001.jpg": 29,
        tmp_path / f"meshes_{instance._session_stamp}" / "Cube.json.zst": 31,
    }
    for path, size in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * size)

    # Staging data, unrelated files, and another recording session do not
    # belong to this durable bundle.
    capture = Path(instance._assets_dir) / ".capture" / "paint.png"
    capture.parent.mkdir(parents=True)
    capture.write_bytes(b"x" * 37)
    Path(instance._output_path + ".tmp").write_bytes(b"x" * 41)
    (tmp_path / "unrelated.bin").write_bytes(b"x" * 43)
    other = tmp_path / "previews_other_session" / "state_000001.jpg"
    other.parent.mkdir()
    other.write_bytes(b"x" * 47)

    assert instance._recording_bundle_size() == sum(files.values())


def test_recording_size_warns_at_selected_value_not_before(tmp_path, caplog):
    instance = recorder.EventRecorder()
    _set_recording_bundle_paths(instance, tmp_path)
    instance.max_file_size_mb = 1
    limit = 1024 * 1024

    output = Path(instance._output_path)
    output.write_bytes(b"x" * (limit - 1))
    with caplog.at_level(logging.WARNING, logger=recorder._logger.name):
        assert instance._update_recording_size() == limit - 1
        assert not [
            record for record in caplog.records
            if "reached warning size" in record.getMessage()
        ]

        preview = Path(instance._previews_dir) / "state_000001.jpg"
        preview.parent.mkdir(parents=True)
        preview.write_bytes(b"x")
        assert instance._track_recording_file(preview) == limit

        # Re-tracking an existing file neither double-counts nor repeats the
        # once-per-session warning.
        assert instance._track_recording_file(preview) == limit

        assert instance.size_warning_status == (limit, 1)
        pending = instance.pending_size_warning()
        assert pending == (instance._session_stamp, limit, 1)
        assert not instance.acknowledge_size_warning("another-session")
        assert instance.pending_size_warning() == pending
        assert instance.acknowledge_size_warning(instance._session_stamp)
        assert instance.pending_size_warning() is None
        # Dismissing the popup must not dismiss the persistent panel warning.
        assert instance.size_warning_status == (limit, 1)

    warnings = [
        record for record in caplog.records
        if "reached warning size" in record.getMessage()
    ]
    assert len(warnings) == 1
    assert "1.0MB" in warnings[0].getMessage()


def test_periodic_checkpoint_is_compact_fast_compressed_and_counted_once(
    tmp_path,
    monkeypatch,
):
    instance = recorder.EventRecorder()
    _set_recording_bundle_paths(instance, tmp_path)
    instance._compression_suffix = ".gz"
    instance.state_tree.add_initial(0.0, {}, {})
    instance._collect_assets = lambda: set()
    instance._capture_asset_changes = lambda _changed: None

    writes = []
    sizes = iter((17, 11))

    def write_checkpoint(path, output, **kwargs):
        size = next(sizes)
        destination = Path(path)
        destination.write_bytes(b"x" * size)
        writes.append((destination, output, kwargs))
        return size

    monkeypatch.setattr(recorder, "write_json", write_checkpoint)

    for expected_size in (17, 11):
        instance._save_to_file()
        instance._save_thread.join(timeout=2.0)
        assert not instance._save_thread.is_alive()
        assert instance._last_file_size == expected_size

    checkpoint = Path(instance._output_path + ".gz")
    assert [entry[0] for entry in writes] == [checkpoint, checkpoint]
    assert all(entry[2]["compact"] is True for entry in writes)
    assert all(
        entry[2]["compression_level"]
        == recorder._CHECKPOINT_COMPRESSION_LEVEL
        for entry in writes
    )
    assert checkpoint.stat().st_size == 11
    assert not Path(instance._output_path).exists()
    assert instance._recording_bundle_size() == 11


def test_changing_warning_threshold_clears_and_rearms_visible_state(tmp_path):
    instance = recorder.EventRecorder()
    _set_recording_bundle_paths(instance, tmp_path)
    instance.max_file_size_mb = 1
    instance.recording = True
    Path(instance._output_path).write_bytes(b"x" * 1024 * 1024)

    instance._update_recording_size()
    assert instance.size_warning_status == (1024 * 1024, 1)

    instance.set_warning_threshold_mb(2)
    assert instance.size_warning_status is None
    assert instance.pending_size_warning() is None

    instance.set_warning_threshold_mb(1)
    assert instance.size_warning_status == (1024 * 1024, 1)
    assert instance.pending_size_warning() == (
        instance._session_stamp,
        1024 * 1024,
        1,
    )


def test_bundle_reconcile_cannot_clobber_a_concurrent_file_update(
    tmp_path,
    monkeypatch,
):
    instance = recorder.EventRecorder()
    _set_recording_bundle_paths(instance, tmp_path)
    output = Path(instance._output_path)
    output.write_bytes(b"main")
    assert instance._update_recording_size() == 4

    scan_finished = threading.Event()
    release_scan = threading.Event()
    original_scan = instance._recording_bundle_file_sizes

    def paused_scan():
        sizes = original_scan()
        scan_finished.set()
        assert release_scan.wait(timeout=2.0)
        return sizes

    monkeypatch.setattr(instance, "_recording_bundle_file_sizes", paused_scan)
    reconcile = threading.Thread(target=instance._update_recording_size)
    reconcile.start()
    assert scan_finished.wait(timeout=2.0)

    preview = Path(instance._previews_dir) / "state_000001.jpg"
    preview.parent.mkdir(parents=True)
    preview.write_bytes(b"preview")
    tracked = threading.Thread(
        target=instance._track_recording_file,
        args=(preview,),
    )
    tracked.start()
    release_scan.set()
    reconcile.join(timeout=2.0)
    tracked.join(timeout=2.0)

    assert not reconcile.is_alive()
    assert not tracked.is_alive()
    assert instance._last_file_size == len(b"mainpreview")


def _mesh(vertices, *, edges=None, faces=None):
    return {
        "vertices": vertices,
        "edges": edges or [],
        "faces": faces or [],
        "verts_count": len(vertices),
        "edges_count": len(edges or []),
        "faces_count": len(faces or []),
    }


def test_partial_changes_none_and_explicit_deletion_are_distinct():
    tree = recorder.StateTree()
    tree.add_initial(0.0, {"active_object": "A"}, {
        "A": {"parent": "B", "location": [0, 0, 0]},
        "B": {"location": [1, 0, 0]},
    })

    node = tree.add_change(1.0, {"active_object": None}, {
        "A": {"parent": None, "location": [2, 0, 0]},
    })
    assert node.scene == {"active_object": None}
    assert node.objects == {
        "A": {"parent": None, "location": [2, 0, 0]},
    }
    assert set(tree._resolve_prev_objects(node.id)) == {"A", "B"}

    removed = tree.add_change(2.0, {}, {}, removed_objects={"B"})
    assert removed is not None
    assert removed.objects == {"B_removed": True}
    assert set(tree._resolve_prev_objects(removed.id)) == {"A"}


def test_undo_branch_keeps_parent_state_and_redo_targets_undone_child():
    tree = recorder.StateTree()
    root = tree.add_initial(0.0, {}, {"A": {"location": [0, 0, 0]}})
    first = tree.add_change(1.0, {}, {"A": {"location": [1, 0, 0]}})
    second = tree.add_change(2.0, {}, {"A": {"location": [2, 0, 0]}})

    tree.on_undo()
    assert tree.current_id == first.id
    tree.on_redo()
    assert tree.current_id == second.id

    tree.on_undo()
    branch = tree.add_change(3.0, {}, {"A": {"scale": [2, 2, 2]}})
    resolved = tree._resolve_prev_objects(branch.id)["A"]
    assert resolved["location"] == [1, 0, 0]
    assert resolved["scale"] == [2, 2, 2]
    assert set(tree._find_node(first.id).child_ids) == {second.id, branch.id}
    assert root.parent_id is None


def test_sparse_mesh_and_same_count_topology_round_trip():
    tree = recorder.StateTree()
    initial = _mesh(
        [[0, 0, 0], [1, 0, 0], [0, 1, 0]],
        edges=[[0, 1], [1, 2], [2, 0]],
        faces=[[0, 1, 2]],
    )
    tree.add_initial(0.0, {}, {"A": {"mesh": initial}})

    moved = _mesh(
        [[0, 0, 0], [2, 0, 0], [0, 1, 0]],
        edges=initial["edges"], faces=initial["faces"],
    )
    moved_node = tree.add_change(1.0, {}, {"A": {"mesh": moved}})
    stored = moved_node.objects["A"]["mesh"]
    assert "vertices_changed" in stored
    assert tree._resolve_prev_objects(moved_node.id)["A"]["mesh"]["vertices"] == moved["vertices"]

    rewired = _mesh(
        moved["vertices"],
        edges=[[0, 2], [2, 1], [1, 0]],
        faces=[[0, 2, 1]],
    )
    rewired_node = tree.add_change(2.0, {}, {"A": {"mesh": rewired}})
    resolved = tree._resolve_prev_objects(rewired_node.id)["A"]["mesh"]
    assert resolved["edges"] == rewired["edges"]
    assert resolved["faces"] == rewired["faces"]
    assert resolved["vertices"] == rewired["vertices"]


def test_compact_viewport_omits_refs_but_live_resolution_still_works():
    store = recorder.ViewportStore()
    store.add(0.0, 0, [0, 0, 0], [1, 0, 0, 0], 5.0, "PERSP")
    store.add(1.0, 0, [1, 0, 0], [1, 0, 0, 0], 5.0, "PERSP")

    encoded = store.to_list()[1]
    assert encoded["loc"] == [1, 0, 0]
    assert not any(key.endswith("_ref") for key in encoded)
    assert store.last_resolved() == (
        [1, 0, 0], [1, 0, 0, 0], 5.0, "PERSP", 50.0,
    )


def test_undo_and_redo_can_cross_multiple_recorder_nodes():
    tree = recorder.StateTree()
    root = tree.add_initial(0.0, {}, {"A": {"location": [0, 0, 0]}})
    one = tree.add_change(1.0, {}, {"A": {"location": [1, 0, 0]}})
    two = tree.add_change(2.0, {}, {"A": {"location": [2, 0, 0]}})
    three = tree.add_change(3.0, {}, {"A": {"location": [3, 0, 0]}})

    tree.on_undo(root.id)
    assert tree.current_id == root.id
    assert tree.redo_candidates() == [one.id, two.id, three.id]

    tree.on_redo(three.id)
    assert tree.current_id == three.id
    assert tree.redo_candidates() == []
