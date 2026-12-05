"""
Depsgraph update handler and primary trigger for state-tree changes.

Extracts:
  - Scene context: mode, active, selection, cursor, frame
  - Render/world: engine, resolution, world color
  - Objects: transforms, visibility, parent, data type, material slots
  - Mesh: vertex positions, topology counts, UV/color layers, shape keys
  - Camera: lens type, focal length, sensor, DOF
  - Light: type, color, energy, shadow
  - Modifiers: name, type, viewport/render visibility, key settings

Edit mode mesh tracking is gesture-aware: mesh data is buffered during
continuous vertex drags and only committed to the state tree when the
selection changes (signal of a new gesture) or when exiting Edit mode.
"""
import copy
import time

import bpy
import bmesh
from mathutils import Quaternion, Vector
from ..log import get_logger
from .recorder import get_recorder

_logger = get_logger()
_last_depsgraph_fire_time = 0.0
_last_sculpt_fire_time = 0.0
_sculpt_stroke_seen_active = False
_processing_sculpt_capture = False
_processing_edit_refresh = False
_pending_updates: dict[int, dict[str, bool]] = {}
_pending_scene_update = False


@bpy.app.handlers.persistent
def _depsgraph_callback(scene, depsgraph=None):
    """Queue changed IDs and coalesce expensive snapshots on the main thread."""
    global _last_depsgraph_fire_time, _last_sculpt_fire_time
    global _sculpt_stroke_seen_active, _pending_scene_update
    if _processing_sculpt_capture or _processing_edit_refresh:
        return
    _last_depsgraph_fire_time = time.time()
    try:
        for a in bpy.context.screen.areas:
            if a.type == 'VIEW_3D':
                a.tag_redraw()
    except Exception:
        pass

    recorder = get_recorder()
    if not recorder.recording or recorder.state_tree.is_restoring:
        return

    try:
        _queue_depsgraph_updates(scene, depsgraph)
        if bpy.context.mode == 'SCULPT' and bpy.context.object is not None:
            active = bpy.context.object.original
            _queue_object(active, geometry=True)
            _last_sculpt_fire_time = time.time()
            if _sculpt_stroke_is_modal():
                _sculpt_stroke_seen_active = True
            queue_sculpt_capture(active.name_full)
            if _uses_internal_sculpt_geometry(active):
                _flag_dyntopo(int(active.session_uid))
    except Exception as exc:
        _logger.warning("Depsgraph callback error: %s", exc)


def _queue_object(obj, *, geometry=False, shading=False, transform=False):
    original = getattr(obj, "original", obj)
    uid = int(getattr(original, "session_uid", original.as_pointer()))
    flags = _pending_updates.setdefault(
        uid, {"geometry": False, "shading": False, "transform": False})
    flags["geometry"] = flags["geometry"] or geometry
    flags["shading"] = flags["shading"] or shading
    flags["transform"] = flags["transform"] or transform


def _queue_depsgraph_updates(scene, depsgraph):
    """Turn depsgraph update IDs into stable object-UID work items."""
    global _pending_scene_update
    current_scene = scene or bpy.context.scene
    objects = list(current_scene.objects) if current_scene else []
    if depsgraph is None:
        for obj in objects:
            _queue_object(obj, geometry=True, shading=True, transform=True)
        _pending_scene_update = True
        return

    updates = list(depsgraph.updates)
    for update in updates:
        updated = getattr(update.id, "original", update.id)
        if isinstance(updated, bpy.types.Object):
            _queue_object(
                updated,
                geometry=update.is_updated_geometry,
                shading=update.is_updated_shading,
                transform=update.is_updated_transform,
            )
            continue

        if isinstance(updated, bpy.types.Scene):
            _pending_scene_update = True
            continue

        # Data-block and node-tree updates are mapped back to their users.
        # This scan is far cheaper than the old depsgraph.ids loop because it
        # snapshots only matched objects, never every mesh in the graph.
        is_shading_id = isinstance(updated, (
            bpy.types.Material, bpy.types.Image, bpy.types.NodeTree,
            bpy.types.Texture, bpy.types.World,
        ))
        for obj in objects:
            geometry = getattr(obj, "data", None) == updated
            shading = False
            if is_shading_id:
                shading = _object_uses_shading_id(obj, updated)
            node_geometry = isinstance(updated, bpy.types.NodeTree) and any(
                modifier.type == 'NODES' and modifier.node_group == updated
                for modifier in obj.modifiers
            )
            if geometry or shading or node_geometry:
                _queue_object(
                    obj,
                    geometry=geometry or node_geometry,
                    shading=shading,
                )
        if isinstance(updated, bpy.types.World):
            _pending_scene_update = True

    # Context changes (selection, mode, frame, cursor) can accompany any ID.
    _pending_scene_update = True


def _object_uses_shading_id(obj, updated):
    if isinstance(updated, bpy.types.Material):
        return any(slot.material == updated for slot in obj.material_slots)
    if isinstance(updated, bpy.types.NodeTree):
        return any(
            slot.material and slot.material.node_tree == updated
            for slot in obj.material_slots
        )
    # Image/texture changes are rare and material node nesting can be
    # arbitrary, so mark material-bearing objects without walking every node.
    return bool(obj.material_slots)


