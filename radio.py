# Wi-Fi spectrum scanner for PlutoSDR - hardware wrapper
# Author: Leonardo Capossio - bard0 design - hello@bard0.com
# Copyright (c) 2026 Leonardo Capossio
# SPDX-License-Identifier: MIT
"""Everything specific to the PlutoSDR (AD936x behind libiio) lives here.

To support another receiver, provide a class with the same members: `info`, `can_tune`, `samples`, `record`
and `close`. `synth.DemoRadio` is a second implementation. Samples are int16, I and Q interleaved,
with full scale at +/-2048.
"""
import re
import time
from dataclasses import dataclass


@dataclass(frozen=True)
class Sweep:
    """Settings used while sweeping."""
    fs: int = 61_440_000        # sample rate, Hz
    bandwidth: int = 56_000_000  # analog filter, Hz
    samples: int = 32768        # per buffer, 0.53 ms at the default rate


KERNEL_BUFS = 2


class PlutoRadio:
    def __init__(self, uri=None, sweep=None):
        try:
            import iio
        except (ImportError, OSError, AttributeError) as e:
            raise RuntimeError(f"cannot load libiio 0.x through pylibiio 0.x (see README, Install): {e}") from e
        self.iio = iio
        self.sweep = sweep or Sweep()
        self.buf = None
        self.saved = []
        uri = uri or self.find(iio)
        self.ctx = iio.Context(uri)
        self.ctx.set_timeout(3000)
        self.phy = self.ctx.find_device("ad9361-phy")
        self.adc = self.ctx.find_device("cf-ad9361-lpc")
        if self.phy is None or self.adc is None:
            raise RuntimeError(f"{uri} is not a PlutoSDR-class radio")
        self.lo = self.phy.find_channel("altvoltage0", True)
        self.rx = self.phy.find_channel("voltage0", False)
        txlo = self.phy.find_channel("altvoltage1", True)
        self.info = {"model": self.ctx.attrs.get("hw_model", "PlutoSDR"),
                     "fw": self.ctx.attrs.get("fw_version", "unknown"), "uri": uri}
        self.range_mhz = self._lo_range()
        # Gain comes last: it can only be written back once the gain mode is manual again.
        self.saved = [(ch, a, ch.attrs[a].value) for ch, a in (
            (txlo, "powerdown"), (self.rx, "sampling_frequency"), (self.rx, "rf_bandwidth"),
            (self.lo, "frequency"), (self.rx, "gain_control_mode"), (self.rx, "hardwaregain"))]
        self.gain = None
        try:
            txlo.attrs["powerdown"].value = "1"       # receive only; its default sits inside the 2.4 GHz band
            self.rx.attrs["gain_control_mode"].value = "manual"
            for c in self.adc.channels:
                c.enabled = c.id in ("voltage0", "voltage1")
            self._sweep_mode()
        except Exception:
            self.close()
            raise

    @staticmethod
    def find(iio):
        found = {u: d for u, d in iio.scan_contexts().items() if "Pluto" in d or "AD936" in d}
        if not found:
            raise RuntimeError("no PlutoSDR found")
        return next((u for u in found if u.startswith("usb:")), next(iter(found)))

    def _lo_range(self):
        try:
            lo, _, hi = map(int, re.findall(r"\d+", self.lo.attrs["frequency_available"].value))
            return lo / 1e6, hi / 1e6
        except (KeyError, OSError, ValueError):
            return 70.0, 6000.0

    def can_tune(self, mhz):
        return self.range_mhz[0] <= mhz <= self.range_mhz[1]

    def _configure(self, fs, bandwidth, kernel_bufs):
        self.buf = None                               # release the old buffer before changing the rate
        self.rx.attrs["sampling_frequency"].value = str(fs)
        self.rx.attrs["rf_bandwidth"].value = str(bandwidth)
        self.adc.set_kernel_buffers_count(kernel_bufs)

    def _sweep_mode(self):
        self._configure(self.sweep.fs, self.sweep.bandwidth, KERNEL_BUFS)
        self.buf = self.iio.Buffer(self.adc, self.sweep.samples, False)

    def _tune(self, mhz, gain):
        self.lo.attrs["frequency"].value = str(int(mhz * 1e6))
        if gain != self.gain:
            self.rx.attrs["hardwaregain"].value = str(gain)
            self.gain = gain

    def _read(self):
        self.buf.refill()
        return bytes(self.buf.read())

    def samples(self, mhz, gain, count):
        """Tune, then return `count` buffers. Every queued buffer may predate the retune, so those are dropped."""
        self._tune(mhz, gain)
        for _ in range(KERNEL_BUFS):
            self._read()
        return [self._read() for _ in range(count)]

    def record(self, mhz, gain, fs, bandwidth, secs):
        """One gap-free recording at its own sample rate, then back to sweep settings."""
        try:
            self._configure(fs, bandwidth, 1)
            self._tune(mhz, gain)
            time.sleep(0.01)
            # Opened after tuning, so nothing in it is stale.
            self.buf = self.iio.Buffer(self.adc, int(fs * secs) // 4096 * 4096, False)
            return self._read()
        finally:
            self._sweep_mode()

    def close(self):
        """Put the radio back as it was found."""
        self.buf = None                               # the buffer must go before its context
        for ch, a, v in self.saved:
            try:
                ch.attrs[a].value = v.split()[0]
            except OSError:
                pass                                  # unplugged, or gain is not writable in this gain mode
        self.saved = []
