"""
Read recording files and build the active-path timeline.

The active path is the linear sequence root → current_id following parent_id.
All _ref chains are resolved so each expanded state has concrete values.

Mesh data is stored externally in per-object cumulative files (meshes_<ts>/<obj>.json.zst).
JSON references them as {"file": "path", "idx": N}. Legacy recordings with inline
mesh data (full, sparse with vertices_ref, or patch with patch_ops) are still supported.
"""
import os
from typing import Any, Optional

from ..log import get_logger
from ..storage import read_json, resolve_relative_path

_logger = get_logger()

CURRENT_RECORDING_VERSION = "0.1"
_LEGACY_DEFAULT_VERSION = "1.0"
_COMPACT_LAYOUT = "compact"
_LEGACY_REF_LAYOUT = "legacy_refs"


def _recording_layout(version: Any) -> Optional[str]:
    """Classify supported recording versions by their on-disk layout.

    ``0.1`` is the current format. Recordings written by development builds
    before the public version reset used 2.x for the same compact layout.
    Legacy 1.x recordings use explicit ``*_ref`` fields instead.
    """
    value = str(version)
    if value == CURRENT_RECORDING_VERSION:
        return _COMPACT_LAYOUT

    parts = value.split(".")
    if not parts or any(not part.isdigit() for part in parts):
        return None
    if parts[0] == "2":
        return _COMPACT_LAYOUT
    if parts[0] == "1":
        return _LEGACY_REF_LAYOUT
    return None


# Mesh file cache
_mesh_file_cache: dict[str, list[dict]] = {}
_recording_dir: str = ""  # set by load_recording, used to resolve relative mesh paths


def get_recording_dir() -> str:
    return _recording_dir

def load_mesh_file(filepath: str) -> list[dict]:
    """Load a cumulative mesh file. Results are cached by filepath.

    Supports .json.zst (zstd), .json.gz (gzip), and .json (uncompressed).
    """
    if filepath in _mesh_file_cache:
        return _mesh_file_cache[filepath]
    if not os.path.isfile(filepath):
        _logger.error("Mesh file not found: %s", filepath)
        return []

    versions: list[dict] = []
    try:
        loaded = read_json(filepath)
        if not isinstance(loaded, list):
            raise ValueError("mesh sidecar root must be a list")
        versions = loaded
    except Exception as e:
        _logger.error("Failed to load mesh file '%s': %s", filepath, e)
        return []

    _mesh_file_cache[filepath] = versions
    return versions

def resolve_mesh_file_version(filepath: str, idx: int = 0) -> Optional[dict]:
    """Load a cumulative mesh file and return the resolved mesh at version idx."""
    if not os.path.isabs(filepath):
        filepath = resolve_relative_path(_recording_dir, filepath)
    versions = load_mesh_file(filepath)
    if idx < 0 or idx >= len(versions):
        _logger.error("Mesh version index %d out of range (0-%d)", idx, len(versions) - 1)
        return None
    return versions[idx]


# File I/O
def load_recording(filepath: str) -> Optional[dict]:
    """Load a recording file. Supports .json, .json.gz, .json.zst.

    Returns parsed dict or None on failure.
    """
    global _recording_dir
    _recording_dir = os.path.dirname(os.path.abspath(filepath))
    _mesh_file_cache.clear()

    if not os.path.isfile(filepath):
        _logger.error("File not found: %s", filepath)
        return None

    try:
        data = read_json(filepath)
    except Exception as e:
        _logger.error("Failed to read '%s': %s", filepath, e)
        return None

    error = _validate_recording(data)
    if error:
        _logger.error("Invalid recording '%s': %s", filepath, error)
        return None
    return data


def _validate_recording(data: Any) -> Optional[str]:
    if not isinstance(data, dict):
        return "root must be an object"
    if data.get("addon") not in (None, "render_timelapse"):
        return "recording belongs to a different add-on"
    version = data.get("version", _LEGACY_DEFAULT_VERSION)
    if _recording_layout(version) is None:
        return f"unsupported format version {version}"
    tree = data.get("state_tree")
    if not isinstance(tree, dict) or not isinstance(tree.get("nodes"), list):
        return "missing state_tree.nodes"
    nodes = tree["nodes"]
    ids = [node.get("id") for node in nodes if isinstance(node, dict)]
    if len(ids) != len(nodes) or len(set(ids)) != len(ids):
        return "node IDs must be present and unique"
    id_set = set(ids)
    current = tree.get("current_id")
    if nodes and current not in id_set:
        return "current_id does not name a node"
    for node in nodes:
        parent = node.get("parent_id")
        if parent is not None and parent not in id_set:
            return f"node {node['id']} has missing parent {parent}"
    node_map = {node["id"]: node for node in nodes}
    for start in ids:
        visited = set()
        current = start
        while current is not None:
            if current in visited:
                return f"parent cycle contains node {current}"
            visited.add(current)
            current = node_map[current].get("parent_id")
    return None


