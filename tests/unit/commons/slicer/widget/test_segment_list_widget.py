"""Which labels SegmentListWidget lists for a labelmap, and that a rebuild keeps the right ones checked.

qt is a MagicMock in unit tests, which cannot hold rows or check states, so the
module is loaded against just enough of a QListWidget to do both. Rebuilds go
through the node observer's signal, the path a labelmap's ModifiedEvent takes.
"""

import importlib.util
import sys
import types
from pathlib import Path

import pytest

from commons.slicer import helpers as real_helpers

MODULE_PATH = (
    Path(__file__).resolve().parents[5] / "src" / "commons" / "commons" / "slicer" / "widget" / "segment_list_widget.py"
)
NODE_ID = "vtkMRMLLabelMapVolumeNode1"

TRANSPARENT = (0.0, 0.0, 0.0, 0.0)
# What RawLoader builds for a BIN volume: label 0 is the rock matrix, named
# "Solid", transparent but with the terminology's orange kept in its RGB.
BIN_TABLE = [("Solid", (1.0, 149 / 255, 0.0, 0.0)), ("Pore", (0.0, 0.5, 1.0, 1.0))]
MULTI_TABLE = [
    ("Background", TRANSPARENT),
    ("Segment_1", (1.0, 0.0, 0.0, 1.0)),
    ("Segment_2", (0.0, 1.0, 0.0, 1.0)),
    ("Segment_3", (0.0, 0.0, 1.0, 1.0)),
]


# --- Just enough Qt -----------------------------------------------------------


class _BoundSignal:
    def __init__(self):
        self.slots = []

    def connect(self, slot):
        self.slots.append(slot)

    def emit(self, *args):
        for slot in list(self.slots):
            slot(*args)


class _Signal:
    def __set_name__(self, owner, name):
        self.name = name

    def __get__(self, obj, objtype=None):
        if obj is None:
            return self
        return obj.__dict__.setdefault(self.name, _BoundSignal())


class Qt:
    CheckState = int  # read by the module's annotations
    Unchecked = 0
    Checked = 2
    ItemIsUserCheckable = 0x10
    UserRole = 0x100


class QSizePolicy:
    Minimum = 1
    Fixed = 0


class QListWidgetItem:
    def __init__(self, text):
        self._text = text
        self._flags = 0
        self._checkState = Qt.Unchecked
        self._data = {}

    def text(self):
        return self._text

    def flags(self):
        return self._flags

    def setFlags(self, flags):
        self._flags = flags

    def checkState(self):
        return self._checkState

    def setCheckState(self, state):
        self._checkState = state

    def setIcon(self, icon):
        pass

    def setData(self, role, value):
        self._data[role] = value

    def data(self, role):
        return self._data.get(role)


class QListWidget:
    itemChanged = _Signal()
    destroyed = _Signal()

    def __init__(self, parent=None):
        self._items = []

    @property
    def count(self):
        return len(self._items)

    def item(self, row):
        return self._items[row]

    def addItem(self, item):
        self._items.append(item)

    def clear(self):
        self._items = []

    def setSizePolicy(self, *args):
        pass

    def setFixedHeight(self, height):
        pass

    def setToolTip(self, text):
        pass


fake_qt = types.SimpleNamespace(
    Qt=Qt, QSizePolicy=QSizePolicy, QListWidget=QListWidget, QListWidgetItem=QListWidgetItem, QWidget=object
)


class NodeObserver:
    """Stands in for commons.slicer.node_observer.NodeObserver; the test fires its signal."""

    def __init__(self, node, parent=None):
        self.modifiedSignal = _BoundSignal()

    def clear(self):
        pass

    def deleteLater(self):
        pass


# --- A labelmap and its color table -------------------------------------------


class ColorTable:
    def __init__(self, entries):
        self.entries = entries

    def GetNumberOfColors(self):
        return len(self.entries)

    def GetColor(self, index, out):
        out[:] = self.entries[index][1]

    def GetColorName(self, index):
        return self.entries[index][0]


class LabelMap:
    def __init__(self, entries, scalarRange):
        self.colors = ColorTable(entries)
        self.scalarRange = scalarRange

    def GetID(self):
        return NODE_ID

    def IsA(self, className):
        return className == "vtkMRMLLabelMapVolumeNode"

    def GetDisplayNode(self):
        return types.SimpleNamespace(GetColorNode=lambda: self.colors)

    def GetImageData(self):
        return types.SimpleNamespace(GetScalarRange=lambda: self.scalarRange)


