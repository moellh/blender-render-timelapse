"""Sidebar panels and operators for recording and rendering timelapses."""
import os

import bpy
from bpy.app.handlers import persistent

from . import preferences as addon_preferences
from .log import get_logger
from .tracking.recorder import get_recorder

_logger = get_logger()

_preview_refresh_scene = None
_PREVIEW_REFRESH_DELAY = 0.075
_DEFAULT_PATH_FIDELITY = 0.75
_DEFAULT_VIEWPORT_ANIM_LENGTH = 24
_DEFAULT_STATE_ANIM_LENGTH = 8
_DEFAULT_VIEWPORT_EASING = 50.0
_RENDER_PROGRESS_POLL_INTERVAL = 1.0 / 60.0
_hidden_render_status = None


def _render_pipeline_active():
    from .rendering import render_job
    from .rendering.controller import render_active

    return render_active() or render_job.is_active()


def _settings_scene(context):
    """Return the scene that owns the currently displayed render settings."""
    from .rendering import get_state

    state = get_state()
    scene = state.get("orig_scene") if state else None
    if scene is not None:
        try:
            scene.as_pointer()
            return scene
        except ReferenceError:
            pass
    return context.scene


def _draw_reset_buttons(layout, scene_property):
    """Draw compact saved and built-in reset actions for one setting."""
    saved_cell = layout.row(align=True)
    saved_cell.ui_units_x = 1.0
    saved_cell.enabled = addon_preferences.get_preferences() is not None
    saved = saved_cell.operator(
        "render_timelapse.reset_setting",
        text="",
        icon="LOOP_BACK",
    )
    saved.scene_property = scene_property
    saved.source = "SAVED"

    builtin_cell = layout.row(align=True)
    builtin_cell.ui_units_x = 1.0
    builtin = builtin_cell.operator(
        "render_timelapse.reset_setting",
        text="",
        icon="FILE_REFRESH",
    )
    builtin.scene_property = scene_property
    builtin.source = "BUILTIN"


def _draw_setting(layout, scene, scene_property, **property_options):
    """Draw a scene property followed by its two reset buttons."""
    row = layout.row(align=True)
    row.prop(scene, scene_property, **property_options)
    _draw_reset_buttons(row, scene_property)
    return row


def _camera_kwargs(scene):
    if getattr(scene, "rtl_camera_mode", "SMOOTH") != "SMOOTH":
        return {}
    return {
        "state_anim_length": getattr(
            scene, "rtl_state_anim_length", _DEFAULT_STATE_ANIM_LENGTH),
        "viewport_anim_length": getattr(
            scene, "rtl_viewport_anim_length", _DEFAULT_VIEWPORT_ANIM_LENGTH),
        "viewport_easing": getattr(
            scene, "rtl_viewport_easing", _DEFAULT_VIEWPORT_EASING),
        "camera_smoothness": 1.0,
        "camera_approximation": getattr(
            scene, "rtl_camera_approximation", _DEFAULT_PATH_FIDELITY),
        "adaptive_timing": getattr(scene, "rtl_adaptive_timing", True),
    }


def _apply_recorded_render_settings(scene, state):
    """Copy the first recorded engine and resolution into the render controls."""
    timeline = state.get("timeline") if state else None
    if not timeline:
        return
    first_scene = timeline[0].get("scene", {})
    resolution = first_scene.get("resolution")
    if isinstance(resolution, (list, tuple)) and len(resolution) == 3:
        scene.rtl_render_res_x = resolution[0]
        scene.rtl_render_res_y = resolution[1]
    engine = first_scene.get("render_engine")
    if engine in {"BLENDER_EEVEE", "CYCLES", "BLENDER_WORKBENCH"}:
        scene.rtl_render_engine = engine


def _absolute_blender_path(value):
    if not value:
        return ""
    return os.path.abspath(os.path.expanduser(bpy.path.abspath(value)))


def _tag_view3d_redraw():
    window_manager = getattr(bpy.context, "window_manager", None)
    for window in tuple(getattr(window_manager, "windows", ())):
        screen = getattr(window, "screen", None)
        for area in tuple(getattr(screen, "areas", ())):
            if area.type == "VIEW_3D":
                area.tag_redraw()


def _format_duration(seconds):
    if seconds is None:
        return "estimating…"
    try:
        total = max(0, int(round(float(seconds))))
    except (TypeError, ValueError, OverflowError):
        return "estimating…"
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}h {minutes:02d}m {secs:02d}s"
    if minutes:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


def _normalise_mp4_output_path(value):
    value = value or addon_preferences.timestamped_output_path()
    value = os.fspath(value)
    output_path = os.path.abspath(
        os.path.expanduser(bpy.path.abspath(value))
    )
    if output_path.endswith(os.sep) or os.path.isdir(output_path):
        return os.path.join(output_path, "render_timelapse.mp4")
    stem, extension = os.path.splitext(output_path)
    if extension.lower() != ".mp4":
        return f"{stem}.mp4" if extension else f"{output_path}.mp4"
    return output_path


def _refresh_timing_preview_timer():
    global _preview_refresh_scene
    scene = _preview_refresh_scene
    _preview_refresh_scene = None
    if scene is None:
        return None
    try:
        from .rendering import get_state
        from .rendering.controller import refresh_preview

        state = get_state()
        if state is None or _render_pipeline_active():
            return None
        original = state.get("orig_scene")
        if original is not None and original.as_pointer() != scene.as_pointer():
            return None
        refresh_preview(
            getattr(scene, "rtl_camera_mode", "SMOOTH"),
            _camera_kwargs(scene),
        )
        _tag_view3d_redraw()
    except (AttributeError, ReferenceError, RuntimeError):
        pass
    return None


def _schedule_timing_preview(scene, context):
    """Debounce live camera/timing preview updates while sliders are dragged."""
    global _preview_refresh_scene
    _preview_refresh_scene = scene
    if context is not None and getattr(context, "area", None) is not None:
        context.area.tag_redraw()
    try:
        if not bpy.app.timers.is_registered(_refresh_timing_preview_timer):
            bpy.app.timers.register(
                _refresh_timing_preview_timer,
                first_interval=_PREVIEW_REFRESH_DELAY,
            )
    except (AttributeError, RuntimeError, ValueError):
        _refresh_timing_preview_timer()