# Active path timeline
def build_active_timeline(data: dict) -> list[dict]:
    """Expand the recording's state tree into a list of full states
    along the active path (root → current_id). Returns list of dicts:

        [{
            "id": int,
            "timestamp": float,
            "scene": {field: value, ...},
            "objects": {name: {attr: value, ...}, ...}
        }, ...]
    """
    tree = data.get("state_tree")
    if not tree:
        _logger.error("No state_tree in recording data")
        return []

    nodes: list[dict] = tree.get("nodes", [])
    current_id: Optional[int] = tree.get("current_id")

    if not nodes:
        return []

    # Build active path root → current_id
    path_ids: list[int] = []
    nid = current_id
    visited: set[int] = set()
    while nid is not None:
        if nid in visited:
            _logger.error("Cycle in active state path at node %s", nid)
            return []
        visited.add(nid)
        path_ids.insert(0, nid)
        node = _find_node(nodes, nid)
        if node is None:
            break
        nid = node.get("parent_id")

    if not path_ids:
        _logger.warning("Empty active path")
        return []

    # Pre-build lookup
    node_map = {n["id"]: n for n in nodes}

    version = data.get("version", _LEGACY_DEFAULT_VERSION)
    layout = _recording_layout(version)
    if layout == _COMPACT_LAYOUT:
        timeline = _expand_compact_path(path_ids, node_map)
    elif layout == _LEGACY_REF_LAYOUT:
        timeline = []
        for nid in path_ids:
            node = node_map.get(nid)
            if node is not None:
                timeline.append(_expand_node(node, node_map))
    else:
        _logger.error("Unsupported recording format version %s", version)
        return []

    _logger.debug("Active timeline: %d states (nodes %d..%d)",
                  len(timeline), path_ids[0], path_ids[-1])
    return timeline


def _expand_compact_path(path_ids: list[int], node_map: dict) -> list[dict]:
    """Incrementally expand compact omitted-field deltas in linear time."""
    scene_state: dict[str, Any] = {}
    object_state: dict[str, dict] = {}
    timeline = []

    for node_id in path_ids:
        node = node_map[node_id]
        for field, value in (node.get("scene") or {}).items():
            if not field.endswith("_ref"):
                scene_state[field] = value

        removed_markers = {}
        for key, raw in (node.get("objects") or {}).items():
            if key.endswith("_removed"):
                name = key[:-8]
                object_state.pop(name, None)
                removed_markers[key] = True
                continue
            if not isinstance(raw, dict):
                # Be liberal with transitional compact files that still use
                # an object-level legacy reference.
                if isinstance(raw, int):
                    resolved = _resolve_single_object(key, raw, node_map)
                    if resolved is not None:
                        object_state[key] = resolved
                continue
            merged = dict(object_state.get(key, {}))
            for field, value in raw.items():
                if field.endswith("_ref"):
                    direct = field[:-4]
                    resolved = _walk_obj_attr_back(key, direct, value, node_map)
                    if resolved is not None:
                        merged[direct] = resolved
                    continue
                if field == "mesh" and isinstance(value, dict):
                    if "file" in value:
                        value = resolve_mesh_file_version(
                            value["file"], value.get("idx", 0))
                    elif "vertices" not in value:
                        value = _resolve_mesh(key, value, node_id, node_map)
                    if value is None:
                        _logger.error("Cannot resolve mesh for '%s' at node %d", key, node_id)
                        return []
                merged[field] = value
            object_state[key] = merged

        # Copy only the small dictionaries. Mesh arrays and immutable values
        # are shared with the sidecar cache instead of duplicated per state.
        expanded_objects = {
            name: dict(values) for name, values in object_state.items()
        }
        expanded_objects.update(removed_markers)
        timeline.append({
            "id": node_id,
            "timestamp": node.get("t", 0.0),
            "scene": dict(scene_state),
            "objects": expanded_objects,
        })
    return timeline


# Node expansion
SCENE_FIELDS = (
    "mode", "active_object", "selected_objects", "cursor", "frame",
    "render_engine", "resolution", "world_color", "world",
)

OBJECT_FIELDS_SCALAR = (
    "name", "object_uid", "location", "rotation", "rotation_mode",
    "rotation_quaternion", "scale",
    "visible_viewport", "visible_render", "visible_select",
    "parent", "matrix_parent_inverse", "matrix_world", "data_type", "data_name",
    "mesh_is_evaluated",
)

OBJECT_FIELDS_COMPOUND = (
    "material_slots", "modifiers", "mesh", "camera", "light", "light_probe",
    "collections",
)


