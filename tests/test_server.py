# Wi-Fi spectrum scanner for PlutoSDR - scanner and server tests
# Author: Leonardo Capossio - bard0 design - hello@bard0.com
# Copyright (c) 2026 Leonardo Capossio
# SPDX-License-Identifier: MIT
import asyncio
import json
import time
from types import SimpleNamespace

import numpy as np
import pytest
from aiohttp import WSServerHandshakeError
from aiohttp.test_utils import TestClient, TestServer

import server
import synth


@pytest.fixture(autouse=True)
def fresh_bands(monkeypatch):
    monkeypatch.setattr(server, "IDENT_EVERY", 0)
    monkeypatch.setattr(server, "IDENT_SLOW", 0)
    monkeypatch.setattr(server, "RETRY", 0.1)
    for b in server.BANDS.values():
        b.reset()
    server.BANDS["2g"].gain, server.BANDS["5g"].gain = 55, 60


def radio():
    return synth.DemoRadio(seed=1, pace=0.1)


def run(open_radio, body):
    async def go():
        async with TestClient(TestServer(server.make_app(open_radio), host="127.0.0.1")) as c:
            return await asyncio.wait_for(body(c), 40)
    return asyncio.run(go())


async def until(ws, test):
    while True:
        m = json.loads((await ws.receive()).data)
        if test(m):
            return m


class Tone(synth.DemoRadio):
    """A steady carrier at one absolute frequency."""
    mhz = 0.0

    def samples(self, mhz, gain, count):
        n = np.arange(self.sweep.samples)
        f = (self.mhz - mhz) * 1e6
        amp = 500 if abs(f) < self.sweep.fs / 2 else 0
        x = amp * np.exp(2j * np.pi * f / self.sweep.fs * n) + self._noise(len(n), 1)
        return [self._pack(x)] * count


@pytest.mark.parametrize("key", ["2g", "5g"])
def test_every_step_puts_a_carrier_at_its_true_frequency(key):
    band, r = server.BANDS[key], Tone()
    width = band.freq[1] - band.freq[0]
    for c in band.centers:
        r.mhz = c + 7.3
        if r.mhz > band.freq[-1]:
            continue
        band.reset()
        for s, lo in enumerate(band.centers):
            band.ingest(s, *server.spectra(r.samples(lo, 50, 1)))
        assert abs(band.freq[np.nanargmax(band.avg.reshape(-1, band.reduce).max(1))] - r.mhz) <= width


def test_steady_carrier_does_not_count_as_airtime():
    band, r = server.BANDS["2g"], Tone(seed=2)
    r.mhz = 2424.0
    for _ in range(5):
        for s, lo in enumerate(band.centers):
            band.ingest(s, *server.spectra(r.samples(lo, 50, 1)))
    assert max(c["busy"] for c in band.channels) < 2


@pytest.mark.parametrize("key", ["2g", "5g"])
def test_every_slice_uses_consecutive_bins(key):
    band = server.BANDS[key]
    for s in range(len(band.centers)):
        assert set(np.diff(band.bin[band.step == s])) == {1}


@pytest.mark.parametrize("duty", [0.3, 0.8, 0.95])
def test_airtime_is_right_from_the_start(duty):
    band, rng = server.BANDS["2g"], np.random.default_rng(1)
    for _ in range(40):
        frames = rng.gamma(4, 0.25, (320, server.NFFT)) * 1e-6
        frames[rng.random(320) < duty] *= 1000
        band.ingest(0, frames, 100)
    assert band.channels[0]["busy"] == pytest.approx(100 * duty, abs=4)


@pytest.mark.parametrize("empty", [1, server.KEEP])   # buffers of zeros among the five
def test_missing_samples_leave_no_trace(empty):
    band, r = server.BANDS["2g"], synth.DemoRadio(seed=1, pace=0)
    good = r.samples(2422, 55, server.KEEP)
    band.ingest(0, *server.spectra([bytes(len(good[0]))] * empty + good[empty:]))
    json.dumps(band.message(True), allow_nan=False)
    for s, c in enumerate(band.centers):
        band.ingest(s, *server.spectra(r.samples(c, 55, server.KEEP)))
    m = band.message(True)
    json.dumps(m, allow_nan=False)
    assert None not in m["avg"] and all(c["level"] > -100 and c["busy"] < 100 for c in m["channels"])