# --- Fixtures -----------------------------------------------------------------


@pytest.fixture
def module(monkeypatch):
    # Imported for real, under the session's mocks, before qt is swapped out.
    import commons.slicer.node_observer  # noqa: F401

    monkeypatch.setitem(sys.modules, "qt", fake_qt)
    monkeypatch.setitem(sys.modules, "commons.slicer.widgets", types.SimpleNamespace(ColoredIcon=lambda *rgb: None))
    spec = importlib.util.spec_from_file_location("segment_list_widget_under_test", MODULE_PATH)
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    loaded.NodeObserver = NodeObserver
    return loaded


def make_widget(module, node, hideBackground):
    module.helpers = types.SimpleNamespace(tryGetNode=lambda nodeId: node if nodeId == NODE_ID else None)
    widget = module.SegmentListWidget(checkable=True, hideBackground=hideBackground)
    widget.setNode(node)
    return widget


def names(widget):
    return [widget.item(row).text() for row in range(widget.count)]


def checked_names(widget):
    return [widget.item(row).text() for row in range(widget.count) if widget.item(row).checkState() == Qt.Checked]


def check(widget, name):
    widget.check(names(widget).index(name))


def node_modified(widget):
    """What the labelmap's ModifiedEvent does: the observer rebuilds the list."""
    for observer in widget._SegmentListWidget__nodeObservers:
        # modifiedSignal carries (caller, event), which Qt drops for a slot
        # taking no arguments, as _updateList does.
        observer.modifiedSignal.emit()


# --- Tests --------------------------------------------------------------------


def test_bin_labelmap_lists_its_background_as_solid_when_shown(module):
    """Why "Solid" appeared: label 0 is listed under its color-table name, and is
    not taken for background because its RGB is not black."""
    widget = make_widget(module, LabelMap(BIN_TABLE, (0, 1)), hideBackground=False)

    assert names(widget) == ["Solid", "Pore"]


def test_bin_labelmap_lists_only_pore_when_background_hidden(module):
    widget = make_widget(module, LabelMap(BIN_TABLE, (0, 1)), hideBackground=True)

    assert names(widget) == ["Pore"]


@pytest.mark.parametrize("hideBackground", [True, False])
def test_checked_label_stays_checked_when_the_node_is_modified(module, hideBackground):
    widget = make_widget(module, LabelMap(MULTI_TABLE, (0, 3)), hideBackground)
    check(widget, "Segment_2")

    node_modified(widget)

    assert checked_names(widget) == ["Segment_2"]


def test_checked_label_stays_checked_when_background_is_hidden_and_shown_again(module):
    widget = make_widget(module, LabelMap(MULTI_TABLE, (0, 3)), hideBackground=False)
    check(widget, "Segment_2")

    widget.setHideBackground(True)
    assert checked_names(widget) == ["Segment_2"]

    widget.setHideBackground(False)
    assert checked_names(widget) == ["Segment_2"]


def test_checked_background_stays_checked_when_the_node_is_modified(module):
    """Label 0 is a valid row when shown; its value 0 must not be lost as falsy."""
    widget = make_widget(module, LabelMap(MULTI_TABLE, (0, 3)), hideBackground=False)
    check(widget, "Background")

    node_modified(widget)

    assert checked_names(widget) == ["Background"]


@pytest.mark.parametrize("entries, scalarRange", [(BIN_TABLE, (0, 1)), (MULTI_TABLE, (0, 3)), (MULTI_TABLE, (0, 2))])
def test_rows_line_up_with_the_labels_microtom_maps_them_to(module, entries, scalarRange):
    """MicrotomRemote turns checked row i into sorted(getColorTableForLabels(node))[i].
    With the background hidden, each row is exactly that label."""
    node = LabelMap(entries, scalarRange)
    widget = make_widget(module, node, hideBackground=True)

    labels = sorted(real_helpers.getColorTableForLabels(node))

    assert [widget.item(row).data(Qt.UserRole) for row in range(widget.count)] == labels
    assert names(widget) == [entries[label][0] for label in labels]


def test_selected_rows_map_to_the_checked_labels(module):
    node = LabelMap(MULTI_TABLE, (0, 3))
    widget = make_widget(module, node, hideBackground=True)
    check(widget, "Segment_1")
    check(widget, "Segment_3")

    labels = sorted(real_helpers.getColorTableForLabels(node))

    assert [labels[i] for i in widget.getCheckedIndexes()] == [1, 3]