def process_pending_updates(depsgraph=None, force=False):
    """Capture the latest state for queued objects (trailing-edge debounce)."""
    global _pending_scene_update
    recorder = get_recorder()
    if not recorder.recording or recorder.state_tree.is_restoring:
        _pending_updates.clear()
        _pending_scene_update = False
        return
    if not force and _edit_mesh_operation_is_modal():
        # A modal Edit operator owns the live BMesh. Reading or synchronizing
        # it here can capture partial topology and can invalidate Blender's
        # operator state. Keep the coalesced work queued until it finishes.
        return
    if not force and _sculpt_stroke_is_modal():
        # Keep every queued update until the modal brush operator finishes.
        # Otherwise the slower UI timer can create partial mid-stroke states.
        return
    now = time.time()
    if (not force and
            now - _last_depsgraph_fire_time < recorder.depsgraph_rate_limit):
        return

    context = bpy.context
    scene = context.scene
    if scene is None:
        return
    depsgraph = depsgraph or context.evaluated_depsgraph_get()
    objects_by_uid = {
        int(obj.session_uid): obj
        for obj in scene.objects
    }

    # Discover additions even when Blender reports only their data block.
    current_keys = set()
    for obj in scene.objects:
        key = recorder.object_key(obj)
        current_keys.add(key)
        if key not in recorder._known_object_keys:
            _queue_object(obj, geometry=True, shading=True, transform=True)
    removed = recorder._known_object_keys - current_keys

    # The periodic timer also calls this function when Blender reported no
    # update. Avoid synthesizing a state from a passive comparison in that
    # case. Forced flushes still inspect scene fields, and object lifecycle
    # changes are still discovered even when Blender only updated a datablock.
    if (
        not force
        and not _pending_updates
        and not _pending_scene_update
        and not removed
    ):
        return

    scene_changes = _extract_scene_changes(recorder, context, scene)
    object_changes = {}
    work = dict(_pending_updates)
    _pending_updates.clear()
    _pending_scene_update = False

    for uid, flags in work.items():
        obj = objects_by_uid.get(uid)
        if obj is None:
            continue
        try:
            attrs = _extract_object_data(
                obj,
                recorder,
                depsgraph,
                include_geometry=flags["geometry"],
            )
            if attrs:
                object_changes[recorder.object_key(obj)] = attrs
        except Exception as exc:
            _logger.warning("Error extracting data for '%s': %s", obj.name, exc)

    node = recorder.state_tree.add_change(
        now, scene_changes, object_changes, removed_objects=removed)
    recorder._queue_history_preview(node)
    recorder._known_object_keys = current_keys
    recorder._last_depsgraph_time = now
    return node


_SKY_TEXTURE_FIELDS = (
    "sky_type",
    "sun_disc",
    "sun_size",
    "sun_intensity",
    "sun_elevation",
    "sun_rotation",
    "altitude",
    "air_density",
    "aerosol_density",
    "ozone_density",
    "sun_direction",
    "turbidity",
    "ground_albedo",
)


def _world_value(value):
    """Return a stable JSON value for a supported World-node property."""
    if isinstance(value, float):
        return round(value, 6)
    if isinstance(value, (bool, int, str)):
        return value
    try:
        return [
            round(float(component), 6)
            for component in value
        ]
    except (TypeError, ValueError):
        return None


def _active_world_background(node_tree):
    """Return the Background directly feeding the active World Output."""
    outputs = [node for node in node_tree.nodes if node.type == "OUTPUT_WORLD"]
    output = next(
        (node for node in outputs if getattr(node, "is_active_output", False)),
        outputs[0] if outputs else None,
    )
    if output is None:
        return None
    surface = output.inputs.get("Surface")
    if surface is None or not surface.is_linked:
        return None
    source = surface.links[0].from_node
    return source if source.type == "BACKGROUND" else None


def _extract_world_data(world, assets=None):
    """Capture the common active World Output -> Background graph."""
    if world is None:
        return None
    result = {
        "color": [round(float(value), 6) for value in world.color],
        "use_nodes": bool(world.use_nodes),
        "background_source": {"type": "COLOR"},
    }
    node_tree = world.node_tree if world.use_nodes else None
    background = (
        _active_world_background(node_tree)
        if node_tree is not None else None
    )
    if background is None:
        if node_tree is not None:
            result["background_source"] = {"type": "UNSUPPORTED"}
        return result
    color_input = background.inputs.get("Color")
    strength_input = background.inputs.get("Strength")
    if color_input is not None and not color_input.is_linked:
        result["background_color"] = [
            round(float(value), 6) for value in color_input.default_value
        ]
    elif color_input is not None and color_input.is_linked:
        source = color_input.links[0].from_node
        vector_input = source.inputs.get("Vector")
        if (
            source.type in {"TEX_ENVIRONMENT", "TEX_SKY"}
            and vector_input is not None
            and vector_input.is_linked
        ):
            result["background_source"] = {
                "type": "UNSUPPORTED",
                "node_type": source.bl_idname,
                "reason": "linked_vector",
            }
        elif source.type == "TEX_ENVIRONMENT":
            image = getattr(source, "image", None)
            encoded = {
                "type": "ENVIRONMENT",
                "projection": getattr(source, "projection", "EQUIRECTANGULAR"),
                "interpolation": getattr(source, "interpolation", "Linear"),
            }
            if image is not None:
                encoded["image"] = image.name_full
                encoded["image_colorspace"] = image.colorspace_settings.name
                asset = (assets or {}).get(image.name_full)
                if isinstance(asset, dict):
                    encoded["image_asset"] = copy.deepcopy(asset)
            result["background_source"] = encoded
        elif source.type == "TEX_SKY":
            encoded = {"type": "SKY"}
            for name in _SKY_TEXTURE_FIELDS:
                if not hasattr(source, name):
                    continue
                value = _world_value(getattr(source, name))
                if value is not None:
                    encoded[name] = value
            result["background_source"] = encoded
        else:
            result["background_source"] = {
                "type": "UNSUPPORTED",
                "node_type": source.bl_idname,
            }
    if strength_input is not None and strength_input.is_linked:
        result["background_source"] = {
            "type": "UNSUPPORTED",
            "node_type": strength_input.links[0].from_node.bl_idname,
            "reason": "linked_strength",
        }
    elif strength_input is not None:
        result["background_strength"] = round(
            float(strength_input.default_value),
            6,
        )
    return result