def _warning_size_update(scene, _context):
    """Keep the stored-size warning threshold active during a recording."""
    recorder = get_recorder()
    recorder.set_warning_threshold_mb(scene.rtl_max_file_mb)


# Recording Panel

class RENDER_TIMELAPSE_PT_recording(bpy.types.Panel):
    bl_category = "Render Timelapse"
    bl_label = "Recording"
    bl_idname = "RENDER_TIMELAPSE_PT_recording"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_order = 0

    def draw(self, context):
        layout = self.layout
        if layout is None:
            return

        recorder = get_recorder()

        # Recording status
        if recorder.recording:
            layout.operator(
                "render_timelapse.stop_recording",
                text="Stop Recording",
                icon="PAUSE",
            )
            row = layout.row()
            row.label(text=f"States: {len(recorder.state_tree.nodes)}")
            row.label(text=f"Viewport: {len(recorder.viewport.entries)}")
            sz = max(0, recorder._last_file_size)
            if sz >= 1024 * 1024:
                label = f"Stored: {sz / 1024 / 1024:.1f}MB"
            elif sz >= 1024:
                label = f"Stored: {sz / 1024:.1f}KB"
            else:
                label = f"Stored: {sz}B"
            row.label(text=label)

            warning = recorder.size_warning_status
            if warning is not None:
                warning_size, _threshold_mb = warning
                warning_box = layout.box()
                warning_box.alert = True
                warning_box.label(
                    text=(
                        f"Stored files reached "
                        f"{warning_size / 1024 / 1024:.1f}MB"
                    ),
                    icon="ERROR",
                )
                warning_box.label(text="Recording continues")

        elif recorder._compressing:
            layout.label(text="Finalizing...", icon="SORTTIME")
        else:
            layout.operator(
                "render_timelapse.start_recording",
                text="Start Recording",
                icon="PLAY",
            )
            if recorder.last_error:
                layout.label(text=recorder.last_error[:80], icon="ERROR")

        # Data directory
        layout.separator()
        layout.label(text="Output Dir:")
        _draw_setting(layout, context.scene, "rtl_data_dir", text="")

        # Settings
        layout.separator()
        layout.label(text="Settings:")
        box = layout.box()
        _draw_setting(
            box,
            context.scene,
            "rtl_save_interval",
            text="Save interval",
        )
        _draw_setting(
            box,
            context.scene,
            "rtl_max_file_mb",
            text="Warn at (MB)",
        )


# Rendering Panel

