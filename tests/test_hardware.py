# Wi-Fi spectrum scanner for PlutoSDR - tests on a connected PlutoSDR
# Author: Leonardo Capossio - bard0 design - hello@bard0.com
# Copyright (c) 2026 Leonardo Capossio
# SPDX-License-Identifier: MIT
"""Run with `python -m pytest --hardware`. Stop any other program that is using the radio first."""
import numpy as np
import pytest

import decode
import server
from radio import PlutoRadio

pytestmark = pytest.mark.hardware


@pytest.fixture
def pluto():
    r = PlutoRadio()
    yield r
    r.close()


def rms(b):
    return float(np.frombuffer(b, np.int16).astype(np.float32).std())


def test_sweeps_every_band_it_can_tune(pluto):
    for band in server.BANDS.values():
        if not all(pluto.can_tune(c) for c in band.centers):
            continue
        band.reset()
        for s, c in enumerate(band.centers):
            band.ingest(s, *server.spectra(pluto.samples(c, band.gain, 2)))
        assert not np.isnan(band.avg).any()


def test_recording_has_the_requested_length_and_sweeping_resumes(pluto):
    for ch in (1, 6, 11):
        x = server.to_iq(pluto.record(2407 + 5 * ch, 55, decode.WIFI_FS, 20_000_000, 0.13))
        assert len(x) / decode.WIFI_FS > 0.1024
        decode.dsss(x)
        assert len(pluto.samples(2422, 55, 1)[0]) == 4 * server.SWEEP.samples


def test_settings_are_restored():
    def state(r):
        return [(ch.id, a, ch.attrs[a].value) for ch, a, _ in r.saved]

    first = PlutoRadio()
    try:
        first.rx.attrs["sampling_frequency"].value = "20000000"
        first.rx.attrs["rf_bandwidth"].value = "15000000"
        first.lo.attrs["frequency"].value = "2450000000"
        first.rx.attrs["hardwaregain"].value = "33"
        first.buf = None
        before = state(first)
        second = PlutoRadio()
        second.samples(2422, 50, 1)
        assert state(second) != before
        keep = second.saved
        second.close()
        second.saved = keep
        assert state(second) == before
        second.saved = []
    finally:
        first.close()