def _extract_scene_changes(recorder, context, scene):
    active = context.object
    values = {
        "mode": context.mode if active else "OBJECT",
        "active_object": recorder.object_key(active) if active else None,
        "selected_objects": [recorder.object_key(o) for o in context.selected_objects],
        "cursor": [round(v, 5) for v in scene.cursor.location],
        "frame": scene.frame_current,
        "render_engine": scene.render.engine,
        "resolution": (
            scene.render.resolution_x,
            scene.render.resolution_y,
            scene.render.resolution_percentage,
        ),
        "world_color": list(scene.world.color) if scene.world else None,
        "world": _extract_world_data(scene.world, recorder._assets),
    }
    return {
        field: value
        for field, value in values.items()
        if value != _get_last_scene_attr(recorder, field)
    }


def refresh_pending_edit_geometry(keys=None):
    """Replace live BMesh pending data with freshly evaluated viewport output.

    ``Object.update_from_editmode`` synchronizes the edit BMesh without a mode
    toggle.  Evaluating afterward captures Array/Mirror/Geometry Nodes exactly
    as the modeller currently sees them.
    """
    global _processing_edit_refresh
    recorder = get_recorder()
    if (
        not recorder.recording
        or bpy.context.mode != 'EDIT_MESH'
        or _processing_edit_refresh
        or _edit_mesh_operation_is_modal()
    ):
        return
    requested = set(keys) if keys is not None else None
    objects = getattr(bpy.context, "objects_in_mode", ()) or ()
    _processing_edit_refresh = True
    try:
        for obj in objects:
            key = recorder.object_key(obj)
            if requested is not None and key not in requested:
                continue
            pending = recorder._edit_pending.get(key)
            if pending is None:
                continue
            try:
                obj.update_from_editmode()
                depsgraph = bpy.context.evaluated_depsgraph_get()
                depsgraph.update()
                mesh_data, _materials = _extract_evaluated_geometry(obj, depsgraph)
                if mesh_data is not None:
                    pending["pending_mesh"] = mesh_data
                    pending["mesh_is_evaluated"] = True
            except (ReferenceError, RuntimeError, TypeError, ValueError) as exc:
                _logger.debug(
                    "Could not evaluate pending Edit mesh '%s': %s",
                    obj.name,
                    exc,
                )
    finally:
        _processing_edit_refresh = False