def _expand_node(node: dict, node_map: dict) -> dict:
    """Resolve all refs in a single state tree node to full values."""
    scene = _resolve_scene(node, node_map)
    objects = _resolve_objects(node, node_map)
    return {
        "id": node["id"],
        "timestamp": node.get("t", 0.0),
        "scene": scene,
        "objects": objects,
    }


# Scene field resolution
def _resolve_scene(node: dict, node_map: dict) -> dict:
    """Walk parent chain to resolve all scene fields to concrete values."""
    result = {}
    for field in SCENE_FIELDS:
        val = _walk_scene_field(node["id"], field, node_map)
        if val is not None:
            result[field] = val
    return result


def _walk_scene_field(node_id: int, field: str, node_map: dict) -> Any:
    """Walk parent chain following _ref links until the field's value is found."""
    visited: set[int] = set()
    while node_id is not None:
        if node_id in visited:
            break
        visited.add(node_id)
        node = node_map.get(node_id)
        if node is None:
            break
        scene = node.get("scene") or {}
        if field in scene:
            return scene[field]
        ref_key = f"{field}_ref"
        if ref_key in scene:
            node_id = scene[ref_key]
            continue
        node_id = node.get("parent_id")
    return None


# Object resolution
def _resolve_objects(node: dict, node_map: dict) -> dict:
    """Resolve ALL objects to their full {attr: value} dicts."""
    objects: dict[str, Any] = {}
    obj_raws = node.get("objects") or {}
    node_id: int = node["id"]

    for key, raw in obj_raws.items():
        # Keep removal markers in the timeline without resolving an object.
        if key.endswith("_removed"):
            objects[key] = True
            continue

        obj_name = key
        if isinstance(raw, int):
            # Object-level int ref → resolve from that node
            resolved = _resolve_single_object(obj_name, raw, node_map)
            if resolved is not None:
                objects[obj_name] = resolved
        elif isinstance(raw, dict):
            # Resolve references inside both partial and full dictionaries.
            resolved = _resolve_object_attrs(obj_name, raw, node_id, node_map)
            objects[obj_name] = resolved
        else:
            objects[obj_name] = raw  # fallback

    return objects


def _resolve_single_object(obj_name: str, source_node_id: int,
                           node_map: dict,
                           visited: Optional[set[int]] = None) -> Optional[dict]:
    """Resolve a full object from an object-level int ref."""
    visited = set() if visited is None else visited
    if source_node_id in visited:
        return None
    visited.add(source_node_id)
    source = node_map.get(source_node_id)
    if source is None:
        return None
    obj_raw = (source.get("objects") or {}).get(obj_name)
    if obj_raw is None:
        # Try old-style _ref key
        obj_raw = (source.get("objects") or {}).get(f"{obj_name}_ref")
    if isinstance(obj_raw, int):
        # Chain
        return _resolve_single_object(obj_name, obj_raw, node_map, visited)
    if isinstance(obj_raw, dict):
        return _resolve_object_attrs(obj_name, obj_raw, source_node_id, node_map)
    return None


def _resolve_object_attrs(obj_name: str, attrs: dict,
                          node_id: int, node_map: dict) -> dict:
    """Resolve all attributes in an object's dict, following _ref chains."""
    result: dict[str, Any] = {}

    for field in OBJECT_FIELDS_SCALAR:
        val = _walk_obj_attr(obj_name, field, attrs, node_id, node_map)
        if val is not None:
            result[field] = val

    for field in OBJECT_FIELDS_COMPOUND:
        val = _walk_obj_attr(obj_name, field, attrs, node_id, node_map)
        if val is not None:
            if field == "mesh" and isinstance(val, dict):
                if "file" in val:
                    val = resolve_mesh_file_version(val["file"], val.get("idx", 0))
                elif "vertices" not in val:
                    val = _resolve_mesh(obj_name, val, node_id, node_map)
            if val is not None:
                result[field] = val

    return result


def _walk_obj_attr(obj_name: str, attr: str, attrs: dict,
                   node_id: int, node_map: dict) -> Any:
    """Walk back through nodes to find a concrete value for obj.attr."""
    if attr in attrs:
        return attrs[attr]

    ref_key = f"{attr}_ref"
    if ref_key in attrs:
        # Follow the ref
        return _walk_obj_attr_back(obj_name, attr, attrs[ref_key], node_map)

    # Walk the parent chain through the object-level reference.
    return _walk_obj_attr_back(obj_name, attr, node_id, node_map)


