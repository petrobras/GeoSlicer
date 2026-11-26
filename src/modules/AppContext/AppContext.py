import logging
import shutil
import slicer
import qt
import vtk
import traceback

from functools import partial
from commons.constants import SaveStatus
from commons.slicer.app import updateWindowTitle, getApplicationVersion, parseApplicationVersion, getJsonData
from commons.slicer.app.custom_3dview import customize_3d_view
from commons.slicer.app.custom_colormaps import customize_color_maps
from commons.slicer.app.drawer import ExpandDataDrawer
from commons.slicer.app.onboard import getLastEnvironment, loadEnvironmentByName
from commons.slicer.app.onboard_view import (
    OnboardLayout,
    environmentForProject,
    recordEnvironmentForPath,
    showOnboardView,
)
from commons.slicer.application_observables import ApplicationObservables
from commons.slicer.custom_main_window_event_filter import CustomizerEventFilter
from commons.slicer.debounce_caller import DebounceCaller
from commons.slicer.helpers import svgToQIcon
from commons.slicer.lazy import lazy
from commons.slicer.module_info import ModuleInfo
from commons.slicer.module_utils import mapByCategory
from commons.slicer.project_manager import ProjectManager, handleCopySuffixOnClonedNodes
from commons.slicer.segment_report_navigator import SegmentReportNavigator
from commons.slicer.segment_report_picker import SegmentPicker
from commons.slicer.widget.custom_toolbar_buttons import addMenuRaw
from commons.slicer.widget.docked_data import DockedData
from commons.slicer.widget.fuzzysearch import FuzzySearchDialog, LinearSearchModel
from commons.slicer_utils import LTracePlugin, getResourcePath
from commons.constants import ImageLogConst
from pathlib import Path
from typing import Any, Tuple, Dict

try:
    from commons.slicer.tracking.tracking_manager import TrackingManager
except ImportError:

    def TrackingManager(*args, **kwargs):
        return None


toBool = slicer.util.toBool


class AppContext(LTracePlugin):
    SETTING_KEY = "AppContext"

    def __init__(self, parent):
        LTracePlugin.__init__(self, parent)
        self.parent.title = "App Context"
        self.parent.categories = ["System"]
        self.parent.dependencies = []
        self.parent.hidden = True
        self.parent.contributors = []
        self.parent.helpText = ""
        self.parent.acknowledgementText = ""

        ####################################################################################
        # Custom properties
        ####################################################################################

        self.appData = getJsonData()
        self._PYSIDE_GC_REGISTRY = {}
        self.__mainWindow = None

        # Cache window for performance and avoids hasattr(w, "objectName") ValueError
        self.__mainWindowCache = None
        if not getattr(slicer.util, "_ltraceOriginalMainWindow", None):
            slicer.util._ltraceOriginalMainWindow = slicer.util.mainWindow
        slicer.util.mainWindow = self._cachedMainWindow

        self.slicesShown = False
        self.appVersionString = parseApplicationVersion(self.appData)
        self.modulesDir = ""
        self.__imageLogLayoutId = ImageLogConst.DEFAULT_LAYOUT_ID_START_VALUE

        self.fuzzySearchModel = LinearSearchModel()
        self.fuzzySearch = FuzzySearchDialog(self.fuzzySearchModel, parent=self.mainWindow)

        self.__trackingManager = TrackingManager()

        self.___projectManager = ProjectManager(folderIconPath=getResourcePath("Icons") / "ico" / "ProjectIcon.ico")

        self.projectEventsLogic = ProjectEventsLogic(self.___projectManager)

        self.modules = ModuleManager(self)

        self.rightDrawer = ExpandDataDrawer(DockedData())
        self.segmentReportNavigator = SegmentReportNavigator()
        self.segmentPicker = SegmentPicker()
        self.appInitialized: bool = False

    @property
    def imageLogLayoutId(self):
        return self.__imageLogLayoutId

    @imageLogLayoutId.setter
    def imageLogLayoutId(self, lid):
        self.__imageLogLayoutId = lid

    @property
    def mainWindow(self):
        if self.__mainWindow is None:
            self.__mainWindow = slicer.util.mainWindow()

        return self.__mainWindow

    def _cachedMainWindow(self):
        """Installed as slicer.util.mainWindow; see __init__ for rationale.

        Uses the captured original for the one-time lookup so it stays correct
        even though slicer.util.mainWindow now points here."""
        if self.__mainWindowCache is None:
            self.__mainWindowCache = slicer.util._ltraceOriginalMainWindow()
        return self.__mainWindowCache

    def setupObservers(self):

        if self.__trackingManager:
            self.__trackingManager.installTrackers()

        self.projectEventsLogic.register()

        qt.QTimer.singleShot(500, lambda: ApplicationObservables().applicationLoadFinished.emit())

    def getTracker(self):
        return self.__trackingManager

    def getAboutGeoSlicer(self) -> str:
        """Returns the HTML string that describes GeoSlicer in the about dialog.

        Returns:
            str: An HTML-formatted string containing the GeoSlicer's description.
        """
        return """
            <br><br>
            GeoSlicer is an AI-powered digital rocks platform, developed in collaboration between LTrace, Petrobras, and Equinor. It provides an integrated computational environment for processing digital rocks at all scales, combining machine learning and advanced data processing tools to support geoscientific analysis.
            <br><br>
            Built on the open-source <a href=\"https://www.slicer.org//\">3DSlicer</a> platform and powered by the <a href=\"https://www.qt.io/\">Qt for Open Source Development</a>,
            <br><br>
            For more information, visit our <a href=\"https://www.ltrace.com.br/\">website</a> or contact us at <a href=\"mailto:contact@ltrace.com.br">contact@ltrace.com.br</a>.
            """