def _extract_object_data(
    obj,
    recorder,
    depsgraph,
    *,
    include_geometry=True,
    force=False,
):
    """Extract all tracked data from an object. Returns a dict or None."""
    orig = getattr(obj, "original", obj)
    object_key = recorder.object_key(orig)

    if orig.rotation_mode == 'QUATERNION':
        rotation_quaternion = orig.rotation_quaternion.copy()
    elif orig.rotation_mode == 'AXIS_ANGLE':
        angle, axis_x, axis_y, axis_z = orig.rotation_axis_angle
        rotation_quaternion = Quaternion((axis_x, axis_y, axis_z), angle)
    else:
        rotation_quaternion = orig.rotation_euler.to_quaternion()
    rotation_quaternion.normalize()

    attrs = {
        "name": orig.name_full,
        "object_uid": int(orig.session_uid),
        "location": [round(v, 5) for v in orig.location],
        "rotation": [round(v, 6) for v in orig.rotation_euler],
        "rotation_mode": orig.rotation_mode,
        "rotation_quaternion": [round(v, 7) for v in rotation_quaternion],
        "scale": [round(v, 5) for v in orig.scale],
        "visible_viewport": not orig.hide_viewport,
        "visible_render": not orig.hide_render,
        "visible_select": not orig.hide_select,
        "parent": recorder.object_key(orig.parent) if orig.parent else None,
        "matrix_parent_inverse": [
            [round(float(value), 7) for value in row]
            for row in orig.matrix_parent_inverse
        ],
        "matrix_world": [
            [round(float(value), 7) for value in row]
            for row in orig.matrix_world
        ],
        "data_type": orig.type,
        "data_name": orig.data.name if orig.data else None,
        "collections": sorted(collection.name_full for collection in orig.users_collection),
    }

    # Preserve holes and Object/Data linking: polygon material indices depend
    # on the exact slot positions.
    attrs["material_slots"] = _serialize_material_slots(orig, recorder)

    # Diagnostic/source metadata.  Replay uses evaluated geometry and must not
    # apply these modifiers a second time.
    mods = []
    for m in orig.modifiers:
        md = {
            "name": m.name,
            "type": m.type,
            "show_viewport": m.show_viewport,
            "show_render": m.show_render,
        }
        if m.type == 'SUBSURF':
            md["levels"] = m.levels
            md["render_levels"] = m.render_levels
        elif m.type == 'MIRROR':
            md["mirror_object"] = m.mirror_object.name if m.mirror_object else None
            md["use_axis"] = [m.use_x, m.use_y, m.use_z]
        elif m.type == 'ARRAY':
            md["count"] = m.count
            md["relative_offset"] = [round(v, 4) for v in m.relative_offset_displace]
        elif m.type == 'BEVEL':
            md["width"] = round(m.width, 4)
            md["segments"] = m.segments
        elif m.type == 'SOLIDIFY':
            md["thickness"] = round(m.thickness, 4)
            md["offset"] = round(m.offset, 4)
        elif m.type == 'SCREW':
            md["steps"] = m.steps
            md["render_steps"] = m.render_steps
        elif m.type == 'WELD':
            md["merge_threshold"] = round(m.merge_threshold, 4)
        elif m.type == 'DECIMATE':
            md["ratio"] = round(m.ratio, 4)
        mods.append(md)
    attrs["modifiers"] = mods

    # Mesh data
    geometry_types = {'MESH', 'CURVE', 'SURFACE', 'META', 'FONT', 'CURVES'}
    if include_geometry and orig.type in geometry_types and orig.data:
        ctx_mode = bpy.context.mode if bpy.context else 'OBJECT'
        objects_in_mode = getattr(bpy.context, "objects_in_mode", ()) or ()
        active = getattr(bpy.context, "object", None)
        is_sculpted = (
            ctx_mode == 'SCULPT'
            and orig.type == 'MESH'
            and getattr(active, "original", active) == orig
        )
        uses_dynamic_topology = bool(
            is_sculpted
            and getattr(orig, "use_dynamic_topology_sculpting", False)
        )
        uses_multires = bool(
            is_sculpted
            and any(
                modifier.type == 'MULTIRES' and modifier.show_viewport
                for modifier in orig.modifiers
            )
        )
        is_edited = (
            ctx_mode == 'EDIT_MESH'
            and orig.type == 'MESH'
            and any(getattr(candidate, "original", candidate) == orig
                    for candidate in objects_in_mode)
        )

        if is_sculpted and not uses_dynamic_topology and not uses_multires:
            # The evaluated object remains frozen at the mesh that entered
            # Sculpt mode. Blender writes completed regular sculpt strokes to
            # the original Mesh, so that datablock is the live source here.
            # Treat it as authored geometry and let replay apply any recorded
            # modifiers instead of baking their stale evaluated result.
            mesh_data = _extract_sculpt_mesh_fresh(orig)
            if mesh_data is not None:
                attrs["mesh"] = mesh_data
                attrs["mesh_is_evaluated"] = False
        elif is_edited:
            # Live BMesh is authoritative during Edit mode.  Refresh the
            # pending snapshot on every accepted depsgraph update. The old
            # implementation kept only the pre-drag geometry.
            try:
                bm = bmesh.from_edit_mesh(orig.data)
                bm.verts.ensure_lookup_table()
                current_sel = frozenset(v.index for v in bm.verts if v.select)
            except Exception:
                current_sel = None
            mesh_data = _extract_mesh_data_bmesh(orig)
            if force:
                attrs["mesh"] = mesh_data
                attrs["mesh_is_evaluated"] = False
                return attrs

            pending = recorder._edit_pending.get(object_key)
            last_sel = pending["last_sel"] if pending else None
            if pending and last_sel is not None and current_sel != last_sel:
                attrs["mesh"] = pending["pending_mesh"]
                attrs["mesh_is_evaluated"] = pending.get("mesh_is_evaluated", False)
            recorder._edit_pending[object_key] = {
                "last_sel": current_sel,
                "pending_mesh": mesh_data,
                "mesh_is_evaluated": False,
                "t_last_update": time.time(),
            }
        else:
            recorder._edit_pending.pop(object_key, None)
            # Dynamic Topology and Multires use internal sculpt data rather
            # than the regular Mesh coordinates. Preserve their evaluated
            # fallback instead of treating ``obj.data`` as a completed
            # regular stroke.
            mesh_data, evaluated_materials = _extract_evaluated_geometry(
                orig, depsgraph)
            if mesh_data is not None:
                attrs["mesh"] = mesh_data
                attrs["mesh_is_evaluated"] = True
                if evaluated_materials:
                    attrs["material_slots"] = _serialize_material_sequence(
                        evaluated_materials, recorder)

    # Light data
    if orig.type == 'LIGHT' and orig.data:
        li = orig.data
        ld = {
            "light_type": li.type,
            "color": [round(c, 4) for c in li.color],
            "energy": round(li.energy, 2),
            "use_shadow": li.use_shadow,
        }
        for name in (
            "use_temperature", "temperature", "specular_factor",
            "diffuse_factor", "transmission_factor", "volume_factor",
            "use_custom_distance", "cutoff_distance", "exposure", "normalize",
            "shadow_soft_size", "use_soft_falloff", "angle", "spot_size",
            "spot_blend", "use_square", "show_cone", "shape", "size",
            "size_y", "spread", "shadow_buffer_clip_start",
            "shadow_filter_radius", "shadow_maximum_resolution",
            "use_shadow_jitter", "shadow_jitter_overblur",
            "use_absolute_resolution", "shadow_cascade_max_distance",
            "shadow_cascade_count", "shadow_cascade_exponent",
            "shadow_cascade_fade",
        ):
            if not hasattr(li, name):
                continue
            value = getattr(li, name)
            ld[name] = round(value, 6) if isinstance(value, float) else value
        attrs["light"] = ld

    elif orig.type == 'LIGHT_PROBE' and orig.data:
        probe = orig.data
        pd = {"probe_type": probe.type}
        for name in (
            "clip_start", "clip_end", "show_clip", "show_influence",
            "influence_distance", "visibility_buffer_bias",
            "visibility_bleed_bias", "visibility_blur", "invert_visibility_collection",
            "show_data", "use_data_display", "data_display_size", "influence_type",
            "falloff", "use_custom_parallax", "show_parallax", "parallax_type",
            "parallax_distance", "bake_samples", "capture_distance",
            "capture_emission", "capture_indirect", "capture_world",
            "clamp_direct", "clamp_indirect", "dilation_radius",
            "dilation_threshold", "escape_bias", "facing_bias", "intensity",
            "normal_bias", "resolution_x", "resolution_y", "resolution_z",
            "surface_bias", "surfel_density", "validity_threshold", "view_bias",
        ):
            if not hasattr(probe, name):
                continue
            value = getattr(probe, name)
            pd[name] = round(value, 6) if isinstance(value, float) else value
        attrs["light_probe"] = pd

    return attrs


