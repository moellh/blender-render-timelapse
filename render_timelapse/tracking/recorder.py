"""
Central recorder for viewport data, the state tree, and JSON persistence.

Current compact JSON output (recording format 0.1):
  viewport[]: camera samples with unchanged fields omitted
  state_tree: scene state (first = full, later nodes = parent-relative diffs)

Mesh data is stored externally in per-object cumulative compressed files
(meshes_<ts>/<obj>.json.zst when Zstandard support is available, otherwise
.json.gz). The JSON stores {"file": "path", "idx": N}.
"""
import hashlib
import copy
import datetime
import os
import shutil
import threading
import time

import bpy
from ..log import get_logger
from ..materials import serialize_material, snapshot_digest
from ..storage import safe_sidecar_name, stdlib_zstd_available, write_json

_logger = get_logger()

_CHECKPOINT_COMPRESSION_LEVEL = 3
_MEBIBYTE = 1024 * 1024

_recorder = None
_MISSING = object()
RECORDING_FORMAT_VERSION = "0.1"


# Viewport Store
class ViewportEntry:
    """One viewport sample. Unchanged fields are omitted when serialized."""
    __slots__ = ('id', 'timestamp', 'state_id',
                 'loc', 'rot', 'dist', 'persp', 'lens',
                 'loc_ref', 'rot_ref', 'dist_ref', 'persp_ref', 'lens_ref')

    def __init__(self):
        self.id = 0
        self.timestamp = 0.0
        self.state_id = None
        self.loc = self.rot = self.dist = self.persp = None
        self.lens: float | None = None
        self.loc_ref = self.rot_ref = self.dist_ref = self.persp_ref = self.lens_ref = None

    def to_dict(self):
        d = {"id": self.id, "t": self.timestamp}
        if self.state_id is not None:
            d["state"] = self.state_id
        for val_attr, ref_attr, key in [
            ('loc', 'loc_ref', 'loc'),
            ('rot', 'rot_ref', 'rot'),
            ('dist', 'dist_ref', 'dist'),
            ('persp', 'persp_ref', 'persp'),
            ('lens', 'lens_ref', 'lens'),
        ]:
            val = getattr(self, val_attr)
            if val is not None:
                d[key] = val
            # The compact format deliberately omits unchanged values. The loader
            # scans backwards, while the in-memory ref still makes live
            # resolution O(1) in the common case.
        return d


class ViewportStore:
    """Stores viewport samples. Each entry diffs against the last resolved value."""

    def __init__(self):
        self.entries = []

    def add(self, timestamp, state_id, loc, rot, dist, persp, lens=50.0):
        entry = ViewportEntry()
        entry.id = len(self.entries)
        entry.timestamp = timestamp
        entry.state_id = state_id

        if not self.entries:
            entry.loc = loc
            entry.rot = rot
            entry.dist = dist
            entry.persp = persp
            entry.lens = lens
        else:
            last = self.entries[-1]
            self._diff_field(entry, 'loc', loc, self._resolve_loc(last))
            self._diff_field(entry, 'rot', rot, self._resolve_rot(last))
            self._diff_field(entry, 'dist', dist, self._resolve_dist(last))
            self._diff_field(entry, 'persp', persp, self._resolve_persp(last))
            self._diff_field(entry, 'lens', lens, self._resolve_lens(last))

        self.entries.append(entry)
        return entry

    def _diff_field(self, entry, field, new_val, resolved_last_val):
        val_attr = field
        ref_attr = field + "_ref"
        if new_val is not None and (
                resolved_last_val is None or new_val != resolved_last_val):
            setattr(entry, val_attr, new_val)
        else:
            setattr(entry, ref_attr, self._last_direct_id(field))

    def _last_direct_id(self, field):
        for i in range(len(self.entries) - 1, -1, -1):
            if getattr(self.entries[i], field) is not None:
                return i
        return None

    def _resolve_field(self, entry, field):
        ref_f = field + "_ref"
        while getattr(entry, ref_f) is not None:
            entry = self.entries[getattr(entry, ref_f)]
        return getattr(entry, field)

    def _resolve_loc(self, entry): return self._resolve_field(entry, 'loc')
    def _resolve_rot(self, entry): return self._resolve_field(entry, 'rot')
    def _resolve_dist(self, entry): return self._resolve_field(entry, 'dist')
    def _resolve_persp(self, entry): return self._resolve_field(entry, 'persp')
    def _resolve_lens(self, entry): return self._resolve_field(entry, 'lens')

    def to_list(self):
        return [e.to_dict() for e in self.entries]

    def last_resolved(self):
        """Return (loc, rot, dist, persp, lens) for the latest sample."""
        if not self.entries:
            return None
        last = self.entries[-1]
        return (
            self._resolve_loc(last),
            self._resolve_rot(last),
            self._resolve_dist(last),
            self._resolve_persp(last),
            self._resolve_lens(last),
        )


# State Tree
class StateNode:
    """Store a full first node, then parent-relative differences."""
    __slots__ = ('id', 'parent_id', 'child_ids', 'timestamp',
                 'scene', 'objects', 'preview')

    def __init__(self, node_id, parent_id, timestamp):
        self.id = node_id
        self.parent_id = parent_id
        self.child_ids = []
        self.timestamp = timestamp
        self.scene = {}
        self.objects = {}
        self.preview = None

    def to_dict(self):
        d = {
            "id": self.id,
            "parent_id": self.parent_id,
            "child_ids": list(self.child_ids),
            "t": self.timestamp,
        }
        if self.scene:
            d["scene"] = dict(self.scene)
        if self.objects:
            d["objects"] = dict(self.objects)
        if self.preview:
            d["preview"] = self.preview
        return d


