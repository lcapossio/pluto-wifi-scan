# Wi-Fi spectrum scanner for PlutoSDR - signal generator and demo radio
# Author: Leonardo Capossio - bard0 design - hello@bard0.com
# Copyright (c) 2026 Leonardo Capossio
# SPDX-License-Identifier: MIT
"""Synthesise Wi-Fi beacons and Bluetooth LE adverts as IQ, for the tests and for `server.py --demo`.

Nothing here is ever transmitted. All names and addresses are invented; the addresses are from the
locally administered range.
"""
import binascii
import time

import numpy as np

import decode
from radio import Sweep


def to_bits(data):
    return np.unpackbits(np.frombuffer(data, np.uint8), bitorder="little")


def scramble(bits):
    out = []
    reg = [1, 1, 0, 1, 1, 0, 0]                       # reg[0] is the most recent output bit
    for b in bits:
        o = int(b) ^ reg[3] ^ reg[6]
        out.append(o)
        reg = [o, *reg[:6]]
    return np.array(out, np.uint8)


def dsss_frame(mpdu, rate=1):
    """802.11b long-preamble frame at 1 or 2 Mbit/s, 22 MSPS, unit amplitude. The FCS is added here."""
    body = to_bits(mpdu + binascii.crc32(mpdu).to_bytes(4, "little"))
    us = len(body) // rate
    hdr = to_bits(bytes([10 * rate, 0, us & 255, us >> 8]))
    crc = decode.crc16_plcp(hdr)
    plcp = np.concatenate([np.ones(128, np.uint8), decode.SFD, hdr, [crc >> i & 1 for i in range(15, -1, -1)]])
    s = scramble(np.concatenate([plcp, body]))
    turns = 2 * s[:len(plcp)].astype(int)             # in quarter turns
    if rate == 1:
        turns = 2 * s.astype(int)
    else:
        d = s[len(plcp):].reshape(-1, 2)
        # Dibits in order of transmission: 00 no change, 01 +90, 11 180, 10 -90 degrees.
        turns = np.concatenate([turns, np.array([0, 1, 3, 2])[d[:, 0] * 2 + d[:, 1]]])
    sym = np.exp(0.5j * np.pi * np.cumsum(turns))
    return (sym[:, None] * np.repeat(decode.BARKER, 2)[None, :]).ravel().astype(np.complex64)


def beacon(ssid, bssid, channel, security="WPA2"):
    a = bytes.fromhex(bssid.replace(":", ""))
    ie = bytes([0, len(ssid.encode())]) + ssid.encode() + bytes([1, 4, 0x82, 0x84, 0x8B, 0x96, 3, 1, channel])
    if security != "Open":
        akm = {"WPA2": [2], "WPA3": [8], "WPA2/WPA3": [2, 8]}[security]
        rsn = b"\x01\x00\x00\x0f\xac\x04\x01\x00\x00\x0f\xac\x04" + len(akm).to_bytes(2, "little")
        rsn += b"".join(b"\x00\x0f\xac" + bytes([k]) for k in akm) + b"\x00\x00"
        ie += bytes([48, len(rsn)]) + rsn
    cap = 0x01 if security == "Open" else 0x11
    return b"\x80\x00\x00\x00" + b"\xff" * 6 + a + a + b"\x00\x00" + bytes(8) + b"\x64\x00" + bytes([cap, 4]) + ie


def ble_adv(addr, payload, channel, pdu_type=0, random=True):
    """Bluetooth LE advertising packet, 8 MSPS, unit amplitude."""
    pdu = bytes.fromhex(addr.replace(":", ""))[::-1] + payload
    return ble_packet(bytes([pdu_type | (0x40 if random else 0), len(pdu)]) + pdu, channel)


def ble_packet(pdu, channel):
    b = to_bits(pdu)
    crc = decode.crc24_ble(b)
    b = np.concatenate([b, np.array([crc >> i & 1 for i in range(23, -1, -1)], np.uint8)])
    b = np.concatenate([to_bits(b"\xaa\xd6\xbe\x89\x8e"), b ^ decode.WHITE[channel][:len(b)]])
    f = np.repeat(2.0 * b - 1, 8)
    g = np.exp(-0.5 * (np.arange(-12, 13) / 3.0) ** 2)
    f = np.convolve(f, g / g.sum(), "same") * 250e3
    return np.exp(2j * np.pi * np.cumsum(f) / decode.BLE_FS).astype(np.complex64)