def _serialize_material_slots(obj, recorder):
    result = []
    for slot in obj.material_slots:
        material = slot.material
        if material is None:
            result.append(None)
        else:
            result.append({
                "name": material.name_full,
                "snapshot": recorder.register_material(material),
                "link": slot.link,
            })
    return result


def _serialize_material_sequence(materials, recorder):
    result = []
    for material in materials:
        if material is None:
            result.append(None)
        else:
            result.append({
                "name": material.name_full,
                "snapshot": recorder.register_material(material),
                "link": "DATA",
            })
    return result


def _extract_evaluated_geometry(obj, depsgraph):
    """Bake viewport-evaluated geometry, including direct GN instances."""
    evaluated = obj.evaluated_get(depsgraph)
    parts = []
    mesh = None
    try:
        mesh = evaluated.to_mesh(
            preserve_all_data_layers=True,
            depsgraph=depsgraph,
        )
        if mesh is not None:
            parts.append((
                _extract_mesh_data_from_orig(mesh),
                [getattr(material, "original", material) if material else None
                 for material in mesh.materials],
                None,
            ))
    except (RuntimeError, TypeError, ValueError) as exc:
        _logger.debug("Evaluated mesh capture failed for '%s': %s", obj.name, exc)
    finally:
        if mesh is not None:
            evaluated.to_mesh_clear()

    # Geometry Nodes can output unrealized instances, for which to_mesh() is
    # empty.  Follow Blender's glTF exporter pattern and consume instance
    # iterator values immediately.
    inverse_world = obj.matrix_world.inverted_safe()
    try:
        for instance in depsgraph.object_instances:
            parent = getattr(instance, "parent", None)
            parent_original = getattr(parent, "original", parent)
            if not instance.is_instance or parent_original != obj:
                continue
            instance_obj = instance.object
            if instance_obj is None or instance_obj.type not in {
                    'MESH', 'CURVE', 'SURFACE', 'META', 'FONT'}:
                continue
            instance_mesh = None
            temporary_mesh = False
            try:
                if instance_obj.type == 'MESH':
                    # For unrealized Geometry Nodes instances Blender 5.1
                    # exposes geometry on the iterator's evaluated data. The
                    # object's to_mesh() call returns the empty host output.
                    instance_mesh = instance_obj.data
                else:
                    instance_mesh = instance_obj.to_mesh(
                        preserve_all_data_layers=True,
                        depsgraph=depsgraph,
                    )
                    temporary_mesh = True
                if instance_mesh is None:
                    continue
                transform = inverse_world @ instance.matrix_world.copy()
                parts.append((
                    _extract_mesh_data_from_orig(instance_mesh),
                    [getattr(material, "original", material) if material else None
                     for material in instance_mesh.materials],
                    transform,
                ))
            except (RuntimeError, TypeError, ValueError) as exc:
                _logger.debug("Instance mesh capture failed: %s", exc)
            finally:
                if instance_mesh is not None and temporary_mesh:
                    instance_obj.to_mesh_clear()
    except (ReferenceError, RuntimeError) as exc:
        _logger.debug("Instance iteration failed for '%s': %s", obj.name, exc)

    if not parts:
        return None, []
    if len(parts) == 1 and parts[0][2] is None:
        return parts[0][0], parts[0][1]
    return _merge_mesh_parts(parts)


