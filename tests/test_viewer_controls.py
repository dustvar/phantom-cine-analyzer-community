from PySide6.QtCore import QCoreApplication, QEvent
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

import numpy as np

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

MODULE_PATH = (
    Path(__file__).resolve().parents[1]
    / 'app-source'
    / 'modules'
    / 'trackmeasure'
)
sys.path.insert(0, str(MODULE_PATH))

from PySide6.QtWidgets import QApplication, QGraphicsPathItem

import simplemeas_ui


class ViewerControlsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.window = simplemeas_ui.MainWindow()

    @classmethod
    def tearDownClass(cls):
        cls.window.hide()
        cls.window.deleteLater(); QCoreApplication.sendPostedEvents(None,QEvent.DeferredDelete)
        cls.app.processEvents()

    def setUp(self):
        self.window.cine_path = '/tmp/test.cine'
        self.window.first_fr = -50
        self.window.last_fr = 50
        self.window.frame_slider.setRange(0, 100)
        for button in self.window.transport_buttons:
            button.setEnabled(True)
        self.window.clip_range.setEnabled(True)
        self.window.clip_range.setRange(0, 100)
        self.window.clip_range.setValues(20, 80)
        self.window.current_tool = self.window.viewer_tool
        self.window._path_point_radius_scale = 1.0
        self.window._heat_map_enabled = False
        self.window.path_heat_map.setChecked(False)
        self.window.fig_dropdown.setCurrentText('Displacement')
        self.window._update_heat_map_availability()

    def tearDown(self):
        self.window._stop_playback()
        self.window._set_follow_object(None)
        self.window._set_pan_mode(False)

    def test_clip_range_orders_and_clamps_values(self):
        self.window.clip_range.setValues(120, -10)
        self.assertEqual(self.window.clip_range.lowerValue(), 0)
        self.assertEqual(self.window.clip_range.upperValue(), 100)

    def test_viewer_playback_uses_clip_bounds(self):
        self.assertEqual(self.window._playback_bounds(), (20, 80))
        self.window.frame_slider.setValue(90)
        self.window._toggle_playback(True)
        self.assertEqual(self.window.frame_slider.value(), 20)
        self.assertTrue(self.window.playback_timer.isActive())

        self.window.frame_slider.setValue(79)
        self.window._advance_playback()
        self.assertEqual(self.window.frame_slider.value(), 80)
        self.assertFalse(self.window.playback_timer.isActive())

    def test_rewind_and_fast_forward_stay_inside_clip(self):
        self.window.frame_slider.setValue(25)
        self.window._seek_by(-50)
        self.assertEqual(self.window.frame_slider.value(), 20)
        self.window._seek_by(500)
        self.assertEqual(self.window.frame_slider.value(), 80)

    def test_continuous_reverse_and_forward_speeds_stop_at_clip_bounds(self):
        self.window.frame_slider.setValue(24)
        self.window._start_playback(-4)
        self.assertEqual(self.window._playback_step, -4)
        self.assertTrue(self.window.reverse_faster_button.isChecked())
        self.assertFalse(self.window.forward_play_button.isChecked())
        self.window._advance_playback()
        self.assertEqual(self.window.frame_slider.value(), 20)
        self.assertFalse(self.window.playback_timer.isActive())
        self.assertTrue(self.window.pause_button.isChecked())

        self.window.frame_slider.setValue(77)
        self.window._start_playback(4)
        self.assertTrue(self.window.forward_faster_button.isChecked())
        self.window._advance_playback()
        self.assertEqual(self.window.frame_slider.value(), 80)
        self.assertFalse(self.window.playback_timer.isActive())

    def test_pcc_normal_play_reverse_and_pause_modes(self):
        self.window.frame_slider.setValue(50)
        self.window._start_playback(-1)
        self.assertTrue(self.window.reverse_play_button.isChecked())
        self.assertEqual(self.window._playback_step, -1)
        self.assertTrue(self.window.playback_timer.isActive())

        # The most recently pressed direction immediately replaces the old one.
        self.window._start_playback(1)
        self.assertTrue(self.window.forward_play_button.isChecked())
        self.assertFalse(self.window.reverse_play_button.isChecked())
        self.assertEqual(self.window._playback_step, 1)

        self.window._pause_playback()
        self.assertFalse(self.window.playback_timer.isActive())
        self.assertFalse(self.window._playback_active)
        self.assertTrue(self.window.pause_button.isChecked())

    def test_playback_timer_is_self_throttling_single_shot(self):
        self.assertTrue(self.window.playback_timer.isSingleShot())

        self.window.frame_slider.setValue(50)
        self.window._start_playback(1)
        self.assertTrue(self.window._playback_active)
        self.assertTrue(self.window.playback_timer.isActive())

        self.window._advance_playback()
        self.assertEqual(self.window.frame_slider.value(), 51)
        self.assertTrue(self.window._playback_active)
        self.assertTrue(self.window.playback_timer.isActive())

    def test_long_track_path_is_batched_into_two_scene_items(self):
        graph = self.window.graph
        graph.scene().clear()
        graph.xMax = 1920
        graph.yMax = 1080
        self.window._path_fade_enabled = False
        points = np.column_stack((
            np.linspace(0, 1919, 2000),
            np.linspace(0, 1079, 2000),
        ))

        self.window.on_draw_track_points('main_graph', points, '#ff0000', 0)

        scene_items = graph.scene().items()
        self.assertEqual(len(scene_items), 2)
        self.assertTrue(all(isinstance(item, QGraphicsPathItem) for item in scene_items))

    def test_path_settings_labels_and_point_radius_scale(self):
        self.assertIn(self.window.path_fade_button.text(), ('Path Settings', 'Path'))
        layout = self.window.path_fade_panel.layout()
        self.assertEqual(
            layout.labelForField(self.window.path_fade_transparency).text(),
            'Transparency',
        )
        self.assertEqual(
            layout.labelForField(self.window.path_fade_radius).text(),
            'Radius (0 = all)',
        )
        self.assertEqual(
            layout.labelForField(self.window.path_point_radius).text(),
            'Point Radius',
        )
        self.assertTrue(self.window.path_show_edge_detection.isChecked())
        self.assertTrue(self.window._show_edge_detection)
        self.assertFalse(self.window.path_heat_map.isChecked())
        self.assertTrue(self.window.path_heat_map.isEnabled())

        graph = self.window.graph
        graph.xMax = 1920
        graph.yMax = 1080
        self.window._path_fade_enabled = False
        point = np.array([[100.0, 100.0]])

        graph.scene().clear()
        self.window._path_point_radius_scale = 1.0
        self.window.on_draw_track_points('main_graph', point, '#ff0000', 0)
        normal_width = graph.scene().items()[0].path().boundingRect().width()

        graph.scene().clear()
        self.window._path_point_radius_scale = 2.0
        self.window.on_draw_track_points('main_graph', point, '#ff0000', 0)
        large_width = graph.scene().items()[0].path().boundingRect().width()

        self.assertAlmostEqual(large_width, normal_width * 2.0)

    def test_pan_and_follow_controls_are_available_in_the_track_viewer(self):
        self.assertEqual(self.window.viewer_pan_button.objectName(), 'viewer_pan_button')
        self.assertEqual(
            self.window.viewer_follow_button.objectName(),
            'viewer_follow_button',
        )
        self.assertFalse(self.window.viewer_pan_button.icon().isNull())
        self.assertFalse(self.window.viewer_follow_button.icon().isNull())
        self.assertIs(
            self.window.viewer_follow_button.menu(),
            self.window.viewer_follow_menu,
        )

        self.window._set_pan_mode(True)
        self.assertTrue(self.window.viewer_pan_button.isChecked())
        self.assertTrue(all(
            pane.graph._pan_enabled for pane in self.window.workspace_panes
        ))

    def test_follow_target_interpolates_gaps_and_disables_manual_pan(self):
        original_vm = self.window.vm
        original_graph = self.window.graph

        class CenterRecorder:
            def __init__(self):
                self.points = []

            def centerOn(self, point):
                self.points.append((point.x(), point.y()))

        recorder = CenterRecorder()
        try:
            self.window.vm = SimpleNamespace(
                active_frame=5,
                track_data={
                    7: {
                        'name': 'Falling marker',
                        'frames': np.array([0, 10]),
                        'points': np.array([[10.0, 20.0], [110.0, 70.0]]),
                    },
                },
            )
            self.window.graph = recorder
            self.window._set_pan_mode(True)
            self.window._set_follow_object(7)

            self.assertFalse(self.window._pan_mode_enabled)
            self.assertFalse(self.window.viewer_pan_button.isChecked())
            self.assertEqual(self.window._follow_object_id, 7)
            self.assertTrue(self.window.viewer_follow_button.isChecked())
            self.assertEqual(recorder.points[-1], (60.0, 45.0))

            self.window._rebuild_follow_menu()
            self.assertIn(
                'Point 7 · Falling marker',
                [action.text() for action in self.window.viewer_follow_menu.actions()],
            )
        finally:
            self.window._follow_object_id = None
            self.window.graph = original_graph
            self.window.vm = original_vm
            self.window._sync_follow_button()

    def test_heat_map_control_is_disabled_for_unsupported_graphs(self):
        self.window.fig_dropdown.setCurrentText('X-Speed')
        self.window._update_heat_map_availability()
        self.assertFalse(self.window.path_heat_map.isEnabled())
        self.assertIn(
            'total/X/Y displacement',
            self.window.path_heat_map.toolTip(),
        )

        self.window.fig_dropdown.setCurrentText('Speed')
        self.window._update_heat_map_availability()
        self.assertTrue(self.window.path_heat_map.isEnabled())
        self.window.path_heat_map.setChecked(True)

        self.window.fig_dropdown.setCurrentText('Y-Displacement')
        self.window._update_heat_map_availability()
        self.assertTrue(self.window.path_heat_map.isEnabled())
        self.assertTrue(self.window.path_heat_map.isChecked())

        self.window.fig_dropdown.setCurrentText('Angle')
        self.window._update_heat_map_availability()
        self.assertTrue(self.window.path_heat_map.isEnabled())
        self.assertTrue(self.window.path_heat_map.isChecked())

    def test_speed_heat_map_colors_lowest_green_and_highest_red(self):
        original_vm = self.window.vm
        original_mode = self.window.fig_dropdown.currentText()
        graph = self.window.graph
        points = np.column_stack((np.arange(6) * 10.0, np.arange(6) * 5.0))
        try:
            self.window.vm = SimpleNamespace(
                n_diff=2,
                track_data={
                    0: {
                        'points': points,
                        'Speed': np.array([0.0, 10.0, 20.0, 30.0]),
                    },
                },
            )
            self.window.fig_dropdown.setCurrentText('Speed')
            self.window._heat_map_enabled = True
            self.window._path_fade_enabled = False

            normalized = self.window._heat_map_values_for_track(0, len(points))
            np.testing.assert_allclose(
                normalized,
                [0.0, 0.0, 1.0 / 3.0, 2.0 / 3.0, 1.0, 1.0],
            )

            graph.scene().clear()
            graph.xMax = 1920
            graph.yMax = 1080
            self.window.on_draw_track_points(
                'main_graph', points, '#3366ff', 0
            )
            dot_colors = {
                item.brush().color().name()
                for item in graph.scene().items()
                if isinstance(item, QGraphicsPathItem)
                and item.brush().style() != simplemeas_ui.Qt.BrushStyle.NoBrush
            }
            self.assertIn('#00ff00', dot_colors)
            self.assertIn('#ff0000', dot_colors)
            self.assertGreaterEqual(len(dot_colors), 4)
        finally:
            graph.scene().clear()
            self.window.vm = original_vm
            self.window.fig_dropdown.setCurrentText(original_mode)
            self.window._heat_map_enabled = False

    def test_edge_detection_toggle_hides_only_hybrid_fixture_graphics(self):
        original_vm = self.window.vm
        original_visibility = self.window._show_edge_detection
        graph = self.window.graph
        try:
            self.window.vm = SimpleNamespace(
                active_object=0,
                active_frame=0,
                _graph='main_graph',
                transformed_img=np.full((120, 160), 50, dtype=np.uint16),
                track_data={
                    0: {
                        'tracking_method': simplemeas_ui.HYBRID_TRACKING_METHOD,
                        'frames': np.array([0]),
                        'points': np.array([[80.0, 60.0]]),
                        'angles': np.array([0.0]),
                        'anchor_frame': 0,
                        'template_offset': (0.0, 0.0),
                        'edge_threshold': 0.30,
                        'color': '#00ff00',
                    },
                },
            )
            graph.scene().clear()
            self.window._show_edge_detection = False
            self.window.on_draw_roi((31, 31), 0, 'template')
            self.window.on_draw_roi((101, 101), 0, 'search_area')
            self.assertEqual(graph.scene().items(), [])
            self.window.on_draw_track_points(
                'main_graph', np.array([[80.0, 60.0]]), '#00ff00', 0
            )
            self.assertTrue(any(
                isinstance(item, QGraphicsPathItem)
                for item in graph.scene().items()
            ))

            graph.scene().clear()
            self.window._show_edge_detection = True
            self.window.on_draw_roi((31, 31), 0, 'template')
            self.assertTrue(any(
                item.data(0) == 'template_0'
                for item in graph.scene().items()
            ))
        finally:
            graph.scene().clear()
            self.window.vm = original_vm
            self.window._show_edge_detection = original_visibility

    def test_pcc_frame_buttons_pause_and_move_exactly_one_frame(self):
        self.window.frame_slider.setValue(50)
        self.window._start_playback(4)
        self.window._step_one_frame(-1)
        self.assertEqual(self.window.frame_slider.value(), 49)
        self.assertFalse(self.window.playback_timer.isActive())
        self.assertTrue(self.window.pause_button.isChecked())

        self.window._step_one_frame(1)
        self.assertEqual(self.window.frame_slider.value(), 50)
        self.assertTrue(self.window.pause_button.isChecked())

    def test_pcc_cluster_has_exactly_seven_controls(self):
        self.assertEqual(len(self.window.transport_buttons), 7)
        self.assertEqual(
            self.window.transport_buttons,
            [
                self.window.reverse_play_button,
                self.window.pause_button,
                self.window.forward_play_button,
                self.window.reverse_faster_button,
                self.window.previous_frame_button,
                self.window.next_frame_button,
                self.window.forward_faster_button,
            ],
        )

    def test_tracking_help_button_is_available_beside_add_object(self):
        self.assertEqual(self.window.tracking_help_button.text(), '?')
        self.assertIn('tracking method', self.window.tracking_help_button.toolTip())
        self.assertEqual(self.window.hybrid_search_multiplier.value(), 1.5)

    def test_seek_bar_keeps_endpoints_and_slider_below_video(self):
        layout=self.window.seek_track.layout()
        self.assertIs(layout.itemAt(0).widget(),self.window.frame_first_button)
        self.assertIs(layout.itemAt(1).widget(),self.window.frame_slider)
        self.assertIs(layout.itemAt(2).widget(),self.window.frame_last_button)
        actions=self.window.seek_actions.layout()
        self.assertIs(actions.itemAt(0).widget(),self.window.group_playback_toggle)
        self.assertIs(actions.itemAt(1).widget(), self.window.video_tools_back)
        self.assertTrue(self.window.video_tools_back.isHidden())
        self.assertIs(actions.itemAt(2).widget(), self.window.smooth_playback.button)
        self.assertIs(actions.itemAt(3).widget(), self.window.transport_toggle)

    def test_current_frame_label_stays_in_playback_header(self):
        self.window.resize(1200, 800)
        simplemeas_ui.QWidget.show(self.window)
        self.addCleanup(self.window.hide)
        self.app.processEvents()
        self.window.frame_slider.setValue(50)
        self.window.update_active_frame(50)
        badge = self.window.active_frame_label
        card = self.window.playback_card
        self.assertIs(badge.parentWidget(), card)
        self.assertTrue(card.rect().contains(badge.geometry()))
        self.assertLessEqual(card.width(),280)
        self.assertLessEqual(card.height(),80)
        self.assertEqual(badge.text(), 'Frame 0')
        # The readout belongs to its workflow and cannot float over other tabs.
        card.hide()
        self.assertFalse(badge.isVisible())
        card.show()

    def test_scrubber_endpoint_buttons_ignore_viewer_clip(self):
        self.window.frame_slider.setValue(50)
        self.window._jump_to_first_frame()
        self.assertEqual(self.window.frame_slider.value(), 0)
        self.window._jump_to_last_frame()
        self.assertEqual(self.window.frame_slider.value(), 100)

    def test_scrubber_endpoint_icons_are_white(self):
        first_image = self.window.frame_first_button.icon().pixmap(24, 24).toImage()
        last_image = self.window.frame_last_button.icon().pixmap(24, 24).toImage()
        self.assertGreater(first_image.pixelColor(6, 12).lightness(), 240)
        self.assertGreater(last_image.pixelColor(17, 12).lightness(), 240)

    def test_path_fade_uses_checked_objects_and_live_values(self):
        original_vm = self.window.vm
        try:
            self.window.vm = SimpleNamespace(
                active_frame=10,
                track_data={
                    0: {
                        'enabled': True,
                        'frames': np.array([10]),
                        'points': np.array([[100.0, 100.0]]),
                    },
                    1: {
                        'enabled': False,
                        'frames': np.array([10]),
                        'points': np.array([[500.0, 500.0]]),
                    },
                },
            )
            self.window._path_fade_enabled = True
            self.window._path_fade_transparency = 70
            self.window._path_fade_radius = 80
            centers = self.window._fade_reference_points()

            self.assertEqual(centers.tolist(), [[100.0, 100.0]])
            self.assertEqual(
                self.window._track_path_alpha((110.0, 100.0), 0, centers),
                77,
            )
            self.assertEqual(
                self.window._track_path_alpha((190.0, 100.0), 0, centers),
                255,
            )
            self.window._path_fade_transparency = 40
            self.window._path_fade_radius = 10
            self.assertEqual(
                self.window._track_path_alpha((110.0, 100.0), 0, centers),
                153,
            )
        finally:
            self.window.vm = original_vm

    def test_checked_object_previews_fill_two_columns(self):
        preview_window = simplemeas_ui.MainWindow()
        preview_window.setParent(self.window)
        preview_window.vm = SimpleNamespace(
            active_frame=0,
            track_data={
                object_id: {
                    'enabled': object_id != 3,
                    'name': f'Fixture {object_id}',
                    'frames': np.array([0]),
                    'points': np.array([[10.0 + object_id, 20.0]]),
                }
                for object_id in range(4)
            },
        )

        preview_window._sync_object_preview_grid()

        self.assertEqual(preview_window._preview_object_order, [0, 1, 2])
        self.assertIs(
            preview_window.preview_grid_layout.itemAtPosition(0, 0).widget(),
            preview_window._preview_tiles[0],
        )
        self.assertIs(
            preview_window.preview_grid_layout.itemAtPosition(0, 1).widget(),
            preview_window._preview_tiles[1],
        )
        self.assertIs(
            preview_window.preview_grid_layout.itemAtPosition(1, 0).widget(),
            preview_window._preview_tiles[2],
        )
        self.assertEqual(
            preview_window._preview_tiles[2].name_label.text(), 'Fixture 2'
        )
        preview_window.deleteLater()

    def test_right_details_panel_collapses_and_opens_only_when_requested(self):
        self.window._collapse_details()
        self.assertTrue(self.window.main_tab.isHidden())
        self.window._ensure_details_panel_open()
        self.assertTrue(self.window.main_tab.isHidden())
        self.window._ensure_details_panel_open(force=True)
        self.assertFalse(self.window.main_tab.isHidden())
        self.assertTrue(self.window.tab_splitter.isCollapsible(1))
        self.assertEqual(self.window.main_tab.minimumWidth(), 0)
        self.window._collapse_details()

    def test_measurement_tools_use_full_timeline(self):
        self.window.current_tool = self.window.two_pt_tool
        self.assertEqual(self.window._playback_bounds(), (0, 100))
        self.window.frame_slider.setValue(95)
        self.window._seek_by(10)
        self.assertEqual(self.window.frame_slider.value(), 100)

    def test_mark_in_out_and_reset(self):
        self.window.frame_slider.setValue(35)
        self.window._set_clip_in()
        self.assertEqual(self.window.clip_range.lowerValue(), 35)
        self.window.frame_slider.setValue(65)
        self.window._set_clip_out()
        self.assertEqual(self.window.clip_range.upperValue(), 65)
        self.window._reset_clip_range()
        self.assertEqual(
            (self.window.clip_range.lowerValue(), self.window.clip_range.upperValue()),
            (0, 100),
        )

    def test_viewer_keeps_details_collapsed_and_restores_analysis_graphs(self):
        self.window._collapse_details()
        self.window._set_viewer_controls_visible(True)
        self.assertTrue(self.window.viewer_controls.isHidden())
        self.assertFalse(self.window.viewer_side_tools.isHidden())
        self.assertFalse(self.window.pcc_transport_controls.isHidden())
        self.assertTrue(self.window.status_toolbar.isHidden())
        self.assertTrue(self.window.main_tab.isHidden())

        self.window.current_tool=self.window.track_tool
        self.window._set_viewer_controls_visible(False)
        self.assertTrue(self.window.viewer_controls.isHidden())
        self.assertFalse(self.window.pcc_transport_controls.isHidden())
        self.assertTrue(self.window.status_toolbar.isHidden())  # Empty graph stays tucked away.
        self.window._set_graphs_open(True)
        self.assertFalse(self.window.status_toolbar.isHidden())
        self.assertTrue(self.window.main_tab.isHidden())

    def test_visible_tracking_setup_uses_the_right_clicked_object(self):
        class FakeAutoDialog:
            def __init__(self):
                self.start_frame = None
                self.end_frame = None
                self.refreshes = []
                self.shown = False
                self.raised = False
                self.activated = False

            def refresh_params(self, **kwargs):
                self.refreshes.append(kwargs)

            def set_start_frame(self, value):
                self.start_frame = value

            def set_end_frame(self, value):
                self.end_frame = value

            def showNormal(self):
                self.shown = True

            def raise_(self):
                self.raised = True

            def activateWindow(self):
                self.activated = True

        class FakeVM:
            track_type = 'Auto'
            active_object = 7
            track_data = {
                7: {
                    'start': 5,
                    'end': 60,
                    'tpl_rng': (19, 19),
                    'search_area': (45, 45),
                    'subpixel_size': '1.0 pix',
                    'subpixel_type': 'Cubic',
                    'frames_enable': True,
                    'search_area_enable': True,
                    'tpl_rng_enable': True,
                    'update_template_enable': False,
                    'acceptable_score': 0.5,
                    'tpl_score': 0.8,
                    'name': 'First object',
                },
                42: {
                    'start': 10,
                    'end': 70,
                    'tpl_rng': (21, 21),
                    'search_area': (51, 51),
                    'subpixel_size': '1.0 pix',
                    'subpixel_type': 'Cubic',
                    'frames_enable': True,
                    'search_area_enable': True,
                    'tpl_rng_enable': True,
                    'update_template_enable': False,
                    'acceptable_score': 0.5,
                    'tpl_score': 0.8,
                    'name': 'Right-click target',
                },
            }

        original_vm = getattr(self.window, 'vm', None)
        original_auto = self.window.auto
        original_set_point_table = self.window._set_point_table
        original_guide=self.window._begin_guided_tracking
        guided=[];self.window._begin_guided_tracking=lambda method,object_id:guided.append(object_id)
        try:
            fake_auto = FakeAutoDialog()
            self.window.vm = FakeVM()
            self.window.auto = fake_auto
            self.window._set_point_table = lambda track_data, selected_id: None
            self.window.track_table.setRowCount(2)
            self.window.first_fr = -50

            self.window.launch_autotrack_dialog(1, 0)

            self.assertEqual(self.window.vm.active_object, 42)
            panel = self.window.tracking_setup
            self.assertEqual(guided[-1],42)
            self.assertEqual(panel.controls['start'].value(), 10)
            self.assertEqual(panel.controls['end'].value(), 70)
            self.assertEqual(panel.controls['name'].text(), 'Right-click target')
            self.assertFalse(fake_auto.shown)

            # Reuse the visible setup panel for another object.
            self.window.launch_autotrack_dialog(0, 0)
            self.assertEqual(self.window.vm.active_object, 7)
            self.assertEqual(panel.controls['end'].value(), 60)
            self.assertEqual(panel.controls['name'].text(), 'First object')
        finally:
            self.window.vm = original_vm
            self.window.auto = original_auto
            self.window._set_point_table = original_set_point_table
            self.window._begin_guided_tracking=original_guide


if __name__ == '__main__':
    unittest.main()
