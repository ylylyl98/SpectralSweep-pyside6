from __future__ import annotations

import os

import numpy as np
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QRectF

from tests.quick_helpers import drain_qt_deletions, quick_application
from ui.power_sweep_panel import PowerSweepPanel
from ui.quick_scientific_plot import ScientificPlotItem


@pytest.mark.parametrize("quick", [False, True])
def test_motion_preview_displays_full_sensor_then_1d(quick):
    app = quick_application()
    original = app.property("spectralQuick")
    app.setProperty("spectralQuick", quick)
    panel = PowerSweepPanel()
    try:
        wavelengths = 700. + np.arange(1024) * 0.25
        counts = np.arange(256 * 1024, dtype=float).reshape(256, 1024)
        panel._on_spectrum(wavelengths, counts[0])
        panel._set_plot_axis_unit("pixel")
        assert panel._sensor_image_view is None
        panel._on_spectrum(wavelengths, counts)
        assert panel._sensor_image.view.getAxis("bottom").labelText == "Pixel"
        panel._set_plot_axis_unit("nm")

        heatmap = panel._sensor_image
        assert panel._spectrum_stack.currentWidget() is heatmap
        assert heatmap.view.getAxis("bottom").labelText == "Wavelength"
        assert heatmap.view.getAxis("left").labelText == "Detector row"
        np.testing.assert_array_equal(heatmap.image.T, counts)

        bounds = (heatmap.model.image_rect if quick else
                  heatmap.getImageItem().mapRectToParent(heatmap.getImageItem().boundingRect()))
        assert bounds == QRectF(699.875, 0.5, 256., 256.)

        panel._on_spectrum(wavelengths, counts[0])
        assert panel._spectrum_stack.currentWidget() is panel._plot
        x, y = panel._curve.getData()
        np.testing.assert_array_equal(x, wavelengths)
        np.testing.assert_array_equal(y, counts[0])
    finally:
        panel._parse_timer.stop()
        panel.close()
        panel.deleteLater()
        drain_qt_deletions()
        app.setProperty("spectralQuick", original)


@pytest.mark.parametrize("quick", [False, True])
def test_motion_preview_uses_calibration_for_ticks_and_cursor_without_resampling(quick):
    app = quick_application()
    original = app.property("spectralQuick")
    app.setProperty("spectralQuick", quick)
    panel = PowerSweepPanel()
    try:
        counts = np.arange(12., dtype=float).reshape(3, 4)
        heatmap = panel._sensor_image
        panel._on_spectrum(np.array([700., 702., 720., 730.]), counts)
        np.testing.assert_array_equal(heatmap.image.T, counts)
        if quick:
            renderer = ScientificPlotItem()
            renderer.plotModel = heatmap.model
            renderer.setWidth(640)
            renderer.setHeight(400)
            heatmap.setRange(xRange=[695., 735.], yRange=[0.5, 3.5], padding=0)
            labels = lambda: [renderer._x_tick_label(value) for value in (710., 715.)]
        else:
            axis = heatmap.view.getAxis("bottom")
            labels = lambda: axis.tickStrings([710., 715.], 1., 5.)
        assert labels() == ["702", "711"]
        if quick:
            position = renderer.map_point(710., 2.)
            assert renderer.coordinatesAt(position.x(), position.y()) == "x = 702   y = 2"

        panel._on_spectrum(np.array([700., 710., 720., 730.]), counts)
        assert labels() == ["710", "715"]
    finally:
        panel._parse_timer.stop()
        panel.close()
        panel.deleteLater()
        drain_qt_deletions()
        app.setProperty("spectralQuick", original)
