"""Persistent user defaults for Render Timelapse.

The active render setup remains on :class:`bpy.types.Scene`, where it can be
saved with a project.  This module stores a second, deliberately limited copy
in Blender's add-on preferences so users can reuse their preferred setup in
other projects and after restarting Blender.
"""

import os
import sys
import time

import bpy


DEFAULT_PATH_FIDELITY = 0.75
DEFAULT_VIEWPORT_ANIM_LENGTH = 24
DEFAULT_STATE_ANIM_LENGTH = 8
DEFAULT_VIEWPORT_EASING = 50.0
DEFAULT_ICOSPHERE_SUBDIVISIONS = 1
DEFAULT_VERTEX_COLOR = (1.0, 0.5, 0.0, 1.0)
DEFAULT_EDGE_COLOR = (0.3, 0.6, 1.0, 1.0)
DEFAULT_FACE_COLOR = (0.8, 0.8, 0.8, 1.0)
DEFAULT_WORLD_COLOR = (0.05, 0.05, 0.05, 1.0)


def icosphere_geometry_counts(subdivisions):
    """Return the Icosphere vertex, edge, and face counts for one marker."""
    try:
        level = int(subdivisions)
    except (TypeError, ValueError):
        level = DEFAULT_ICOSPHERE_SUBDIVISIONS
    level = max(1, min(5, level))
    multiplier = 4 ** (level - 1)
    return (10 * multiplier + 2, 30 * multiplier, 20 * multiplier)


def _xdg_videos_directory(home):
    config_home = os.environ.get(
        "XDG_CONFIG_HOME",
        os.path.join(home, ".config"),
    )
    config_path = os.path.join(config_home, "user-dirs.dirs")
    try:
        with open(config_path, encoding="utf-8") as handle:
            lines = tuple(handle)
    except (OSError, UnicodeError):
        return os.path.join(home, "Videos")

    for line in lines:
        key, separator, raw_value = line.partition("=")
        if not separator or key.strip() != "XDG_VIDEOS_DIR":
            continue
        value = raw_value.strip().strip('"').strip("'")
        value = value.replace("${HOME}", home).replace("$HOME", home)
        value = os.path.expanduser(value)
        if not os.path.isabs(value):
            value = os.path.join(home, value)
        return os.path.normpath(value)
    return os.path.join(home, "Videos")


def default_output_directory():
    """Return the platform's video folder for Render Timelapse output."""
    home = os.path.expanduser("~")
    if sys.platform == "darwin":
        videos = os.path.join(home, "Movies")
    elif os.name == "nt":
        videos = os.path.join(home, "Videos")
    else:
        videos = _xdg_videos_directory(home)
    return os.path.join(videos, "render_timelapse")


def timestamped_output_path(directory=None, timestamp=None):
    """Return a timestamped MP4 path without creating its directory."""
    stamp = timestamp or time.strftime("%Y%m%d_%H%M%S")
    target_directory = directory or default_output_directory()
    return os.path.join(target_directory, f"rendering_{stamp}.mp4")


# Scene property -> AddonPreferences property.  File selections, render
# progress, and other runtime state are intentionally absent.
RECORDING_DEFAULT_MAP = {
    "rtl_data_dir": "recording_directory",
    "rtl_save_interval": "save_interval",
    "rtl_max_file_mb": "warning_size_mb",
}

CAMERA_DEFAULT_MAP = {
    "rtl_camera_mode": "camera_mode",
    "rtl_camera_approximation": "camera_approximation",
    "rtl_viewport_anim_length": "viewport_anim_length",
    "rtl_viewport_easing": "viewport_easing",
    "rtl_state_anim_length": "state_anim_length",
    "rtl_adaptive_timing": "adaptive_timing",
}

