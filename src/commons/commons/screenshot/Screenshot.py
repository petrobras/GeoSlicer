from pathlib import Path

import qt
import slicer
import vtk
import pyqtgraph.exporters
import pyqtgraph as pg

from commons.slicer_utils import getResourcePath

GRAPHIC_VIEW_DATA = "GraphicViewData"
SLICE_VIEW_DATA = "SliceViewData"
THREED_VIEW_NAME = "3D View"


def _captureRenderWindow(renderWindow, isTransparent, fileName):
    renderWindow.Render()

    windowToImage = vtk.vtkWindowToImageFilter()
    if isTransparent:
        windowToImage.SetInputBufferTypeToRGBA()
    windowToImage.SetInput(renderWindow)

    writer = vtk.vtkPNGWriter()
    writer.SetFileName(fileName)
    writer.SetInputConnection(windowToImage.GetOutputPort())
    writer.Write()


def _capture3DView(isTransparent, fileName):
    view = slicer.app.layoutManager().threeDWidget(0).threeDView()
    renderWindow = view.renderWindow()

    if isTransparent:
        viewNode = view.mrmlViewNode()
        color = viewNode.GetBackgroundColor()
        color2 = viewNode.GetBackgroundColor2()
        alphaBitPlanes = renderWindow.GetAlphaBitPlanes()

        # Prepare views for capture with transparency
        viewNode.SetBackgroundColor(0, 0, 0)
        viewNode.SetBackgroundColor2(0, 0, 0)
        renderWindow.SetAlphaBitPlanes(1)

    _captureRenderWindow(renderWindow, isTransparent, fileName)

    if isTransparent:
        # Restore properties
        viewNode.SetBackgroundColor(color)
        viewNode.SetBackgroundColor2(color2)
        renderWindow.SetAlphaBitPlanes(alphaBitPlanes)


def _captureSliceView(sliceName, isTransparent, fileName):
    view = slicer.app.layoutManager().sliceWidget(sliceName).sliceView()
    renderWindow = view.renderWindow()

    if isTransparent:
        color = view.backgroundColor
        color2 = view.backgroundColor2
        alphaBitPlanes = renderWindow.GetAlphaBitPlanes()

        # Prepare views for capture with transparency
        view.setBackgroundColor(qt.QColor("black"))
        view.setBackgroundColor2(qt.QColor("black"))
        renderWindow.SetAlphaBitPlanes(1)

    _captureRenderWindow(renderWindow, isTransparent, fileName)

    if isTransparent:
        # Restore properties
        view.setBackgroundColor(color)
        view.setBackgroundColor2(color2)
        renderWindow.SetAlphaBitPlanes(alphaBitPlanes)


def _isViewShown(viewName):
    layoutManager = slicer.app.layoutManager()
    if viewName == THREED_VIEW_NAME:
        widget = layoutManager.threeDWidget(0) if layoutManager.threeDViewCount > 0 else None
    else:
        widget = layoutManager.sliceWidget(viewName)
    return widget is not None and widget.isVisible()


def _captureView(viewName, isTransparent, fileName):
    if viewName == THREED_VIEW_NAME:
        _capture3DView(isTransparent, fileName)
    else:
        _captureSliceView(viewName, isTransparent, fileName)


def _suffixedFileName(fileName, viewName):
    path = Path(fileName)
    suffix = viewName.replace(" View", "").replace(" ", "_")
    return str(path.with_name(f"{path.stem}_{suffix}{path.suffix}"))


def viewGroupFileNames(fileName, viewNames):
    """Return the files where each view of a group is saved, besides the mosaic saved at fileName."""
    return [_suffixedFileName(fileName, viewName) for viewName in viewNames]