def _walk_obj_attr_back(obj_name: str, attr: str,
                        node_id: Optional[int], node_map: dict) -> Any:
    """Walk node chain to find obj.attr, following _ref everywhere."""
    visited: set[int] = set()
    while node_id is not None:
        if node_id in visited:
            break
        visited.add(node_id)
        node = node_map.get(node_id)
        if node is None:
            break
        objs = node.get("objects") or {}
        raw = objs.get(obj_name)
        # Handle object-level int ref
        while isinstance(raw, int):
            if raw in visited:
                return None
            visited.add(raw)
            node_id = raw
            node = node_map.get(node_id)
            raw = (node.get("objects") or {}).get(obj_name) if node else None

        if isinstance(raw, dict):
            if attr in raw:
                return raw[attr]
            ref_key = f"{attr}_ref"
            if ref_key in raw:
                node_id = raw[ref_key]
                continue
        elif raw is None:
            # Try old-style _ref key
            raw = objs.get(f"{obj_name}_ref")
            if isinstance(raw, int):
                node_id = raw
                continue

        node_id = node.get("parent_id") if node else None

    return None


# Mesh resolution (sparse + patch)
def _resolve_mesh(obj_name: str, mesh_val: dict,
                  node_id: int, node_map: dict,
                  visited: Optional[set[int]] = None) -> dict:
    """Resolve a mesh dict to full form (concrete vertices array).

    Handles: full, sparse (vertices_ref + vertices_changed), patch (patch_base + patch_ops).
    """
    if not isinstance(mesh_val, dict):
        return mesh_val
    if "vertices" in mesh_val:
        return mesh_val
    visited = set() if visited is None else visited
    if node_id in visited:
        return mesh_val
    visited.add(node_id)

    # Sparse vertices
    if "vertices_ref" in mesh_val:
        changes_stack: list[list] = []
        current = mesh_val
        while isinstance(current, dict) and "vertices_ref" in current:
            changes_stack.append(current.get("vertices_changed", []))
            ref_id = current["vertices_ref"]
            if ref_id in visited:
                return mesh_val
            visited.add(ref_id)
            current = _resolve_mesh_raw(ref_id, obj_name, node_map)
            if current is None:
                return mesh_val

        base_verts = current.get("vertices", []) if isinstance(current, dict) else []
        if not base_verts:
            return mesh_val

        result = dict(mesh_val)
        result["vertices"] = [list(v) for v in base_verts]
        # Apply in reverse order: later nodes override earlier ones
        for ch_list in reversed(changes_stack):
            for ch in ch_list:
                idx = ch["i"]
                if idx < len(result["vertices"]):
                    result["vertices"][idx] = ch["co"]
                else:
                    _logger.warning("Sparse index %d out of range (max %d), skipping",
                                    idx, len(result["vertices"]) - 1)
        result.pop("vertices_ref", None)
        result.pop("vertices_changed", None)
        return result

    # Patch operations
    if "patch_ops" in mesh_val:
        base_id = mesh_val["patch_base"]
        base_mesh = _resolve_mesh_raw(base_id, obj_name, node_map)
        if base_mesh is None:
            return mesh_val
        base_mesh = _resolve_mesh(
            obj_name, base_mesh, base_id, node_map, visited)
        base_verts = base_mesh.get("vertices", []) if isinstance(base_mesh, dict) else []
        if not base_verts:
            return mesh_val

        result_verts: list = []
        for op in mesh_val["patch_ops"]:
            if op["op"] == "keep":
                result_verts.extend(base_verts[op["i"]:op["i"] + op["count"]])
            elif op["op"] == "modify":
                result_verts.extend(op["co"])
            elif op["op"] == "add":
                result_verts.extend(op["co"])
            elif op["op"] == "remove":
                pass

        result = dict(mesh_val)
        result["vertices"] = result_verts
        result.pop("patch_base", None)
        result.pop("patch_ops", None)
        if "vertices_ref" in result:
            result.pop("vertices_ref")
        if "vertices_changed" in result:
            result.pop("vertices_changed")
        return result

    return mesh_val


def _resolve_mesh_raw(node_id: int, obj_name: str, node_map: dict,
                      visited: Optional[set[int]] = None) -> Optional[dict]:
    """Get the raw mesh dict from a specific node, following object-level refs."""
    visited = set() if visited is None else visited
    if node_id in visited:
        return None
    visited.add(node_id)
    node = node_map.get(node_id)
    if node is None:
        return None
    obj_raw = (node.get("objects") or {}).get(obj_name)
    while isinstance(obj_raw, int):
        if obj_raw in visited:
            return None
        visited.add(obj_raw)
        node = node_map.get(obj_raw)
        obj_raw = (node.get("objects") or {}).get(obj_name) if node else None
    if isinstance(obj_raw, dict):
        mesh = obj_raw.get("mesh")
        if isinstance(mesh, int):
            return _resolve_mesh_raw(mesh, obj_name, node_map, visited)
        return mesh
    return None


# Helpers
def _find_node(nodes: list[dict], node_id: int) -> Optional[dict]:
    for n in nodes:
        if n["id"] == node_id:
            return n
    return None