PRIMITIVE_DEFAULT_MAP = {
    "rtl_show_vertices": "show_vertices",
    "rtl_show_edges": "show_edges",
    "rtl_show_faces": "show_faces",
    "rtl_dynamic_primitives": "dynamic_primitives",
    "rtl_vertex_primitive": "vertex_primitive",
    "rtl_icosphere_subdivisions": "icosphere_subdivisions",
    "rtl_face_color": "face_color",
    "rtl_face_emission": "face_emission",
    "rtl_primitive_scale": "vertex_size",
    "rtl_edge_thickness": "edge_thickness",
    "rtl_vertex_color": "vertex_color",
    "rtl_vertex_emission": "vertex_emission",
    "rtl_edge_color": "edge_color",
    "rtl_edge_emission": "edge_emission",
}

WORLD_DEFAULT_MAP = {
    "rtl_world_mode": "world_mode",
    "rtl_world_color": "world_color",
    "rtl_world_strength": "world_strength",
    "rtl_world_environment_path": "world_environment_path",
}

RENDER_DEFAULT_MAP = {
    "rtl_render_engine": "default_render_engine",
    "rtl_render_res_x": "default_resolution_x",
    "rtl_render_res_y": "default_resolution_y",
    "rtl_render_fps": "default_fps",
}

SCENE_DEFAULT_MAP = {
    **RECORDING_DEFAULT_MAP,
    **CAMERA_DEFAULT_MAP,
    **PRIMITIVE_DEFAULT_MAP,
    **WORLD_DEFAULT_MAP,
    **RENDER_DEFAULT_MAP,
}
SCENE_DEFAULT_PROPERTIES = tuple(SCENE_DEFAULT_MAP)

OUTPUT_PATH_SCENE_PROPERTY = "rtl_output_path"
OUTPUT_DIRECTORY_PREFERENCE = "default_output_directory"

_VECTOR_SCENE_PROPERTIES = {
    "rtl_face_color",
    "rtl_vertex_color",
    "rtl_edge_color",
    "rtl_world_color",
}


