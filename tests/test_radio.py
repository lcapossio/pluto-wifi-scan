# Wi-Fi spectrum scanner for PlutoSDR - radio wrapper tests
# Author: Leonardo Capossio - bard0 design - hello@bard0.com
# Copyright (c) 2026 Leonardo Capossio
# SPDX-License-Identifier: MIT
"""Runs radio.PlutoRadio against a stand-in for libiio, so that failures can be produced on demand."""
import sys
import time
from types import SimpleNamespace

import numpy as np
import pytest

import radio
import server
from radio import PlutoRadio


class Attr:
    def __init__(self, board, name, value):
        self.board, self.name, self.text = board, name, value

    @property
    def value(self):
        self.board.touch(self.name)
        return self.text

    @value.setter
    def value(self, v):
        self.board.touch(self.name)
        self.board.written(self.name, v)
        self.text = v


class Board:
    """An AD936x as radio.py sees it. Records what must never happen while scanning."""

    def __init__(self, serial="A", max_bw=56_000_000, decimation=1):
        self.serial, self.max_bw, self.decimation = serial, max_bw, decimation
        self.broken, self.fail_read = set(), False    # attributes that raise, or "all"
        self.tx_pulses = self.changed_under_buffer = self.buffers = self.reads = 0
        self.kernel_buffers = 4
        a = self.attrs = {n: Attr(self, n, v) for n, v in dict(
            sampling_frequency="30720000", rf_bandwidth="18000000", gain_control_mode="slow_attack",
            hardwaregain="71.000000 dB", rx_lo="2400000000", powerdown="0", calib_mode="auto", adc_rate="30720000",
        ).items()}
        a["frequency_available"] = Attr(self, "frequency_available", "[70000000 1 6000000000]")

    def touch(self, name):
        if "all" in self.broken or name in self.broken:
            raise OSError(32, "broken pipe")

    def written(self, name, v):
        if name in ("sampling_frequency", "rf_bandwidth"):
            self.changed_under_buffer += self.buffers > 0
            # What the driver does unless told otherwise: turn the transmit oscillator on to calibrate it.
            self.tx_pulses += self.attrs["powerdown"].text == "1" and self.attrs["calib_mode"].text != "manual_tx_quad"
        if name == "sampling_frequency":
            self.attrs["adc_rate"].text = str(int(v) // self.decimation)
        if name == "gain_control_mode" and v != "manual":
            self.attrs["hardwaregain"].text = "71.000000 dB"         # the chip now chooses it
        if name == "hardwaregain" and self.attrs["gain_control_mode"].text != "manual":
            raise OSError(22, "invalid argument")

    def state(self):
        return {n: a.text.split()[0] for n, a in self.attrs.items()} | {"kernel_buffers": self.kernel_buffers}

    def module(self):
        board, a = self, self.attrs

        def pick(**names):
            return SimpleNamespace(id="", enabled=False, attrs={k: a[v] for k, v in names.items()})
        channels = {
            "altvoltage0": pick(frequency="rx_lo", frequency_available="frequency_available"),
            "altvoltage1": pick(powerdown="powerdown"),
            "voltage0": pick(sampling_frequency="sampling_frequency", rf_bandwidth="rf_bandwidth",
                             gain_control_mode="gain_control_mode", hardwaregain="hardwaregain")}
        phy = SimpleNamespace(attrs={"calib_mode": a["calib_mode"]}, find_channel=lambda i, out: channels[i])

        class Adc:
            channels = [SimpleNamespace(id=f"voltage{k}", enabled=False) for k in range(2)]

            def find_channel(self, i, out):
                return pick(sampling_frequency="adc_rate")

            def set_kernel_buffers_count(self, n):
                board.touch("kernel_buffers")
                board.kernel_buffers = n

        class Context:
            def __init__(self, uri):
                board.touch("context")
                self.attrs = {"hw_serial": board.serial}

            def set_timeout(self, ms):
                pass

            def find_device(self, name):
                return phy if name == "ad9361-phy" else Adc()

        class Buffer:
            def __init__(self, dev, n, cyclic):
                board.buffers += 1
                self.n = n

            def refill(self):
                board.reads += 1
                if board.fail_read:
                    raise OSError(110, "timed out")

            def read(self):
                time.sleep(0.001)
                return np.random.default_rng(1).integers(-9, 9, 2 * self.n, np.int16).tobytes()

            def __del__(self):
                board.buffers -= 1
        return SimpleNamespace(Context=Context, Buffer=Buffer, scan_contexts=lambda: {"usb:1": "PlutoSDR"})


@pytest.fixture
def board(monkeypatch):
    def plug(**kw):
        b = Board(**kw)
        monkeypatch.setitem(sys.modules, "iio", b.module())
        return b
    plug.first = plug()
    return plug


def test_transmit_oscillator_stays_off_from_start_to_close(board):
    b = board.first
    before = b.state()
    r = PlutoRadio()
    r.samples(2422, 55, 1)
    r.record(2412, 55, 22_000_000, 20_000_000, 0.001)
    r.samples(2422, 55, 1)
    assert (b.attrs["powerdown"].text, b.tx_pulses, b.changed_under_buffer) == ("1", 0, 0)
    r.close()
    r.close()                                         # harmless
    assert b.state() == before and b.tx_pulses == 0 and r.originals == {}


def test_manual_gain_is_put_back(board):
    a = board.first.attrs
    a["gain_control_mode"].text, a["hardwaregain"].text = "manual", "33.000000 dB"
    r = PlutoRadio()
    r.samples(2422, 50, 1)
    r.close()
    assert (a["gain_control_mode"].text, a["hardwaregain"].text) == ("manual", "33.000000")


def test_original_settings_survive_a_dropout(board):
    b, originals = board.first, {}
    before = b.state()
    r = PlutoRadio(originals=originals)
    b.broken.add("all")
    r.close()                                         # nothing can be written: the values are kept
    b.broken.clear()
    r = PlutoRadio(originals=originals)
    r.close()
    assert b.state() == before and originals == {}


def test_each_radio_gets_its_own_settings_back(board):
    originals = {}
    PlutoRadio(originals=originals).release()
    b = board(serial="B")
    b.attrs["rx_lo"].text = "915000000"
    PlutoRadio(originals=originals).close()
    assert b.attrs["rx_lo"].text == "915000000" and list(originals) == ["A"]


@pytest.mark.parametrize("attr", ["sampling_frequency", "rf_bandwidth", "rx_lo", "gain_control_mode", "calib_mode", "powerdown"])
def test_a_setting_that_cannot_be_put_back_is_reported_and_the_rest_still_are(board, attr, caplog):
    b = board.first
    before = b.state()
    r = PlutoRadio()
    b.broken.add(attr)
    r.close()
    assert "could not put back" in caplog.text and r.originals
    assert {k for k, v in b.state().items() if v != before[k]} <= {attr, "adc_rate", "hardwaregain"}


def test_failed_recording_leaves_the_radio_alone(board):
    b = board.first
    r = PlutoRadio()
    b.fail_read = True
    with pytest.raises(OSError, match="timed out"):
        r.record(2412, 55, 22_000_000, 20_000_000, 0.001)
    assert b.attrs["sampling_frequency"].text == "22000000" and b.changed_under_buffer == 0
    r.release()
    assert b.attrs["powerdown"].text == "1"


@pytest.mark.parametrize("kw,why", [(dict(max_bw=20_000_000), "20 MHz of bandwidth"), (dict(decimation=8), "7.68 MSPS")])
def test_unsuitable_radio_is_refused_and_left_as_found(board, kw, why, monkeypatch):
    b = board(**kw)
    a, before = b.attrs["rf_bandwidth"], b.state()
    monkeypatch.setattr(Attr, "__setattr__", lambda s, k, v: object.__setattr__(
        s, k, str(min(int(v), b.max_bw)) if s is a and k == "text" else v))
    with pytest.raises(RuntimeError, match=why):
        PlutoRadio()
    after = b.state()
    assert {k: v for k, v in after.items() if k != "adc_rate"} == {k: v for k, v in before.items() if k != "adc_rate"}


def test_restarted_radio_is_noticed(board):
    r = PlutoRadio()
    r.check()
    board.first.attrs["powerdown"].text = "0"
    with pytest.raises(RuntimeError, match="receive only"):
        r.check()


@pytest.fixture
def scanner(monkeypatch):
    monkeypatch.setattr(server, "IDENT_EVERY", 0)
    monkeypatch.setattr(server, "IDENT_SLOW", 0)
    monkeypatch.setattr(server, "RETRY", 0.05)
    originals = {}
    s = server.Scanner(lambda m: None, lambda: PlutoRadio(None, radio.Sweep(samples=4096), originals), originals)
    yield s
    s.stop.set()                                      # or a failed test would never end
    s.join(20)


def wait_for(test):
    end = time.monotonic() + 20
    while not test():
        assert time.monotonic() < end
        time.sleep(0.005)


def test_scanner_puts_the_radio_back_when_stopped(board, scanner):
    b, s = board.first, scanner
    before = b.state()
    assert not s.daemon
    s.start()
    wait_for(lambda: s.ident_n >= 2)
    s.stop.set()
    s.join(20)
    assert not s.is_alive() and b.state() == before
    assert (b.tx_pulses, b.changed_under_buffer, b.buffers) == (0, 0, 0)


def test_scanner_keeps_the_oscillator_off_between_retries_and_still_puts_the_radio_back(board, scanner):
    b, s = board.first, scanner
    before = b.state()
    s.start()
    wait_for(lambda: s.ident_n >= 1)
    b.broken.add("context")                           # it will stay away until the scanner is stopped
    b.fail_read = True
    wait_for(lambda: s.status["state"] == "error")
    n = b.reads
    wait_for(lambda: s.retry > 0.2)
    assert b.attrs["powerdown"].text == "1" and b.buffers == 0 and b.reads == n
    b.broken.clear()
    b.fail_read = False
    s.stop.set()
    s.join(20)
    assert not s.is_alive() and b.state() == before
    assert (b.tx_pulses, b.changed_under_buffer) == (0, 0)


@pytest.mark.parametrize("stuck", [True, False])
def test_program_ends_even_if_the_radio_hangs(stuck, monkeypatch, caplog):
    ended = []
    monkeypatch.setattr(sys, "argv", ["server.py", "--demo"])
    monkeypatch.setattr(server.os, "_exit", ended.append)
    scanner = SimpleNamespace(is_alive=lambda: stuck)
    monkeypatch.setattr(server.web, "run_app", lambda app, **kw: app.update({server.SCANNER: scanner}))
    server.main()
    assert ended == [1] * stuck and ("not put back" in caplog.text) == stuck


def test_scanner_says_so_when_the_radio_cannot_be_put_back(board, scanner, caplog):
    b, s = board.first, scanner
    s.start()
    wait_for(lambda: s.ident_n >= 1)
    b.broken.add("all")
    s.stop.set()
    s.join(20)
    assert not s.is_alive() and "could not be put back" in caplog.text