class RENDER_TIMELAPSE_PT_rendering(bpy.types.Panel):
    bl_category = "Render Timelapse"
    bl_label = "Rendering"
    bl_idname = "RENDER_TIMELAPSE_PT_rendering"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_order = 2

    def draw(self, context):
        layout = self.layout
        if layout is None:
            return

        # Read properties from original scene (not render temp scene)
        from .rendering import get_state, render_job

        state = get_state()
        main_scene = _settings_scene(context)
        is_loaded = state is not None
        is_rendering = _render_pipeline_active()

        # Recording file
        layout.label(text="Recording File:")
        file_row = layout.row(align=True)
        file_row.enabled = not is_rendering
        file_row.prop(main_scene, "rtl_recording_path", text="")
        file_row.operator("render_timelapse.load_recording", text="", icon="FILE_REFRESH")

        # Loaded recording information
        if is_loaded:
            from .rendering.controller import preview_frame_count

            info_box = layout.box()
            col = info_box.column(align=True)
            col.label(text=f"States: {state['n_states']}")
            col.label(text=f"Viewport entries: {state['n_viewport']}")
            frame_count = preview_frame_count(
                state,
                fps=main_scene.rtl_render_fps,
            )
            col.label(text=f"Frames: {frame_count}")

            meta = state.get("meta", {})
            if meta.get("start_time"):
                import datetime

                dt = datetime.datetime.fromtimestamp(meta["start_time"])
                col.label(text=f"Recorded: {dt.strftime('%Y-%m-%d %H:%M')}")

        # Camera mode
        layout.separator()
        layout.label(text="Camera:")
        box = layout.box()
        box.enabled = not is_rendering
        _draw_setting(box, main_scene, "rtl_camera_mode", text="Mode")
        if main_scene.rtl_camera_mode == "SMOOTH":
            _draw_setting(
                box,
                main_scene,
                "rtl_camera_approximation",
                text="Recorded Path Fidelity",
                slider=True,
            )
            _draw_setting(
                box,
                main_scene,
                "rtl_viewport_anim_length",
                text="Viewport Anim Length",
            )
            _draw_setting(
                box,
                main_scene,
                "rtl_viewport_easing",
                text="Viewport Easing",
                slider=True,
            )
            _draw_setting(
                box,
                main_scene,
                "rtl_adaptive_timing",
                text="Adaptive Timing",
            )

            state_column = layout.column(align=True)
            state_column.enabled = not is_rendering
            state_column.label(text="Object Animation:")
            _draw_setting(
                state_column,
                main_scene,
                "rtl_state_anim_length",
                text="State Anim Length",
            )

        # Primitives
        layout.separator()
        box = layout.box()
        box.enabled = not is_rendering
        box.label(text="Primitives:", icon="MODIFIER")
        visibility = box.grid_flow(
            row_major=True,
            columns=2,
            even_columns=True,
            even_rows=False,
            align=True,
        )
        for scene_property, label in (
            ("rtl_show_vertices", "Vertices"),
            ("rtl_show_edges", "Edges"),
            ("rtl_show_faces", "Faces"),
            ("rtl_dynamic_primitives", "Dynamic"),
        ):
            _draw_setting(
                visibility,
                main_scene,
                scene_property,
                text=label,
                toggle=True,
            )

        # Collapsable primitive settings
        box.prop(
            main_scene,
            "rtl_primitive_settings_expand",
            text="Colors & Sizes",
            icon="TRIA_DOWN" if main_scene.rtl_primitive_settings_expand else "TRIA_RIGHT",
            toggle=True,
        )

        if main_scene.rtl_primitive_settings_expand:
            sub = box.column(align=True)
            _draw_setting(
                sub,
                main_scene,
                "rtl_vertex_primitive",
                text="Vertex Shape",
            )
            if main_scene.rtl_vertex_primitive == "ICOSPHERE":
                _draw_setting(
                    sub,
                    main_scene,
                    "rtl_icosphere_subdivisions",
                    text="Icosphere Detail",
                )
            _draw_setting(
                sub,
                main_scene,
                "rtl_primitive_scale",
                text="Vertex Size",
            )
            _draw_setting(
                sub,
                main_scene,
                "rtl_edge_thickness",
                text="Edge Thickness",
            )
            sub.separator()

            for color_property, emission_property, label in (
                ("rtl_vertex_color", "rtl_vertex_emission", "Vert Color"),
                ("rtl_edge_color", "rtl_edge_emission", "Edge Color"),
                ("rtl_face_color", "rtl_face_emission", "Face Color"),
            ):
                _draw_setting(
                    sub,
                    main_scene,
                    color_property,
                    text=label,
                )
                _draw_setting(
                    sub,
                    main_scene,
                    emission_property,
                    text="Emission",
                )

        layout.separator()
        layout.label(text="World:")
        world_box = layout.box()
        world_box.enabled = not is_rendering
        _draw_setting(
            world_box,
            main_scene,
            "rtl_world_mode",
            text="Background",
        )
        if main_scene.rtl_world_mode == "CUSTOM":
            _draw_setting(
                world_box,
                main_scene,
                "rtl_world_color",
                text="Color",
            )
            _draw_setting(
                world_box,
                main_scene,
                "rtl_world_strength",
                text="Strength",
            )
        elif main_scene.rtl_world_mode == "ENVIRONMENT":
            _draw_setting(
                world_box,
                main_scene,
                "rtl_world_environment_path",
                text="Map",
            )
            _draw_setting(
                world_box,
                main_scene,
                "rtl_world_strength",
                text="Strength",
            )

        # Render settings
        layout.separator()
        layout.label(text="Render Settings:")
        set_box = layout.box()
        set_box.enabled = not is_rendering
        _draw_setting(
            set_box,
            main_scene,
            "rtl_render_engine",
            text="Engine",
        )
        resolution = set_box.grid_flow(
            row_major=True,
            columns=2,
            even_columns=True,
            even_rows=False,
            align=True,
        )
        _draw_setting(
            resolution,
            main_scene,
            "rtl_render_res_x",
            text="W",
        )
        _draw_setting(
            resolution,
            main_scene,
            "rtl_render_res_y",
            text="H",
        )
        _draw_setting(
            set_box,
            main_scene,
            "rtl_render_fps",
            text="FPS",
        )

        save_defaults = layout.row()
        save_defaults.enabled = not is_rendering
        save_defaults.operator(
            "render_timelapse.save_defaults",
            text="Save Current as Defaults",
            icon="PREFERENCES",
        )

        # Output
        layout.separator()
        layout.label(text="Output:")
        output_row = layout.row()
        output_row.enabled = not is_rendering
        _draw_setting(
            output_row,
            main_scene,
            "rtl_output_path",
            text="",
        )

        # Render action
        layout.separator()
        layout.separator()

        # Action buttons
        layout.separator()
        big_row = layout.row(align=True)

        big_row.operator(
            "render_timelapse.render_timelapse",
            text="Render Timelapse",
            icon="RENDER_ANIMATION",
        )
        big_row.enabled = is_loaded and not is_rendering

        progress = render_job.get_progress(refresh=False)
        stage = progress.get("stage", "idle")
        status_token = (progress.get("job_id", ""), stage)
        if status_token == _hidden_render_status:
            stage = "idle"
        if stage != "idle":
            progress_box = layout.box()
            stage_labels = {
                "launching": "Launching render worker…",
                "preparing": "Preparing render…",
                "running": "Rendering…",
                "cancelling": "Cancelling…",
                "completed": "Render complete",
                "cancelled": "Render cancelled",
                "failed": "Render failed",
            }
            heading = progress_box.row(align=True)
            heading.label(
                text=stage_labels.get(stage, "Render status"),
                icon=("ERROR" if stage == "failed" else "RENDER_ANIMATION"),
            )
            if stage in {"completed", "cancelled", "failed"}:
                heading.operator(
                    "render_timelapse.dismiss_render_status",
                    text="",
                    icon="X",
                )
            fraction = max(0.0, min(1.0, float(progress.get("fraction", 0.0))))
            progress_box.progress(
                factor=fraction,
                type="BAR",
                text=(
                    f"Frame {int(progress.get('completed', 0))} of "
                    f"{int(progress.get('total', 0))}  "
                    f"{float(progress.get('percent', 0.0)):.1f}%"
                ),
            )
            stats = progress_box.row(align=True)
            stats.label(
                text=(
                    f"{int(progress.get('completed', 0))} / "
                    f"{int(progress.get('total', 0))} frames"
                )
            )
            if stage == "completed":
                stats.label(
                    text=f"Time: {_format_duration(progress.get('elapsed'))}"
                )
            else:
                stats.label(text=f"ETA: {_format_duration(progress.get('eta'))}")
            if stage in {"launching", "preparing", "running", "cancelling"}:
                cancel_row = progress_box.row()
                cancel_row.enabled = stage != "cancelling"
                cancel_row.operator(
                    "render_timelapse.cancel_render",
                    text="Cancel Render",
                    icon="CANCEL",
                )
            elif stage == "failed" and progress.get("error"):
                progress_box.label(
                    text=str(progress["error"])[:120],
                    icon="ERROR",
                )
                if progress.get("log_path"):
                    progress_box.label(
                        text=f"Log: {progress['log_path']}",
                        icon="TEXT",
                    )


# Recording Operators