class RENDER_TIMELAPSE_Preferences(bpy.types.AddonPreferences):
    """Defaults shared by Render Timelapse across Blender projects."""

    # Extension namespaces include their repository, so this must never be a
    # literal package name.
    bl_idname = __package__

    recording_directory: bpy.props.StringProperty(
        name="Recording Directory",
        description="Default directory in which recordings are saved",
        default=bpy.app.tempdir,
        subtype="DIR_PATH",
    )
    save_interval: bpy.props.FloatProperty(
        name="Save Interval (s)",
        description="Default interval between periodic recording flushes",
        default=5.0,
        min=1.0,
        max=60.0,
        step=1.0,
    )
    warning_size_mb: bpy.props.IntProperty(
        name="Warning Size (MB)",
        description=(
            "Default warning threshold. Warn when the compressed recovery "
            "checkpoint and all stored recording sidecars together reach the "
            "selected value. Recording continues"
        ),
        default=50,
        min=1,
        max=1000,
    )
    camera_mode: bpy.props.EnumProperty(
        name="Camera Mode",
        description="Default mapping from recorded viewport motion to video frames",
        items=[
            ("DIRECT", "Direct", "Map recorded entries directly to frames"),
            ("SMOOTH", "Smooth", "Build a smooth path between recorded entries"),
        ],
        default="SMOOTH",
    )
    # Kept so preferences saved by earlier versions still load cleanly.
    camera_smoothness: bpy.props.FloatProperty(
        name="Corner Smoothing",
        description=(
            "Round direction changes between recorded viewpoints by default. "
            "0 keeps straight segments, 1 uses a smooth spline"
        ),
        default=1.0,
        min=0.0,
        max=1.0,
        subtype="FACTOR",
    )
    camera_approximation: bpy.props.FloatProperty(
        name="Recorded Path Fidelity",
        description=(
            "Default influence of intermediate recorded viewpoints. "
            "0 takes a direct shortcut, 1 follows the full path"
        ),
        default=DEFAULT_PATH_FIDELITY,
        min=0.0,
        max=1.0,
        subtype="FACTOR",
    )
    viewport_anim_length: bpy.props.IntProperty(
        name="Viewport Animation Length",
        description="Default frames allocated to camera motion between viewport entries",
        default=DEFAULT_VIEWPORT_ANIM_LENGTH,
        min=1,
    )
    viewport_easing: bpy.props.FloatProperty(
        name="Viewport Easing",
        description=(
            "Default share of each camera move spent easing. The time is "
            "divided evenly between easing in and easing out"
        ),
        default=DEFAULT_VIEWPORT_EASING,
        min=0.0,
        max=100.0,
        subtype="PERCENTAGE",
    )
    state_anim_length: bpy.props.IntProperty(
        name="State Animation Length",
        description="Default frames allocated to object and geometry transitions",
        default=DEFAULT_STATE_ANIM_LENGTH,
        min=1,
    )
    adaptive_timing: bpy.props.BoolProperty(
        name="Adaptive Timing",
        description="Give denser or larger recorded camera edits more video frames by default",
        default=True,
    )

    show_vertices: bpy.props.BoolProperty(
        name="Show Vertices",
        description="Visualize mesh vertices by default",
        default=True,
    )
    show_edges: bpy.props.BoolProperty(
        name="Show Edges",
        description="Visualize mesh edges by default",
        default=True,
    )
    show_faces: bpy.props.BoolProperty(
        name="Show Faces",
        description="Render mesh faces by default",
        default=True,
    )
    dynamic_primitives: bpy.props.BoolProperty(
        name="Dynamic Primitives",
        description="Hide vertex and edge primitives where they are inside rendered faces",
        default=True,
    )
    vertex_primitive: bpy.props.EnumProperty(
        name="Vertex Shape",
        description="Default geometry used to visualize vertices",
        items=[
            ("ICOSPHERE", "Icosphere", "Round markers that read well from every angle"),
            ("CUBE", "Cube", "Block-shaped markers for a low-poly style"),
            ("POINT", "Point", "Flat point-cloud markers with the fastest render time"),
        ],
        default="ICOSPHERE",
    )
    icosphere_subdivisions: bpy.props.IntProperty(
        name="Icosphere Detail",
        description=(
            "Default Icosphere subdivision level. Geometry per marker: "
            "detail 1 has 12 verts, 30 edges, and 20 faces. "
            "Detail 2 has 42 verts, 120 edges, and 80 faces. "
            "Detail 3 has 162 verts, 480 edges, and 320 faces. "
            "Detail 4 has 642 verts, 1920 edges, and 1280 faces. "
            "Detail 5 has 2562 verts, 7680 edges, and 5120 faces"
        ),
        default=DEFAULT_ICOSPHERE_SUBDIVISIONS,
        min=1,
        max=5,
    )
    face_color: bpy.props.FloatVectorProperty(
        name="Face Color",
        description="Default fallback color for mesh faces",
        subtype="COLOR_GAMMA",
        size=4,
        default=DEFAULT_FACE_COLOR,
        min=0.0,
        max=1.0,
    )
    face_emission: bpy.props.FloatProperty(
        name="Face Emission",
        description="Default emission strength for mesh faces",
        default=0.1,
        min=0.0,
        max=10.0,
    )
    vertex_size: bpy.props.FloatProperty(
        name="Vertex Size",
        description="Default size of vertex markers",
        default=0.05,
        min=0.001,
        max=1.0,
        step=0.01,
    )
    edge_thickness: bpy.props.FloatProperty(
        name="Edge Thickness",
        description="Default thickness of edge visualization",
        default=0.01,
        min=0.001,
        max=0.5,
        step=0.001,
    )
    vertex_color: bpy.props.FloatVectorProperty(
        name="Vertex Color",
        description="Default color of vertex markers",
        subtype="COLOR_GAMMA",
        size=4,
        default=DEFAULT_VERTEX_COLOR,
        min=0.0,
        max=1.0,
    )
    vertex_emission: bpy.props.FloatProperty(
        name="Vertex Emission",
        description="Default emission strength of vertex markers",
        default=0.5,
        min=0.0,
        max=100.0,
    )
    edge_color: bpy.props.FloatVectorProperty(
        name="Edge Color",
        description="Default color of edge visualization",
        subtype="COLOR_GAMMA",
        size=4,
        default=DEFAULT_EDGE_COLOR,
        min=0.0,
        max=1.0,
    )
    edge_emission: bpy.props.FloatProperty(
        name="Edge Emission",
        description="Default emission strength of edge visualization",
        default=0.3,
        min=0.0,
        max=100.0,
    )

    world_mode: bpy.props.EnumProperty(
        name="World Background",
        description="Default background used by the timelapse render",
        items=[
            (
                "RECORDED",
                "Recorded",
                "Replay the recorded direct Background, Environment Texture, or Sky Texture",
            ),
            ("CUSTOM", "Color", "Use one color for the whole timelapse"),
            (
                "ENVIRONMENT",
                "Environment Map",
                "Light the scene with a selected environment image",
            ),
        ],
        default="RECORDED",
    )
    world_color: bpy.props.FloatVectorProperty(
        name="World Color",
        description="Default world background color used in Color mode",
        subtype="COLOR_GAMMA",
        size=4,
        default=DEFAULT_WORLD_COLOR,
        min=0.0,
        max=1.0,
    )
    world_strength: bpy.props.FloatProperty(
        name="World Strength",
        description="Default brightness of a color or environment background",
        default=0.3,
        min=0.0,
        max=100.0,
    )
    world_environment_path: bpy.props.StringProperty(
        name="Environment Map",
        description="Default HDRI or equirectangular world image",
        subtype="FILE_PATH",
        default="",
    )
    default_render_engine: bpy.props.EnumProperty(
        name="Render Engine",
        description="Fallback engine for recordings without a supported recorded engine",
        items=[
            ("BLENDER_EEVEE", "Eevee", "Fast real-time render engine"),
            ("CYCLES", "Cycles", "Physically based path tracer"),
            ("BLENDER_WORKBENCH", "Workbench", "Simple viewport-style render"),
        ],
        default="BLENDER_EEVEE",
    )
    default_resolution_x: bpy.props.IntProperty(
        name="Resolution X",
        description="Default output width",
        default=1920,
        min=64,
        max=7680,
        step=10,
    )
    default_resolution_y: bpy.props.IntProperty(
        name="Resolution Y",
        description="Default output height",
        default=1080,
        min=64,
        max=4320,
        step=10,
    )
    default_fps: bpy.props.IntProperty(
        name="FPS",
        description="Default video frame rate",
        default=24,
        min=1,
        max=120,
    )
    default_output_directory: bpy.props.StringProperty(
        name="Output Directory",
        description="Default directory for rendered timelapse videos",
        default=default_output_directory(),
        subtype="DIR_PATH",
    )

    def draw(self, _context):
        layout = self.layout

        recording = layout.box()
        recording.label(text="Recording Defaults", icon="REC")
        recording.prop(self, "recording_directory")
        recording.prop(self, "save_interval")
        recording.prop(self, "warning_size_mb")

        camera = layout.box()
        camera.label(text="Camera & Timing", icon="CAMERA_DATA")
        camera.prop(self, "camera_mode")
        camera.prop(self, "camera_approximation")
        camera.prop(self, "viewport_anim_length")
        camera.prop(self, "viewport_easing")
        camera.prop(self, "state_anim_length")
        camera.prop(self, "adaptive_timing")

        primitives = layout.box()
        primitives.label(text="Primitive Defaults", icon="MODIFIER")
        visibility = primitives.row(align=True)
        visibility.prop(self, "show_vertices", toggle=True)
        visibility.prop(self, "show_edges", toggle=True)
        visibility.prop(self, "show_faces", toggle=True)
        visibility.prop(
            self,
            "dynamic_primitives",
            text="Dynamic",
            toggle=True,
        )
        primitives.prop(self, "vertex_primitive")
        if self.vertex_primitive == "ICOSPHERE":
            primitives.prop(self, "icosphere_subdivisions")
        primitives.prop(self, "vertex_size")
        primitives.prop(self, "edge_thickness")
        primitives.prop(self, "vertex_color")
        primitives.prop(self, "vertex_emission")
        primitives.prop(self, "edge_color")
        primitives.prop(self, "edge_emission")
        primitives.prop(self, "face_color")
        primitives.prop(self, "face_emission")

        world = layout.box()
        world.label(text="World Defaults", icon="WORLD")
        world.prop(self, "world_mode")
        if self.world_mode == "CUSTOM":
            world.prop(self, "world_color")
            world.prop(self, "world_strength")
        elif self.world_mode == "ENVIRONMENT":
            world.prop(self, "world_environment_path")
            world.prop(self, "world_strength")

        rendering = layout.box()
        rendering.label(text="Render Defaults", icon="RENDER_ANIMATION")
        rendering.prop(self, "default_render_engine")
        resolution = rendering.row(align=True)
        resolution.prop(self, "default_resolution_x", text="Width")
        resolution.prop(self, "default_resolution_y", text="Height")
        rendering.prop(self, "default_fps")
        rendering.prop(self, "default_output_directory")