NETWORKS = [  # name, address, channel, security, amplitude in ADC counts, share of airtime
    ("Demo-Home", "02:00:00:00:00:01", 1, "WPA2", 220, 0.30), ("Demo-Office", "02:00:00:00:00:02", 6, "WPA2/WPA3", 90, 0.12),
    ("", "02:00:00:00:00:03", 6, "WPA3", 70, 0.02), ("Demo-Cafe", "02:00:00:00:00:04", 11, "Open", 50, 0.06),
    ("", "", 44, "", 40, 0.08), ("", "", 157, "", 60, 0.04)]
DEVICES = [("c2:00:00:00:00:01", b"\x0b\x09Demo Watch", 90), ("d2:00:00:00:00:02", b"\x05\xff\x4c\x00\x10\x05", 45)]


class DemoRadio:
    """Simulated receiver with the same members as radio.PlutoRadio."""

    def __init__(self, uri=None, sweep=None, seed=None, pace=1.0):
        self.sweep = sweep or Sweep()
        self.rng = np.random.default_rng(seed)
        self.pace = pace
        self.info = {"model": "Simulated radio", "fw": "demo", "uri": "demo", "demo": True}

    def can_tune(self, mhz):
        return True

    def _noise(self, n, rms):
        return (self.rng.normal(0, rms, n) + 1j * self.rng.normal(0, rms, n)).astype(np.complex64)

    @staticmethod
    def _pack(x):
        out = np.empty(2 * len(x), np.int16)
        out[0::2] = np.clip(np.rint(x.real), -2048, 2047)
        out[1::2] = np.clip(np.rint(x.imag), -2048, 2047)
        return out.tobytes()

    def samples(self, mhz, gain, count):
        n, fs = self.sweep.samples, self.sweep.fs
        time.sleep(self.pace * 0.009 * count)
        g = 10 ** ((gain - 55) / 20)
        f = np.fft.fftfreq(n, 1 / fs) / 1e6 + mhz
        out = []
        for _ in range(count):
            x = self._noise(n, 2.5 + 2.0 * g)
            for _name, _mac, ch, _sec, amp, duty in NETWORKS:
                fc = (2407 if ch < 15 else 5000) + 5 * ch
                if abs(fc - mhz) > 30 or self.rng.random() > 2 * duty:
                    continue
                burst = np.fft.ifft(np.fft.fft(self._noise(n, 1.0)) * (np.abs(f - fc) < 8.5))
                a = int(self.rng.integers(0, n // 2))
                x[a:a + n // 2] += amp * g * burst[a:a + n // 2] / np.std(burst)
            out.append(self._pack(x))
        return out

    def record(self, mhz, gain, fs, bandwidth, secs):
        time.sleep(self.pace * secs)
        n = int(fs * secs) // 4096 * 4096
        g = 10 ** ((gain - 55) / 20)
        x = self._noise(n, 2.5 + 2.0 * g)
        if fs == decode.WIFI_FS:
            sent = [(dsss_frame(beacon(s, a, c, sec)), amp) for s, a, c, sec, amp, _ in NETWORKS if a and 2407 + 5 * c == mhz]
        else:
            ch = {v: k for k, v in decode.BLE_CH.items()}[mhz]
            sent = [(ble_adv(a, p, ch), amp) for a, p, amp in DEVICES]
        slot = n // max(1, len(sent))
        for i, (s, amp) in enumerate(sent):           # one slot each, so packets never collide
            if len(s) < slot:
                a = i * slot + int(self.rng.integers(0, slot - len(s)))
                x[a:a + len(s)] += amp * g * s * np.exp(2j * np.pi * 15e3 / fs * np.arange(len(s)))
        return self._pack(x)

    def check(self):
        pass

    def release(self):
        pass

    def close(self):
        pass