class StateTree:
    """Tree of scene states. Undo/redo navigates the pointer."""

    def __init__(self):
        self.nodes = []
        self._node_map = {}
        self._resolved_objects_cache = {}
        self.current_id = None
        self._next_id = 0
        self.is_restoring = False
        self._last_set = {}
        self._redo_stack = []

    def _set_last(self, key, node_id):
        self._last_set[key] = node_id

    def _get_last(self, key):
        return self._last_set.get(key)

    def _collect_subtree_ids(self, node_id):
        """Return set of all node IDs in the sub-tree rooted at node_id."""
        ids = set()
        stack = [node_id]
        while stack:
            nid = stack.pop()
            if nid in ids:
                continue
            ids.add(nid)
            node = self._find_node(nid)
            if node is not None:
                stack.extend(node.child_ids)
        return ids

    def add_initial(self, timestamp, scene_full, objects_full):
        node = StateNode(self._next_id, None, timestamp)
        self._next_id += 1
        node.scene = dict(scene_full)
        node.objects = dict(objects_full)

        for k in scene_full:
            self._set_last(k, node.id)
        for obj_name in objects_full:
            self._set_last(f"_obj:{obj_name}", node.id)
            for attr in objects_full[obj_name]:
                self._set_last(f"_obj:{obj_name}:{attr}", node.id)
            # Mark this node as the full-mesh anchor for objects with vertices
            obj_data = objects_full[obj_name]
            if isinstance(obj_data, dict):
                mesh = obj_data.get("mesh")
                if isinstance(mesh, dict) and "vertices" in mesh:
                    self._set_last(f"_obj:{obj_name}:last_full_mesh", node.id)

        self.nodes.append(node)
        self._node_map[node.id] = node
        self._resolved_objects_cache[node.id] = {
            name: dict(value) if isinstance(value, dict) else value
            for name, value in objects_full.items()
        }
        self.current_id = node.id
        return node

    def add_change(
        self,
        timestamp,
        scene_changes,
        object_changes,
        removed_objects=None,
    ):
        """Append a parent-relative state delta.

        ``object_changes`` is intentionally a *partial* mapping.  Sculpt and
        edit-mode flushes often contain only one object and must never imply
        that every other object was deleted.  Deletions are explicit through
        ``removed_objects``.
        """
        if self.is_restoring:
            return None

        node_id = self._next_id
        prev_objects = self._resolve_prev_objects(self.current_id)
        prev_scene = self._resolve_prev_scene(self.current_id)

        # Preserve explicit ``None`` values: clearing a parent or active object
        # is a real change, not a missing field.
        scene_diff = {
            field: copy.deepcopy(value)
            for field, value in scene_changes.items()
            if field not in prev_scene or value != prev_scene[field]
        }

        object_diff = {}
        for name, current in object_changes.items():
            if not isinstance(current, dict):
                continue
            previous = prev_objects.get(name)
            if previous is None:
                encoded = dict(current)
            else:
                encoded = {}
                for attr, value in current.items():
                    previous_value = previous.get(attr, _MISSING)
                    if previous_value is not _MISSING and value == previous_value:
                        continue
                    if attr == "mesh" and isinstance(value, dict) and "vertices" in value:
                        value = self._optimize_mesh_storage(
                            name, value, previous_value
                            if isinstance(previous_value, dict) else None, node_id)
                    encoded[attr] = value
            if encoded:
                object_diff[name] = encoded

        for name in sorted(set(removed_objects or ())):
            if name in prev_objects:
                object_diff[f"{name}_removed"] = True

        if not scene_diff and not object_diff:
            return None

        node = StateNode(node_id, self.current_id, timestamp)
        self._next_id += 1
        node.scene = scene_diff
        node.objects = object_diff

        if self.current_id is not None:
            parent = self._find_node(self.current_id)
            if parent is not None:
                parent.child_ids.append(node.id)

        self.nodes.append(node)
        self._node_map[node.id] = node
        resolved_objects = dict(prev_objects)
        for name in removed_objects or ():
            resolved_objects.pop(name, None)
        for name, attrs in object_diff.items():
            if name.endswith("_removed") or not isinstance(attrs, dict):
                continue
            merged = dict(resolved_objects.get(name, {}))
            for attr, value in attrs.items():
                merged[attr] = (
                    self._resolve_mesh(name, value)
                    if attr == "mesh" and isinstance(value, dict)
                    else value
                )
            resolved_objects[name] = merged
        self._resolved_objects_cache[node.id] = resolved_objects
        self.current_id = node.id
        self._redo_stack.clear()
        self._index_node(node)
        return node

    def _resolve_prev_scene(self, node_id):
        result = {}
        for node in self._active_path(node_id):
            for key, value in node.scene.items():
                if key.endswith("_ref"):
                    continue
                result[key] = value
        return result

    def _active_path(self, node_id):
        path = []
        visited = set()
        while node_id is not None and node_id not in visited:
            visited.add(node_id)
            node = self._find_node(node_id)
            if node is None:
                break
            path.append(node)
            node_id = node.parent_id
        path.reverse()
        return path

    def _resolve_prev_objects(self, node_id):
        """Return the cumulative object state on the active parent path."""
        if node_id in self._resolved_objects_cache:
            return self._resolved_objects_cache[node_id]
        result = {}
        for node in self._active_path(node_id):
            for key, raw in node.objects.items():
                if key.endswith("_removed"):
                    result.pop(key[:-8], None)
                    continue
                obj_name = key[:-4] if key.endswith("_ref") else key
                if isinstance(raw, int):  # Legacy object-level reference.
                    resolved = self._resolve_object(raw, obj_name)
                    if resolved:
                        result[obj_name] = dict(resolved)
                    continue
                if not isinstance(raw, dict):
                    continue
                current = result.setdefault(obj_name, {})
                for attr, value in raw.items():
                    if attr.endswith("_ref"):
                        direct = attr[:-4]
                        resolved = self._resolve_single_attr(value, obj_name, direct)
                        if resolved is not None:
                            current[direct] = resolved
                    elif attr == "mesh":
                        current[attr] = self._resolve_mesh(obj_name, value)
                    else:
                        current[attr] = value
        if node_id is not None:
            self._resolved_objects_cache[node_id] = result
        return result

    def _index_node(self, node):
        """Update branch-local lookup data after appending *node*."""
        for key in node.scene:
            if not key.endswith("_ref"):
                self._set_last(key, node.id)
        for name, attrs in node.objects.items():
            if name.endswith("_removed"):
                base = name[:-8]
                for key in list(self._last_set):
                    if key.startswith(f"_obj:{base}"):
                        self._last_set.pop(key, None)
                continue
            if not isinstance(attrs, dict):
                continue
            self._set_last(f"_obj:{name}", node.id)
            for attr in attrs:
                if not attr.endswith("_ref"):
                    self._set_last(f"_obj:{name}:{attr}", node.id)
            if isinstance(attrs.get("mesh"), dict):
                self._set_last(f"_obj:{name}:last_full_mesh", node.id)

    def _rebuild_last_set(self):
        self._last_set.clear()
        for node in self._active_path(self.current_id):
            self._index_node(node)

    def _resolve_object_attrs(self, node_id, obj_name, obj_data):
        """Resolve ALL attributes for an object, following inner _ref chains."""
        resolved = {}
        # Simple scalar attrs
        for attr in ("name", "object_uid", "location", "rotation",
                     "rotation_mode", "rotation_quaternion", "scale",
                     "visible_viewport", "visible_render", "visible_select",
                     "parent", "matrix_parent_inverse", "matrix_world",
                     "data_type", "data_name",
                     "mesh_is_evaluated"):
            if attr in obj_data:
                resolved[attr] = obj_data[attr]
            elif f"{attr}_ref" in obj_data:
                resolved[attr] = self._resolve_single_attr(
                    obj_data[f"{attr}_ref"], obj_name, attr)
            else:
                resolved[attr] = self._resolve_single_attr(node_id, obj_name, attr)
        # Compound attrs (lists, dicts)
        for attr in (
                "material_slots", "modifiers", "camera", "light",
                "light_probe", "collections"):
            if attr in obj_data:
                resolved[attr] = obj_data[attr]
            elif f"{attr}_ref" in obj_data:
                resolved[attr] = self._resolve_single_attr(
                    obj_data[f"{attr}_ref"], obj_name, attr)
            # else: not applicable for this object type
        # Mesh needs special handling for sparse format
        if "mesh" in obj_data:
            resolved["mesh"] = self._resolve_mesh(obj_name, obj_data["mesh"])
        elif "mesh_ref" in obj_data:
            resolved["mesh"] = self._resolve_single_attr(
                obj_data["mesh_ref"], obj_name, "mesh")
        return resolved

    def _resolve_single_attr(self, node_id, obj_name, attr):
        """Walk back through nodes to find the direct value of obj_name.attr."""
        visited = set()
        while node_id is not None:
            if node_id in visited:
                break
            visited.add(node_id)
            node = self._find_node(node_id)
            if node is None:
                break
            if node.objects.get(f"{obj_name}_removed"):
                return None
            obj = node.objects.get(obj_name)
            if obj is None:
                # Check for old-style _ref key
                ref_key = f"{obj_name}_ref"
                if ref_key in node.objects:
                    node_id = node.objects[ref_key]
                    continue
                node_id = node.parent_id
                continue
            if isinstance(obj, int):
                node_id = obj
                continue
            if isinstance(obj, dict):
                if attr in obj:
                    return obj[attr]
                ref_key = f"{attr}_ref"
                if ref_key in obj:
                    node_id = obj[ref_key]
                    continue
            node_id = node.parent_id
        return None

    def _resolve_object(self, node_id, obj_name):
        """Resolve all known attributes for an object at a node."""
        fields = (
            "name", "object_uid", "location", "rotation", "rotation_mode",
            "rotation_quaternion", "scale",
            "visible_viewport", "visible_render", "visible_select", "parent",
            "matrix_parent_inverse", "matrix_world", "data_type", "data_name",
            "material_slots",
            "modifiers", "mesh",
            "camera", "light", "light_probe", "collections",
        )
        result = {}
        for attr in fields:
            value = self._resolve_single_attr(node_id, obj_name, attr)
            if value is not None:
                result[attr] = value
        if isinstance(result.get("mesh"), dict):
            result["mesh"] = self._resolve_mesh(obj_name, result["mesh"])
        return result

    def _is_ancestor(self, ancestor_id, descendant_id):
        visited = set()
        while descendant_id is not None and descendant_id not in visited:
            if descendant_id == ancestor_id:
                return True
            visited.add(descendant_id)
            node = self._find_node(descendant_id)
            descendant_id = node.parent_id if node is not None else None
        return False

    def redo_candidates(self):
        """Return the recorded nodes reachable by the next Blender redo step."""
        if self.current_id is None or not self._redo_stack:
            return []
        head = self._redo_stack[-1]
        if not self._is_ancestor(self.current_id, head):
            return []
        path = []
        node_id = head
        while node_id is not None and node_id != self.current_id:
            path.append(node_id)
            node = self._find_node(node_id)
            node_id = node.parent_id if node is not None else None
        path.reverse()
        return path

    def on_undo(self, target_id=None):
        """Navigate to the restored ancestor without creating a node."""
        if self.current_id is None:
            return
        node = self._find_node(self.current_id)
        if node is not None and node.parent_id is not None:
            old_id = self.current_id
            if (
                target_id is None
                or target_id == old_id
                or not self._is_ancestor(target_id, old_id)
            ):
                target_id = node.parent_id
            self.current_id = target_id
            self._redo_stack.append(old_id)
            self._rebuild_last_set()

    def on_redo(self, target_id=None):
        """Navigate to the descendant restored by Blender redo."""
        if self.current_id is None:
            return
        node = self._find_node(self.current_id)
        if node is None:
            return
        candidates = self.redo_candidates()
        if target_id in candidates:
            self.current_id = target_id
            if self._redo_stack and target_id == self._redo_stack[-1]:
                self._redo_stack.pop()
            self._rebuild_last_set()
            return
        if not node.child_ids:
            return
        target = None
        while self._redo_stack:
            candidate = self._redo_stack.pop()
            if candidate in node.child_ids:
                target = candidate
                break
        self.current_id = target if target is not None else node.child_ids[-1]
        self._rebuild_last_set()

    def navigate_to(self, target_id, *, clear_redo=True):
        """Move the active pointer to any recorded branch without a new node."""
        if self._find_node(target_id) is None:
            return False
        self.current_id = target_id
        if clear_redo:
            self._redo_stack.clear()
        self._rebuild_last_set()
        return True

    def _node_has_real_changes(self, scene_diff, object_diff):
        """True if the node carries actual data changes (not just refs)."""
        for key in scene_diff:
            if not key.endswith("_ref"):
                return True
        for val in object_diff.values():
            if isinstance(val, dict):
                return True
            if val is True:
                return True
        return False

    # Sparse & patch mesh storage
    def _optimize_mesh_storage(self, obj_name, new_mesh, prev_mesh, node_id):
        """Store mesh as sparse deltas or topology patches.

        No topology change: use vertices_changed (sparse) if <50% moved.
        Topology change: use patch_ops unless ratio/cap triggers full storage.
        """
        new_verts = new_mesh.get("vertices", [])
        prev_verts = prev_mesh.get("vertices", []) if prev_mesh else []
        topo_changed = (
            len(new_verts) != len(prev_verts)
            or new_mesh.get("edges", []) != prev_mesh.get("edges", [])
            or new_mesh.get("faces", []) != prev_mesh.get("faces", [])
        )

        if not prev_verts:
            # First snapshot becomes the anchor.
            self._set_last(f"_obj:{obj_name}:last_full_mesh", node_id)
            self._set_last(f"_obj:{obj_name}:patch_count", 0)
            self._set_last(f"_obj:{obj_name}:total_patched", 0)
            return new_mesh

        if not topo_changed:
            # Same topology uses sparse vertex deltas.
            changed = []
            for i, (nv, pv) in enumerate(zip(new_verts, prev_verts)):
                if nv != pv:
                    changed.append({"i": i, "co": nv})

            if not changed:
                return new_mesh

            if len(changed) > len(new_verts) * 0.5:
                self._set_last(f"_obj:{obj_name}:last_full_mesh", node_id)
                self._set_last(f"_obj:{obj_name}:patch_count", 0)
                self._set_last(f"_obj:{obj_name}:total_patched", 0)
                return new_mesh

            full_node = self._get_last(f"_obj:{obj_name}:last_full_mesh")
            if full_node is None:
                self._set_last(f"_obj:{obj_name}:last_full_mesh", node_id)
                self._set_last(f"_obj:{obj_name}:patch_count", 0)
                self._set_last(f"_obj:{obj_name}:total_patched", 0)
                return new_mesh

            sparse = dict(new_mesh)
            sparse["vertices_ref"] = full_node
            sparse["vertices_changed"] = changed
            del sparse["vertices"]
            # Chain: next sparse entry references THIS node, not the original anchor.
            # Without this, each sparse entry is resolved against the original full
            # mesh, losing all intermediate vertex changes.
            self._set_last(f"_obj:{obj_name}:last_full_mesh", node_id)
            return sparse

        # Choose a patch or full snapshot after a topology change.
        patch_count = self._get_last(f"_obj:{obj_name}:patch_count") or 0
        total_patched = self._get_last(f"_obj:{obj_name}:total_patched") or 0
        added = abs(len(new_verts) - len(prev_verts))
        total_patched_new = total_patched + added

        should_full = (
            total_patched_new >= len(new_verts) * 0.5
            or patch_count >= 100
        )

        if should_full:
            self._set_last(f"_obj:{obj_name}:last_full_mesh", node_id)
            self._set_last(f"_obj:{obj_name}:patch_count", 0)
            self._set_last(f"_obj:{obj_name}:total_patched", 0)
            return new_mesh

        # Build patch_ops
        full_node = self._get_last(f"_obj:{obj_name}:last_full_mesh")
        if full_node is None:
            self._set_last(f"_obj:{obj_name}:last_full_mesh", node_id)
            self._set_last(f"_obj:{obj_name}:patch_count", 0)
            self._set_last(f"_obj:{obj_name}:total_patched", 0)
            return new_mesh

        patch_ops = self._build_patch_ops(prev_verts, new_verts)
        self._set_last(f"_obj:{obj_name}:patch_count", patch_count + 1)
        self._set_last(f"_obj:{obj_name}:total_patched", total_patched_new)
        # Update anchor so subsequent sparse changes reference this node (correct vertex count)
        self._set_last(f"_obj:{obj_name}:last_full_mesh", node_id)

        result = dict(new_mesh)
        result["patch_base"] = full_node
        result["patch_ops"] = patch_ops
        del result["vertices"]
        return result

    def _build_patch_ops(self, base_verts, new_verts):
        """Compare old and new vertex arrays, return patch_ops list.

        Produces keep/modify/add/remove operations by scanning forward
        and matching vertices at the same index, then checking for
        insertions/deletions at the point of mismatch.
        """
        ops = []
        i_b, i_n = 0, 0
        old_n = len(base_verts)
        new_n = len(new_verts)

        while i_b < old_n or i_n < new_n:
            if i_b < old_n and i_n < new_n and base_verts[i_b] == new_verts[i_n]:
                # Match at same position → keep a run
                start = i_b
                while i_b < old_n and i_n < new_n and base_verts[i_b] == new_verts[i_n]:
                    i_b += 1
                    i_n += 1
                cnt = i_b - start
                if cnt > 0:
                    ops.append({"op": "keep", "i": start, "count": cnt})
                continue

            # Look ahead to detect insertion or deletion
            lookahead = 16
            inserted = None
            deleted = None

            if i_b < old_n and i_n < new_n:
                # Try to match new[i_n] later in base (insertion in new)
                for la in range(1, lookahead + 1):
                    if i_b + la < old_n and new_verts[i_n] == base_verts[i_b + la]:
                        deleted = la
                        break
                # Try to match base[i_b] later in new (deletion in new / insertion in base)
                if deleted is None:
                    for la in range(1, lookahead + 1):
                        if i_n + la < new_n and base_verts[i_b] == new_verts[i_n + la]:
                            inserted = la
                            break

            if inserted is not None:
                # New vertices inserted at this point
                add_co = [new_verts[i_n + k] for k in range(inserted)]
                ops.append({"op": "add", "co": add_co})
                i_n += inserted
            elif deleted is not None:
                # Base vertices removed
                ops.append({"op": "remove", "i": i_b, "count": deleted})
                i_b += deleted
            elif i_b < old_n and i_n < new_n:
                # Same index, different position → modify
                start = i_b
                mod_co = []
                while i_b < old_n and i_n < new_n and base_verts[i_b] != new_verts[i_n]:
                    mod_co.append(new_verts[i_n])
                    i_b += 1
                    i_n += 1
                if mod_co:
                    ops.append({"op": "modify", "i": start, "count": len(mod_co), "co": mod_co})
            elif i_b < old_n:
                # Remaining base vertices → remove
                ops.append({"op": "remove", "i": i_b, "count": old_n - i_b})
                i_b = old_n
            elif i_n < new_n:
                # Remaining new vertices → add
                add_co = [new_verts[k] for k in range(i_n, new_n)]
                ops.append({"op": "add", "co": add_co})
                i_n = new_n

        return ops

    def _resolve_mesh(self, obj_name, mesh_val):
        """Resolve a mesh dict to its full form (with vertices array).

        Handles three storage formats:
          - Full:       {"vertices": [[x,y,z], ...], ...}
          - Sparse:     {"vertices_ref": N, "vertices_changed": [...], ...}
          - Patch:      {"patch_base": N, "patch_ops": [...], ...}
        """
        if not isinstance(mesh_val, dict):
            return mesh_val
        if "vertices" in mesh_val:
            return mesh_val

        # Sparse vertex changes
        if "vertices_ref" in mesh_val:
            changes_stack = []
            current = mesh_val
            while isinstance(current, dict) and "vertices_ref" in current:
                changes_stack.append(current.get("vertices_changed", []))
                ref_id = current["vertices_ref"]
                current = self._resolve_mesh_raw(ref_id, obj_name)
                if current is None:
                    return mesh_val

            base_verts = current.get("vertices", []) if isinstance(current, dict) else []
            if not base_verts:
                return mesh_val

            result = dict(mesh_val)
            result["vertices"] = list(base_verts)
            # Apply in reverse order: later nodes override earlier ones
            # (each change stores absolute position, most recent wins)
            for ch_list in reversed(changes_stack):
                for ch in ch_list:
                    idx = ch["i"]
                    if idx < len(result["vertices"]):
                        result["vertices"][idx] = ch["co"]
                    else:
                        _logger.warning("Sparse index %d out of range (max %d), skipping",
                                        idx, len(result["vertices"]) - 1)
            for key in ("vertices_ref", "vertices_changed"):
                result.pop(key, None)
            return result

        # Patch operations
        if "patch_ops" in mesh_val:
            base_id = mesh_val["patch_base"]
            base_mesh = self._resolve_mesh_raw(base_id, obj_name)
            if base_mesh is None:
                return mesh_val
            base_mesh = self._resolve_mesh(obj_name, base_mesh)
            base_verts = base_mesh.get("vertices", []) if isinstance(base_mesh, dict) else []
            if not base_verts:
                return mesh_val

            result_verts = []
            for op in mesh_val["patch_ops"]:
                if op["op"] == "keep":
                    result_verts.extend(base_verts[op["i"]:op["i"] + op["count"]])
                elif op["op"] == "modify":
                    result_verts.extend(op["co"])
                elif op["op"] == "add":
                    result_verts.extend(op["co"])
                elif op["op"] == "remove":
                    pass  # skip these base verts

            result = dict(mesh_val)
            result["vertices"] = result_verts
            del result["patch_base"]
            del result["patch_ops"]
            return result

        return mesh_val

    def _resolve_mesh_raw(self, node_id, obj_name):
        """Get a raw mesh dict, following refs and parent deltas."""
        visited = set()
        while node_id is not None and node_id not in visited:
            visited.add(node_id)
            node = self._find_node(node_id)
            if node is None:
                return None
            if node.objects.get(f"{obj_name}_removed"):
                return None
            obj = node.objects.get(obj_name)
            if isinstance(obj, int):
                node_id = obj
                continue
            if isinstance(obj, dict):
                mesh = obj.get("mesh")
                if isinstance(mesh, int):
                    node_id = mesh
                    continue
                if isinstance(mesh, dict):
                    return mesh
            node_id = node.parent_id
        return None

    def _find_node(self, node_id):
        return self._node_map.get(node_id)

    def to_dict(self):
        return {
            "nodes": [n.to_dict() for n in self.nodes],
            "current_id": self.current_id,
        }