def _preferences_owner(context=None):
    if context is not None:
        owner = getattr(context, "preferences", None)
        if owner is not None:
            return owner
    return getattr(bpy.context, "preferences", None)


def get_preferences(context=None):
    """Return this extension's preferences, or ``None`` when unavailable.

    ``None`` is expected in a few source-level tests where the Python package
    is registered directly instead of being enabled as an installed add-on.
    """
    owner = _preferences_owner(context)
    addons = getattr(owner, "addons", None) if owner is not None else None
    if addons is None:
        return None

    try:
        addon = addons.get(__package__)
    except AttributeError:
        try:
            addon = addons[__package__]
        except (KeyError, TypeError):
            return None
    if addon is None:
        return None
    return getattr(addon, "preferences", None)


def _copyable_value(scene_property, value):
    if scene_property in _VECTOR_SCENE_PROPERTIES:
        return tuple(value)
    return value


def _property_is_set(scene, name):
    checker = getattr(scene, "is_property_set", None)
    if checker is None:
        return False
    try:
        return bool(checker(name))
    except (AttributeError, TypeError, ValueError):
        return False


def _scene_output_directory(scene):
    value = getattr(scene, OUTPUT_PATH_SCENE_PROPERTY, "") or ""
    if not value:
        return ""
    try:
        path = os.path.abspath(os.path.expanduser(bpy.path.abspath(value)))
    except (AttributeError, OSError, TypeError, ValueError):
        path = os.path.abspath(os.path.expanduser(value))
    if value.endswith((os.sep, "/", "\\")) or os.path.isdir(path):
        return path
    return os.path.dirname(path)