def _merge_mesh_parts(parts):
    merged = {
        "vertices": [],
        "edges": [],
        "faces": [],
        "face_material_indices": [],
        "face_smooth": [],
        "uv_data": {},
        "color_data": {},
        "attributes": [],
    }
    materials = []
    material_indices = {}
    empty_material_index = None
    generic_attributes = {}
    total_loops = 0

    def domain_count(domain, counts):
        return counts.get(domain, 0)

    def zero_value(values, property_name=None, data_type=None):
        if values and isinstance(values[0], (list, tuple)):
            return [0.0] * len(values[0])
        if property_name == "vector":
            return [0.0, 0.0, 0.0]
        if property_name == "color" or data_type in {'FLOAT_COLOR', 'BYTE_COLOR'}:
            return [0.0, 0.0, 0.0, 0.0]
        if data_type == 'BOOLEAN':
            return False
        if data_type in {'INT', 'INT8', 'INT32'}:
            return 0
        return 0.0

    def fitted_values(values, count, default):
        result = list(values[:count])
        while len(result) < count:
            result.append(list(default) if isinstance(default, list) else default)
        return result

    def compatible_name(target, requested, domain, data_type, property_name=None):
        """Return a deterministic unique name for a layer metadata signature."""
        current = target.get(requested)
        if current is None or (
            current.get("domain") == domain
            and current.get("data_type") == data_type
            and (property_name is None or current.get("property") == property_name)
        ):
            return requested
        stem = f"{requested}__{str(domain).lower()}_{str(data_type).lower()}"
        candidate = stem
        suffix = 2
        while candidate in target and not (
            target[candidate].get("domain") == domain
            and target[candidate].get("data_type") == data_type
            and (property_name is None
                 or target[candidate].get("property") == property_name)
        ):
            candidate = f"{stem}_{suffix}"
            suffix += 1
        return candidate

    def get_empty_material_index():
        nonlocal empty_material_index
        if empty_material_index is None:
            empty_material_index = len(materials)
            materials.append(None)
        return empty_material_index

    for snapshot, part_materials, matrix in parts:
        vertex_offset = len(merged["vertices"])
        edge_offset = len(merged["edges"])
        face_offset = len(merged["faces"])
        prior_counts = {
            'POINT': vertex_offset,
            'EDGE': edge_offset,
            'FACE': face_offset,
            'CORNER': total_loops,
        }
        part_vertices = snapshot.get("vertices", [])
        if matrix is None:
            merged["vertices"].extend(part_vertices)
        else:
            for coordinate in part_vertices:
                value = matrix @ Vector(coordinate)
                merged["vertices"].append([round(v, 5) for v in value])
        merged["edges"].extend([
            [edge[0] + vertex_offset, edge[1] + vertex_offset]
            for edge in snapshot.get("edges", [])
        ])
        faces = [
            [index + vertex_offset for index in face]
            for face in snapshot.get("faces", [])
        ]
        merged["faces"].extend(faces)

        local_to_global = {}
        for index, material in enumerate(part_materials):
            if material is None:
                local_to_global[index] = get_empty_material_index()
                continue
            pointer = material.as_pointer()
            if pointer not in material_indices:
                material_indices[pointer] = len(materials)
                materials.append(material)
            local_to_global[index] = material_indices[pointer]
        local_face_materials = snapshot.get(
            "face_material_indices", [0] * len(faces))
        for index in fitted_values(local_face_materials, len(faces), 0):
            global_index = local_to_global.get(index)
            if global_index is None:
                global_index = get_empty_material_index()
            merged["face_material_indices"].append(global_index)
        merged["face_smooth"].extend(
            fitted_values(snapshot.get("face_smooth", []), len(faces), False))

        loop_count = sum(len(face) for face in faces)
        part_counts = {
            'POINT': len(part_vertices),
            'EDGE': len(snapshot.get("edges", [])),
            'FACE': len(faces),
            'CORNER': loop_count,
        }
        part_uv = snapshot.get("uv_data", {})
        all_uv_names = set(merged["uv_data"]) | set(part_uv)
        for name in sorted(all_uv_names):
            target = merged["uv_data"].setdefault(
                name, [[0.0, 0.0] for _ in range(total_loops)])
            target.extend(fitted_values(
                part_uv.get(name, []), loop_count, [0.0, 0.0]))

        part_colors = {}
        for requested, info in snapshot.get("color_data", {}).items():
            if not isinstance(info, dict):
                continue
            domain = info.get("domain", "CORNER")
            data_type = info.get("data_type", "FLOAT_COLOR")
            name = compatible_name(
                merged["color_data"], requested, domain, data_type)
            part_colors[name] = info
            if name not in merged["color_data"]:
                default = zero_value(info.get("values", []), data_type=data_type)
                merged["color_data"][name] = {
                    "domain": domain,
                    "data_type": data_type,
                    "values": fitted_values(
                        [], domain_count(domain, prior_counts), default),
                }
        for name, target in merged["color_data"].items():
            info = part_colors.get(name)
            count = domain_count(target["domain"], part_counts)
            values = info.get("values", []) if info else []
            default = zero_value(
                values, data_type=target.get("data_type"))
            target["values"].extend(fitted_values(values, count, default))

        part_attributes = {}
        for info in snapshot.get("attributes", []):
            if not isinstance(info, dict) or not info.get("name"):
                continue
            domain = info.get("domain", "POINT")
            data_type = info.get("data_type", "FLOAT")
            property_name = info.get("property", "value")
            name = compatible_name(
                generic_attributes,
                info["name"],
                domain,
                data_type,
                property_name,
            )
            part_attributes[name] = info
            if name not in generic_attributes:
                default = zero_value(
                    info.get("values", []), property_name, data_type)
                generic_attributes[name] = {
                    "name": name,
                    "domain": domain,
                    "data_type": data_type,
                    "property": property_name,
                    "values": fitted_values(
                        [], domain_count(domain, prior_counts), default),
                }
        for name, target in generic_attributes.items():
            info = part_attributes.get(name)
            count = domain_count(target["domain"], part_counts)
            values = info.get("values", []) if info else []
            default = zero_value(
                values, target.get("property"), target.get("data_type"))
            target["values"].extend(fitted_values(values, count, default))
        total_loops += loop_count

    merged["verts_count"] = len(merged["vertices"])
    merged["edges_count"] = len(merged["edges"])
    merged["faces_count"] = len(merged["faces"])
    merged["uv_layers"] = list(merged["uv_data"])
    merged["color_layers"] = list(merged["color_data"])
    merged["attributes"] = list(generic_attributes.values())
    merged["topology_hash"] = _topology_hash(merged)
    return merged, materials


def _topology_hash(mesh_data):
    import hashlib
    import json

    payload = json.dumps(
        [mesh_data.get("edges", []), mesh_data.get("faces", [])],
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:20]


def _extract_mesh_data_bmesh(obj):
    """Extract mesh data from live BMesh during Edit mode."""
    try:
        bm = bmesh.from_edit_mesh(obj.data)
        bm.verts.ensure_lookup_table()
        bm.edges.ensure_lookup_table()
        bm.faces.ensure_lookup_table()
    except Exception:
        return None

    vertices = [[round(v.co.x, 6), round(v.co.y, 6), round(v.co.z, 6)]
                for v in bm.verts]
    uv_layers = list(bm.loops.layers.uv)
    color_layers = list(bm.loops.layers.color)
    uv_names = [layer.name for layer in uv_layers]
    color_names = [layer.name for layer in color_layers]

    edges = [[e.verts[0].index, e.verts[1].index] for e in bm.edges]
    faces = [[v.index for v in f.verts] for f in bm.faces]

    result = {
        "verts_count": len(bm.verts),
        "edges_count": len(bm.edges),
        "faces_count": len(bm.faces),
        "uv_layers": uv_names,
        "color_layers": color_names,
        "vertices": vertices,
        "edges": edges,
        "faces": faces,
        "face_material_indices": [face.material_index for face in bm.faces],
        "face_smooth": [face.smooth for face in bm.faces],
        "uv_data": {
            layer.name: [
                [round(value, 6) for value in loop[layer].uv]
                for face in bm.faces for loop in face.loops
            ]
            for layer in uv_layers
        },
        "color_data": {
            layer.name: {
                "domain": "CORNER",
                "data_type": "FLOAT_COLOR",
                "values": [
                    [round(value, 6) for value in loop[layer]]
                    for face in bm.faces for loop in face.loops
                ],
            }
            for layer in color_layers
        },
    }
    result["topology_hash"] = _topology_hash(result)
    return result


