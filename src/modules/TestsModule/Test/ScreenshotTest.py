import shutil
import tempfile
from pathlib import Path
from unittest.mock import patch

import qt
import slicer
from commons.screenshot.Screenshot import ScreenshotWidget
from commons.slicer.helpers import tryGetNode
from commons.slicer_utils import LTracePluginTest
from commons.slicer.tests.utils import load_project, wait, process_events, loadEnvironmentByName
from commons.slicer import helpers

SCREENSHOT_PROJECT_FILE = Path(__file__).parent / "Resources" / "SCREENSHOT" / "SCREENSHOT.mrml"


class ScreenshotTest(LTracePluginTest):
    def run_screenshot(self, option: str) -> None:
        screenshotWidget = ScreenshotWidget()
        viewComboBox = screenshotWidget.viewCombobox
        viewComboBox.setCurrentIndex(0)
        viewComboBox.setCurrentText(option)
        process_events()

        fileName = option.replace(" ", "_")
        filePath = self.tempDirectory / f"{fileName}.png"
        with patch("qt.QFileDialog.getSaveFileName") as mockTempPath:
            mockTempPath.return_value = filePath.as_posix()
            with patch("commons.screenshot.Screenshot.ScreenshotWidget.accept") as mockAccept:
                mockAccept.return_value = None
                screenshotWidget.onSaveAs()

        process_events()
        assert filePath.exists(), f"Expected {filePath} to exist, but was not found"

    def post_setup(self) -> None:
        self.tempDirectory = Path(tempfile.TemporaryDirectory().name)
        self.tempDirectory.mkdir(parents=True, exist_ok=True)

    def tear_down(self) -> None:
        shutil.rmtree(self.tempDirectory, onexc=helpers.make_directory_writable)

    def test_views_options(self):
        """
        Tests widget expected behavior, asserting counts of available option and widget enabled options update
        """
        loadEnvironmentByName("Well Logs")

        # Load a project with a view
        load_project(project_file_path=SCREENSHOT_PROJECT_FILE)
        wait(1)  # Wait imagelog load views with volume

        table = tryGetNode("TEST_TABLE")

        ImageLogDataWidget = slicer.modules.ImageLogDataWidget
        ImageLogDataWidget.addView()
        ImageLogDataWidget.logic.primaryNodeChanged(1, table)  # Add graphic to imagelog view
        ImageLogDataWidget.logic.refreshViews()
        wait(1)  # Wait for view to load change

        screenshotWidget = ScreenshotWidget()
        viewComboBox = screenshotWidget.viewCombobox
        viewComboBox.setCurrentIndex(0)
        viewComboBox.setCurrentText(table.GetName())
        process_events()

        assert viewComboBox.count == 8, f"Expected 8 itens, but got {viewComboBox.count}"

        screenshotOptions = screenshotWidget.FIXED_OPTIONS + ["TEST_VOLUME", "TEST_TABLE"]

        for index in range(0, viewComboBox.count):
            assert viewComboBox.itemText(index) in screenshotOptions, (
                f"Expected {viewComboBox.itemText(index)} to be in {screenshotOptions}"
            )

        assert screenshotWidget.annotationsOptionsWidget.enabled is False, (
            f"Expected to be False, but got {screenshotWidget.annotationsOptionsWidget.enabled}"
        )

    def test_export_graphic_view(self):
        """
        Tests ImageLog Graphic View Screenshot Export
        """
        loadEnvironmentByName("Well Logs")

        load_project(project_file_path=SCREENSHOT_PROJECT_FILE)
        wait(1)

        table = tryGetNode("TEST_TABLE")

        ImageLogDataWidget = slicer.modules.ImageLogDataWidget
        ImageLogDataWidget.logic.primaryNodeChanged(0, table)
        ImageLogDataWidget.logic.refreshViews()
        wait(1)

        self.run_screenshot(table.GetName())

    def test_export_slice_view(self):
        """
        Tests ImageLog Slice View Screenshot Export
        """
        loadEnvironmentByName("Well Logs")

        load_project(project_file_path=SCREENSHOT_PROJECT_FILE)
        wait(1)

        self.run_screenshot("TEST_VOLUME")

    def test_export_3D_view(self):
        """
        Tests Slicer 3D View Screenshot Export
        """
        load_project(project_file_path=SCREENSHOT_PROJECT_FILE)
        wait(1)

        self.run_screenshot("3D View")

    def run_view_group_screenshot(self, option: str, expectedSuffixes: list, expectedGrid: tuple, layout=None) -> None:
        load_project(project_file_path=SCREENSHOT_PROJECT_FILE)
        wait(1)
        if layout is not None:
            slicer.app.layoutManager().setLayout(layout)
            process_events()

        self.run_screenshot(option)

        fileName = option.replace(" ", "_")
        viewImages = []
        for suffix in expectedSuffixes:
            viewFile = self.tempDirectory / f"{fileName}_{suffix}.png"
            assert viewFile.exists(), f"Expected {viewFile} to exist, but was not found"
            viewImages.append(qt.QImage(viewFile.as_posix()))

        mosaic = qt.QImage((self.tempDirectory / f"{fileName}.png").as_posix())
        assert not mosaic.isNull(), "Mosaic image could not be loaded"

        columns, rows = expectedGrid
        expectedWidth = max(image.width() for image in viewImages) * columns
        expectedHeight = max(image.height() for image in viewImages) * rows
        assert (mosaic.width(), mosaic.height()) == (expectedWidth, expectedHeight), (
            f"Expected a {expectedWidth}x{expectedHeight} mosaic, but got {mosaic.width()}x{mosaic.height()}"
        )

    def test_export_all_views(self):
        """
        Tests capturing the 3D and 2D slice views into separate images plus a 2x2 mosaic
        """
        self.run_view_group_screenshot(ScreenshotWidget.ALL_VIEWS_OPTION, ["Red", "3D", "Green", "Yellow"], (2, 2))

    def test_export_all_2d_slices(self):
        """
        Tests capturing the 2D slice views into separate images plus a 1x3 mosaic
        """
        self.run_view_group_screenshot(ScreenshotWidget.ALL_SLICES_OPTION, ["Red", "Green", "Yellow"], (3, 1))

    def test_export_view_group_restores_layout(self):
        """
        Tests that a layout missing some views is temporarily switched and then restored
        """
        redOnlyLayout = slicer.vtkMRMLLayoutNode.SlicerLayoutOneUpRedSliceView
        self.run_view_group_screenshot(
            ScreenshotWidget.ALL_VIEWS_OPTION, ["Red", "3D", "Green", "Yellow"], (2, 2), layout=redOnlyLayout
        )

        layoutManager = slicer.app.layoutManager()

        assert layoutManager.layout == redOnlyLayout, (
            f"Expected the Red-only layout to be restored, but got {layoutManager.layout}"
        )

    def test_export_view_group_declines_overwrite(self):
        """
        Tests that declining to replace an existing per-view file aborts the capture without writing anything
        """
        load_project(project_file_path=SCREENSHOT_PROJECT_FILE)
        wait(1)

        option = ScreenshotWidget.ALL_SLICES_OPTION
        fileName = option.replace(" ", "_")
        filePath = self.tempDirectory / f"{fileName}.png"
        filePath.write_bytes(b"existing")
        existingViewFile = self.tempDirectory / f"{fileName}_Red.png"
        existingViewFile.write_bytes(b"existing")

        screenshotWidget = ScreenshotWidget()
        screenshotWidget.viewCombobox.setCurrentText(option)
        process_events()

        with patch("qt.QFileDialog.getSaveFileName", return_value=filePath.as_posix()):
            with patch("slicer.util.confirmYesNoDisplay", return_value=False) as mockConfirm:
                with patch("commons.screenshot.Screenshot.ScreenshotWidget.accept") as mockAccept:
                    screenshotWidget.onSaveAs()

        process_events()
        assert mockConfirm.call_count == 1, f"Expected one confirmation, but got {mockConfirm.call_count}"
        message = mockConfirm.call_args.args[0]
        for existingFile in (filePath, existingViewFile):
            assert existingFile.name in message, f"Expected {existingFile.name} to be listed in: {message}"
        assert not mockAccept.called, "The dialog should stay open when the overwrite is declined"
        assert filePath.read_bytes() == b"existing", "The existing mosaic file should not be replaced"
        assert existingViewFile.read_bytes() == b"existing", "The existing view file should not be replaced"
