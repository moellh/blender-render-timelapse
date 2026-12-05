"""Serialize and rebuild Blender materials used by a recording.

The recorder stores content-addressed material snapshots.  Object states only
refer to those hashes, which keeps shared materials and repeated states small.
The serializer intentionally uses Blender's RNA metadata for ordinary node
properties and has explicit handling for images, color ramps, curve mappings,
and nested node groups.
"""

from __future__ import annotations

import hashlib
import json
import os
from typing import Any, Callable, Optional

import bpy

from .log import get_logger
from .storage import resolve_relative_path


_logger = get_logger()

_NODE_PROPERTY_SKIP = {
    "rna_type",
    "type",
    "name",
    "label",
    "location",
    "width",
    "height",
    "dimensions",
    "select",
    "inputs",
    "outputs",
    "internal_links",
    "parent",
    "node_tree",
    "image",
    "color_ramp",
    "mapping",
}


def _json_value(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (list, tuple)):
        result = [_json_value(item) for item in value]
        return result if all(item is not _UNSUPPORTED for item in result) else _UNSUPPORTED
    # mathutils vectors/colors/quaternions and bpy_prop_array are iterable.
    if hasattr(value, "__iter__") and not isinstance(value, (dict, bytes, bytearray)):
        try:
            result = [_json_value(item) for item in value]
            return result if all(item is not _UNSUPPORTED for item in result) else _UNSUPPORTED
        except (TypeError, ReferenceError):
            pass
    return _UNSUPPORTED


_UNSUPPORTED = object()