class RENDER_TIMELAPSE_OT_start_recording(bpy.types.Operator):
    bl_idname = "render_timelapse.start_recording"
    bl_label = "Start Recording"
    bl_description = "Start recording operators, depsgraph, viewport, and undo tree"

    @classmethod
    def poll(cls, context):
        recorder = get_recorder()
        return (
            not recorder.recording
            and not recorder._compressing
            and not _render_pipeline_active()
        )

    def execute(self, context):
        from .rendering import render_job

        render_job.reset_progress()
        recorder = get_recorder()
        data_dir = getattr(context.scene, "rtl_data_dir", "") or ""
        recorder.save_interval = max(1.0, context.scene.rtl_save_interval)
        recorder.max_file_size_mb = max(1, context.scene.rtl_max_file_mb)
        if not recorder.start(data_dir):
            self.report({"ERROR"}, recorder.last_error or "Could not start recording")
            return {"CANCELLED"}
        self.report(
            {"INFO"},
            f"Recording started -> {recorder.checkpoint_output_path or data_dir}",
        )
        return {"FINISHED"}


class RENDER_TIMELAPSE_OT_stop_recording(bpy.types.Operator):
    bl_idname = "render_timelapse.stop_recording"
    bl_label = "Stop Recording"
    bl_description = "Stop recording and save data to JSON file"

    @classmethod
    def poll(cls, context):
        return get_recorder().recording

    def execute(self, context):
        recorder = get_recorder()
        count = recorder.stop()

        # The tracking timer selects/loads only the successfully finalized
        # path.  Compressed output does not necessarily exist yet here.
        self.report({"INFO"}, f"Finalizing {count} recorded states")
        return {"FINISHED"}


class RENDER_TIMELAPSE_OT_save_defaults(bpy.types.Operator):
    bl_idname = "render_timelapse.save_defaults"
    bl_label = "Save Current Settings as Defaults"
    bl_description = (
        "Copy reusable recording, camera, visualization, and render settings "
        "to Blender's persistent add-on preferences"
    )

    def execute(self, context):
        scene = _settings_scene(context)
        if not addon_preferences.save_scene_defaults(scene, context):
            self.report({"ERROR"}, "Add-on preferences are unavailable")
            return {"CANCELLED"}
        if getattr(context.preferences, "use_preferences_save", True):
            message = "Saved current settings as persistent defaults"
        else:
            message = "Defaults copied. Use Save Preferences to persist them"
        self.report({"INFO"}, message)
        return {"FINISHED"}


class RENDER_TIMELAPSE_OT_reset_setting(bpy.types.Operator):
    bl_idname = "render_timelapse.reset_setting"
    bl_label = "Reset Setting"
    bl_description = "Reset this setting to a saved or built-in default"
    bl_options = {"UNDO", "INTERNAL"}

    scene_property: bpy.props.StringProperty(options={"HIDDEN"})
    source: bpy.props.EnumProperty(
        items=(
            ("SAVED", "Saved", "Use the value in add-on preferences"),
            ("BUILTIN", "Built-in", "Use the value shipped with the add-on"),
        ),
        default="SAVED",
        options={"HIDDEN"},
    )

    @classmethod
    def description(cls, context, properties):
        source = getattr(properties, "source", "SAVED")
        scene_property = getattr(properties, "scene_property", "")
        scene = _settings_scene(context)
        prop = getattr(
            getattr(scene, "bl_rna", None),
            "properties",
            None,
        )
        try:
            label = prop[scene_property].name
        except (KeyError, TypeError):
            label = scene_property.removeprefix("rtl_").replace("_", " ")
        source_label = "saved preference" if source == "SAVED" else "built-in"
        return f"Reset {label} to its {source_label} value"

    @classmethod
    def poll(cls, _context):
        return not _render_pipeline_active()

    def execute(self, context):
        scene = _settings_scene(context)
        if not addon_preferences.apply_scene_property_default(
            scene,
            self.scene_property,
            source=self.source,
            context=context,
        ):
            self.report({"ERROR"}, "This setting has no available default")
            return {"CANCELLED"}
        if self.scene_property in addon_preferences.CAMERA_DEFAULT_MAP:
            _schedule_timing_preview(scene, context)
        label = "saved" if self.source == "SAVED" else "built-in"
        self.report({"INFO"}, f"Restored {label} value")
        return {"FINISHED"}


# Rendering Operators

class RENDER_TIMELAPSE_OT_load_recording(bpy.types.Operator):
    bl_idname = "render_timelapse.load_recording"
    bl_label = "Load Recording"
    bl_description = "Load a recording JSON file and prepare for rendering"

    @classmethod
    def poll(cls, context):
        recorder = get_recorder()
        return (
            not _render_pipeline_active()
            and not recorder.recording
            and not recorder._compressing
        )

    def execute(self, context):
        from .rendering import render_job

        scene = _settings_scene(context)
        path = getattr(scene, "rtl_recording_path", "")
        if not path:
            self.report({"ERROR"}, "No recording file selected")
            return {"CANCELLED"}

        render_job.reset_progress()

        from .rendering import clear_loaded
        from .rendering.controller import load_and_preview

        camera_mode = getattr(scene, "rtl_camera_mode", "SMOOTH")
        camera_kwargs = _camera_kwargs(scene)

        clear_loaded()
        state = load_and_preview(
            path,
            camera_mode=camera_mode,
            camera_kwargs=camera_kwargs,
            orig_scene=scene,
        )
        if state is None:
            self.report({"ERROR"}, "Failed to load recording")
            return {"CANCELLED"}

        _apply_recorded_render_settings(scene, state)

        self.report(
            {"INFO"},
            (
                f"Loaded recording: {state['n_states']} states, "
                f"{state['n_viewport']} viewport entries"
            ),
        )
        return {"FINISHED"}


class RENDER_TIMELAPSE_OT_unload_recording(bpy.types.Operator):
    bl_idname = "render_timelapse.unload_recording"
    bl_label = "Unload Recording"
    bl_description = "Clear loaded recording data"

    @classmethod
    def poll(cls, context):
        from .rendering import get_state
        return get_state() is not None and not _render_pipeline_active()

    def execute(self, context):
        from .rendering import clear_loaded, render_job

        clear_loaded()
        render_job.reset_progress()
        self.report({"INFO"}, "Recording unloaded")
        return {"FINISHED"}