@pytest.mark.parametrize("change", [dict(paused=True), dict(focus="5g"), dict(identify=False)])
def test_old_devices_are_dropped_even_when_nothing_is_identified(change):
    async def body(c):
        ws = await c.ws_connect("/ws")
        await until(ws, lambda m: m["type"] == "ident" and m["wifi"] and m["ble"])
        await ws.send_json(change)
        await until(ws, lambda m: m["type"] == "status")
        s = c.app[server.SCANNER]
        while s.job and not s.job.done():
            await asyncio.sleep(0.01)
        with s.lists:
            for d in [*s.wifi.values(), *s.le.values()]:
                d["last"] = time.time() - 3600
        m = await until(ws, lambda m: m["type"] == "ident" and not m["wifi"] and not m["ble"])
        assert m["keep"] == dict(wifi=server.KEEP_WIFI, ble=server.KEEP_BLE)
    run(radio, body)


def test_adverts_without_an_address_are_not_one_device():
    s = server.Scanner(lambda m: None, None)
    x = synth.ble_packet(b"\x07\x07\x06\x18\x34\x12\x05\x10\x20", 37)
    s.decode_job("ble", 37, synth.DemoRadio._pack(np.concatenate([np.zeros(4096), 100 * x, np.zeros(4096)])))
    assert s.seen_msg["ble"] == [] and s.seen_msg["no_addr"]


def test_each_run_has_its_own_session():
    async def body(c):
        a, b = [json.loads((await (await c.ws_connect("/ws")).receive()).data)["session"] for _ in range(2)]
        assert a == b
        seen.append(a)
    seen = []
    run(radio, body)
    run(radio, body)
    assert seen[0] != seen[1]


def test_demo_stream_names_the_networks():
    async def body(c):
        page = await c.get("/")
        assert page.status == 200 and "Wi-Fi spectrum" in await page.text()
        ws = await c.ws_connect("/ws")
        assert (await until(ws, lambda m: True))["type"] == "meta"
        assert (await until(ws, lambda m: m["type"] == "status" and m["state"] == "scanning"))["demo"]
        sweep = await until(ws, lambda m: m["type"] == "sweep" and m["row"])
        assert None not in sweep["avg"]
        want = {"Demo-Home", "Demo-Office", "Demo-Cafe", ""}
        m = await until(ws, lambda m: m["type"] == "ident" and m["ble"] and {d["ssid"] for d in m["wifi"]} == want)
        assert {d["ssid"]: d["channel"] for d in m["wifi"] if d["ssid"]} == {"Demo-Home": 1, "Demo-Office": 6, "Demo-Cafe": 11}
        assert "Demo Watch" in {d["name"] for d in m["ble"]}
    run(radio, body)


def test_gain_focus_and_pause():
    async def body(c):
        ws = await c.ws_connect("/ws")
        await until(ws, lambda m: m.get("state") == "scanning")
        await ws.send_json(dict(band="5g", gain=41))  # not being swept yet: shown at once, applied later
        assert (await until(ws, lambda m: m["type"] == "status"))["gains"]["5g"] == 41
        await ws.send_json(dict(focus="5g"))
        assert (await until(ws, lambda m: m["type"] == "sweep" and m["band"] == "5g" and m["row"]))["gain"] == 41
        await ws.send_json(dict(paused=True))
        assert (await until(ws, lambda m: m["type"] == "status" and m["paused"]))["focus"] == "5g"
        await ws.send_str("not json")
        await ws.send_json([1, 2])
        await ws.send_json(dict(band=[], focus={}, gain="x"))
        await ws.send_json(dict(paused=False, focus="both"))
        await until(ws, lambda m: m["type"] == "sweep" and m["band"] == "2g")
    run(radio, body)


