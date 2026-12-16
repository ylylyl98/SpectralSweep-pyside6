import os
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtTest import QSignalSpy
from utils.motion_conditions import sequence_preview
from PySide6.QtWidgets import QApplication, QDialog

from ui.power_sweep_panel import PowerSweepPanel


class MotionConditionPanelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def panel(self):
        panel = PowerSweepPanel()
        panel.show()
        self.app.processEvents()
        self.addCleanup(panel.close)
        self.addCleanup(panel._parse_timer.stop)
        return panel

    def _conditions(self, panel):
        panel._conditions_grp.setChecked(True)
        panel._condition_editor.setEnabled(True)
        panel._condition_editor.mode.setCurrentIndex(1)
        panel._condition_editor.a.setText("1, 2")
        panel._condition_editor.b.setText("0")
        panel._condition_editor.add_batch()
        panel._pos_input.setText("0, 1")
        panel._update_position_preview()

    def test_summary_is_one_compact_line_and_tracks_position_count(self):
        panel = self.panel()
        self._conditions(panel)
        self.assertIn("2 sweeps × 2 points = 4 spectra", panel._condition_preview_lbl.text())
        self.assertEqual(panel._condition_preview_lbl.text().count("\n"), 0)
        panel._pos_input.setText("0")
        panel._update_position_preview()
        self.assertIn("2 sweeps × 1 points = 2 spectra", panel._condition_preview_lbl.text())

    def test_summary_counts_large_plan_without_expanding_rows(self):
        panel = self.panel()
        self._conditions(panel)
        editor = panel._condition_editor
        with patch.object(editor, "sequence", side_effect=AssertionError("expanded summary")):
            editor.rot1_plan.setText("(1, 100, 1)")
            editor.repeats.setValue(500)
            editor.table.item(0, 1).setText("edited")
            self.assertIn("100000 sweeps × 2 points = 200000 spectra", panel._condition_preview_lbl.text())
            editor.repeats.setValue(501)
            self.assertIn("Expanded sequence exceeds 100000 entries", panel._condition_preview_lbl.text())

    def test_position_edits_reuse_rotation_count_until_the_plan_changes(self):
        panel = self.panel()
        self._conditions(panel)
        editor = panel._condition_editor
        editor.rot1_plan.setText("(1, 100, 1)")
        with patch.object(editor, "rotation_plans", wraps=editor.rotation_plans) as parse:
            panel._pos_input.setText("[1, 2, 3]")
            panel._update_position_preview()
            self.assertIn("200 sweeps × 3 points = 600 spectra", panel._condition_preview_lbl.text())
            parse.assert_not_called()
            editor.set_inner_sweep_axis("rot1")
            parse.assert_called_once_with()
            self.assertIn("2 sweeps × 3 points = 6 spectra", panel._condition_preview_lbl.text())

    def test_axis_typing_batches_refresh_and_preview_reads_latest_values(self):
        panel = self.panel()
        self._conditions(panel)
        changes = QSignalSpy(panel.position_preview_changed)
        for edit in panel._axis_value_edits.values():
            edit.setText("[1, 2]")
            edit.setText("[1, 2, 3]")
        self.assertEqual(changes.count(), 0)
        self.assertTrue(panel._parse_timer.isActive())
        *_, rows = panel._planned_condition_sequence()
        self.assertFalse(panel._parse_timer.isActive())
        self.assertEqual(changes.count(), 1)
        self.assertEqual(rows[0]["point_count"], 3)
        panel._pos_input.setText("bad")
        self.assertTrue(changes.wait(1500))
        self.assertEqual(changes.count(), 2)
        self.assertEqual(panel._positions.size, 0)

    def test_summary_reuses_validation_and_rechecks_edited_and_disabled_rows(self):
        panel = self.panel()
        self._conditions(panel)
        editor = panel._condition_editor
        with patch.object(editor, "_read_row", wraps=editor._read_row) as read:
            editor.repeats.setValue(3)
            editor.rot1_plan.setText("[1, 2]")
            panel._update_position_preview()
            read.assert_not_called()
            editor.table.item(1, 0).setCheckState(Qt.CheckState.Unchecked)
            read.assert_called_once_with(1)
            self.assertIn("6 sweeps", panel._condition_preview_lbl.text())
            editor.table.item(1, 4).setText("invalid")
            self.assertIn("Condition row 2", panel._condition_preview_lbl.text())
            editor.table.item(1, 4).setText("2")
            self.assertIn("6 sweeps", panel._condition_preview_lbl.text())
            self.assertTrue(all(call.args == (1,) for call in read.call_args_list))
        with patch.object(editor, "conditions", wraps=editor.conditions) as validate:
            panel._planned_condition_sequence()
            validate.assert_called_once_with()

    def test_summary_tracks_blocked_swaps_undo_and_voltage_limit(self):
        panel = self.panel()
        self._conditions(panel)
        editor = panel._condition_editor
        editor.table.item(0, 0).setCheckState(Qt.CheckState.Unchecked)
        editor.table.selectRow(0)
        editor.reorder(1)
        editor.table.item(1, 0).setCheckState(Qt.CheckState.Checked)
        self.assertEqual(editor.preview_condition_count(), 2)
        editor.undo_add()
        self.assertEqual(editor.preview_condition_count(), 1)
        with patch.object(editor, "_configured_voltage_limit", 1.5):
            with self.assertRaisesRegex(ValueError, "compliance"):
                editor.preview_condition_count()
        self.assertEqual(editor.preview_condition_count(), len(editor.conditions()))

    def test_run_formats_only_visible_rows_and_keeps_all_worker_entries(self):
        panel = self.panel()
        self._conditions(panel)
        panel._condition_editor.rot1_plan.setText("[2, 4]")
        panel._condition_editor.repeats.setValue(10)
        panel._apply_gates_chk.setChecked(True)
        panel._devid_edit.setText("sample")
        panel._pos_input.setText("[3, 4, 5]")
        with (patch.object(panel, "_validate", return_value=True),
              patch.object(panel, "_start_sweep") as start,
              patch("ui.power_sweep_panel.QMessageBox.critical") as error,
              patch("ui.power_sweep_panel.sequence_preview", wraps=sequence_preview) as preview):
            panel._on_run()
            error.assert_not_called()
            self.assertEqual(len(preview.call_args.args[0]), 24)
            self.assertIn("16 more", panel._condition_preview_lbl.text())
            params = start.call_args.args[0]
            self.assertEqual(params["positions"].tolist(), [3., 4., 5.])
            sequence = params["condition_sequence"]
            self.assertEqual(len(sequence), 40)
            panel._custom_condition_sequence = [sequence[-1], sequence[2]]
            with patch("ui.power_sweep_panel.expand_sequence") as expand:
                panel._on_run()
                expand.assert_not_called()
                self.assertEqual(start.call_args.args[0]["condition_sequence"], [sequence[-1], sequence[2]])
            for invalid in ({"condition_index": 2}, {"repeat": "invalid"}, {"rot1_index": 2}):
                panel._custom_condition_sequence = sequence[:24] + [dict(sequence[-1], **invalid)]
                start.reset_mock()
                error.reset_mock()
                panel._on_run()
                start.assert_not_called()
                error.assert_called_once()

    def test_inner_axis_excludes_outer_plan_and_restores_it_on_switch(self):
        panel = self.panel()
        self._conditions(panel)
        editor = panel._condition_editor
        editor.rot1_plan.setText("[10, 20]")
        editor.rot2_plan.setText("[30, 40]")
        for axis, other in (("rot1", "rot2"), ("rot2", "rot1")):
            panel._motion_buttons[axis].click()
            plans = editor.rotation_plans()
            self.assertEqual(plans[axis]["values"], [])
            self.assertEqual(len(plans[other]["values"]), 2)
            self.assertFalse(editor._selected_rotation_edit(axis).isEnabled())
            self.assertTrue(editor._selected_rotation_edit(other).isEnabled())
        panel._motion_buttons["stage"].click()
        self.assertEqual(editor.rotation_plans()["rot1"]["values"], [10.0, 20.0])
        self.assertEqual(editor.rotation_plans()["rot2"]["values"], [30.0, 40.0])

    def test_preview_handler_reorders_actual_dialog_rows_and_state_roundtrips(self):
        panel = self.panel()
        self._conditions(panel)
        captured = {}

        class FakeDialog:
            Accepted = QDialog.DialogCode.Accepted

            def __init__(self, rows, **kwargs):
                captured.setdefault("calls", []).append(rows)
                self.rows = rows

            def exec(self):
                return QDialog.DialogCode.Accepted

            def deleteLater(self):
                pass

            def result_indices(self):
                # Choose only the second planned source on the first open;
                # subsequent opens return the dialog's checked rows.
                if len(captured["calls"]) == 1:
                    return [self.rows[1]["_source_index"]]
                return [row["_source_index"] for row in self.rows if row.get("enabled", True)]

        with patch("ui.power_sweep_panel.MotionSequencePreviewDialog", FakeDialog):
            panel._show_condition_preview()
            self.assertEqual([row["condition_index"] for row in panel._custom_condition_sequence], [1])
            panel._show_condition_preview()
        reopened = captured["calls"][1]
        self.assertEqual([row["_source_index"] for row in reopened], [1, 0])
        self.assertEqual([row["enabled"] for row in reopened], [True, False])
        self.assertEqual(reopened[0]["condition_index"], 2)
        self.assertIn("custom selection", panel._condition_preview_lbl.text())
        state = panel.capture_session_state()
        restored = self.panel()
        restored.restore_session_state(state)
        self.assertEqual([row["condition_index"] for row in restored._custom_condition_sequence], [1])

    def test_invalid_stage_values_show_zero_sequence_count(self):
        panel = self.panel()
        panel._conditions_grp.setChecked(True)
        panel._condition_editor.setEnabled(True)
        panel._condition_editor.add_row()
        panel._pos_input.setText("not a stage value")
        panel._update_position_preview()
        self.assertIn("0 sweeps × 0 points = 0 spectra", panel._condition_preview_lbl.text())
        self.assertEqual(panel._positions.size, 0)

    def test_power_input_labels_follow_visibility_without_duplicate_condition_inputs(self):
        panel = self.panel()
        self.assertFalse(hasattr(panel, "_condition_a_edit"))
        self.assertFalse(hasattr(panel, "_condition_b_edit"))
        panel._input_mode.setCurrentIndex(panel._input_mode.findData("power"))
        panel._power_kind.setCurrentIndex(panel._power_kind.findData("list"))
        panel._update_power_input_visibility()
        self.assertTrue(panel._power_range_edit.isVisible())
        self.assertTrue(panel._motion_form.labelForField(panel._power_range_edit).isVisible())
        panel._input_mode.setCurrentIndex(panel._input_mode.findData("position"))
        panel._update_power_input_visibility()
        self.assertFalse(panel._power_range_edit.isVisible())
        self.assertFalse(panel._motion_form.labelForField(panel._power_range_edit).isVisible())

    def test_simple_mode_is_preserved_and_acquisition_locks_condition_editor(self):
        panel = self.panel()
        panel._conditions_grp.setChecked(True)
        panel._condition_editor.setEnabled(True)
        panel._sweep_busy = True
        panel._conditions_ui_was_enabled = panel._conditions_grp.isEnabled()
        panel._conditions_grp.setEnabled(False)
        self.assertFalse(panel._condition_editor.isEnabled())
        panel._sweep_busy = False
        panel._conditions_grp.setEnabled(True)
        panel._condition_editor.setEnabled(True)
        panel._conditions_grp.setChecked(False)
        state = panel.capture_session_state()
        restored = self.panel()
        restored.restore_session_state(state)
        self.assertFalse(restored._conditions_grp.isChecked())
        self.assertEqual(restored._condition_preview_lbl.text(), "Disabled")


if __name__ == "__main__":
    unittest.main()