class ModuleManager:
    def __init__(self, context):
        self.__ctx = context
        self.groups = {}
        self.availableModules = {}
        self.currentWorkingDataType = "", "EmptyEnv"

    def initCache(self, modules):
        logging.info(f"Found {len(modules)} available LTrace's modules to load.")
        self.availableModules = modules
        logging.info("Building reverse index...")
        self.groups = mapByCategory(modules.values())  # replace this with the movel below
        self.__ctx.fuzzySearchModel.setDataSource(modules)

    def addModules(self, new_modules: list):
        """
        Dynamically adds one or more modules to the manager's cache.
        This updates the fuzzy search model and category mappings in the current session.
        """
        if not new_modules:
            return

        modules_added_count = 0
        for module in new_modules:
            if module.key not in self.availableModules:
                self.availableModules[module.key] = module
                modules_added_count += 1
        if modules_added_count > 0:
            # Rebuild the category groups to include the new module
            self.groups = mapByCategory(self.availableModules.values())
            # Update the fuzzy search's data source
            self.__ctx.fuzzySearchModel.setDataSource(self.availableModules)
            logging.info(f"Dynamically registered {modules_added_count} new module(s) with the application context.")

    def setEnvironment(self, environment: Tuple[str, Any]):
        if self.currentWorkingDataType == environment:
            return

        self.currentWorkingDataType = environment
        ApplicationObservables().environmentChanged.emit()

    def fetchByCategory(self, query, intersectWith=None) -> Dict[str, ModuleInfo]:
        if intersectWith:
            result = set(self.groups.get(intersectWith, []))
            for category in query:
                result.intersection_update(self.groups.get(category, []))

        else:
            result = set(self.groups.get(query[0], []))
            for category in query[1:]:
                result.update(self.groups.get(category, []))

        return {m.key: m for m in result}

    def addToolsMenu(self, toolbar, tools=None):
        if tools is None:
            return

        toolModules = [self.availableModules[m] for m in tools]

        addMenuRaw(
            svgToQIcon(getResourcePath("Icons") / "svg" / "Table.svg"),
            "More tools",
            toolModules,
            toolbar,
        )

    def addLoadersMenu(self, toolbar):

        loaders = [
            "BIAEPBrowser",
            "OpenRockData",
            "NetCDF",
            "SurfaceLoader3D",
            "FolderMonitor",
        ]

        toolModules = []

        for m in loaders:
            if m in self.availableModules:
                toolModules.append(self.availableModules[m])

        addMenuRaw(
            svgToQIcon(getResourcePath("Icons") / "svg" / "Database.svg"),
            "Import",
            toolModules,
            toolbar,
        )

    def showDataLoaders(self, toolbar):
        showOnboardView(toolbar)

    def loadEnvironmentByName(self, toolbar, displayName):
        loadEnvironmentByName(toolbar, displayName)