def _extract_vertex_positions(mesh):
    """Return vertex positions without discarding sub-millimetre edits."""
    verts = mesh.vertices
    n = len(verts)
    if n == 0:
        return []
    co = [0.0] * (n * 3)
    verts.foreach_get("co", co)
    return [
        [round(co[i], 6), round(co[i + 1], 6), round(co[i + 2], 6)]
        for i in range(0, len(co), 3)
    ]


def _add_edge_face_data(mesh_data, mesh):
    """Populate mesh_data dict with edges and faces arrays."""
    mesh_data["edges"] = [list(e.vertices) for e in mesh.edges]
    mesh_data["faces"] = [list(p.vertices) for p in mesh.polygons]
    mesh_data["face_material_indices"] = [p.material_index for p in mesh.polygons]
    mesh_data["face_smooth"] = [p.use_smooth for p in mesh.polygons]



# Sculpt mode: direct mesh commit + fallback poll timer
def _extract_mesh_data_from_orig(mesh):
    """Extract vertex/edge/face data directly from a Mesh data block.

    Works with both original and evaluated mesh data blocks.
    Compatible with Blender 4.x (vertex_colors) and 5.x (color_attributes).
    """
    if mesh is None:
        return None

    # Color layers: Blender 5.x removed mesh.vertex_colors,
    # use color_attributes (4.0+) with vertex_colors as fallback.
    try:
        color_layers = [a.name for a in mesh.color_attributes]
    except AttributeError:
        try:
            color_layers = [l.name for l in mesh.vertex_colors]
        except AttributeError:
            color_layers = []

    uv_data = {
        layer.name: [
            [round(value, 6) for value in loop.uv]
            for loop in layer.data
        ]
        for layer in mesh.uv_layers
    }
    color_data = {}
    for attribute in getattr(mesh, "color_attributes", []):
        values = []
        try:
            values = [
                [round(value, 6) for value in item.color]
                for item in attribute.data
            ]
        except (AttributeError, TypeError):
            continue
        color_data[attribute.name] = {
            "domain": attribute.domain,
            "data_type": attribute.data_type,
            "values": values,
        }

    mesh_data = {
        "verts_count": len(mesh.vertices),
        "edges_count": len(mesh.edges),
        "faces_count": len(mesh.polygons),
        "uv_layers": list(uv_data),
        "color_layers": color_layers,
        "uv_data": uv_data,
        "color_data": color_data,
        "attributes": _extract_generic_attributes(mesh, set(uv_data) | set(color_data)),
    }
    if mesh.shape_keys and mesh.shape_keys.key_blocks:
        mesh_data["shape_keys"] = [
            {"name": kb.name, "value": round(kb.value, 4)}
            for kb in mesh.shape_keys.key_blocks
        ]
    mesh_data["vertices"] = _extract_vertex_positions(mesh)
    _add_edge_face_data(mesh_data, mesh)
    mesh_data["topology_hash"] = _topology_hash(mesh_data)
    return mesh_data


def _extract_generic_attributes(mesh, excluded_names):
    """Capture named mesh attributes needed by shaders and Geometry Nodes."""
    excluded = set(excluded_names) | {
        "position", ".edge_verts", ".corner_vert", ".corner_edge",
    }
    result = []
    for attribute in getattr(mesh, "attributes", []):
        if attribute.name in excluded or attribute.is_internal:
            continue
        values = []
        property_name = None
        for candidate in ("value", "vector", "color"):
            if len(attribute.data) == 0 or hasattr(attribute.data[0], candidate):
                property_name = candidate
                break
        if property_name is None:
            continue
        try:
            for item in attribute.data:
                value = getattr(item, property_name)
                if hasattr(value, "__iter__"):
                    values.append([round(float(v), 6) for v in value])
                elif isinstance(value, float):
                    values.append(round(value, 6))
                else:
                    values.append(value)
        except (AttributeError, TypeError, ValueError):
            continue
        result.append({
            "name": attribute.name,
            "domain": attribute.domain,
            "data_type": attribute.data_type,
            "property": property_name,
            "values": values,
        })
    return result


def _extract_sculpt_mesh_fresh(obj):
    """Read the Mesh that Blender updates after each completed sculpt stroke.

    ``Object.evaluated_get(...).to_mesh()`` is deliberately not used here.
    While Sculpt mode is active, that evaluated copy can stay frozen at the
    mode-entry geometry until the user changes mode. The original Mesh is the
    authoritative Python-visible source for completed regular sculpt strokes.
    """
    original = getattr(obj, "original", obj)
    try:
        return _extract_mesh_data_from_orig(original.data)
    except (AttributeError, ReferenceError, RuntimeError, TypeError) as exc:
        _logger.warning("Sculpt mesh extraction failed for '%s': %s", obj.name, exc)
        return None






# Scene field resolution
def _get_last_scene_attr(recorder, field):
    """Walk parent chain and _ref chain to find the field's value."""
    node_id = recorder.state_tree.current_id
    while node_id is not None:
        node = recorder.state_tree._find_node(node_id)
        if node is None:
            break
        if field in node.scene:
            return node.scene[field]
        ref_key = f"{field}_ref"
        if ref_key in node.scene:
            return _resolve_scene_field(recorder.state_tree, node.scene[ref_key], field)
        node_id = node.parent_id  # walk up to parent
    return None


