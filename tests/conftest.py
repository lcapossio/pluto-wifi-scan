# Wi-Fi spectrum scanner for PlutoSDR - test configuration
# Author: Leonardo Capossio - bard0 design - hello@bard0.com
# Copyright (c) 2026 Leonardo Capossio
# SPDX-License-Identifier: MIT
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def pytest_addoption(parser):
    parser.addoption("--hardware", action="store_true", help="also run the tests that need a connected PlutoSDR")


def pytest_configure(config):
    if not config.getoption("--hardware"):
        sys.modules["iio"] = None                     # importing it now fails, so no test can reach a real radio by mistake


def pytest_collection_modifyitems(config, items):
    if not config.getoption("--hardware"):
        for i in items:
            if "hardware" in i.keywords:
                i.add_marker(pytest.mark.skip(reason="needs --hardware and a PlutoSDR"))
