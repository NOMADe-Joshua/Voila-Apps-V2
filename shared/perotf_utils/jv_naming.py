"""What the names of JV files and entries say about a measurement: pixel, cycle and status.

JV-Analysis and Process_JV_Overview had identical copies of these two functions; the AI
Assistant uses them as well, so they live here now. Behaviour is unchanged.
"""

import re

_STATUS_IN_NAME = re.compile(r"_([LD]\d+)(?:_3min)?_")
_STATUS_ANYWHERE = re.compile(r"([LD]\d+)")
_PX_AND_CYCLE = re.compile(r"px(?P<px>\d+)Cycle_(?P<cycle>\d+)", re.IGNORECASE)
_PX = re.compile(r"px(?P<px>\d+)(?!Cycle)", re.IGNORECASE)
_CYCLE = re.compile(r"Cycle_(?P<cycle>\d+)", re.IGNORECASE)


def extract_status_from_metadata(data, metadata):
    """The status tag (e.g. "L1", "D3") in the file name of a JV entry, or "N/A"."""
    filename_candidates = [
        metadata.get("mainfile", ""),
        metadata.get("upload_name", ""),
        metadata.get("entry_name", ""),
        metadata.get("filename", ""),
        # Also check in data if filename is stored there
        data.get("data_file", "") if isinstance(data, dict) else "",
    ]

    for candidate in filename_candidates:
        if candidate:
            # Extract status from filename like "HZB_JJ_1_B_C-8.JJ_1_B_8_L1_jv.jv.txt"
            status_match = _STATUS_IN_NAME.search(candidate)
            if not status_match:
                status_match = _STATUS_ANYWHERE.search(candidate)

            if status_match:
                return status_match.group(1)

    return "N/A"


def extract_px_and_cycle_info(*texts):
    """Extract px and cycle identifiers from description/file-name text.

    Supports these cases:
    - pxN
    - Cycle_M
    - pxNCycle_M
    - no px/cycle info

    Returns (px, cycle): e.g. ("px3", 0); None for what the texts do not say.
    """
    px_number = None
    cycle_number = None

    for text in texts:
        if not text:
            continue

        combined_match = _PX_AND_CYCLE.search(str(text))
        if combined_match:
            if px_number is None:
                px_number = f"px{combined_match.group('px')}"
            if cycle_number is None:
                cycle_number = int(combined_match.group("cycle"))
            continue

        if px_number is None:
            px_match = _PX.search(str(text))
            if px_match:
                px_number = f"px{px_match.group('px')}"

        if cycle_number is None:
            cycle_match = _CYCLE.search(str(text))
            if cycle_match:
                cycle_number = int(cycle_match.group("cycle"))

    return px_number, cycle_number
