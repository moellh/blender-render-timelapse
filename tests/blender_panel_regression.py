"""Blender regression coverage for sidebar reset controls and previews.

Run from the repository root with::

    blender --background --factory-startup --python-exit-code 1 \
        --python tests/blender_panel_regression.py
"""

from __future__ import annotations

from contextlib import nullcontext
import inspect
from pathlib import Path
from types import SimpleNamespace
import sys


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import bpy  # noqa: E402

import render_timelapse as addon  # noqa: E402
from render_timelapse import history_ui, panel, preferences, tracking  # noqa: E402


def main() -> None:
    addon.register()
    try:
        scene = bpy.context.scene

        assert not hasattr(panel, "RENDER_TIMELAPSE_PT_defaults")
        assert not hasattr(bpy.types.Scene, "rtl_default_values_source")
        assert hasattr(bpy.types.Scene, "rtl_render_res_x")
        for format_name in (
            "rtl_format_json",
            "rtl_format_gzip",
            "rtl_format_zstd",
        ):
            assert not hasattr(bpy.types.Scene, format_name)

        preference_properties = (
            preferences.RENDER_TIMELAPSE_Preferences.bl_rna.properties
        )
        for format_name in ("format_json", "format_gzip", "format_zstd"):
            assert format_name not in preference_properties

        recording_source = inspect.getsource(
            panel.RENDER_TIMELAPSE_PT_recording.draw)
        assert "Export:" not in recording_source
        assert "rtl_format_" not in recording_source
        assert 'label = f"Stored:' in recording_source
        assert "size_warning_status" in recording_source
        assert "warning_box.alert = True" in recording_source
        assert 'icon="ERROR"' in recording_source
        assert "Recording continues" in recording_source

        stop_source = inspect.getsource(
            panel.RENDER_TIMELAPSE_OT_stop_recording.execute)
        assert "recorder.stop()" in stop_source
        assert "format_" not in stop_source

        rendering_source = inspect.getsource(
            panel.RENDER_TIMELAPSE_PT_rendering.draw)
        assert "Per marker" not in rendering_source
        assert "Save Current as Defaults" in rendering_source
        assert rendering_source.index(
            "Save Current as Defaults"
        ) < rendering_source.index("# Output")
        assert 'save_defaults.alignment = "RIGHT"' not in rendering_source
        assert "_draw_setting" in rendering_source
        assert panel.RENDER_TIMELAPSE_OT_reset_setting.description(
            bpy.context,
            SimpleNamespace(
                scene_property="rtl_render_res_x",
                source="SAVED",
            ),
        ) == "Reset Resolution X to its saved preference value"
        assert panel.RENDER_TIMELAPSE_OT_reset_setting.description(
            bpy.context,
            SimpleNamespace(
                scene_property="rtl_render_res_x",
                source="BUILTIN",
            ),
        ) == "Reset Resolution X to its built-in value"

        detail = bpy.types.Scene.bl_rna.properties[
            "rtl_icosphere_subdivisions"
        ].description
        assert "12 verts, 30 edges, and 20 faces" in detail
        assert "2562 verts, 7680 edges, and 5120 faces" in detail

        warning_descriptions = (
            bpy.types.Scene.bl_rna.properties[
                "rtl_max_file_mb"
            ].description,
            preferences.RENDER_TIMELAPSE_Preferences.bl_rna.properties[
                "warning_size_mb"
            ].description,
        )
        for warning_description in warning_descriptions:
            warning_description = warning_description.lower()
            assert "selected value" in warning_description
            assert "compressed recovery checkpoint" in warning_description
            assert "stored recording sidecars" in warning_description
            assert "recording continues" in warning_description
            assert "90%" not in warning_description

        active_recorder = panel.get_recorder()
        scene.rtl_max_file_mb = 73
        assert active_recorder.max_file_size_mb == 73

        popup_labels = []
        popup_calls = []
        fake_window = SimpleNamespace(screen=object())

        class FakeLayout:
            def label(self, **kwargs):
                popup_labels.append(kwargs)

        class FakeManager:
            windows = (fake_window,)

            def popup_menu(self, draw, **kwargs):
                popup_calls.append(kwargs)
                draw(SimpleNamespace(layout=FakeLayout()), None)

        class FakeRecorder:
            recording = True
            pending = ("session", 75 * 1024 * 1024, 73)

            def pending_size_warning(self):
                return self.pending

            def acknowledge_size_warning(self, session_stamp):
                if self.pending is None or self.pending[0] != session_stamp:
                    return False
                self.pending = None
                return True

        fake_manager = FakeManager()
        fake_recorder = FakeRecorder()
        original_tracking_bpy = tracking.bpy
        tracking.bpy = SimpleNamespace(
            app=SimpleNamespace(background=False),
            context=SimpleNamespace(
                window_manager=fake_manager,
                window=fake_window,
                temp_override=lambda **_kwargs: nullcontext(),
            ),
        )
        try:
            assert tracking._show_pending_size_warning(fake_recorder)
            assert not tracking._show_pending_size_warning(fake_recorder)
        finally:
            tracking.bpy = original_tracking_bpy
        assert len(popup_calls) == 1
        assert popup_calls[0]["title"] == "Recording Size Warning"
        assert popup_calls[0]["icon"] == "ERROR"
        assert popup_labels == [
            {"text": "Stored files reached 75.0MB", "icon": "ERROR"},
            {"text": "Recording continues"},
        ]

        scale = history_ui._preview_display_scale(320, 1.0)
        assert abs(scale - 15.0) < 1.0e-6
        history_source = inspect.getsource(
            history_ui.RENDER_TIMELAPSE_PT_history.draw)
        assert "Image selects" not in history_source
        assert "layout.box()" not in history_source
        assert "image_row.scale_y" not in history_source
        assert "ui_units_y" not in history_source

        fake_preferences = SimpleNamespace(
            default_resolution_x=1234,
            default_output_directory="/tmp/render-timelapse-panel",
        )
        original_get_preferences = preferences.get_preferences
        preferences.get_preferences = lambda _context=None: fake_preferences
        try:
            scene.rtl_render_res_x = 800
            result = bpy.ops.render_timelapse.reset_setting(
                scene_property="rtl_render_res_x",
                source="SAVED",
            )
            assert result == {"FINISHED"}
            assert scene.rtl_render_res_x == 1234

            scene.rtl_render_res_x = 800
            result = bpy.ops.render_timelapse.reset_setting(
                scene_property="rtl_render_res_x",
                source="BUILTIN",
            )
            assert result == {"FINISHED"}
            assert scene.rtl_render_res_x == 1920

            scene.rtl_output_path = "/tmp/changed.mp4"
            result = bpy.ops.render_timelapse.reset_setting(
                scene_property="rtl_output_path",
                source="SAVED",
            )
            assert result == {"FINISHED"}
            assert scene.rtl_output_path.startswith(
                "/tmp/render-timelapse-panel/rendering_"
            )
            assert scene.rtl_output_path.endswith(".mp4")

            assert not preferences.apply_scene_property_default(
                scene,
                "rtl_recording_path",
                source="BUILTIN",
            )
        finally:
            preferences.get_preferences = original_get_preferences

        print("blender panel regression: PASS", flush=True)
    finally:
        addon.unregister()


if __name__ == "__main__":
    main()