def test_identification_slows_down_after_the_first_round_and_can_be_switched_off(monkeypatch):
    now, taken = [1000.0], []
    monkeypatch.setattr(server, "IDENT_EVERY", 1.5)
    monkeypatch.setattr(server, "IDENT_SLOW", 10.0)
    monkeypatch.setattr(server, "time", SimpleNamespace(time=lambda: now[0]))
    s = server.Scanner(lambda m: None, None)
    s.pool = SimpleNamespace(submit=lambda *a: None)
    fake = SimpleNamespace(record=lambda *a: taken.append(now[0]))

    def pass_time(secs):
        taken.clear()
        for _ in range(int(secs * 10)):
            now[0] += 0.1
            s.identify(fake)
        return len(taken)

    n = len(server.IDENT_PLAN)
    assert pass_time(1.6 * n + 1) == n                # one quick round
    assert 9 <= pass_time(100) <= 10                  # then about one every 10 s
    s.command(dict(identify=False))
    assert s.status["identify"] is False and pass_time(60) == 0
    s.command(dict(identify="yes"))                   # not a yes or no: ignored
    assert s.status["identify"] is False
    s.command(dict(identify=True))
    assert s.status["identify"] is True and pass_time(1.6 * n + 1) == n


def test_radio_without_5_ghz_stays_on_2_4():
    class Stock(synth.DemoRadio):                     # a receiver that stops at 3.8 GHz
        def can_tune(self, mhz):
            return 325 <= mhz <= 3800

        def samples(self, mhz, gain, count):
            assert self.can_tune(mhz)
            return super().samples(mhz, gain, count)

    async def body(c):
        ws = await c.ws_connect("/ws")
        assert (await until(ws, lambda m: m.get("state") == "scanning"))["bands"] == ["2g"]
        for f in ("5g", "both"):
            await ws.send_json(dict(focus=f))
            assert (await until(ws, lambda m: m["type"] == "status"))["focus"] == "2g"
        await until(ws, lambda m: m["type"] == "sweep" and m["row"])
    run(lambda: Stock(seed=1, pace=0.1), body)


def test_scanner_recovers_after_the_radio_drops_out():
    opened = []

    class Flaky(synth.DemoRadio):
        def record(self, *a):
            if len(opened) == 1:
                raise OSError(110, "timed out")
            return super().record(*a)

    def make():
        opened.append(1)
        return Flaky(seed=1, pace=0.1)

    async def body(c):
        ws = await c.ws_connect("/ws")
        assert "timed out" in (await until(ws, lambda m: m.get("state") == "error"))["error"]
        await until(ws, lambda m: m.get("state") == "scanning")
        await until(ws, lambda m: m["type"] == "ident" and m["wifi"])
    run(make, body)


def test_other_origins_and_host_names_are_refused():
    async def body(c):
        own = f"127.0.0.1:{c.port}"
        for h in ({"Origin": "http://evil.example"}, {"Host": "evil.example", "Origin": "http://evil.example"},
                  {"Origin": "null"}, {"Origin": "http://127.0.0.1:1"}, {"Origin": "http://127.0.0.1"},
                  {"Origin": f"http://{own}.evil.example"}, {"Origin": f"http://evil.example/{own}"},
                  {"Origin": f"http://localhost:{c.port}"}, {"Host": f"evil.example:{c.port}"},
                  {"Host": f"127.0.0.1.evil.example:{c.port}"}):
            with pytest.raises(WSServerHandshakeError) as e:
                await c.ws_connect("/ws", headers=h)
            assert e.value.status == 403
        assert (await c.get("/", headers={"Host": "evil.example"})).status == 403
        assert (await c.get("/server.py")).status == 404
        for host in (own, f"localhost:{c.port}"):
            await (await c.ws_connect("/ws", headers={"Host": host, "Origin": f"http://{host}"})).close()
    run(radio, body)