def _buildMosaic(imageFiles, columns, isTransparent, fileName):
    """Compose the images into a grid, each one centered in a cell as large as the biggest image."""
    images = [qt.QImage(str(imageFile)) for imageFile in imageFiles]
    if any(image.isNull() for image in images):
        raise RuntimeError("Failed to load the captured views to build the mosaic.")

    cellWidth = max(image.width() for image in images)
    cellHeight = max(image.height() for image in images)
    rows = -(-len(images) // columns)

    mosaic = qt.QImage(cellWidth * columns, cellHeight * rows, qt.QImage.Format_ARGB32)
    mosaic.fill(qt.QColor(0, 0, 0, 0 if isTransparent else 255))

    painter = qt.QPainter(mosaic)
    for index, image in enumerate(images):
        row, column = divmod(index, columns)
        x = column * cellWidth + (cellWidth - image.width()) // 2
        y = row * cellHeight + (cellHeight - image.height()) // 2
        painter.drawImage(x, y, image)
    painter.end()

    if not mosaic.save(fileName, "PNG"):
        raise RuntimeError(f"Failed to save the screenshot to {fileName}.")


def _captureViewGroup(viewNames, columns, isTransparent, fileName):
    """Capture each view to '<name>_<view>.png' and compose them into a mosaic saved at fileName.

    If any of the views is not shown in the current layout, the Four-Up layout is used temporarily,
    since rendering a hidden view gives an invalid image.
    """
    layoutManager = slicer.app.layoutManager()
    previousLayout = layoutManager.layout
    switchLayout = not all(_isViewShown(viewName) for viewName in viewNames)
    if switchLayout:
        layoutManager.setLayout(slicer.vtkMRMLLayoutNode.SlicerLayoutFourUpView)
        slicer.app.processEvents()

    try:
        slicer.util.forceRenderAllViews()
        viewFiles = viewGroupFileNames(fileName, viewNames)
        for viewName, viewFile in zip(viewNames, viewFiles):
            _captureView(viewName, isTransparent, viewFile)
        _buildMosaic(viewFiles, columns, isTransparent, fileName)
    finally:
        if switchLayout:
            layoutManager.setLayout(previousLayout)
            slicer.app.processEvents()

    return viewFiles


def _captureGraphView(viewIdentifier, fileName):
    plotItem = slicer.util.getModuleWidget("ImageLogData").getGraphicViewPlotItem(viewIdentifier)
    if isinstance(plotItem, pg.PlotItem):
        exporter = pg.exporters.ImageExporter(plotItem.scene())
        exporter.export(fileName)


class ScreenshotWidget(qt.QDialog):
    VIEW_OPTION = ["Red", "Green", "Yellow"]
    THREED_VIEW_OPTION = THREED_VIEW_NAME
    ALL_VIEWS_OPTION = "All Views"
    ALL_SLICES_OPTION = "All 2D Slices"
    # Views of each group (row-major order) and the number of columns of its mosaic
    VIEW_GROUPS = {
        ALL_VIEWS_OPTION: (["Red", THREED_VIEW_OPTION, "Green", "Yellow"], 2),
        ALL_SLICES_OPTION: (VIEW_OPTION, 3),
    }
    FIXED_OPTIONS = [THREED_VIEW_OPTION] + VIEW_OPTION + [ALL_VIEWS_OPTION, ALL_SLICES_OPTION]
    FONT_ANNOTATION_INITIAL_VALUE = 12

    SETTINGS_NAME = "ScreenShotWidget"
    VIEW_SETTINGS_KEY = "/".join((SETTINGS_NAME, "view"))
    IS_TRANSPARENT_SETTINGS_KEY = "/".join((SETTINGS_NAME, "isTransparent"))
    SAVE_DIRECTORY_SETTINGS_KEY = "/".join((SETTINGS_NAME, "saveDirectory"))

    ICON = "ScreenShot.png"

    def __init__(self):
        super().__init__(
            0,
            qt.Qt.WindowSystemMenuHint | qt.Qt.WindowTitleHint | qt.Qt.WindowCloseButtonHint,
        )

        self.setWindowTitle("ScreenShot")
        self.setAttribute(qt.Qt.WA_DeleteOnClose)
        self.saved_lines = []

        try:
            self.imagelogViews = slicer.util.getModuleWidget("ImageLogData").getVisibleViews()
        except Exception:
            self.imagelogViews = None

        self.setup()

    def setup(self):
        layout = qt.QFormLayout(self)

        # View option
        self.viewCombobox = qt.QComboBox()

        imagelogOptions = []
        if self.imagelogViews:
            self.imagelogValidIds = []
            for key, value in self.imagelogViews.items():
                if value["type"] in [GRAPHIC_VIEW_DATA, SLICE_VIEW_DATA]:
                    imagelogOptions.append(value["name"])
                    self.imagelogValidIds.append(key)

        options = self.FIXED_OPTIONS + imagelogOptions
        for option in options:
            self.viewCombobox.addItem(option)
        self.viewCombobox.currentText = slicer.app.settings().value(self.VIEW_SETTINGS_KEY, self.THREED_VIEW_OPTION)
        self.transparentCheck = qt.QCheckBox()
        self.transparentCheck.checked = slicer.app.settings().value(self.IS_TRANSPARENT_SETTINGS_KEY, False) == "True"
        layout.addRow("View to capture:", self.viewCombobox)
        layout.addRow("Transparent background:", self.transparentCheck)

        # Annotations options
        self.annotationsOptionsWidget = qt.QWidget()
        annotationsOptionsLayout = qt.QFormLayout(self.annotationsOptionsWidget)
        annotationsOptionsLayout.setContentsMargins(0, 0, 0, 0)

        hbox_line = qt.QHBoxLayout()
        hbox_line.setSpacing(10)
        line_left = qt.QFrame()
        line_left.setFrameShape(qt.QFrame.HLine)
        line_left.setFrameShadow(qt.QFrame.Sunken)
        hbox_line.addWidget(line_left)
        text_label = qt.QLabel("Add Annotations")
        hbox_line.addWidget(text_label)
        line_right = qt.QFrame()
        line_right.setFrameShape(qt.QFrame.HLine)
        line_right.setFrameShadow(qt.QFrame.Sunken)
        line = qt.QFrame()
        line.setFrameShape(qt.QFrame.HLine)
        line.setFrameShadow(qt.QFrame.Sunken)
        hbox_line.addWidget(line_right)
        annotationsOptionsLayout.addRow(hbox_line)

        self.input = qt.QLineEdit("Click Add")
        annotationsOptionsLayout.addRow("Annotation:", self.input)

        hbox = qt.QHBoxLayout()
        self.radio_left = qt.QRadioButton("Left")
        self.radio_center = qt.QRadioButton("Center")
        self.radio_right = qt.QRadioButton("Right")
        self.radio_center.setChecked(True)
        hbox.addWidget(self.radio_left)
        hbox.addWidget(self.radio_center)
        hbox.addWidget(self.radio_right)
        annotationsOptionsLayout.addRow("Text Position:", hbox)

        self.fontSizeSlider = slicer.qMRMLSliderWidget()
        self.fontSizeSlider.maximum = 100
        self.fontSizeSlider.minimum = 12
        self.fontSizeSlider.value = 15
        self.fontSizeSlider.singleStep = 1
        annotationsOptionsLayout.addRow("Font Size:", self.fontSizeSlider)

        textButtons = qt.QHBoxLayout()
        addTextButton = qt.QPushButton("Add")
        removeTextButton = qt.QPushButton("Remove")
        addTextButton.setFixedWidth(100)
        removeTextButton.setFixedWidth(100)
        textButtons.addWidget(addTextButton)
        textButtons.addWidget(removeTextButton)
        textButtons.setAlignment(qt.Qt.AlignCenter)
        annotationsOptionsLayout.addRow(textButtons)

        layout.addRow(self.annotationsOptionsWidget)
        layout.addRow(line)
        layout.addRow(qt.QFrame())

        # Save options
        buttonBox = qt.QDialogButtonBox()
        buttonBox.addButton(qt.QPushButton("Save as…"), qt.QDialogButtonBox.AcceptRole)
        buttonBox.addButton(qt.QPushButton("Cancel"), qt.QDialogButtonBox.RejectRole)
        buttonBox.accepted.connect(self.onSaveAs)
        buttonBox.rejected.connect(self.onReject)
        layout.addRow(buttonBox)

        self.viewCombobox.currentIndexChanged.connect(self.viewIndexChange)
        self.radio_left.clicked.connect(lambda: self.clearAll())
        self.radio_center.clicked.connect(lambda: self.clearAll())
        self.radio_right.clicked.connect(lambda: self.clearAll())
        self.fontSizeSlider.valueChanged.connect(lambda: self.renderText())
        addTextButton.clicked.connect(self.addText)
        removeTextButton.clicked.connect(self.removeText)

        self.setWindowIcon(qt.QIcon(getResourcePath("Icons") / "png" / self.ICON))
        self._updateOptionsState()

    def addText(self):
        input_text = self.input.text
        if input_text:
            self.saved_lines.append(input_text)
        self.input.text = ""
        self.renderText()

    def removeText(self):
        if self.saved_lines:
            del self.saved_lines[-1]
            self.renderText()

    def _imagelogIdFromIndex(self, index):
        """Return the ImageLog view identifier of a combobox index, or None for the fixed options."""
        offset = len(self.FIXED_OPTIONS)
        if index < offset:
            return None
        return self.imagelogValidIds[index - offset]

    def _updateOptionsState(self):
        imagelogId = self._imagelogIdFromIndex(self.viewCombobox.currentIndex)
        isGraphicView = imagelogId is not None and self.imagelogViews[imagelogId]["type"] == GRAPHIC_VIEW_DATA
        self.annotationsOptionsWidget.setEnabled(not isGraphicView)

    def viewIndexChange(self, index):
        self._updateOptionsState()
        self.clearAll()

    def clearAll(self):
        textColor = (1.0, 1.0, 1.0)
        for viewName in self.VIEW_OPTION:
            self.renderInView("", viewName, textColor)
        self.renderIn3DView("", textColor)
        self.renderText()

    def renderText(self):
        textColor = (1.0, 1.0, 1.0)
        viewName = self.viewCombobox.currentText
        viewIndex = self.viewCombobox.currentIndex
        text = self.get_saved_text()
        if viewName == self.THREED_VIEW_OPTION:
            self.renderIn3DView(text, textColor)

        elif viewName in self.VIEW_OPTION:  # RED, GREEN or YELLOW Camera
            self.renderInView(text, viewName, textColor)

        elif viewName in self.VIEW_GROUPS:
            viewNames, _ = self.VIEW_GROUPS[viewName]
            for groupViewName in viewNames:
                if groupViewName == self.THREED_VIEW_OPTION:
                    self.renderIn3DView(text, textColor)
                else:
                    self.renderInView(text, groupViewName, textColor)

        else:  # ImageLog Views
            id = self._imagelogIdFromIndex(viewIndex)
            if self.imagelogViews[id]["type"] == SLICE_VIEW_DATA:
                self.renderInView(text, f"ImageLogSliceView{id}", textColor)

    def renderInView(self, text, viewName, textColor):
        lm = slicer.app.layoutManager()
        view = lm.sliceWidget(viewName).sliceView()
        # Set font
        view.cornerAnnotation().ClearAllTexts()
        view.cornerAnnotation().SetLinearFontScaleFactor(2)
        view.cornerAnnotation().SetNonlinearFontScaleFactor(1)
        view.cornerAnnotation().SetMaximumFontSize(int(self.fontSizeSlider.value))
        self.setText(view, text)
        # Set color
        textProperty = view.cornerAnnotation().GetTextProperty()
        textProperty.SetColor(textColor)
        view.forceRender()

    def renderIn3DView(self, text, textColor):
        view = slicer.app.layoutManager().threeDWidget(0).threeDView()
        # Set font
        view.cornerAnnotation().SetLinearFontScaleFactor(1.0)
        view.cornerAnnotation().SetNonlinearFontScaleFactor(2.0)
        view.cornerAnnotation().SetMaximumFontSize(int(self.fontSizeSlider.value))
        self.setText(view, text)
        # Set color
        textProperty = view.cornerAnnotation().GetTextProperty()
        textProperty.SetColor(textColor)

        view.forceRender()

    def setText(self, view, text):
        if self.radio_right.checked:
            view.cornerAnnotation().SetText(vtk.vtkCornerAnnotation.UpperRight, text)
            view.cornerAnnotation().SetText(vtk.vtkCornerAnnotation.UpperLeft, "")
            view.cornerAnnotation().SetText(vtk.vtkCornerAnnotation.UpperEdge, "")
        if self.radio_center.checked:
            view.cornerAnnotation().SetText(vtk.vtkCornerAnnotation.UpperRight, "")
            view.cornerAnnotation().SetText(vtk.vtkCornerAnnotation.UpperLeft, "")
            view.cornerAnnotation().SetText(vtk.vtkCornerAnnotation.UpperEdge, text)
        if self.radio_left.checked:
            view.cornerAnnotation().SetText(vtk.vtkCornerAnnotation.UpperRight, "")
            view.cornerAnnotation().SetText(vtk.vtkCornerAnnotation.UpperLeft, text)
            view.cornerAnnotation().SetText(vtk.vtkCornerAnnotation.UpperEdge, "")

    def get_saved_text(self):
        return "\n".join(self.saved_lines)

    def onSaveAs(self):
        viewName = self.viewCombobox.currentText
        viewIndex = self.viewCombobox.currentIndex
        isTransparent = self.transparentCheck.checked
        directory = slicer.app.settings().value(
            self.SAVE_DIRECTORY_SETTINGS_KEY,
            slicer.mrmlScene.GetRootDirectory(),
        )
        fileName = qt.QFileDialog.getSaveFileName(self, "Save screenshot", directory, "Images (*.png)")

        if not fileName:
            return

        if not fileName.lower().endswith(".png"):
            fileName += ".png"

        if viewName in self.VIEW_GROUPS and not self._confirmOverwriteViewFiles(fileName, viewName):
            return

        directory = str(Path(fileName).parent.absolute())
        slicer.app.settings().setValue(self.VIEW_SETTINGS_KEY, viewName)
        slicer.app.settings().setValue(self.IS_TRANSPARENT_SETTINGS_KEY, str(isTransparent))
        slicer.app.settings().setValue(self.SAVE_DIRECTORY_SETTINGS_KEY, directory)

        try:
            self._capture(viewName, viewIndex, isTransparent, fileName)
        except Exception as error:
            slicer.util.errorDisplay(f"Failed to save the screenshot:\n{error}", parent=self)
            return

        self.accept()

    def _confirmOverwriteViewFiles(self, fileName, viewName):
        """The save dialog only asks about the mosaic file, so ask before overwriting the files of each view.

        The mosaic file is listed too, so the message shows everything that will be replaced.
        """
        viewNames, _ = self.VIEW_GROUPS[viewName]
        viewFiles = [Path(viewFile) for viewFile in viewGroupFileNames(fileName, viewNames)]
        if not any(viewFile.exists() for viewFile in viewFiles):
            return True  # Only the mosaic may exist, and the save dialog already asked about it
        existingFiles = [path.name for path in [Path(fileName), *viewFiles] if path.exists()]
        return slicer.util.confirmYesNoDisplay(
            "The following files already exist and will be replaced:\n" + "\n".join(existingFiles) + "\n\nContinue?",
            windowTitle="Replace files",
            parent=self,
        )

    def _capture(self, viewName, viewIndex, isTransparent, fileName):
        if viewName == self.THREED_VIEW_OPTION:
            _capture3DView(isTransparent, fileName)

        elif viewName in self.VIEW_OPTION:  # RED, GREEN or YELLOW Camera
            _captureSliceView(viewName, isTransparent, fileName)

        elif viewName in self.VIEW_GROUPS:
            viewNames, columns = self.VIEW_GROUPS[viewName]
            _captureViewGroup(viewNames, columns, isTransparent, fileName)

        else:  # ImageLog Views
            id = self._imagelogIdFromIndex(viewIndex)
            if self.imagelogViews[id]["type"] == GRAPHIC_VIEW_DATA:
                _captureGraphView(id, fileName)
            else:
                _captureSliceView(f"ImageLogSliceView{id}", isTransparent, fileName)

    def onReject(self):
        self.saved_lines = []
        self.fontSizeSlider.value = self.FONT_ANNOTATION_INITIAL_VALUE
        self.clearAll()
        self.reject()

    def closeEvent(self, event):
        self.fontSizeSlider.value = self.FONT_ANNOTATION_INITIAL_VALUE
        self.saved_lines = []
        self.clearAll()