class RENDER_TIMELAPSE_OT_render_timelapse(bpy.types.Operator):
    bl_idname = "render_timelapse.render_timelapse"
    bl_label = "Render Timelapse"
    bl_description = (
        "Render the timelapse in an isolated Blender worker so this interface "
        "remains responsive"
    )

    _timer = None
    _job_id = ""
    _progress_token = None

    @classmethod
    def poll(cls, context):
        from .rendering import get_state

        recorder = get_recorder()
        return (
            get_state() is not None
            and not recorder.recording
            and not recorder._compressing
            and not _render_pipeline_active()
        )

    def invoke(self, context, event):
        return self._launch(context)

    def execute(self, context):
        return self._launch(context)

    def _launch(self, context):
        global _hidden_render_status

        from .rendering import get_state, render_job
        from .rendering.controller import load_and_preview, preview_frame_count

        _hidden_render_status = None

        if context.window is None:
            self.report({"ERROR"}, "Rendering requires an interactive Blender window")
            return {"CANCELLED"}

        # Recompute timing/camera once from the current controls.  Slider
        # updates stay cheap and never repeatedly decompress a recording.
        scene = _settings_scene(context)
        path = getattr(scene, "rtl_recording_path", "")
        path = os.path.abspath(os.path.expanduser(bpy.path.abspath(path)))
        camera_mode = getattr(scene, "rtl_camera_mode", "SMOOTH")
        camera_kwargs = _camera_kwargs(scene)
        if not load_and_preview(
                path, camera_mode=camera_mode, camera_kwargs=camera_kwargs,
                orig_scene=scene):
            self.report({"ERROR"}, "Could not refresh the recording")
            return {"CANCELLED"}

        # Gather settings
        output_path = _normalise_mp4_output_path(
            getattr(scene, "rtl_output_path", "")
        )
        try:
            os.makedirs(os.path.dirname(output_path), exist_ok=True)
        except OSError as exc:
            self.report({"ERROR"}, f"Cannot create output directory: {exc}")
            return {"CANCELLED"}
        scene.rtl_output_path = output_path

        from .rendering.scene import DEFAULT_FINAL_HOLD_SECONDS

        settings = {
            "scene_name": "__rtl_render__",
            "fps": getattr(scene, "rtl_render_fps", 24),
            "final_hold_seconds": DEFAULT_FINAL_HOLD_SECONDS,
            "render_engine": getattr(scene, "rtl_render_engine", "BLENDER_EEVEE"),
            "resolution_x": getattr(scene, "rtl_render_res_x", 1920),
            "resolution_y": getattr(scene, "rtl_render_res_y", 1080),
            "resolution_percentage": 100,
            "output_path": output_path,
            "show_vertices": getattr(scene, "rtl_show_vertices", True),
            "show_edges": getattr(scene, "rtl_show_edges", True),
            "show_faces": getattr(scene, "rtl_show_faces", True),
            "dynamic_primitives": getattr(scene, "rtl_dynamic_primitives", True),
            "vertex_primitive": getattr(scene, "rtl_vertex_primitive", "ICOSPHERE"),
            "icosphere_subdivisions": getattr(
                scene,
                "rtl_icosphere_subdivisions",
                addon_preferences.DEFAULT_ICOSPHERE_SUBDIVISIONS,
            ),
            "face_color": getattr(scene, "rtl_face_color", (0.8, 0.8, 0.8, 1.0)),
            "face_emission": getattr(scene, "rtl_face_emission", 0.0),
            "vertex_size": getattr(scene, "rtl_primitive_scale", 0.05),
            "vertex_color": getattr(scene, "rtl_vertex_color", (1.0, 0.5, 0.0, 1.0)),
            "vertex_emission": getattr(scene, "rtl_vertex_emission", 0.5),
            "edge_color": getattr(scene, "rtl_edge_color", (0.3, 0.6, 1.0, 1.0)),
            "edge_emission": getattr(scene, "rtl_edge_emission", 0.3),
            "edge_thickness": getattr(scene, "rtl_edge_thickness", 0.01),
            "world_mode": getattr(scene, "rtl_world_mode", "RECORDED"),
            "world_color": getattr(
                scene, "rtl_world_color", (0.05, 0.05, 0.05, 1.0)),
            "world_strength": getattr(scene, "rtl_world_strength", 0.3),
            "world_environment_path": _absolute_blender_path(getattr(
                scene, "rtl_world_environment_path", "")),
        }

        state = get_state()
        if not render_job.start_job(
            path,
            camera_mode,
            camera_kwargs,
            settings,
            preview_frame_count(state, fps=settings["fps"]),
        ):
            progress = render_job.get_progress(refresh=False)
            self.report(
                {"ERROR"},
                progress.get("error") or "Failed to launch the render worker",
            )
            return {"CANCELLED"}

        self._job_id = render_job.get_progress(refresh=False).get("job_id", "")
        self._progress_token = None
        self._timer = context.window_manager.event_timer_add(
            _RENDER_PROGRESS_POLL_INTERVAL,
            window=context.window,
        )
        context.window_manager.modal_handler_add(self)
        _tag_view3d_redraw()
        self.report({"INFO"}, "Timelapse render started")
        return {"RUNNING_MODAL"}

    def _remove_timer(self, context):
        if self._timer is not None:
            try:
                context.window_manager.event_timer_remove(self._timer)
            except (ReferenceError, RuntimeError, ValueError):
                pass
            self._timer = None

    def modal(self, context, event):
        from .rendering import render_job

        if event.type == "ESC":
            render_job.request_cancel()
            _tag_view3d_redraw()
            return {"RUNNING_MODAL"}
        # Blender's Event RNA does not expose the native timer that produced a
        # TIMER event. Filtering on ``event.timer`` therefore discards every
        # progress tick and leaves mouse hover as the only redraw trigger.
        if event.type != "TIMER":
            return {"PASS_THROUGH"}

        progress = render_job.update()
        progress_token = (
            progress.get("stage"),
            progress.get("completed"),
            progress.get("total"),
            progress.get("updated_at"),
        )
        if progress_token != self._progress_token:
            self._progress_token = progress_token
            area = getattr(context, "area", None)
            if area is not None:
                area.tag_redraw()
            _tag_view3d_redraw()
        if progress.get("job_id") != self._job_id:
            self._remove_timer(context)
            return {"FINISHED"}
        if render_job.is_active(refresh=False):
            return {"RUNNING_MODAL"}

        progress = render_job.finalize()
        self._remove_timer(context)
        stage = progress.get("stage")
        if stage == "completed":
            self.report(
                {"INFO"},
                f"Rendered timelapse -> {progress.get('output', '')}",
            )
            return {"FINISHED"}
        if stage == "cancelled":
            self.report({"WARNING"}, "Timelapse render cancelled")
        else:
            self.report(
                {"ERROR"},
                progress.get("error") or "Timelapse render failed",
            )
        return {"CANCELLED"}

    def cancel(self, context):
        from .rendering import render_job

        progress = render_job.get_progress(refresh=False)
        if progress.get("job_id") == self._job_id:
            render_job.cleanup(timeout=1.0)
        self._remove_timer(context)
        _tag_view3d_redraw()