def _rna_property(source, name):
    properties = getattr(getattr(source, "bl_rna", None), "properties", None)
    if properties is None:
        return None
    try:
        return properties.get(name)
    except AttributeError:
        try:
            return properties[name]
        except (KeyError, TypeError):
            return None


def _builtin_value(scene, name):
    prop = _rna_property(scene, name)
    if prop is None:
        raise KeyError(name)
    if getattr(prop, "is_array", False):
        return tuple(prop.default_array)
    return prop.default


def apply_builtin_defaults(scene):
    """Apply the registered RNA defaults and keep them explicit in the scene."""
    if scene is None:
        return False
    values = {}
    for name in (*SCENE_DEFAULT_PROPERTIES, OUTPUT_PATH_SCENE_PROPERTY):
        try:
            values[name] = _builtin_value(scene, name)
        except KeyError:
            continue
    if not values:
        return False

    for name, value in values.items():
        if not hasattr(scene, name):
            continue
        setattr(scene, name, _copyable_value(name, value))
    return True


def scene_property_default(scene, scene_property, source="SAVED", context=None):
    """Return one durable setting from saved preferences or RNA defaults."""
    if scene is None:
        raise KeyError(scene_property)
    source = str(source or "SAVED").upper()
    allowed = {*SCENE_DEFAULT_PROPERTIES, OUTPUT_PATH_SCENE_PROPERTY}
    if scene_property not in allowed or not hasattr(scene, scene_property):
        raise KeyError(scene_property)

    if source == "BUILTIN":
        if scene_property == OUTPUT_PATH_SCENE_PROPERTY:
            return timestamped_output_path()
        return _copyable_value(
            scene_property,
            _builtin_value(scene, scene_property),
        )
    if source != "SAVED":
        raise ValueError(f"Unknown default source: {source}")

    preferences = get_preferences(context)
    if preferences is None:
        raise LookupError("Add-on preferences are unavailable")
    if scene_property == OUTPUT_PATH_SCENE_PROPERTY:
        directory = (
            preferences.default_output_directory
            or default_output_directory()
        )
        return timestamped_output_path(directory)
    preference_name = SCENE_DEFAULT_MAP[scene_property]
    return _copyable_value(
        scene_property,
        getattr(preferences, preference_name),
    )


