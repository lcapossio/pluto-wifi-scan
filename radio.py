# Wi-Fi spectrum scanner for PlutoSDR - hardware wrapper
# Author: Leonardo Capossio - bard0 design - hello@bard0.com
# Copyright (c) 2026 Leonardo Capossio
# SPDX-License-Identifier: MIT
"""Everything specific to the PlutoSDR (AD936x behind libiio) lives here.

To support another receiver, provide a class with the same members: `info`, `can_tune`, `samples`, `record`,
`check`, `release` and `close`. `synth.DemoRadio` is a second implementation. Samples are int16, I and Q interleaved,
with full scale at +/-2048.
"""
import logging
import math
import re
import time
from dataclasses import dataclass

log = logging.getLogger("wifi-scan")


@dataclass(frozen=True)
class Sweep:
    """Settings used while sweeping."""
    fs: int = 61_440_000        # sample rate, Hz
    bandwidth: int = 56_000_000  # analog filter, Hz
    samples: int = 32768        # per buffer, 0.53 ms at the default rate


KERNEL_BUFS = 2
LIBIIO_BUFS = 4             # libiio's default; the value in use cannot be read


def same(a, b):
    """Compare two attribute values, allowing for the driver rounding numbers."""
    a, b = a.split()[0], b.split()[0]
    try:
        return math.isclose(float(a), float(b), rel_tol=1e-5)
    except ValueError:
        return a == b


class PlutoRadio:
    def __init__(self, uri=None, sweep=None, originals=None):
        """`originals` remembers how each radio was found; share one dict to keep that across reconnects."""
        try:
            import iio
        except (ImportError, OSError, AttributeError) as e:
            raise RuntimeError(f"cannot load libiio 0.x through pylibiio 0.x (see README, Install): {e}") from e
        self.iio = iio
        self.sweep = sweep or Sweep()
        self.originals = {} if originals is None else originals
        self.buf = None
        uri = uri or self.find(iio)
        self.ctx = iio.Context(uri)
        self.ctx.set_timeout(3000)
        self.phy = self.ctx.find_device("ad9361-phy")
        self.adc = self.ctx.find_device("cf-ad9361-lpc")
        if self.phy is None or self.adc is None:
            raise RuntimeError(f"{uri} is not a PlutoSDR-class radio")
        if "calib_mode" not in self.phy.attrs:
            raise RuntimeError("this radio's driver cannot keep its transmit oscillator off")
        self.lo = self.phy.find_channel("altvoltage0", True)
        self.rx = self.phy.find_channel("voltage0", False)
        self.info = {"model": self.ctx.attrs.get("hw_model", "PlutoSDR"),
                     "fw": self.ctx.attrs.get("fw_version", "unknown"), "uri": uri}
        self.range_mhz = self._lo_range()
        # In the order they are put back: the transmit oscillator comes last, once the rest is settled.
        self.settings = {
            "sample rate": self.rx.attrs["sampling_frequency"], "bandwidth": self.rx.attrs["rf_bandwidth"],
            "frequency": self.lo.attrs["frequency"], "gain mode": self.rx.attrs["gain_control_mode"],
            "gain": self.rx.attrs["hardwaregain"], "calibration mode": self.phy.attrs["calib_mode"],
            "transmit oscillator off": self.phy.find_channel("altvoltage1", True).attrs["powerdown"]}
        # After a dropout the radio may still hold this program's settings, so only the first look counts.
        self.serial = self.ctx.attrs.get("hw_serial", uri)
        if self.serial not in self.originals:
            self.originals[self.serial] = {k: a.value.split()[0] for k, a in self.settings.items()}
        self.gain = None
        try:
            # Receive only. By default the driver turns the transmit oscillator on for a moment, to calibrate it,
            # at every change of rate or bandwidth. So that is switched off before anything else is changed.
            self.settings["calibration mode"].value = "manual_tx_quad"
            self.settings["transmit oscillator off"].value = "1"
            self.check()
            self.settings["gain mode"].value = "manual"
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

    def check(self):
        """Raise if the radio is gone, or no longer set to receive only (it restarted, or another program changed it)."""
        if (self.settings["calibration mode"].value.split()[0] != "manual_tx_quad"
                or self.settings["transmit oscillator off"].value != "1"):
            raise RuntimeError("the radio is no longer set to receive only")

    def _configure(self, fs, bandwidth, kernel_bufs):
        self.buf = None                               # release the old buffer before changing the rate
        self.settings["sample rate"].value = str(fs)
        self.settings["bandwidth"].value = str(bandwidth)
        got = float(self.settings["bandwidth"].value)
        if got < 0.99 * bandwidth:
            raise RuntimeError(f"this radio is limited to {got / 1e6:g} MHz of bandwidth and the scanner needs "
                               f"{bandwidth / 1e6:g} (see README, Limits)")
        got = float(self.adc.find_channel("voltage0", False).attrs["sampling_frequency"].value)
        if abs(got - fs) > 1e-4 * fs:
            raise RuntimeError(f"the radio delivers {got / 1e6:g} MSPS instead of {fs / 1e6:g}; "
                               "unplug it and plug it back in to clear another program's settings")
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
        # On an error nothing more is asked of the radio: the failed buffer is still open until the caller has
        # dealt with the exception, and the rate must not change under it.
        self._configure(fs, bandwidth, 1)
        self._tune(mhz, gain)
        time.sleep(0.01)
        # Opened after tuning, so nothing in it is stale.
        self.buf = self.iio.Buffer(self.adc, int(fs * secs) // 4096 * 4096, False)
        raw = self._read()
        self._sweep_mode()
        return raw

    def release(self):
        """Let go of a radio that failed, without changing it: the transmit oscillator stays off."""
        self.buf = None                               # the buffer must go before its context
        self.settings = {}
        self.lo = self.rx = self.adc = self.phy = self.ctx = None

    def close(self):
        """Put the radio back as it was found. If that fails, `originals` keeps the values for another try."""
        if self.ctx is None:
            return
        self.buf = None
        old, failed = self.originals.get(self.serial, {}), []
        for name, v in old.items():
            if name == "gain" and old["gain mode"] != "manual":
                continue                              # the radio sets it by itself in this mode
            try:
                self.settings[name].value = v
                if not same(self.settings[name].value, v):
                    failed.append(name)
            except OSError as e:
                failed.append(f"{name} ({e})")
        try:
            self.adc.set_kernel_buffers_count(LIBIIO_BUFS)
        except OSError as e:
            failed.append(f"buffer count ({e})")
        if failed:
            log.warning("could not put back the radio's %s", ", ".join(failed))
        else:
            self.originals.pop(self.serial, None)
        self.release()