class RENDER_TIMELAPSE_OT_cancel_render(bpy.types.Operator):
    bl_idname = "render_timelapse.cancel_render"
    bl_label = "Cancel Render"
    bl_description = "Stop the isolated Blender render worker"

    @classmethod
    def poll(cls, context):
        from .rendering import render_job

        return render_job.is_active()

    def execute(self, context):
        from .rendering import render_job

        if not render_job.request_cancel():
            self.report({"WARNING"}, "No render worker is active")
            return {"CANCELLED"}
        _tag_view3d_redraw()
        self.report({"INFO"}, "Cancelling timelapse render")
        return {"FINISHED"}


class RENDER_TIMELAPSE_OT_dismiss_render_status(bpy.types.Operator):
    bl_idname = "render_timelapse.dismiss_render_status"
    bl_label = "Dismiss Render Status"
    bl_description = "Hide the finished render status"

    @classmethod
    def poll(cls, context):
        from .rendering import render_job

        stage = render_job.get_progress(refresh=False).get("stage")
        return stage in {"completed", "cancelled", "failed"}

    def execute(self, context):
        global _hidden_render_status

        from .rendering import render_job

        progress = render_job.get_progress(refresh=False)
        _hidden_render_status = (
            progress.get("job_id", ""),
            progress.get("stage", "idle"),
        )
        render_job.reset_progress()
        _tag_view3d_redraw()
        return {"FINISHED"}


def _auto_reload_recording(self, context):
    from .rendering import clear_loaded, get_state, render_job
    from .rendering.controller import load_and_preview

    if _render_pipeline_active():
        return

    scene = self
    state = get_state()
    original = state.get("orig_scene") if state else None
    if original is not None:
        try:
            if original.as_pointer() != scene.as_pointer():
                return
        except ReferenceError:
            # Blender can remove a temporary render scene before this property
            # callback runs. Drop the stale owner and reload for the live scene.
            clear_loaded()
    path = getattr(scene, "rtl_recording_path", "")
    render_job.reset_progress()
    if not path:
        clear_loaded()
        return
    camera_mode = getattr(scene, "rtl_camera_mode", "SMOOTH")
    camera_kwargs = _camera_kwargs(scene)
    clear_loaded()
    loaded = load_and_preview(
        path, camera_mode=camera_mode, camera_kwargs=camera_kwargs,
        orig_scene=scene)
    if loaded is not None:
        _apply_recorded_render_settings(scene, loaded)


# Scene Properties