def _serialize_rna_properties(value: Any, skip: set[str]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    rna = getattr(value, "bl_rna", None)
    if rna is None:
        return result
    for prop in rna.properties:
        name = prop.identifier
        if name in skip or prop.is_readonly or prop.type in {"POINTER", "COLLECTION"}:
            continue
        try:
            encoded = _json_value(getattr(value, name))
        except (AttributeError, TypeError, ValueError, ReferenceError):
            continue
        if encoded is not _UNSUPPORTED:
            result[name] = encoded
    return result


def _serialize_socket(socket: Any, index: int) -> Optional[dict[str, Any]]:
    if not hasattr(socket, "default_value"):
        return None
    try:
        value = _json_value(socket.default_value)
    except (AttributeError, TypeError, ValueError, ReferenceError):
        return None
    if value is _UNSUPPORTED:
        return None
    return {
        "index": index,
        "name": socket.name,
        "identifier": getattr(socket, "identifier", ""),
        "value": value,
    }


def _serialize_color_ramp(ramp: Any) -> dict[str, Any]:
    return {
        "color_mode": ramp.color_mode,
        "hue_interpolation": ramp.hue_interpolation,
        "interpolation": ramp.interpolation,
        "elements": [
            {"position": element.position, "color": list(element.color)}
            for element in ramp.elements
        ],
    }


def _serialize_curve_mapping(mapping: Any) -> dict[str, Any]:
    try:
        mapping.initialize()
        return {
            "use_clip": mapping.use_clip,
            "clip_min_x": mapping.clip_min_x,
            "clip_min_y": mapping.clip_min_y,
            "clip_max_x": mapping.clip_max_x,
            "clip_max_y": mapping.clip_max_y,
            "curves": [
                [
                    {"location": list(point.location), "handle_type": point.handle_type}
                    for point in curve.points
                ]
                for curve in mapping.curves
            ],
        }
    except (AttributeError, RuntimeError):
        return {}


def _tree_identity(tree: Any) -> str:
    uid = getattr(tree, "session_uid", None)
    return f"{tree.bl_idname}:{uid if uid is not None else tree.name_full}"


def _serialize_interface(tree: Any) -> list[dict[str, Any]]:
    result = []
    interface = getattr(tree, "interface", None)
    if interface is None:
        return result
    for item in interface.items_tree:
        if getattr(item, "item_type", "") != "SOCKET":
            continue
        result.append({
            "name": item.name,
            "in_out": item.in_out,
            "socket_type": getattr(item, "socket_type", "NodeSocketFloat"),
            "description": getattr(item, "description", ""),
        })
    return result


def _serialize_node_tree(
    tree: Any,
    groups: dict[str, dict],
    active: set[str],
) -> dict[str, Any]:
    nodes = list(tree.nodes)
    node_indices = {node.as_pointer(): index for index, node in enumerate(nodes)}
    encoded_nodes = []

    for node in nodes:
        encoded: dict[str, Any] = {
            "bl_idname": node.bl_idname,
            "name": node.name,
            "label": node.label,
            "location": list(node.location),
            "width": node.width,
            "hide": node.hide,
            "mute": node.mute,
            "properties": _serialize_rna_properties(node, _NODE_PROPERTY_SKIP),
            "inputs": [
                item
                for index, socket in enumerate(node.inputs)
                if (item := _serialize_socket(socket, index)) is not None
            ],
        }

        image = getattr(node, "image", None)
        if image is not None:
            encoded["image"] = image.name_full
            encoded["image_colorspace"] = image.colorspace_settings.name

        ramp = getattr(node, "color_ramp", None)
        if ramp is not None:
            encoded["color_ramp"] = _serialize_color_ramp(ramp)

        mapping = getattr(node, "mapping", None)
        if mapping is not None:
            curve_data = _serialize_curve_mapping(mapping)
            if curve_data:
                encoded["mapping"] = curve_data

        group_tree = getattr(node, "node_tree", None)
        if group_tree is not None:
            key = _tree_identity(group_tree)
            encoded["group"] = key
            if key not in groups and key not in active:
                active.add(key)
                groups[key] = {
                    "name": group_tree.name,
                    "bl_idname": group_tree.bl_idname,
                    "interface": _serialize_interface(group_tree),
                    "tree": _serialize_node_tree(group_tree, groups, active),
                }
                active.remove(key)

        encoded_nodes.append(encoded)

    links = []
    for link in tree.links:
        try:
            links.append({
                "from_node": node_indices[link.from_node.as_pointer()],
                "from_socket": list(link.from_node.outputs).index(link.from_socket),
                "to_node": node_indices[link.to_node.as_pointer()],
                "to_socket": list(link.to_node.inputs).index(link.to_socket),
            })
        except (KeyError, ValueError, ReferenceError):
            continue
    return {"nodes": encoded_nodes, "links": links}


def serialize_material(material: bpy.types.Material) -> dict[str, Any]:
    """Return a JSON-compatible snapshot of *material*."""
    snapshot: dict[str, Any] = {
        "name": material.name_full,
        "use_nodes": material.use_nodes,
        "diffuse_color": list(material.diffuse_color),
        "metallic": material.metallic,
        "roughness": material.roughness,
        "properties": _serialize_rna_properties(
            material,
            {
                "rna_type", "name", "name_full", "node_tree", "diffuse_color",
                "metallic", "roughness", "use_nodes", "users", "library",
                "asset_data", "preview", "is_embedded_data", "original",
            },
        ),
    }
    if material.use_nodes and material.node_tree is not None:
        groups: dict[str, dict] = {}
        snapshot["node_tree"] = _serialize_node_tree(material.node_tree, groups, set())
        if groups:
            snapshot["node_groups"] = groups
    return snapshot


def snapshot_digest(snapshot: dict[str, Any]) -> str:
    """Return the content address used in recording object slots."""
    payload = json.dumps(snapshot, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:20]


def _set_rna_properties(value: Any, properties: dict[str, Any]) -> None:
    for name, prop_value in properties.items():
        try:
            setattr(value, name, prop_value)
        except (AttributeError, TypeError, ValueError, RuntimeError):
            continue


def _set_socket_value(socket: Any, value: Any) -> None:
    try:
        socket.default_value = value
    except (AttributeError, TypeError, ValueError):
        # Some array sockets reject a list but accept an equal-sized tuple.
        if isinstance(value, list):
            try:
                socket.default_value = tuple(value)
            except (AttributeError, TypeError, ValueError):
                pass


def _restore_color_ramp(ramp: Any, data: dict[str, Any]) -> None:
    for name in ("color_mode", "hue_interpolation", "interpolation"):
        if name in data:
            try:
                setattr(ramp, name, data[name])
            except (AttributeError, TypeError, ValueError):
                pass
    elements = data.get("elements", [])
    if not elements:
        return
    while len(ramp.elements) > 1:
        ramp.elements.remove(ramp.elements[-1])
    first = ramp.elements[0]
    first.position = elements[0].get("position", 0.0)
    first.color = elements[0].get("color", (0, 0, 0, 1))
    for item in elements[1:]:
        element = ramp.elements.new(item.get("position", 1.0))
        element.color = item.get("color", (1, 1, 1, 1))


def _restore_curve_mapping(mapping: Any, data: dict[str, Any]) -> None:
    try:
        mapping.initialize()
        for name in ("use_clip", "clip_min_x", "clip_min_y", "clip_max_x", "clip_max_y"):
            if name in data:
                setattr(mapping, name, data[name])
        for curve, points in zip(mapping.curves, data.get("curves", [])):
            while len(curve.points) > 2:
                curve.points.remove(curve.points[-2])
            for index, item in enumerate(points):
                location = item.get("location", (0.0, 0.0))
                point = curve.points[index] if index < len(curve.points) else curve.points.new(*location)
                point.location = location
                if "handle_type" in item:
                    point.handle_type = item["handle_type"]
        mapping.update()
    except (AttributeError, TypeError, ValueError, RuntimeError):
        pass


def _load_image(
    image_name: str,
    assets: dict[str, dict],
    recording_dir: str,
    cache: dict[str, bpy.types.Image],
    own: Optional[Callable[[Any], None]] = None,
    cache_namespace: str = "",
) -> Optional[bpy.types.Image]:
    entry = assets.get(image_name, {})
    entry = entry if isinstance(entry, dict) else {}
    asset_identity = (
        entry.get("hash")
        or entry.get("copied")
        or entry.get("original")
        or image_name
    )
    # The same Blender image name may point at different bytes in two
    # historical material revisions.  Namespace the cache by material
    # snapshot and asset identity so one revision cannot overwrite another.
    cache_key = f"{cache_namespace}\0{image_name}\0{asset_identity}"
    if cache_key in cache:
        return cache[cache_key]
    candidates = [entry.get("copied"), entry.get("original")]
    fallback = entry.get("_fallback")
    if isinstance(fallback, dict):
        candidates.extend((fallback.get("copied"), fallback.get("original")))
    for value in candidates:
        if not value:
            continue
        path = resolve_relative_path(recording_dir, value)
        if not os.path.isfile(path):
            continue
        try:
            # Never reuse an image from the user's file: restoring colorspace
            # metadata on a shared image would mutate their datablock.
            image = bpy.data.images.load(path, check_existing=False)
            if own is not None:
                own(image)
            cache[cache_key] = image
            return image
        except RuntimeError:
            continue
    return None


def load_recorded_image(
    image_name: str,
    *,
    assets: Optional[dict[str, dict]] = None,
    recording_dir: str = "",
    image_cache: Optional[dict[str, bpy.types.Image]] = None,
    own: Optional[Callable[[Any], None]] = None,
    cache_namespace: str = "",
) -> Optional[bpy.types.Image]:
    """Load an isolated image from a recording's portable asset table."""
    return _load_image(
        image_name,
        assets if isinstance(assets, dict) else {},
        recording_dir,
        image_cache if image_cache is not None else {},
        own,
        cache_namespace,
    )


def _create_group_library(
    groups: dict[str, dict],
    prefix: str,
    own: Optional[Callable[[Any], None]] = None,
) -> dict[str, Any]:
    created: dict[str, Any] = {}
    # Create all trees and interfaces before nodes so cyclic references remain safe.
    for index, (key, group) in enumerate(groups.items()):
        try:
            tree = bpy.data.node_groups.new(
                f"{prefix}_group_{index}_{group.get('name', 'Group')}",
                group.get("bl_idname", "ShaderNodeTree"),
            )
        except (RuntimeError, TypeError, ValueError):
            continue
        if own is not None:
            own(tree)
        created[key] = tree
        for socket in group.get("interface", []):
            try:
                item = tree.interface.new_socket(
                    socket.get("name", "Socket"),
                    in_out=socket.get("in_out", "INPUT"),
                    socket_type=socket.get("socket_type", "NodeSocketFloat"),
                )
                item.description = socket.get("description", "")
            except (AttributeError, RuntimeError, TypeError, ValueError):
                continue
    return created


def _restore_node_tree(
    tree: Any,
    data: dict[str, Any],
    group_library: dict[str, Any],
    image_loader: Callable[[str], Optional[bpy.types.Image]],
) -> None:
    tree.nodes.clear()
    created: list[Optional[Any]] = []
    for node_data in data.get("nodes", []):
        try:
            node = tree.nodes.new(node_data["bl_idname"])
        except (RuntimeError, TypeError, ValueError) as exc:
            _logger.debug("Cannot restore node %s: %s", node_data.get("bl_idname"), exc)
            created.append(None)
            continue
        created.append(node)
        node.name = node_data.get("name", node.name)
        node.label = node_data.get("label", "")
        node.location = node_data.get("location", (0.0, 0.0))
        node.width = node_data.get("width", node.width)
        node.hide = node_data.get("hide", False)
        node.mute = node_data.get("mute", False)
        _set_rna_properties(node, node_data.get("properties", {}))

        group_key = node_data.get("group")
        if group_key in group_library and hasattr(node, "node_tree"):
            try:
                node.node_tree = group_library[group_key]
            except (AttributeError, TypeError, RuntimeError):
                pass

        image_name = node_data.get("image")
        if image_name and hasattr(node, "image"):
            image = image_loader(image_name)
            if image is not None:
                try:
                    node.image = image
                    colorspace = node_data.get("image_colorspace")
                    if colorspace:
                        image.colorspace_settings.name = colorspace
                except (AttributeError, TypeError, ValueError):
                    pass

        ramp_data = node_data.get("color_ramp")
        if ramp_data and hasattr(node, "color_ramp"):
            _restore_color_ramp(node.color_ramp, ramp_data)
        mapping_data = node_data.get("mapping")
        if mapping_data and hasattr(node, "mapping"):
            _restore_curve_mapping(node.mapping, mapping_data)

        for input_data in node_data.get("inputs", []):
            index = input_data.get("index", -1)
            if 0 <= index < len(node.inputs):
                _set_socket_value(node.inputs[index], input_data.get("value"))

    for link in data.get("links", []):
        try:
            from_node = created[link["from_node"]]
            to_node = created[link["to_node"]]
            if from_node is None or to_node is None:
                continue
            tree.links.new(
                from_node.outputs[link["from_socket"]],
                to_node.inputs[link["to_socket"]],
            )
        except (IndexError, KeyError, RuntimeError, TypeError):
            continue


_NATIVE_DEPENDENCY_COLLECTIONS = (
    "actions",
    "armatures",
    "cameras",
    "collections",
    "curves",
    "fonts",
    "grease_pencils",
    "grease_pencils_v3",
    "hair_curves",
    "lattices",
    "lights",
    "materials",
    "meshes",
    "metaballs",
    "node_groups",
    "objects",
    "images",
    "pointclouds",
    "speakers",
    "texts",
    "textures",
    "volumes",
    "worlds",
)


def _datablock_pointers(collection_name: str) -> set[int]:
    collection = getattr(bpy.data, collection_name, ())
    result: set[int] = set()
    for datablock in collection:
        try:
            result.add(datablock.as_pointer())
        except ReferenceError:
            continue
    return result


def _load_native_material(
    snapshot_id: str,
    entry: dict[str, Any],
    recording_dir: str,
    own: Optional[Callable[[Any], None]],
) -> tuple[Optional[bpy.types.Material], set[int]]:
    """Append a material snapshot and report every newly created dependency."""
    library_value = entry.get("library")
    datablock_name = entry.get("datablock")
    if not library_value or not datablock_name:
        return None, set()

    library_path = resolve_relative_path(recording_dir, library_value)
    if not os.path.isfile(library_path):
        _logger.warning("Material library is missing: %s", library_path)
        return None, set()

    before = {
        name: _datablock_pointers(name)
        for name in _NATIVE_DEPENDENCY_COLLECTIONS
    }
    material: Optional[bpy.types.Material] = None
    try:
        with bpy.data.libraries.load(library_path, link=False) as (data_from, data_to):
            if datablock_name not in data_from.materials:
                _logger.warning(
                    "Material '%s' is absent from library %s",
                    datablock_name,
                    library_path,
                )
                return None, set()
            data_to.materials = [datablock_name]
        material = data_to.materials[0] if data_to.materials else None
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        _logger.warning(
            "Cannot load native material snapshot '%s': %s", snapshot_id, exc)
        return None, set()

    new_pointers: set[int] = set()
    for name in _NATIVE_DEPENDENCY_COLLECTIONS:
        for datablock in getattr(bpy.data, name, ()):
            try:
                pointer = datablock.as_pointer()
            except ReferenceError:
                continue
            if pointer not in before[name]:
                new_pointers.add(pointer)
                if own is not None:
                    own(datablock)
    return material, new_pointers


def _material_assets(
    snapshot: dict[str, Any],
    assets: dict[str, dict],
) -> dict[str, dict]:
    """Overlay revision-local image records on the recording asset table."""
    result = {
        name: dict(entry)
        for name, entry in assets.items()
        if isinstance(entry, dict)
    }
    historical = snapshot.get("image_assets", {})
    if isinstance(historical, dict):
        # A material revision is authoritative for images it referenced at the
        # time of capture.  Top-level assets remain a backward-compatible
        # fallback for old recordings, incomplete revisions, and a missing
        # revision sidecar.
        for name, entry in historical.items():
            if not isinstance(entry, dict):
                continue
            revision = dict(entry)
            if name in result:
                revision["_fallback"] = result[name]
            result[name] = revision
    return result


def _relink_native_images(
    material: bpy.types.Material,
    snapshot: dict[str, Any],
    assets: dict[str, dict],
    recording_dir: str,
    image_cache: dict[str, bpy.types.Image],
    snapshot_id: str,
    own: Optional[Callable[[Any], None]],
    new_pointers: set[int],
) -> None:
    """Relink appended nodes to the image bytes captured for this revision.

    Native libraries preserve Blender-only material state, but their external
    image paths can later change or disappear.  The JSON snapshot supplies the
    exact recorded image names.  Nested groups are touched only when they were
    appended by this load, never when Blender resolved a pre-existing user ID.
    """
    tree_data = snapshot.get("node_tree")
    if material.node_tree is None or not isinstance(tree_data, dict):
        return

    groups = snapshot.get("node_groups", {})
    visited: set[int] = set()

    def relink_tree(tree: Any, data: dict[str, Any], *, root: bool = False) -> None:
        try:
            pointer = tree.as_pointer()
        except (AttributeError, ReferenceError):
            return
        if pointer in visited or (not root and pointer not in new_pointers):
            return
        visited.add(pointer)

        nodes = list(tree.nodes)
        by_name = {node.name: node for node in nodes}
        for index, node_data in enumerate(data.get("nodes", [])):
            if not isinstance(node_data, dict):
                continue
            node = by_name.get(node_data.get("name"))
            if node is None and index < len(nodes):
                node = nodes[index]
            if node is None:
                continue

            image_name = node_data.get("image")
            if image_name and hasattr(node, "image"):
                image = _load_image(
                    image_name,
                    assets,
                    recording_dir,
                    image_cache,
                    own,
                    snapshot_id,
                )
                if image is not None:
                    try:
                        node.image = image
                        colorspace = node_data.get("image_colorspace")
                        if colorspace:
                            image.colorspace_settings.name = colorspace
                    except (AttributeError, TypeError, ValueError):
                        pass

            group_key = node_data.get("group")
            group_data = groups.get(group_key) if isinstance(groups, dict) else None
            group_tree = getattr(node, "node_tree", None)
            if group_tree is not None and isinstance(group_data, dict):
                relink_tree(group_tree, group_data.get("tree", {}))

    relink_tree(material.node_tree, tree_data, root=True)


def build_material(
    snapshot_id: str,
    snapshot: dict[str, Any],
    *,
    assets: Optional[dict[str, dict]] = None,
    recording_dir: str = "",
    material_cache: Optional[dict[str, bpy.types.Material]] = None,
    image_cache: Optional[dict[str, bpy.types.Image]] = None,
    own: Optional[Callable[[Any], None]] = None,
) -> bpy.types.Material:
    """Build a namespaced material without mutating the user's datablocks.

    ``snapshot`` accepts both the legacy JSON material snapshot and the compact
    content-addressed entry ``{library, datablock, snapshot}``. The native
    Blender library is lossless and preferred. JSON reconstruction
    remains the fallback for missing or incompatible sidecars.
    """
    material_cache = material_cache if material_cache is not None else {}
    image_cache = image_cache if image_cache is not None else {}
    assets = assets if isinstance(assets, dict) else {}
    if snapshot_id in material_cache:
        return material_cache[snapshot_id]

    is_entry = any(key in snapshot for key in ("library", "datablock", "snapshot"))
    entry = snapshot if is_entry else {"snapshot": snapshot}
    snapshot_data = entry.get("snapshot") or {}
    snapshot_data = snapshot_data if isinstance(snapshot_data, dict) else {}
    revision_assets = _material_assets(snapshot_data, assets)

    native, new_pointers = _load_native_material(
        snapshot_id, entry, recording_dir, own)
    if native is not None:
        display_name = snapshot_data.get("name") or entry.get("datablock") or "Material"
        try:
            native.name = f"__rtl_{snapshot_id}_{display_name}"
        except (AttributeError, TypeError, ValueError):
            pass
        _relink_native_images(
            native,
            snapshot_data,
            revision_assets,
            recording_dir,
            image_cache,
            snapshot_id,
            own,
            new_pointers,
        )
        material_cache[snapshot_id] = native
        return native

    display_name = snapshot_data.get("name", entry.get("datablock", "Material"))
    material = bpy.data.materials.new(f"__rtl_{snapshot_id}_{display_name}")
    if own is not None:
        own(material)
    material_cache[snapshot_id] = material
    material.diffuse_color = snapshot_data.get("diffuse_color", (0.8, 0.8, 0.8, 1.0))
    material.metallic = snapshot_data.get("metallic", 0.0)
    material.roughness = snapshot_data.get("roughness", 0.5)
    _set_rna_properties(material, snapshot_data.get("properties", {}))
    material.use_nodes = snapshot_data.get("use_nodes", False)

    if material.use_nodes and material.node_tree is not None and snapshot_data.get("node_tree"):
        prefix = f"__rtl_{snapshot_id}"
        groups_data = snapshot_data.get("node_groups", {})
        groups = _create_group_library(groups_data, prefix, own)
        loader = lambda name: _load_image(
            name,
            revision_assets,
            recording_dir,
            image_cache,
            own,
            snapshot_id,
        )
        for key, group in groups_data.items():
            tree = groups.get(key)
            if tree is not None:
                _restore_node_tree(tree, group.get("tree", {}), groups, loader)
        _restore_node_tree(material.node_tree, snapshot_data["node_tree"], groups, loader)
    return material
