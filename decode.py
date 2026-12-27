# Wi-Fi spectrum scanner for PlutoSDR - packet decoders
# Author: Leonardo Capossio - bard0 design - hello@bard0.com
# Copyright (c) 2026 Leonardo Capossio
# SPDX-License-Identifier: MIT
"""Decode what 2.4 GHz transmitters broadcast about themselves, from raw IQ.

Wi-Fi: 802.11b DSSS frames at 1 and 2 Mbit/s (the rates nearly all 2.4 GHz beacons use).
Bluetooth LE: advertising packets on channels 37, 38, 39.
Every frame returned has passed its own CRC, so names and addresses are not guesses.
"""
import binascii

import numpy as np
from scipy.signal import firwin, oaconvolve

WIFI_FS = 22_000_000     # two samples per DSSS chip
BLE_FS = 8_000_000       # eight samples per bit
BLE_CH = {37: 2402, 38: 2426, 39: 2480}

BARKER = np.array([1, -1, 1, 1, -1, 1, 1, 1, -1, -1, -1], np.float32)
SPS = 22                 # samples per DSSS symbol
WSYM = 32                # symbols per timing window


def bits_to_bytes(b):
    return np.packbits(np.asarray(b, np.uint8), bitorder="little").tobytes()


def crc16_plcp(bits):
    r = 0xFFFF
    for b in bits:
        r = ((r << 1) & 0xFFFF) ^ (0x1021 if (r >> 15) ^ int(b) else 0)
    return r ^ 0xFFFF


SFD = np.array([(0xF3A0 >> i) & 1 for i in range(16)], np.uint8)


def descramble(b):
    o = b.copy()
    o[4:] ^= b[:-4]
    o[7:] ^= b[:-7]
    return o


def find(bits, pattern, max_err=0):
    if len(bits) < len(pattern):
        return []
    s = np.lib.stride_tricks.sliding_window_view(bits, len(pattern))
    return np.flatnonzero((s != pattern).sum(1) <= max_err)


