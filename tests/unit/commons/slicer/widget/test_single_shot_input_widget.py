"""SingleShotInputWidget's segment list never offers a labelmap's background (label 0).

Every module maps checked row i onto the i-th label from 1 up (or onto i + 1).
Listing label 0 shifted each selection by one label, and showed a BIN volume's
background under its color-table name, "Solid". Which rows a hidden background
leaves is test_segment_list_widget's; this is about every input widget asking
for it, so no module has to remember to.
"""

from unittest.mock import patch

import pytest

from commons.slicer import widgets


@pytest.mark.parametrize("checkable", [True, False])
def test_segment_list_hides_the_labelmap_background(checkable):
    # Sub-widgets that cannot be built on the mocked Qt base are stubbed out.
    with (
        patch.object(widgets, "ui"),
        patch.object(widgets, "DimensionsLabelGroup"),
        patch.object(widgets, "SegmentListWidget") as segmentListWidget,
    ):
        widgets.SingleShotInputWidget(checkable=checkable)

    _, kwargs = segmentListWidget.call_args
    assert kwargs["hideBackground"] is True
    assert kwargs["checkable"] is checkable
