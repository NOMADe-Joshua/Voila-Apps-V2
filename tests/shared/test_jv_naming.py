"""perotf_utils.jv_naming: pixel, cycle and status from JV file names and descriptions."""

import pytest

from perotf_utils.jv_naming import extract_px_and_cycle_info, extract_status_from_metadata


@pytest.mark.parametrize(
    "texts, expected",
    [
        (("Notes from file name: px3Cycle_0", ""), ("px3", 0)),
        (("", "KIT_HaGu_20251113_K16_0_K16.px3Cycle_0.jv.csv"), ("px3", 0)),
        (("KIT_P1_20260101_1_0_3.px2.jv.csv",), ("px2", None)),
        (("Cycle_4 after storage",), (None, 4)),
        (("px1", "Cycle_2"), ("px1", 2)),  # from two texts
        (("no pixel here", None), (None, None)),
    ],
)
def test_pixel_and_cycle(texts, expected):
    assert extract_px_and_cycle_info(*texts) == expected


def test_status_from_the_file_name():
    data = {"data_file": "HZB_JJ_1_B_C-8.JJ_1_B_8_L1_jv.jv.txt"}
    assert extract_status_from_metadata(data, {}) == "L1"
    assert extract_status_from_metadata({}, {"mainfile": "x_D3_3min_y.jv.txt"}) == "D3"
    assert extract_status_from_metadata({"data_file": "KIT_P1.px2.jv.csv"}, {}) == "N/A"