def apply_scene_property_default(
    scene,
    scene_property,
    source="SAVED",
    context=None,
):
    """Reset one scene setting without changing unrelated project values."""
    try:
        value = scene_property_default(
            scene,
            scene_property,
            source=source,
            context=context,
        )
    except (AttributeError, KeyError, LookupError, ValueError):
        return False
    setattr(scene, scene_property, value)
    return True


def save_scene_defaults(scene, context=None):
    """Copy durable settings from *scene* into the user defaults.

    This deliberately marks Blender's preferences dirty and leaves persistence
    to Blender's normal Auto-Save Preferences behavior.  It never invokes the
    global ``wm.save_userpref`` operator.
    """
    preferences = get_preferences(context)
    if preferences is None or scene is None:
        return False

    for scene_name, preference_name in SCENE_DEFAULT_MAP.items():
        if not hasattr(scene, scene_name) or not hasattr(preferences, preference_name):
            continue
        value = _copyable_value(scene_name, getattr(scene, scene_name))
        setattr(preferences, preference_name, value)

    output_directory = _scene_output_directory(scene)
    if output_directory:
        preferences.default_output_directory = output_directory

    owner = _preferences_owner(context)
    if owner is not None and hasattr(owner, "is_dirty"):
        owner.is_dirty = True
    return True


def apply_scene_defaults(scene, context=None, only_unset=False):
    """Apply persistent defaults to *scene*.

    With ``only_unset=True``, values already stored in a ``.blend`` are
    preserved using Blender's ``is_property_set`` API.
    """
    preferences = get_preferences(context)
    if preferences is None or scene is None:
        return False

    applied = False
    for scene_name, preference_name in SCENE_DEFAULT_MAP.items():
        if only_unset and _property_is_set(scene, scene_name):
            continue
        if not hasattr(scene, scene_name) or not hasattr(preferences, preference_name):
            continue
        value = _copyable_value(scene_name, getattr(preferences, preference_name))
        setattr(scene, scene_name, value)
        applied = True

    if (
        hasattr(scene, OUTPUT_PATH_SCENE_PROPERTY)
        and (not only_unset or not _property_is_set(scene, OUTPUT_PATH_SCENE_PROPERTY))
    ):
        directory = (
            preferences.default_output_directory
            or default_output_directory()
        )
        setattr(
            scene,
            OUTPUT_PATH_SCENE_PROPERTY,
            timestamped_output_path(directory),
        )
        applied = True

    return applied


_CLASSES = (RENDER_TIMELAPSE_Preferences,)


def register():
    for cls in _CLASSES:
        bpy.utils.register_class(cls)


def unregister():
    for cls in reversed(_CLASSES):
        bpy.utils.unregister_class(cls)