def dsss(x):
    """x: complex IQ at 22 MSPS centred on the channel. Returns CRC-checked MPDUs."""
    c = oaconvolve(x, np.repeat(BARKER, 2)[::-1], mode="valid")
    step = WSYM * SPS
    nw = len(c) // step
    fold = (np.abs(c[:nw * step]) ** 2).reshape(nw, WSYM, SPS).mean(1)
    fold = fold + 0.5 * (np.roll(fold, 1, 1) + np.roll(fold, -1, 1))
    good = fold.max(1) > 3.0 * np.median(fold, 1)
    out, w = [], 0
    while w < nw:
        if not good[w]:
            w += 1
            continue
        a = w
        while w < nw and good[max(a, w - 2):w + 1].any():     # tolerate two weak windows
            w += 1
        if w - a < 6:
            continue
        a = max(0, a - 1)
        # Follow the symbol phase window by window; unwrapping keeps the symbol count continuous.
        ph = np.zeros(w - a, int)
        cur = None
        for i in range(a, w):
            p = int(fold[i].argmax())
            if cur is None or not good[i]:
                cur = p if cur is None else cur
            else:
                d = (p - cur + SPS // 2) % SPS - SPS // 2
                cur = cur + d if abs(d) <= 3 or not good[i - 1] else cur
            ph[i - a] = cur
        idx = (np.arange(a, w)[:, None] * step + np.arange(WSYM)[None, :] * SPS + ph[:, None]).ravel()
        idx = idx[(idx >= 0) & (idx < len(c))]
        s = c[idx]
        d = s[1:] * np.conj(s[:-1])
        # A frequency offset turns every symbol by the same small angle.
        sq = oaconvolve(d ** 2 / (np.abs(d) + 1e-9), np.ones(101), mode="same")
        d1 = d * np.exp(-0.5j * np.angle(sq))
        raw = (d1.real < 0).astype(np.uint8)
        bits = descramble(raw)
        end = 0
        for k in find(bits, SFD):
            h = k + 16
            if h < end or h + 48 > len(bits) or crc16_plcp(bits[h:h + 32]) != int("".join(map(str, bits[h + 32:h + 48])), 2):
                continue
            hdr = bits_to_bytes(bits[h:h + 32])
            rate, us = hdr[0], hdr[2] | hdr[3] << 8
            p0 = h + 48
            if p0 + us > len(raw):
                continue
            if rate == 0x0A:
                pb = bits[p0:p0 + us]
            elif rate == 0x14:
                rot = np.exp(-0.5j * np.angle(np.sum(d[k - 40:p0] ** 2)))
                q = np.rint(np.angle(d[p0:p0 + us] * rot) / (np.pi / 2)).astype(int) % 4
                dib = np.array([[0, 0], [0, 1], [1, 1], [1, 0]], np.uint8)[q].ravel()
                pb = descramble(np.concatenate([raw[p0 - 7:p0], dib]))[7:]
            else:
                continue
            m = bits_to_bytes(pb[:len(pb) // 8 * 8])
            if len(m) < 14 or binascii.crc32(m[:-4]) != int.from_bytes(m[-4:], "little"):
                continue
            i0, i1 = idx[k], idx[min(p0 + us, len(idx) - 1)]
            out.append(dict(mpdu=m[:-4], rate=1 if rate == 0x0A else 2, start=int(i0),
                            power=float(10 * np.log10(np.mean(np.abs(x[i0:i1]) ** 2) / 2048 ** 2))))
            end = p0 + us
    return out


def mac(b):
    return ":".join(f"{v:02x}" for v in b)


def rsn_security(v):
    """Name the security in an RSN element, or say "Protected" when it is incomplete or uses something else."""
    n = v[6] | v[7] << 8 if len(v) >= 8 else 0
    j = 8 + 4 * n
    k = v[j] | v[j + 1] << 8 if n and len(v) >= j + 2 else 0
    if not k or len(v) < j + 2 + 4 * k:
        return "Protected"
    suites = [v[j + 2 + 4 * q:j + 6 + 4 * q] for q in range(k)]
    akm = {s[3] for s in suites if s[:3] == b"\x00\x0f\xac"}       # other makers number theirs differently
    sae, psk = akm & {8, 9, 24, 25}, akm & {2, 4, 6, 19, 20}
    return ("WPA2/WPA3" if sae and psk else "WPA3" if sae else "WPA2" if psk
            else "Enterprise" if akm & {1, 3, 5, 11, 12, 13, 22, 23} else "Enhanced Open" if 18 in akm else "Protected")


def parse_beacon(m):
    """Beacon or probe response -> what the access point says about itself, else None."""
    if len(m) < 36 or m[0] not in (0x80, 0x50):
        return None
    r = dict(bssid=mac(m[16:22]), ssid="", channel=None, security="WEP" if m[34] & 0x10 else "Open", gen="802.11b/g")
    i = 36
    while i + 2 <= len(m) and i + 2 + m[i + 1] <= len(m):
        t, v = m[i], m[i + 2:i + 2 + m[i + 1]]
        i += 2 + len(v)
        if t == 0 and len(v) <= 32:
            r["ssid"] = v.decode("utf-8", "replace") if any(v) else ""
        elif t == 3 and len(v) == 1 and 1 <= v[0] <= 14:
            r["channel"] = v[0]
        elif t == 48:
            r["security"] = rsn_security(v)
        elif t == 221 and v[:4] == b"\x00\x50\xf2\x01" and r["security"] in ("WEP", "Open"):
            r["security"] = "WPA"
        elif t == 45 and len(v) >= 26 and r["gen"] == "802.11b/g":
            r["gen"] = "Wi-Fi 4"
        elif t == 61 and len(v) >= 22 and 1 <= v[0] <= 14:
            r["channel"] = r["channel"] or v[0]
        elif t == 255 and len(v) >= 22 and v[0] == 35 and r["gen"] != "Wi-Fi 7":
            r["gen"] = "Wi-Fi 6"
        elif t == 255 and len(v) >= 13 and v[0] == 108:
            r["gen"] = "Wi-Fi 7"
    return r


def _whiten(ch, n):
    # Register positions 0..6: position 0 is one, then the channel number, most significant bit first.
    p = [1] + [ch >> i & 1 for i in range(5, -1, -1)]
    o = np.zeros(n, np.uint8)
    for i in range(n):
        t = p[6]
        o[i] = t
        p = [t, p[0], p[1], p[2], p[3] ^ t, p[4], p[5]]
    return o


WHITE = {c: _whiten(c, 8 * 42) for c in BLE_CH}
BLE_SYNC = np.array([(0x8E89BED6AA >> i) & 1 for i in range(40)], np.uint8)[4:]
BLE_TAPS = firwin(33, 0.65e6, fs=BLE_FS).astype(np.float32)
BLE_TYPES = {0: "ADV_IND", 1: "ADV_DIRECT_IND", 2: "ADV_NONCONN_IND", 3: "SCAN_REQ", 4: "SCAN_RSP",
             5: "CONNECT_IND", 6: "ADV_SCAN_IND", 7: "ADV_EXT_IND"}


def crc24_ble(bits):
    r = [(0x555555 >> i) & 1 for i in range(23, -1, -1)]      # r[0] is bit 23
    r = int("".join(map(str, r)), 2)
    for b in bits:
        f = (r >> 23 & 1) ^ int(b)
        r = (r << 1) & 0xFFFFFF
        if f:
            r ^= 0x00065B
    return r


def ble(x, ch):
    """x: complex IQ at 8 MSPS centred on advertising channel ch. Returns CRC-checked PDUs."""
    y = oaconvolve(x, BLE_TAPS, mode="same")
    f = np.angle(y[1:] * np.conj(y[:-1]))
    f = oaconvolve(f, np.ones(6, np.float32) / 6, mode="same")
    out, seen = [], []
    for ph in range(8):
        s = f[ph::8]
        # Remove carrier offset using the balance of a sliding 32-bit window.
        base = oaconvolve(s, np.ones(32) / 32, mode="same")
        for k in find((s > 0).astype(np.uint8), BLE_SYNC, 3).tolist() + find((s > base).astype(np.uint8), BLE_SYNC, 3).tolist():
            p = k + 36
            if p + 40 > len(s) or any(abs(p * 8 - q) < 16 for q in seen):
                continue
            pat = s[k:p]
            thr = (pat[BLE_SYNC == 1].mean() + pat[BLE_SYNC == 0].mean()) / 2
            b = (s[p:p + 336] > thr).astype(np.uint8)
            b ^= WHITE[ch][:len(b)]
            h = bits_to_bytes(b[:16])
            n = h[1] & 0x3F
            e = 16 + 8 * n
            if not 6 <= n <= 37 or e + 24 > len(b):
                continue
            if crc24_ble(b[:e]) != int("".join(map(str, b[e:e + 24])), 2):
                continue
            seen.append(p * 8)
            i0 = max(0, k * 8 - 32)
            out.append(dict(type=BLE_TYPES.get(h[0] & 15, str(h[0] & 15)), random=bool(h[0] & 0x40),
                            pdu=bits_to_bytes(b[16:e]), start=p * 8,
                            power=float(10 * np.log10(np.mean(np.abs(y[i0:(p + e) * 8]) ** 2) / 2048 ** 2))))
    return sorted(out, key=lambda r: r["start"])


COMPANY = {0x004C: "Apple", 0x0006: "Microsoft", 0x0075: "Samsung", 0x00E0: "Google", 0x0087: "Garmin",
           0x0059: "Nordic Semiconductor", 0x0157: "Huami (Amazfit)", 0x038F: "Xiaomi", 0x027D: "Huawei",
           0x00C4: "LG", 0x012D: "Sony", 0x009E: "Bose", 0x0499: "Ruuvi", 0x02E5: "Espressif",
           0x0001: "Nokia Mobile", 0x0002: "Intel", 0x000F: "Broadcom", 0x0171: "Amazon"}
SERVICE = {0xFD6F: "Exposure notification", 0xFEAA: "Eddystone beacon", 0xFE2C: "Google Fast Pair",
           0xFE95: "Xiaomi", 0xFEED: "Tile", 0xFD5A: "Samsung SmartTag", 0x1812: "HID (keyboard or mouse)",
           0x180D: "Heart rate", 0x180F: "Battery", 0xFCF1: "Google", 0xFEF3: "Google", 0xFE9F: "Google", 0xFD62: "Google",
           0x180A: "Device information", 0xFFF6: "Matter"}


def addr_kind(a, random):
    if not random:
        return "public"
    return {3: "random static", 1: "random, resolvable", 0: "random, non-resolvable"}.get(a[0] >> 6, "random")


def addr_id(a, random):
    """A public and a random address with the same digits are two different devices."""
    return ("random " if random else "public ") + mac(a)


def parse_adv(r):
    """Advertising PDU -> address, name and maker hints, else None. `addr` is empty if none was sent."""
    p = r["pdu"]
    if r["type"] == "ADV_EXT_IND":                    # only a pointer; the details follow on a data channel
        a = p[2:8][::-1] if len(p) >= 8 and p[0] & 0x3F >= 7 and p[1] & 1 else b""
        return dict(id=addr_id(a, r["random"]), addr=mac(a), kind=addr_kind(a, r["random"]) if a else "", name="",
                    maker="Extended advertiser", services=[])
    if r["type"] not in ("ADV_IND", "ADV_NONCONN_IND", "ADV_SCAN_IND", "SCAN_RSP") or len(p) < 6:
        return None                                   # the other types carry no name, or are not known here
    a = p[:6][::-1]
    d = dict(id=addr_id(a, r["random"]), addr=mac(a), kind=addr_kind(a, r["random"]), name="", maker="", services=[])
    v, i = r["pdu"][6:], 0
    while i + 1 < len(v) and v[i] and i + 1 + v[i] <= len(v):
        t, w = v[i + 1], v[i + 2:i + 1 + v[i]]
        i += 1 + v[i]
        if t in (8, 9):
            d["name"] = w.decode("utf-8", "replace")
        elif t == 0xFF and len(w) >= 2:
            c = w[0] | w[1] << 8
            d["maker"] = COMPANY.get(c, f"company 0x{c:04X}")
        elif t in (2, 3, 0x16) and len(w) >= 2:
            for q in range(0, 2 if t == 0x16 else len(w) - 1, 2):
                u = w[q] | w[q + 1] << 8
                n = SERVICE.get(u, f"0x{u:04X}")
                if n not in d["services"]:
                    d["services"].append(n)
    return d