def _register_properties():
    # Recording properties
    bpy.types.Scene.rtl_data_dir = bpy.props.StringProperty(
        name="Data Directory",
        description="Directory to save recording JSON files",
        default=bpy.app.tempdir,
        subtype="DIR_PATH",
    )
    bpy.types.Scene.rtl_save_interval = bpy.props.FloatProperty(
        name="Save Interval (s)",
        description="How often to flush events to JSON",
        default=5.0,
        min=1.0,
        max=60.0,
        step=1.0,
    )
    bpy.types.Scene.rtl_max_file_mb = bpy.props.IntProperty(
        name="Warning Size (MB)",
        description=(
            "Warn when the compressed recovery checkpoint and all stored "
            "recording sidecars together reach the selected value. Recording "
            "continues"
        ),
        default=50,
        min=1,
        max=1000,
        update=_warning_size_update,
    )
    # Rendering properties
    bpy.types.Scene.rtl_recording_path = bpy.props.StringProperty(
        name="Recording File",
        description="Path to recording JSON file (.json, .json.gz, .json.zst)",
        subtype="FILE_PATH",
        default="",
        update=_auto_reload_recording,
    )
    bpy.types.Scene.rtl_camera_mode = bpy.props.EnumProperty(
        name="Camera Mode",
        description="How to interpolate camera from viewport entries",
        items=[
            ("DIRECT", "Direct", "1:1 mapping of recorded events to frames"),
            ("SMOOTH", "Smooth", "Catmull-Rom spline across entries for smoother motion"),
        ],
        default="SMOOTH",
        update=_schedule_timing_preview,
    )
    # Compatibility property for .blend files saved before smoothing became
    # unconditional. It is intentionally absent from the panel and defaults.
    bpy.types.Scene.rtl_camera_smoothness = bpy.props.FloatProperty(
        name="Corner Smoothing",
        description=(
            "Round direction changes between recorded viewpoints. "
            "0 keeps straight segments, 1 uses a smooth spline"
        ),
        default=1.0,
        min=0.0,
        max=1.0,
        subtype="FACTOR",
        update=_schedule_timing_preview,
    )
    bpy.types.Scene.rtl_camera_approximation = bpy.props.FloatProperty(
        name="Recorded Path Fidelity",
        description=(
            "How closely the camera follows intermediate recorded viewpoints. "
            "0 takes a direct shortcut, 1 follows the full recorded path"
        ),
        default=_DEFAULT_PATH_FIDELITY,
        min=0.0,
        max=1.0,
        subtype="FACTOR",
        update=_schedule_timing_preview,
    )
    bpy.types.Scene.rtl_viewport_anim_length = bpy.props.IntProperty(
        name="Viewport Anim Length",
        description="Frames taken to move camera between states",
        default=_DEFAULT_VIEWPORT_ANIM_LENGTH,
        min=1,
        update=_schedule_timing_preview,
    )
    bpy.types.Scene.rtl_viewport_easing = bpy.props.FloatProperty(
        name="Viewport Easing",
        description=(
            "Share of each camera move spent easing. The time is divided "
            "evenly between easing in and easing out"
        ),
        default=_DEFAULT_VIEWPORT_EASING,
        min=0.0,
        max=100.0,
        subtype="PERCENTAGE",
        update=_schedule_timing_preview,
    )
    bpy.types.Scene.rtl_state_anim_length = bpy.props.IntProperty(
        name="State Anim Length",
        description="Frames taken for object changes (translation, geometry fade)",
        default=_DEFAULT_STATE_ANIM_LENGTH,
        min=1,
        update=_schedule_timing_preview,
    )
    bpy.types.Scene.rtl_adaptive_timing = bpy.props.BoolProperty(
        name="Adaptive Timing",
        description="Give denser and longer camera edits more video frames",
        default=True,
        update=_schedule_timing_preview,
    )
    bpy.types.Scene.rtl_show_vertices = bpy.props.BoolProperty(
        name="Show Vertices",
        description="Visualize vertices in the timelapse",
        default=True,
    )
    bpy.types.Scene.rtl_show_edges = bpy.props.BoolProperty(
        name="Show Edges",
        description="Visualize edges as thin wireframes in the timelapse",
        default=True,
    )
    bpy.types.Scene.rtl_show_faces = bpy.props.BoolProperty(
        name="Show Faces",
        description="Render the actual mesh faces",
        default=True,
    )
    bpy.types.Scene.rtl_dynamic_primitives = bpy.props.BoolProperty(
        name="Dynamic Primitives",
        description=(
            "Hide vertex and edge markers covered by rendered faces. "
            "exposed primitives remain visible"
        ),
        default=True,
    )
    bpy.types.Scene.rtl_vertex_primitive = bpy.props.EnumProperty(
        name="Vertex Shape",
        description="Geometry used to represent vertices",
        items=[
            ("ICOSPHERE", "Icosphere", "Round markers that read well from every angle"),
            ("CUBE", "Cube", "Block-shaped markers for a low-poly style"),
            ("POINT", "Point", "Flat point-cloud markers with the fastest render time"),
        ],
        default="ICOSPHERE",
    )
    bpy.types.Scene.rtl_icosphere_subdivisions = bpy.props.IntProperty(
        name="Icosphere Detail",
        description=(
            "Icosphere subdivision level. Geometry per marker: "
            "detail 1 has 12 verts, 30 edges, and 20 faces. "
            "Detail 2 has 42 verts, 120 edges, and 80 faces. "
            "Detail 3 has 162 verts, 480 edges, and 320 faces. "
            "Detail 4 has 642 verts, 1920 edges, and 1280 faces. "
            "Detail 5 has 2562 verts, 7680 edges, and 5120 faces"
        ),
        default=addon_preferences.DEFAULT_ICOSPHERE_SUBDIVISIONS,
        min=1,
        max=5,
    )
    bpy.types.Scene.rtl_face_color = bpy.props.FloatVectorProperty(
        name="Face Color",
        description="Base color for faces (if no material exists)",
        subtype="COLOR_GAMMA",
        size=4,
        default=addon_preferences.DEFAULT_FACE_COLOR,
        min=0.0,
        max=1.0,
    )
    bpy.types.Scene.rtl_face_emission = bpy.props.FloatProperty(
        name="Face Emission",
        description="Emission strength of faces",
        default=0.1,
        min=0.0,
        max=10.0,
    )
    bpy.types.Scene.rtl_primitive_scale = bpy.props.FloatProperty(
        name="Vertex Size",
        description="Size of vertex visualization markers",
        default=0.05,
        min=0.001,
        max=1.0,
        step=0.01,
    )
    bpy.types.Scene.rtl_edge_thickness = bpy.props.FloatProperty(
        name="Edge Thickness",
        description="Thickness of edge wireframe visualization",
        default=0.01,
        min=0.001,
        max=0.5,
        step=0.001,
    )
    bpy.types.Scene.rtl_vertex_color = bpy.props.FloatVectorProperty(
        name="Vertex Color",
        description="Emission color for vertices",
        subtype="COLOR_GAMMA",
        size=4,
        default=addon_preferences.DEFAULT_VERTEX_COLOR,
        min=0.0,
        max=1.0,
    )
    bpy.types.Scene.rtl_vertex_emission = bpy.props.FloatProperty(
        name="Vertex Emission",
        description="Emission strength for vertices",
        default=0.5,
        min=0.0,
        max=100.0,
    )
    bpy.types.Scene.rtl_edge_color = bpy.props.FloatVectorProperty(
        name="Edge Color",
        description="Emission color for edges",
        subtype="COLOR_GAMMA",
        size=4,
        default=addon_preferences.DEFAULT_EDGE_COLOR,
        min=0.0,
        max=1.0,
    )
    bpy.types.Scene.rtl_edge_emission = bpy.props.FloatProperty(
        name="Edge Emission",
        description="Emission strength for edges",
        default=0.3,
        min=0.0,
        max=100.0,
    )
    bpy.types.Scene.rtl_primitive_settings_expand = bpy.props.BoolProperty(
        name="Colors & Sizes",
        description="Expand/collapse primitive visualization settings",
        default=True,
    )
    bpy.types.Scene.rtl_world_mode = bpy.props.EnumProperty(
        name="World Background",
        description="Background used by the timelapse render",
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
    bpy.types.Scene.rtl_world_color = bpy.props.FloatVectorProperty(
        name="World Color",
        description="World background color used in Color mode",
        subtype="COLOR_GAMMA",
        size=4,
        default=addon_preferences.DEFAULT_WORLD_COLOR,
        min=0.0,
        max=1.0,
    )
    bpy.types.Scene.rtl_world_strength = bpy.props.FloatProperty(
        name="World Strength",
        description="Brightness of the color or environment background",
        default=0.3,
        min=0.0,
        max=100.0,
    )
    bpy.types.Scene.rtl_world_environment_path = bpy.props.StringProperty(
        name="Environment Map",
        description="HDRI or other equirectangular image used for the world",
        subtype="FILE_PATH",
        default="",
    )
    bpy.types.Scene.rtl_render_engine = bpy.props.EnumProperty(
        name="Render Engine",
        description="Render engine for the timelapse",
        items=[
            ("BLENDER_EEVEE", "Eevee", "Fast real-time render engine"),
            ("CYCLES", "Cycles", "Physically-based path tracer"),
            ("BLENDER_WORKBENCH", "Workbench", "Simple viewport-style render"),
        ],
        default="BLENDER_EEVEE",
    )
    bpy.types.Scene.rtl_render_res_x = bpy.props.IntProperty(
        name="Resolution X",
        description="Output resolution width",
        default=1920,
        min=64,
        max=7680,
        step=10,
    )
    bpy.types.Scene.rtl_render_res_y = bpy.props.IntProperty(
        name="Resolution Y",
        description="Output resolution height",
        default=1080,
        min=64,
        max=4320,
        step=10,
    )
    bpy.types.Scene.rtl_render_fps = bpy.props.IntProperty(
        name="FPS",
        description="Output frame rate",
        default=24,
        min=1,
        max=120,
    )
    bpy.types.Scene.rtl_output_path = bpy.props.StringProperty(
        name="Output Path",
        description="File path for the rendered MP4 video",
        subtype="FILE_PATH",
        default=addon_preferences.timestamped_output_path(),
    )


def _unregister_properties():
    props = (
        # Recording
        "rtl_data_dir",
        "rtl_save_interval",
        "rtl_max_file_mb",
        # Removed format controls, retained here for hot-reload cleanup.
        "rtl_format_json",
        "rtl_format_gzip",
        "rtl_format_zstd",
        # Rendering
        "rtl_recording_path",
        "rtl_camera_mode",
        "rtl_camera_smoothness",
        "rtl_camera_approximation",
        "rtl_viewport_anim_length",
        "rtl_viewport_easing",
        "rtl_state_anim_length",
        "rtl_adaptive_timing",
        "rtl_show_vertices",
        "rtl_show_edges",
        "rtl_show_faces",
        "rtl_dynamic_primitives",
        "rtl_vertex_primitive",
        "rtl_icosphere_subdivisions",
        "rtl_face_color",
        "rtl_face_emission",
        "rtl_primitive_scale",
        "rtl_edge_thickness",
        "rtl_vertex_color",
        "rtl_vertex_emission",
        "rtl_edge_color",
        "rtl_edge_emission",
        "rtl_primitive_settings_expand",
        "rtl_world_mode",
        "rtl_world_color",
        "rtl_world_strength",
        "rtl_world_environment_path",
        "rtl_render_engine",
        "rtl_render_res_x",
        "rtl_render_res_y",
        "rtl_render_fps",
        "rtl_output_path",
    )
    for p in props:
        if hasattr(bpy.types.Scene, p):
            delattr(bpy.types.Scene, p)


# Registration

@persistent
def _load_defaults_post(_filepath):
    """Fill only settings absent from a loaded project with user defaults."""
    from .rendering import render_job

    render_job.reset_progress()
    for scene in tuple(getattr(bpy.data, "scenes", ())):
        addon_preferences.apply_scene_defaults(scene, only_unset=True)


def _install_defaults_handler():
    handlers = bpy.app.handlers.load_post
    for candidate in tuple(handlers):
        if (
            getattr(candidate, "__name__", "") == _load_defaults_post.__name__
            and getattr(candidate, "__module__", "").endswith(".panel")
        ):
            handlers.remove(candidate)
    handlers.append(_load_defaults_post)


def _remove_defaults_handler():
    handlers = bpy.app.handlers.load_post
    for candidate in tuple(handlers):
        if (
            candidate is _load_defaults_post
            or (
                getattr(candidate, "__name__", "") == _load_defaults_post.__name__
                and getattr(candidate, "__module__", "").endswith(".panel")
            )
        ):
            handlers.remove(candidate)

_classes = (
    # Recording
    RENDER_TIMELAPSE_PT_recording,
    RENDER_TIMELAPSE_OT_start_recording,
    RENDER_TIMELAPSE_OT_stop_recording,
    RENDER_TIMELAPSE_OT_save_defaults,
    RENDER_TIMELAPSE_OT_reset_setting,
    # Rendering
    RENDER_TIMELAPSE_PT_rendering,
    RENDER_TIMELAPSE_OT_load_recording,
    RENDER_TIMELAPSE_OT_unload_recording,
    RENDER_TIMELAPSE_OT_render_timelapse,
    RENDER_TIMELAPSE_OT_cancel_render,
    RENDER_TIMELAPSE_OT_dismiss_render_status,
)


def register():
    _register_properties()
    for cls in _classes:
        try:
            bpy.utils.register_class(cls)
            _logger.debug("Registered class %s", cls.__name__)
        except (RuntimeError, ValueError):
            _logger.warning("Class %s already registered (reload)", cls.__name__)
    _install_defaults_handler()
    for scene in tuple(getattr(bpy.data, "scenes", ())):
        addon_preferences.apply_scene_defaults(scene, only_unset=True)


def unregister():
    global _hidden_render_status, _preview_refresh_scene
    _hidden_render_status = None
    _preview_refresh_scene = None
    try:
        if bpy.app.timers.is_registered(_refresh_timing_preview_timer):
            bpy.app.timers.unregister(_refresh_timing_preview_timer)
    except (AttributeError, RuntimeError, ValueError):
        pass
    _remove_defaults_handler()
    for cls in reversed(_classes):
        try:
            bpy.utils.unregister_class(cls)
            _logger.debug("Unregistered class %s", cls.__name__)
        except (RuntimeError, ValueError):
            pass
    _unregister_properties()