# Event Recorder
class EventRecorder:
    """Manage viewport samples, the state tree, and recording files."""

    def __init__(self):
        self.viewport = ViewportStore()
        self.state_tree = StateTree()
        self.recording = False
        self.start_time = 0.0

        self.data_dir = ""
        self._output_path = ""
        self._compression_suffix = ""

        self._last_depsgraph_time = 0.0
        self._prev_view_matrix = None
        self._viewport_draw_handle = None
        self._edit_pending = {}  # Edit mode mesh gesture buffer
        self._last_file_size = 0
        self._size_warning_emitted = False
        self._size_warning_info = None
        self._pending_size_warning = None
        self._recording_file_sizes = {}
        self._size_lock = threading.Lock()
        self._save_thread = None
        self._finalize_thread = None
        self._compressing = False
        self._assets = {}
        self._asset_paths_by_hash = {}
        self._material_library = {}
        self._object_keys_by_uid = {}
        self._object_display_names = {}
        self._known_object_keys = set()
        self._session_stamp = ""
        self._assets_dir = ""
        self._materials_dir = ""
        self._last_error = ""
        self._completed_output_path = ""
        self._completion_pending = False
        self._previews_dir = ""
        self._history_preview_event = threading.Event()
        self._history_preview_event.set()

        self.max_file_size_mb = 50
        self.save_interval = 5.0
        self.depsgraph_rate_limit = 0.2

    @property
    def output_path(self):
        return self._output_path

    @property
    def checkpoint_output_path(self):
        """Return the compressed recovery-checkpoint path for this session."""
        if not self._output_path:
            return ""
        suffix = self._compression_suffix or self._preferred_compression_suffix()
        return self._output_path + suffix

    @property
    def last_error(self):
        return self._last_error

    @property
    def completed_output_path(self):
        return self._completed_output_path

    @staticmethod
    def _preferred_compression_suffix():
        return ".zst" if stdlib_zstd_available() else ".gz"

    def consume_completed_output_path(self):
        if not self._completion_pending:
            return ""
        self._completion_pending = False
        return self._completed_output_path

    def _recording_bundle_file_sizes(self):
        """Return durable current-session files mapped to their byte sizes.

        A recording is a bundle rather than a single JSON file.  Keep the
        scan restricted to this session's stamped paths so recordings already
        present in ``data_dir`` are never included.  Atomic JSON ``.tmp``
        files and generated-image capture files are staging data, not durable
        bundle members.
        """
        if not self._session_stamp or not self._output_path:
            return {}

        sizes = {}

        def add_file(path):
            normalized = os.path.abspath(path)
            if normalized in sizes:
                return
            try:
                if os.path.isfile(normalized):
                    sizes[normalized] = os.path.getsize(normalized)
            except OSError:
                # A preview or atomic writer may replace a file while the
                # background size scan is running.  The next refresh will
                # include its completed size.
                pass

        for path in (
            self._output_path,
            self._output_path + ".gz",
            self._output_path + ".zst",
        ):
            add_file(path)

        mesh_dir = os.path.join(
            self.data_dir, f"meshes_{self._session_stamp}")
        for root in (
            self._assets_dir,
            self._materials_dir,
            self._previews_dir,
            mesh_dir,
        ):
            if not root or not os.path.isdir(root):
                continue
            for directory, child_dirs, filenames in os.walk(root):
                if os.path.abspath(root) == os.path.abspath(self._assets_dir):
                    child_dirs[:] = [
                        name for name in child_dirs if name != ".capture"
                    ]
                for filename in filenames:
                    add_file(os.path.join(directory, filename))
        return sizes

    def _recording_bundle_size(self):
        """Return the bytes used by durable files in the current recording."""
        return sum(self._recording_bundle_file_sizes().values())

    @property
    def size_warning_status(self):
        """Return the persistent ``(bytes, threshold_mb)`` warning state."""
        with self._size_lock:
            if self._size_warning_info is None:
                return None
            _session_stamp, size, threshold_mb = self._size_warning_info
            return size, threshold_mb

    def pending_size_warning(self):
        """Return the one-shot popup payload without acknowledging it."""
        with self._size_lock:
            return self._pending_size_warning

    def acknowledge_size_warning(self, session_stamp):
        """Acknowledge a popup only if it still belongs to this session."""
        with self._size_lock:
            pending = self._pending_size_warning
            if pending is None or pending[0] != session_stamp:
                return False
            self._pending_size_warning = None
            return True

    def set_warning_threshold_mb(self, threshold_mb):
        """Apply a new threshold, clear stale UI state, and re-evaluate it."""
        threshold_mb = max(1, int(threshold_mb))
        with self._size_lock:
            changed = threshold_mb != self.max_file_size_mb
            self.max_file_size_mb = threshold_mb
            if changed:
                self._size_warning_emitted = False
                self._size_warning_info = None
                self._pending_size_warning = None
        if self.recording:
            return self._update_recording_size()
        return self._last_file_size

    def _set_recording_size_locked(self, size):
        """Publish *size* and return the crossed threshold, if any."""
        self._last_file_size = size
        limit = self.max_file_size_mb * _MEBIBYTE
        if size >= limit and not self._size_warning_emitted:
            self._size_warning_emitted = True
            warning = (self._session_stamp, size, self.max_file_size_mb)
            self._size_warning_info = warning
            self._pending_size_warning = warning
            return self.max_file_size_mb
        return None

    def _log_recording_size_warning(self, size, threshold_mb):
        _logger.warning(
            "Recording files total %.1fMB reached warning size of %dMB",
            size / _MEBIBYTE,
            threshold_mb,
        )

    def _update_recording_size(self):
        """Reconcile the bundle total and emit the session warning once."""
        with self._size_lock:
            # Keep direct per-file updates from interleaving with a scan and
            # then being overwritten by its older snapshot.
            sizes = self._recording_bundle_file_sizes()
            size = sum(sizes.values())
            self._recording_file_sizes = sizes
            crossed_threshold = self._set_recording_size_locked(size)
        if crossed_threshold is not None:
            self._log_recording_size_warning(size, crossed_threshold)
        return size

    def _track_recording_file(self, path, size=None):
        """Update the live total in O(1) after one durable file is written."""
        if not self._session_stamp or not path:
            return self._last_file_size
        normalized = os.path.abspath(path)
        if size is None:
            try:
                size = os.path.getsize(normalized)
            except OSError:
                return self._last_file_size
        size = max(0, int(size))
        with self._size_lock:
            previous = self._recording_file_sizes.get(normalized, 0)
            self._recording_file_sizes[normalized] = size
            total = self._last_file_size - previous + size
            crossed_threshold = self._set_recording_size_locked(total)
        if crossed_threshold is not None:
            self._log_recording_size_warning(total, crossed_threshold)
        return total

    def _untrack_recording_file(self, path):
        """Remove one deleted bundle file from the live total."""
        normalized = os.path.abspath(path)
        with self._size_lock:
            previous = self._recording_file_sizes.pop(normalized, 0)
            total = max(0, self._last_file_size - previous)
            self._last_file_size = total
        return total

    def object_key(self, obj):
        """Return a stable recording key for an object, surviving renames."""
        original = getattr(obj, "original", obj)
        uid = int(getattr(original, "session_uid", original.as_pointer()))
        key = self._object_keys_by_uid.get(uid)
        if key is None:
            base = original.name_full
            key = base
            used = set(self._object_keys_by_uid.values())
            if key in used or key.endswith(("_removed", "_ref")):
                key = f"{base}~{uid:x}"
            self._object_keys_by_uid[uid] = key
        self._object_display_names[key] = original.name_full
        return key

    def key_for_object_uid(self, uid):
        return self._object_keys_by_uid.get(int(uid))

    def _history_live_snapshot(self, candidate_ids):
        """Capture a full history comparison without creating a state node."""
        from . import depsgraph as depsgraph_tracking

        context = bpy.context
        scene = context.scene
        if scene is None:
            return None
        candidate_ids = list(candidate_ids)

        # Undo can recreate RNA wrappers. Reassociate a changed session UID with
        # its stable key by the unique historical display-name/type pair before
        # extracting parent and selection references.
        historical = {}
        for node_id in candidate_ids:
            for key, attrs in self.state_tree._resolve_prev_objects(node_id).items():
                if not isinstance(attrs, dict):
                    continue
                signature = (attrs.get("name"), attrs.get("data_type"))
                historical.setdefault(signature, set()).add(key)
        assigned = set()
        for obj in scene.objects:
            uid = int(obj.session_uid)
            key = self._object_keys_by_uid.get(uid)
            if key is not None:
                assigned.add(key)
                continue
            matches = historical.get((obj.name_full, obj.type), set()) - assigned
            if len(matches) == 1:
                key = next(iter(matches))
                self._object_keys_by_uid[uid] = key
                self._object_display_names[key] = obj.name_full
                assigned.add(key)
        for obj in scene.objects:
            assigned.add(self.object_key(obj))

        active = context.object
        scene_state = {
            "mode": context.mode if active else "OBJECT",
            "active_object": self.object_key(active) if active else None,
            "selected_objects": sorted(
                self.object_key(obj) for obj in context.selected_objects),
            "cursor": [round(value, 5) for value in scene.cursor.location],
            "frame": scene.frame_current,
            "render_engine": scene.render.engine,
            "resolution": (
                scene.render.resolution_x,
                scene.render.resolution_y,
                scene.render.resolution_percentage,
            ),
            "world_color": list(scene.world.color) if scene.world else None,
            "world": depsgraph_tracking._extract_world_data(
                scene.world,
                self._assets,
            ),
        }

        edit_objects = {
            getattr(obj, "original", obj)
            for obj in (getattr(context, "objects_in_mode", ()) or ())
        } if context.mode == 'EDIT_MESH' else set()
        for obj in edit_objects:
            try:
                obj.update_from_editmode()
            except (AttributeError, ReferenceError, RuntimeError):
                pass
        graph = context.evaluated_depsgraph_get()
        try:
            graph.update()
        except RuntimeError:
            pass

        objects = {}
        for obj in scene.objects:
            attrs = depsgraph_tracking._extract_object_data(
                obj, self, graph, include_geometry=True, force=True)
            if attrs is None:
                continue
            original = getattr(obj, "original", obj)
            if original in edit_objects:
                mesh, _materials = depsgraph_tracking._extract_evaluated_geometry(
                    original, graph)
                if mesh is not None:
                    attrs["mesh"] = mesh
                    attrs["mesh_is_evaluated"] = True
            objects[self.object_key(obj)] = attrs
        return scene_state, objects

    @staticmethod
    def _history_comparable_scene(values):
        result = dict(values)
        result["selected_objects"] = sorted(result.get("selected_objects") or [])
        return result

    @staticmethod
    def _history_comparable_objects(values):
        result = {}
        for key, attrs in values.items():
            if not isinstance(attrs, dict):
                result[key] = attrs
                continue
            result[key] = {
                field: value
                for field, value in attrs.items()
                if field not in {"object_uid", "mesh_is_evaluated"}
            }
        return result

    def match_live_history_node(self, candidate_ids):
        """Find which candidate exactly matches Blender's restored undo state."""
        candidate_ids = list(candidate_ids)
        if not candidate_ids:
            return None
        snapshot = self._history_live_snapshot(candidate_ids)
        if snapshot is None:
            return None
        live_scene, live_objects = snapshot
        live_scene = self._history_comparable_scene(live_scene)
        live_objects = self._history_comparable_objects(live_objects)
        for node_id in candidate_ids:
            recorded_scene = self._history_comparable_scene(
                self.state_tree._resolve_prev_scene(node_id))
            recorded_objects = self._history_comparable_objects(
                self.state_tree._resolve_prev_objects(node_id))
            if recorded_scene == live_scene and recorded_objects == live_objects:
                return node_id
        return None

    def undo_candidates(self):
        """Return ancestors from nearest to root for post-undo matching."""
        result = []
        node = self.state_tree._find_node(self.state_tree.current_id)
        node_id = node.parent_id if node is not None else None
        visited = set()
        while node_id is not None and node_id not in visited:
            visited.add(node_id)
            result.append(node_id)
            node = self.state_tree._find_node(node_id)
            node_id = node.parent_id if node is not None else None
        return result

    def register_material(self, material):
        """Store a content-addressed material and return its snapshot id."""
        snapshot = serialize_material(material)
        image_names = set()
        for node in snapshot.get("node_tree", {}).get("nodes", []):
            if node.get("image"):
                image_names.add(node["image"])
        for group in snapshot.get("node_groups", {}).values():
            for node in group.get("tree", {}).get("nodes", []):
                if node.get("image"):
                    image_names.add(node["image"])
        snapshot["image_assets"] = {
            name: copy.deepcopy(self._assets[name])
            for name in sorted(image_names)
            if name in self._assets
        }
        digest = snapshot_digest(snapshot)
        if digest in self._material_library:
            return digest

        entry = {"snapshot": snapshot, "datablock": material.name_full}
        # A native Blender library is the lossless primary representation:
        # it retains nested node groups and pointer-valued node properties
        # that no generic JSON serializer can reproduce completely.  JSON is
        # kept alongside it as a portable/debuggable fallback.
        if self._materials_dir:
            filename = safe_sidecar_name(
                material.name_full, digest, ".blend")
            library_path = os.path.join(self._materials_dir, filename)
            try:
                os.makedirs(self._materials_dir, exist_ok=True)
                bpy.data.libraries.write(
                    library_path, {material}, fake_user=True, compress=True)
                self._track_recording_file(library_path)
                entry["library"] = os.path.relpath(
                    library_path, os.path.dirname(self._output_path))
            except (OSError, RuntimeError, TypeError, ValueError) as exc:
                _logger.warning(
                    "Native material snapshot failed for '%s': %s",
                    material.name_full, exc)
        self._material_library[digest] = entry
        return digest

    def start(self, data_dir=""):
        if self.recording or self._compressing:
            _logger.warning("Already recording")
            return False

        self.viewport = ViewportStore()
        self.state_tree = StateTree()
        self._prev_view_matrix = None
        self._last_depsgraph_time = 0.0
        self._edit_pending.clear()
        self._compressing = False
        self._assets.clear()
        self._asset_paths_by_hash.clear()
        self._material_library.clear()
        self._object_keys_by_uid.clear()
        self._object_display_names.clear()
        self._known_object_keys.clear()
        self._last_error = ""
        self._completed_output_path = ""
        self._completion_pending = False
        with self._size_lock:
            self._last_file_size = 0
            self._size_warning_emitted = False
            self._size_warning_info = None
            self._pending_size_warning = None
            self._recording_file_sizes.clear()
        self.start_time = time.time()

        if data_dir:
            self.data_dir = os.path.abspath(
                os.path.expanduser(bpy.path.abspath(data_dir)))
        elif not self.data_dir:
            self.data_dir = bpy.app.tempdir

        try:
            os.makedirs(self.data_dir, exist_ok=True)
        except OSError as exc:
            self._last_error = f"Cannot create output directory: {exc}"
            _logger.error(self._last_error)
            return False

        self._session_stamp = datetime.datetime.now().strftime(
            "%Y%m%d_%H%M%S_%f")
        self._assets_dir = os.path.join(self.data_dir, f"assets_{self._session_stamp}")
        self._materials_dir = os.path.join(
            self.data_dir, f"materials_{self._session_stamp}")
        self._previews_dir = os.path.join(
            self.data_dir, f"previews_{self._session_stamp}")
        self._output_path = os.path.join(
            self.data_dir, f"recording_{self._session_stamp}.json")
        self._compression_suffix = self._preferred_compression_suffix()
        self.recording = True

        try:
            from .. import history_ui

            history_ui.reset_session(self)
        except (ImportError, RuntimeError):
            _logger.debug("History preview reset is unavailable", exc_info=True)

        try:
            # Material libraries and generated-image snapshots can themselves
            # notify the dependency graph. Keep the tree closed until its one
            # authoritative initial node exists.
            self.state_tree.is_restoring = True
            self._collect_assets()
            self._capture_initial()
        except Exception as e:
            self.recording = False
            self._last_error = f"Initial capture failed: {e}"
            _logger.exception(self._last_error)
            return False
        finally:
            self.state_tree.is_restoring = False
        self._queue_history_preview(
            self.state_tree._find_node(self.state_tree.current_id))
        self._update_recording_size()
        _logger.info("Recording started -> %s", self.checkpoint_output_path)
        return True

    def _capture_initial(self):
        ctx = bpy.context
        sce = ctx.scene
        active = ctx.object

        # Register every object identity first so parent references are stable
        # even when the parent is encountered later in scene iteration order.
        if sce:
            for obj in sce.objects:
                self.object_key(obj)

        scene_full = {
            "mode": ctx.mode if active else "OBJECT",
            "active_object": self.object_key(active) if active else None,
            "selected_objects": [self.object_key(o) for o in ctx.selected_objects],
            "cursor": list(sce.cursor.location) if sce else [0, 0, 0],
            "frame": sce.frame_current if sce else 1,
        }
        if sce:
            scene_full["render_engine"] = sce.render.engine
            scene_full["resolution"] = (
                sce.render.resolution_x,
                sce.render.resolution_y,
                sce.render.resolution_percentage,
            )
            if sce.world:
                scene_full["world_color"] = list(sce.world.color)

        from . import depsgraph as depsgraph_tracking

        if sce and sce.world:
            scene_full["world"] = depsgraph_tracking._extract_world_data(
                sce.world,
                self._assets,
            )

        objects_full = {}
        depsgraph = ctx.evaluated_depsgraph_get()
        if sce:
            for obj in sce.objects:
                key = self.object_key(obj)
                obj_data = depsgraph_tracking._extract_object_data(
                    obj, self, depsgraph, include_geometry=True, force=True)
                if obj_data:
                    objects_full[key] = obj_data
        self._known_object_keys = set(objects_full)

        node = self.state_tree.add_initial(
            self.start_time, scene_full, objects_full)

        # Initial viewport capture uses the same active/recent viewport
        # selection policy as subsequent samples (including quad-view).
        from . import viewport as viewport_tracking

        state = viewport_tracking._get_viewport_state()
        if state is not None:
            loc, rot, dist, persp, lens, view_matrix = state
            self._prev_view_matrix = view_matrix
            self.viewport.add(self.start_time, 0, loc, rot, dist, persp, lens)

    def _collect_assets(self):
        """Incrementally copy file/packed images into the session asset store."""
        assets_base = self._assets_dir
        copied_count = 0
        changed = set()

        for img in bpy.data.images:
            try:
                if img.source not in {'FILE', 'GENERATED'} and not img.packed_file:
                    continue

                original = img.filepath or ""
                filepath = bpy.path.abspath(
                    original, library=img.library) if original else ""
                payload = None
                h = None
                created_temp = False
                if getattr(img, "is_dirty", False) or img.source == 'GENERATED':
                    # Disk and packed bytes are stale after painting.  Snapshot
                    # the current pixel buffer first.  Blender chooses the
                    # encoder from file_format, not the suffix.
                    ext = ".exr" if getattr(img, "is_float", False) else ".png"
                    temp_name = safe_sidecar_name(
                        img.name_full, str(img.session_uid), ext)
                    filepath = os.path.join(assets_base, ".capture", temp_name)
                    os.makedirs(os.path.dirname(filepath), exist_ok=True)
                    old_format = img.file_format
                    try:
                        img.file_format = 'OPEN_EXR' if img.is_float else 'PNG'
                        img.save(filepath=filepath, save_copy=True)
                    finally:
                        img.file_format = old_format
                    created_temp = True
                    digest = hashlib.sha256()
                    with open(filepath, "rb") as stream:
                        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                            digest.update(chunk)
                    h = digest.hexdigest()[:20]
                elif img.packed_file is not None:
                    payload = bytes(img.packed_file.data)
                elif filepath and os.path.isfile(filepath):
                    digest = hashlib.sha256()
                    with open(filepath, "rb") as stream:
                        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                            digest.update(chunk)
                    h = digest.hexdigest()[:20]
                else:
                    self._assets.setdefault(img.name_full, {
                        "original": original, "copied": None, "hash": None})
                    continue

                if payload is not None:
                    h = hashlib.sha256(payload).hexdigest()[:20]
                if h is None:
                    continue

                copied = self._asset_paths_by_hash.get(h)
                if copied is None:
                    suffix = os.path.splitext(filepath or original)[1] or ".bin"
                    filename = safe_sidecar_name(img.name_full, h, suffix)
                    dest_dir = os.path.join(assets_base, h[:12])
                    os.makedirs(dest_dir, exist_ok=True)
                    dest_path = os.path.join(dest_dir, filename)
                    if payload is not None:
                        with open(dest_path, "wb") as stream:
                            stream.write(payload)
                    elif os.path.abspath(filepath) != os.path.abspath(dest_path):
                        shutil.copy2(filepath, dest_path)
                    self._track_recording_file(dest_path)
                    copied = os.path.relpath(
                        dest_path, os.path.dirname(self._output_path))
                    self._asset_paths_by_hash[h] = copied
                    copied_count += 1

                if created_temp:
                    try:
                        os.unlink(filepath)
                    except OSError:
                        pass

                previous_hash = self._assets.get(img.name_full, {}).get("hash")
                self._assets[img.name_full] = {
                    "original": original,
                    "copied": copied,
                    "hash": h,
                    "source": img.source,
                }
                if h != previous_hash:
                    changed.add(img.name_full)

            except Exception as e:
                _logger.warning("Skipping image '%s': %s", img.name if img else "?", e)

        if self._assets:
            _logger.info("Recorded %d texture(s), copied %d new asset(s)",
                         len(self._assets), copied_count)
        return changed

    def _capture_asset_changes(self, changed_images):
        """Create material revisions when painted/generated pixels changed."""
        if not changed_images or not self.recording or bpy.context.scene is None:
            return
        from . import depsgraph as depsgraph_tracking

        for obj in bpy.context.scene.objects:
            if obj.material_slots:
                depsgraph_tracking._queue_object(obj, shading=True)
        depsgraph_tracking.process_pending_updates(force=True)

    def stop(self):
        if not self.recording:
            return 0

        try:
            from . import viewport as viewport_tracking
            viewport_tracking.capture_final_viewport(self)
        except Exception as exc:
            _logger.debug("Final viewport sample failed: %s", exc)

        # The depsgraph recorder is trailing-edge debounced. Drain every queue
        # while Blender RNA is still available on the main thread so clicking
        # Stop immediately after an edit cannot lose the final gesture.
        from . import depsgraph as depsgraph_tracking
        try:
            depsgraph_tracking.process_dyntopo_pending()
            depsgraph_tracking.process_sculpt_capture()
            depsgraph_tracking.process_pending_updates(force=True)
        except Exception as exc:
            _logger.warning("Final dependency-graph flush failed: %s", exc)

        # Flush any buffered Edit mode mesh data before saving.
        if self._edit_pending:
            try:
                depsgraph_tracking.refresh_pending_edit_geometry()
            except Exception as exc:
                _logger.debug("Could not evaluate final Edit-mode mesh: %s", exc)
        self._flush_edit_pending()

        # Scan for images added/painted during recording while still on the
        # main thread.  The final worker never touches Blender RNA.
        try:
            changed = self._collect_assets()
            self._capture_asset_changes(changed)
        except Exception as exc:
            _logger.warning("Final asset scan failed: %s", exc)

        self.recording = False
        n_state = len(self.state_tree.nodes)
        n_vp = len(self.viewport.entries)

        # All remaining work in background thread (write + compress + remove)
        self._compressing = True
        thread = threading.Thread(
            target=self._final_save_worker,
            args=(n_state, n_vp),
            daemon=False,
            name="render-timelapse-finalize",
        )
        self._finalize_thread = thread
        thread.start()
        _logger.info("Finalizing recording in background...")
        return n_state

    def _final_save_worker(self, n_state, n_vp):
        """Write sidecars and the preferred compressed recording format."""
        path = self._output_path
        try:
            # A periodic save may still own the same compressed checkpoint.
            # Waiting prevents it from overwriting the finalized recording.
            if self._save_thread is not None and self._save_thread.is_alive():
                self._save_thread.join()

            # An interactive Stop can flush one final state when no usable GPU
            # context is available. Give the History timer a short chance to
            # attach that optional preview before detaching the output copy.
            # Headless capture never clears the event and does not wait here.
            if not self._history_preview_event.wait(timeout=1.5):
                _logger.debug(
                    "Finalizing before all optional history previews arrived")

            output = copy.deepcopy(self._build_output())

            # The live checkpoint, final main file, and mesh sidecars all use
            # the codec selected when this recording session started.
            compression_suffix = (
                self._compression_suffix
                or self._preferred_compression_suffix()
            )
            self._extract_meshes(output, compression_suffix)

            destination = path + compression_suffix
            try:
                write_json(destination, output, compact=True)
                final = destination
            except Exception as exc:
                _logger.error(
                    "Failed to write compressed recording '%s': %s; "
                    "writing a complete raw JSON fallback",
                    destination,
                    exc,
                )
                # The failed atomic replacement leaves the last compressed
                # checkpoint intact until this complete fallback is durable.
                write_json(path, output)
                final = path
                try:
                    os.remove(destination)
                except FileNotFoundError:
                    pass
                except OSError as cleanup_exc:
                    _logger.warning(
                        "Could not remove stale compressed checkpoint '%s': %s",
                        destination,
                        cleanup_exc,
                    )
            else:
                # Clean up a raw fallback left by an earlier failed attempt or
                # a recording created by an older add-on version.
                try:
                    os.remove(path)
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    # The compressed recording is already durable. A cleanup
                    # problem must not hide that successful output from the
                    # UI, though the stale raw snapshot remains in the bundle.
                    _logger.warning(
                        "Could not remove raw recovery file '%s': %s",
                        path,
                        exc,
                    )

            self._completed_output_path = final
            self._completion_pending = True
            self._update_recording_size()
            self._last_error = ""
            _logger.info("Recording stopped -- %d states, %d viewport -> %s",
                         n_state, n_vp, final)

        except Exception as e:
            self._last_error = f"Final save failed: {e}"
            _logger.exception(self._last_error)
        finally:
            self._compressing = False

    def _build_output(self):
        return {
            "version": RECORDING_FORMAT_VERSION,
            "addon": "render_timelapse",
            "start_time": self.start_time,
            "save_time": time.time(),
            "total_state_nodes": len(self.state_tree.nodes),
            "total_viewport_entries": len(self.viewport.entries),
            "assets": self._assets,
            "materials": self._material_library,
            "object_names": self._object_display_names,
            "viewport": self.viewport.to_list(),
            "state_tree": self.state_tree.to_dict(),
        }

    def _extract_meshes(self, output, compression_suffix):
        """Extract inline mesh data to per-object cumulative compressed files.

        Walks all state nodes, resolves each mesh to full, writes a single
        <object_name>.json[.zst|.gz] file per object containing all its mesh
        versions. ``compression_suffix`` is the same automatically selected
        codec used for the main recording.
        Replaces inline mesh dicts in output with {"file": path, "idx": N}.
        """
        nodes = output["state_tree"]["nodes"]
        by_obj: dict[str, list[tuple[int, dict]]] = {}
        for node in nodes:
            for obj_name, obj_data in node.get("objects", {}).items():
                if isinstance(obj_data, dict):
                    mesh = obj_data.get("mesh")
                    if isinstance(mesh, dict):
                        by_obj.setdefault(obj_name, []).append((node["id"], mesh))

        if not by_obj:
            return

        mesh_dir = os.path.join(self.data_dir, f"meshes_{self._session_stamp}")
        os.makedirs(mesh_dir, exist_ok=True)

        json_dir = os.path.dirname(self._output_path)
        mesh_refs: dict[tuple[str, int], tuple[str, int]] = {}

        for obj_name, versions in by_obj.items():
            versions.sort(key=lambda x: x[0])

            cumulative = []
            for node_id, mesh_dict in versions:
                resolved = self.state_tree._resolve_mesh(obj_name, mesh_dict)
                cumulative.append(resolved)

            display_name = self._object_display_names.get(obj_name, obj_name)
            suffix = ".json" + compression_suffix
            final_path = os.path.join(
                mesh_dir,
                safe_sidecar_name(display_name, obj_name, suffix),
            )
            try:
                write_json(final_path, cumulative, compact=True)
            except Exception as e:
                _logger.warning("Failed to write mesh file for '%s': %s", obj_name, e)
                continue

            _logger.info("Wrote %s (%d versions)", final_path, len(cumulative))
            rel = os.path.relpath(final_path, json_dir)
            for idx, (node_id, _) in enumerate(versions):
                mesh_refs[(obj_name, node_id)] = (rel, idx)

        for node in nodes:
            for obj_name, obj_data in node.get("objects", {}).items():
                if isinstance(obj_data, dict) and "mesh" in obj_data:
                    key = (obj_name, node["id"])
                    if key in mesh_refs:
                        fpath, idx = mesh_refs[key]
                        obj_data["mesh"] = {"file": fpath, "idx": idx}

    def _save_to_file(self):
        """Build output on main thread, write to disk in background."""
        if not self.state_tree.nodes and not self.viewport.entries:
            return
        if not self._output_path:
            return

        # Don't start a new save if one is in progress
        if self._save_thread is not None and self._save_thread.is_alive():
            _logger.debug("Save thread busy, skipping")
            return

        try:
            changed = self._collect_assets()
            self._capture_asset_changes(changed)
        except Exception as exc:
            _logger.warning("Periodic asset scan failed: %s", exc)

        # Detach the background writer from mutable live state.
        output = copy.deepcopy(self._build_output())

        path = self.checkpoint_output_path
        self._save_thread = threading.Thread(
            target=self._write_file_worker,
            args=(path, output),
            daemon=False,
            name="render-timelapse-periodic-save",
        )
        self._save_thread.start()

    def _write_file_worker(self, path, output):
        """Write a compact, fast-compressed recovery checkpoint."""
        try:
            write_json(
                path,
                output,
                compact=True,
                compression_level=_CHECKPOINT_COMPRESSION_LEVEL,
            )
            self._update_recording_size()
            _logger.debug("Saved compressed checkpoint -> %s", path)
        except Exception as e:
            self._last_error = f"Failed to save: {e}"
            _logger.error(self._last_error)

    def _check_file_size(self):
        """Compatibility wrapper for callers that request a size refresh."""
        return self._update_recording_size()

    def _flush_edit_pending(self, keys=None):
        """Commit any buffered Edit mode mesh data as a final state node."""
        if not self._edit_pending:
            return
        now = time.time()
        object_changes = {}
        
        target_keys = keys if keys is not None else list(self._edit_pending.keys())
        for obj_name in target_keys:
            pending = self._edit_pending.get(obj_name)
            if pending and pending.get("pending_mesh") is not None:
                object_changes[obj_name] = {
                    "mesh": pending["pending_mesh"],
                    "mesh_is_evaluated": pending.get("mesh_is_evaluated", False),
                }
            self._edit_pending.pop(obj_name, None)
            
        if object_changes:
            node = self.state_tree.add_change(now, {}, object_changes)
            self._queue_history_preview(node)
            _logger.info("Flushed %d buffered Edit mode mesh state(s)",
                         len(object_changes))

    def flush_idle_edits(self, timeout=0.2):
        """Flush any pending edits that have been idle for the given timeout."""
        if not self._edit_pending:
            return
        now = time.time()
        idle_keys = []
        for obj_name, pending in self._edit_pending.items():
            t_last = pending.get("t_last_update", now)
            if now - t_last >= timeout:
                idle_keys.append(obj_name)
                
        if idle_keys:
            self._flush_edit_pending(keys=idle_keys)

    def _queue_history_preview(self, node):
        """Request a viewport thumbnail after a state has been committed."""
        if node is None or not self.recording or self.state_tree.is_restoring:
            return
        try:
            from .. import history_ui

            history_ui.queue_state_preview(self, node.id)
        except (ImportError, RuntimeError):
            _logger.debug("History preview capture is unavailable", exc_info=True)


def get_recorder():
    global _recorder
    if _recorder is None:
        _recorder = EventRecorder()
    return _recorder


def _extract_vertex_positions_here(mesh):
    """Return flattened vertex positions [[x,y,z], ...] rounded to 4dp."""
    verts = mesh.vertices
    n = len(verts)
    if n == 0:
        return []
    co = [0.0] * (n * 3)
    verts.foreach_get("co", co)
    return [
        [round(co[i], 3), round(co[i + 1], 3), round(co[i + 2], 3)]
        for i in range(0, len(co), 3)
    ]


def _get_color_layer_names(mesh):
    """Get color layer names, compatible with Blender 4.x and 5.x.

    Blender 5.x removed mesh.vertex_colors, so use color_attributes instead.
    """
    try:
        return [a.name for a in mesh.color_attributes]
    except AttributeError:
        try:
            return [l.name for l in mesh.vertex_colors]
        except AttributeError:
            return []