class ProjectEventsLogic:
    def __init__(self, projectManager):
        self.__projectManager = projectManager
        self.__customizerEventFilter = None

        self.startCloseSceneObserverHandler = None
        self.endCloseSceneObserverHandler = None
        self.nodeAddedObserverHandler = None
        self.__updateRecentProjectsDebounce = None

    def __del__(self):
        slicer.mrmlScene.RemoveObserver(self.startCloseSceneObserverHandler)
        slicer.mrmlScene.RemoveObserver(self.endCloseSceneObserverHandler)
        slicer.mrmlScene.RemoveObserver(self.nodeAddedObserverHandler)

    def register(self):
        self.__projectManager.projectChangedSignal.connect(
            partial(updateWindowTitle, versionString=getApplicationVersion())
        )

        self.__customizerEventFilter = CustomizerEventFilter(saveSceneCallback=self.saveScene)
        slicer.modules.AppContextInstance.mainWindow.installEventFilter(self.__customizerEventFilter)

        self.startCloseSceneObserverHandler = slicer.mrmlScene.AddObserver(
            slicer.mrmlScene.StartCloseEvent, self.__beginSceneClosing
        )
        self.endCloseSceneObserverHandler = slicer.mrmlScene.AddObserver(
            slicer.mrmlScene.EndCloseEvent, self.__endSceneClosing
        )

        self.nodeAddedObserverHandler = slicer.mrmlScene.AddObserver(
            slicer.mrmlScene.NodeAddedEvent, self.__onNodeAdded
        )

        self.endImportSceneObserverHandler = slicer.mrmlScene.AddObserver(
            slicer.mrmlScene.EndImportEvent, self.__onEndImportEvent
        )

        self.endImportSceneObserverHandler = slicer.mrmlScene.AddObserver(
            slicer.mrmlScene.NodeAddedEvent, self.__onNodeAddedEvent
        )

        self.__updateRecentProjectsDebounce = DebounceCaller(
            parent=slicer.modules.AppContextInstance.mainWindow, intervalMs=10
        )
        self.__updateRecentProjectsDebounce.triggered.connect(self.setupRecentlyLoadedMenu)

        lazy.register_eye_event()
        self.__projectManager.projectChangedSignal.connect(lazy.register_eye_event)

        self.setupRecentlyLoadedMenu()

    def loadScene(self, path=None):
        if path:
            return self.__loadScenePath(Path(path).resolve())

        fileDialog = qt.QFileDialog(
            slicer.modules.AppContextInstance.mainWindow,
            "Load a scene",
            slicer.app.defaultScenePath,
            "GeoSlicer scene file (*.mrml)",
        )
        try:
            if fileDialog.exec():
                paths = fileDialog.selectedFiles()
                return self.__loadScenePath(Path(paths[0]).resolve())
            return False
        finally:
            fileDialog.deleteLater()

    def __loadScenePath(self, projectFilePath: Path) -> bool:
        # Asked before loading: the unsaved-changes prompt and the load itself
        # must not decide whether the onboarding still has a step to take.
        onboardingShown = OnboardLayout.isActive()

        if projectFilePath == Path(slicer.mrmlScene.GetURL()):
            # Already open. Only the onboarding still has a step to take: the
            # user may have switched environments by hand since, and reopening
            # the project must not undo that.
            if onboardingShown:
                self.__enterProjectEnvironment(projectFilePath, onboardingShown)
            return True
        if not self.onCloseScene():
            # The user backed out of the unsaved-changes prompt: nothing was
            # loaded, so leave whatever is on screen alone.
            return False
        status, errorMessage = self.__projectManager.load(projectFilePath)
        if not status:
            slicer.util.errorDisplay(errorMessage)
            return False
        self.setupRecentlyLoadedMenu()
        self.__enterProjectEnvironment(projectFilePath, onboardingShown)
        return True

    @staticmethod
    def __enterProjectEnvironment(projectFilePath: Path, onboardingShown: bool) -> None:
        """Put the user in the loaded project's environment, whichever way it was opened.

        File > Load Scene, File > Recent and the onboarding's own buttons all
        load through here, so they all take the same step:

        - with the onboarding on screen, it moves on: into the project's
          environment, or to the data-type picker when that cannot be told;
        - otherwise, when the project belongs to another environment, the user
          is asked whether to switch to it (no question when none is in use
          yet). A project whose environment cannot be told keeps the current
          one, or gets the picker when there is none yet.
        """
        try:
            if onboardingShown:
                OnboardLayout.onProjectLoaded(projectFilePath)
                return

            toolbar = slicer.util.mainWindow().findChild(qt.QToolBar, "ModuleToolBar")
            environment = environmentForProject(projectFilePath)
            current = getLastEnvironment()

            if environment is None:
                if current is None:
                    OnboardLayout.showOnlyDataTypes(toolbar)
                return
            if current is not None:
                if current.displayName == environment:
                    return
                # The user chose the environment they are in: leaving it is
                # theirs to decide, not something a load does behind their back.
                if not slicer.util.confirmYesNoDisplay(
                    f"This project belongs to the '{environment}' environment, but you are working in "
                    f"'{current.displayName}'.\n\nSwitch to the '{environment}' environment?",
                    windowTitle="Switch environment",
                ):
                    return

            recordEnvironmentForPath(str(projectFilePath), environment)
            loadEnvironmentByName(toolbar, environment)
        except Exception as error:  # pragma: no cover - never block a load
            logging.error(f"Could not enter the environment of {projectFilePath}: {error}")
            OnboardLayout.hide()

    def saveScene(self):
        """Save current scene/project

        Returns:
            bool: True if scene was saved successfully, otherwise returns False
        """
        url = slicer.mrmlScene.GetURL()
        if url == "":
            return self.saveSceneAs()

        status = self.__projectManager.save(url)

        if status == SaveStatus.FAILED:
            slicer.util.errorDisplay(
                "An error occurred while saving the project. Please check the following:\n\n"
                + "1. Ensure that there is sufficient disk space available.\n"
                + "2. Verify that you have the necessary file writing permissions.\n\n"
                + "For further details, please consult the GeoSlicer log file. If the problem persists, consider reaching out to support.",
                "Failed to save project",
            )

        return status

    def saveSceneAs(self):
        """Handles save button clicked on save scene as dialog"""
        # Save directory
        path = qt.QFileDialog.getSaveFileName(
            slicer.modules.AppContextInstance.mainWindow,
            "Save project",
            slicer.app.defaultScenePath,
            "GeoSlicer project folder (*)",
            "",
            qt.QFileDialog.DontConfirmOverwrite,
        )

        if not path:
            return SaveStatus.CANCELLED  # Nothing to do

        status = self.__projectManager.saveAs(path)

        if status == SaveStatus.FAILED:
            slicer.util.errorDisplay(
                "An error occurred while saving the project. Please check the following:\n\n"
                + "1. Ensure that there is sufficient disk space available.\n"
                + "2. Verify that you have the necessary file writing permissions.\n\n"
                + "For further details, please consult the GeoSlicer log file. If the problem persists, consider reaching out to support.",
                "Failed to save project",
            )

            failedProjectpath = Path(path)
            if failedProjectpath.exists():
                shutil.rmtree(failedProjectpath, ignore_errors=True)

        return status

    def onCloseScene(self) -> bool:
        """Handle close scene event"

        Returns:
            bool: True if scene was saved successfully, otherwise returns False
        """

        def wrapper(save=False):
            if save:
                status = self.saveScene()
                if status != SaveStatus.SUCCEED:
                    # saveScene handles possible errors and warns the user
                    return False

                if status == SaveStatus.IN_PROGRESS:
                    logging.debug("Unexpected state from the saving process.")
                    return False

            self.__projectManager.close()
            updateWindowTitle(versionString=getApplicationVersion())
            return True

        mainWindow = slicer.modules.AppContextInstance.mainWindow
        isModified = mainWindow.isWindowModified()
        if not isModified:
            return wrapper(save=False)

        messageBox = qt.QMessageBox(mainWindow)
        messageBox.setWindowTitle("Close scene")
        messageBox.setIcon(messageBox.Warning)
        messageBox.setText("Save the changes before closing the scene?")
        saveButton = messageBox.addButton("&Save and Close", qt.QMessageBox.AcceptRole)
        messageBox.addButton("Close &without Saving", qt.QMessageBox.RejectRole)
        cancelButton = messageBox.addButton("&Cancel", qt.QMessageBox.ResetRole)
        messageBox.exec_()

        if messageBox.clickedButton() == cancelButton:
            return False

        shouldSave = messageBox.clickedButton() == saveButton
        return wrapper(save=shouldSave)

    def __beginSceneClosing(self, *args):
        """Handle the beginning of the scene closing process"""
        selectedModule = slicer.util.moduleSelector().selectedModule

        # Switch to another module so exit() gets called for the current module
        # and then switch back to the original module and restore layout
        layout = slicer.app.layoutManager().layout
        slicer.util.selectModule(selectedModule)
        slicer.app.layoutManager().setLayout(layout)
        slicer.app.processEvents()

    def __endSceneClosing(self, *args):
        """Handle the end of the scene closing process"""
        customize_3d_view()
        customize_color_maps()
        slicer.modules.AppContextInstance.slicesShown = False

    @vtk.calldata_type(vtk.VTK_OBJECT)
    def __onNodeAdded(self, caller, eventId, callData):
        if isinstance(callData, slicer.vtkMRMLSegmentationDisplayNode):
            display_node = callData
            display_node.SetOpacity(0.50)
            display_node.SetOpacity2DFill(1.00)
            display_node.Visibility2DOutlineOff()
            display_node.SetOpacity2DOutline(0.00)
            display_node.SetOpacity3D(1.00)
        self.__noInterpolate()

        if callData and callData.IsA("vtkMRMLVolumeArchetypeStorageNode"):
            handleCopySuffixOnClonedNodes(callData)

    def __noInterpolate(self, *args):
        for node in slicer.util.getNodes("*").values():
            if node.IsA("vtkMRMLScalarVolumeDisplayNode") or node.IsA("vtkMRMLVectorVolumeDisplayNode"):
                node.SetInterpolate(0)

    def onRecentLoadedActionTriggered(self, sender: qt.QAction, state: bool) -> None:
        fileParameters = sender.property("fileParameters")
        fileName = fileParameters.get("fileName")

        if not fileName:
            return

        # Same load as File > Load Scene, onboarding step included.
        self.loadScene(fileName)
        self.setupRecentlyLoadedMenu()

    def setupRecentlyLoadedMenu(self, *args, **kwargs) -> None:
        """Method to install project manager load method into the recently loaded project actions."""
        fileMenu = slicer.modules.AppContextInstance.mainWindow.findChild("QMenu", "FileMenu")
        recentMenu = fileMenu.findChild("QMenu", "RecentlyLoadedMenu")

        recentMenuActions = {action.text: action for action in recentMenu.actions()}
        for action in recentMenuActions.values():
            if action.text == "Clear History":
                continue

            try:
                if action.text and not action.text.endswith(".mrml"):
                    recentMenu.removeAction(action)
                    continue

                action.triggered.disconnect()
                action.triggered.connect(partial(self.onRecentLoadedActionTriggered, action))
            except Exception as error:
                logging.error(f"{error}.\n{traceback.format_exc()}")

        if len(recentMenu.actions()) <= 2:  # Clear History and separator
            recentMenuActions["Clear History"].triggered()

    def __updateRecentLoadedMenu(self) -> None:
        # Assure method is called only after the file history update from the last project load.
        self.__updateRecentProjectsDebounce()

    def __onEndImportEvent(self, *args, **kwargs) -> None:
        self.__updateRecentLoadedMenu()

    def __onNodeAddedEvent(self, *args, **kwargs) -> None:
        self.__updateRecentLoadedMenu()
