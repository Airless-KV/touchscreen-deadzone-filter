#!/usr/bin/env python3
"""
Touchscreen Deadzone Filter (`tdf`) — Entry point & compatibility wrapper.

Run `sudo tdf` (or `sudo python3 touch_deadzone_filter.py`) with no flags in a
terminal to launch the full-screen interactive TUI, or pass flags for headless
filtering, diagnostics, and systemd background service mode.
"""

import os
import sys

# Ensure sibling package `touchfilter_app` is importable regardless of cwd/symlink
_REAL_DIR = os.path.dirname(os.path.realpath(__file__))
if _REAL_DIR not in sys.path:
    sys.path.insert(0, _REAL_DIR)

from touchfilter_app.cli import _render_detect_dashboard, build_parser, main as _cli_main  # noqa: E402
from touchfilter_app.core import (  # noqa: E402
    DEFAULT_CONFIG_PATH,
    Deadzone,
    DeadzoneCircle,
    SERVICE_PATH,
    STYLE,
    TouchFilterMT,
    TouchFilterST,
    cluster_hits,
    find_duplicate_zone,
    format_zone,
    load_config,
    parse_index_selection,
    save_config,
    vis_fit as _vis_fit,
    vis_len as _vis_len,
    zone_from_dict,
)
from touchfilter_app.grid import build_grid_test_html, render_terminal_grid, zones_to_pct_payload  # noqa: E402
from touchfilter_app.service import save_zones_to_config as _save_zones_to_config  # noqa: E402


def main():
    _cli_main(script_path=os.path.realpath(__file__))


if __name__ == "__main__":
    main()
