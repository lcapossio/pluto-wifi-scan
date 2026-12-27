# Wi-Fi spectrum scanner for PlutoSDR - tests on a connected PlutoSDR
# Author: Leonardo Capossio - bard0 design - hello@bard0.com
# Copyright (c) 2026 Leonardo Capossio
# SPDX-License-Identifier: MIT
"""Run with `python -m pytest --hardware`. Stop any other program that is using the radio first."""
import asyncio

import numpy as np
import pytest
from aiohttp.test_utils import TestServer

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


def settings(values=None):
    """Read the radio's settings as another program would, after writing `values` if given."""
    import iio
    ctx = iio.Context(PlutoRadio.find(iio))           # must outlive the attributes
    phy = ctx.find_device("ad9361-phy")
    rx, lo, tx = phy.find_channel("voltage0", False), phy.find_channel("altvoltage0", True), phy.find_channel("altvoltage1", True)
    attrs = [rx.attrs["sampling_frequency"], rx.attrs["rf_bandwidth"], lo.attrs["frequency"], rx.attrs["gain_control_mode"],
             phy.attrs["calib_mode"], tx.attrs["powerdown"]]
    for a, v in zip(attrs, values or [], strict=values is not None):
        a.value = v
    return [a.value.split()[0] for a in attrs]


def test_stopping_the_server_puts_the_radio_back(monkeypatch):
    found = settings()
    want = ["20000000", "15000000", "2450000000", "slow_attack", "auto", "0"]
    monkeypatch.setattr(server, "IDENT_EVERY", 0)
    originals, busy = {}, []

    async def session():
        app = server.make_app(lambda: PlutoRadio(None, server.SWEEP, originals), originals)
        async with TestServer(app, host="127.0.0.1"):
            scanner = app[server.SCANNER]
            for _ in range(200):
                await asyncio.sleep(0.1)
                if scanner.ident_n >= 4:              # both kinds of recording were made
                    break
            busy.append((scanner.ident_n, scanner.status["state"]))
    try:
        settings(want)
        asyncio.run(session())
        assert busy[0][0] >= 4 and busy[0][1] == "scanning"
        got = settings()
        assert got[3:] == want[3:]
        assert [int(v) for v in got[:3]] == pytest.approx([int(v) for v in want[:3]], rel=1e-6)
        assert originals == {}
    finally:
        settings(found)