def _resolve_scene_field(st, node_id, field):
    node = st._find_node(node_id)
    if node is None:
        return None
    if field in node.scene:
        return node.scene[field]
    ref_key = f"{field}_ref"
    if ref_key in node.scene:
        return _resolve_scene_field(st, node.scene[ref_key], field)
    return None


# A depsgraph callback can only see the graph that is still being evaluated.
# This trailing-edge timer captures sculpt geometry after the current stroke
# has stopped updating the graph. It rearms for the next stroke independently
# of the slower panel redraw timer.
_sculpt_capture_queue: list = []


def _modal_operator_identifiers():
    """Return identifiers for modal operators running in any Blender window."""
    identifiers = []
    try:
        manager = getattr(bpy.context, "window_manager", None)
        windows = tuple(getattr(manager, "windows", ())) if manager else ()
    except (AttributeError, ReferenceError, RuntimeError, TypeError):
        return ()

    for window in windows:
        try:
            operators = tuple(getattr(window, "modal_operators", ()))
        except (AttributeError, ReferenceError, RuntimeError, TypeError):
            continue
        for operator in operators:
            try:
                identifier = getattr(
                    getattr(operator, "bl_rna", None), "identifier", ""
                )
            except (AttributeError, ReferenceError, RuntimeError, TypeError):
                continue
            if identifier:
                identifiers.append(identifier)
    return tuple(identifiers)


def _edit_mesh_operation_is_modal():
    """Avoid reading Blender's live Edit BMesh while a modal tool owns it."""
    try:
        if getattr(bpy.context, "mode", None) != 'EDIT_MESH':
            return False
    except (AttributeError, ReferenceError, RuntimeError, TypeError):
        return False
    return bool(_modal_operator_identifiers())


def _sculpt_stroke_is_modal():
    """Return whether a window is currently handling a sculpt brush stroke."""
    return "SCULPT_OT_brush_stroke" in _modal_operator_identifiers()


def _uses_internal_sculpt_geometry(obj):
    """Return whether Sculpt mode geometry is not authored in ``obj.data``."""
    original = getattr(obj, "original", obj)
    if getattr(original, "use_dynamic_topology_sculpting", False):
        return True
    return any(
        modifier.type == 'MULTIRES' and modifier.show_viewport
        for modifier in original.modifiers
    )


def queue_sculpt_capture(obj_name):
    global _sculpt_capture_queue
    if obj_name in _sculpt_capture_queue:
        return
    _sculpt_capture_queue.append(obj_name)
    try:
        registered = bpy.app.timers.is_registered(process_sculpt_capture)
    except (ReferenceError, RuntimeError, ValueError):
        registered = False
    if not registered:
        bpy.app.timers.register(process_sculpt_capture, first_interval=0.0)


def process_sculpt_capture():
    global _sculpt_capture_queue, _sculpt_stroke_seen_active
    global _processing_sculpt_capture
    if not _sculpt_capture_queue:
        return None
    rec = get_recorder()
    if not rec.recording:
        _sculpt_capture_queue.clear()
        _sculpt_stroke_seen_active = False
        return None

    if _sculpt_stroke_is_modal():
        _sculpt_stroke_seen_active = True
        return 0.03

    completed_modal_stroke = _sculpt_stroke_seen_active
    _sculpt_stroke_seen_active = False
    if not completed_modal_stroke:
        # Scripted strokes and some short click-dabs can finish before a timer
        # gets to observe the modal operator. Their trailing graph updates are
        # still grouped using the ordinary debounce interval.
        idle_for = time.time() - _last_sculpt_fire_time
        settle_time = max(0.02, float(rec.depsgraph_rate_limit))
        if idle_for < settle_time:
            return max(0.02, min(0.2, settle_time - idle_for))

    targets = list(_sculpt_capture_queue)
    _sculpt_capture_queue.clear()
    _processing_sculpt_capture = True
    try:
        for obj_name in targets:
            try:
                sobj = bpy.data.objects.get(obj_name)
                if not sobj or not rec.recording:
                    continue
                _queue_object(sobj, geometry=True)
            except Exception as exc:
                _logger.warning('Deferred sculpt error: %s', exc)
        process_pending_updates(force=True)
    finally:
        _processing_sculpt_capture = False
    return None

# Dyntopo has not committed BMesh data when its depsgraph callback runs. The
# redraw timer consumes this flag after evaluation finishes.

_dyntopo_pending: set = set()


def _flag_dyntopo(object_uid):
    _dyntopo_pending.add(int(object_uid))


def process_dyntopo_pending():
    """Called from _ui_redraw_timer. Captures flagged sculpt objects.

    Sculpt updates are deferred out of the depsgraph callback. Regular sculpt
    reads the original Mesh after the stroke. Dynamic Topology and Multires
    retain the evaluated fallback because their internal sculpt data is not
    exposed as regular Mesh coordinates during the session.
    """
    global _dyntopo_pending
    if not _dyntopo_pending:
        return
    if _sculpt_stroke_is_modal():
        return
    targets = list(_dyntopo_pending)
    _dyntopo_pending.clear()
    rec = get_recorder()
    if not rec.recording:
        return
    objects_by_uid = {
        int(obj.session_uid): obj
        for obj in bpy.context.scene.objects
    } if bpy.context.scene else {}
    for object_uid in targets:
        try:
            sobj = objects_by_uid.get(object_uid)
            if not sobj or sobj.type != 'MESH':
                continue
            _queue_object(sobj, geometry=True)
        except Exception as exc:
            _logger.warning('Dyntopo capture error: %s', exc)
    process_pending_updates(force=True)
