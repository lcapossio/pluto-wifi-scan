# Wi-Fi spectrum scanner for PlutoSDR - decoder tests
# Author: Leonardo Capossio - bard0 design - hello@bard0.com
# Copyright (c) 2026 Leonardo Capossio
# SPDX-License-Identifier: MIT
import numpy as np
import pytest

import decode
import synth

BSSID = "02:11:22:33:44:55"


def channel(x, fs, cfo=0.0, rms=2.0, ppm=0.0, amp=100.0, pad=5000, seed=1):
    """Put a unit-amplitude signal through frequency offset, clock error and noise."""
    rng = np.random.default_rng(seed)
    if ppm:
        t = np.arange(int(len(x) / (1 + ppm * 1e-6))) * (1 + ppm * 1e-6)
        x = np.interp(t, np.arange(len(x)), x.real) + 1j * np.interp(t, np.arange(len(x)), x.imag)
    x = np.concatenate([np.zeros(pad), x * np.exp(2j * np.pi * cfo / fs * np.arange(len(x))), np.zeros(pad)])
    return (amp * x + rng.normal(0, rms, len(x)) + 1j * rng.normal(0, rms, len(x))).astype(np.complex64)


@pytest.mark.parametrize("rate", [1, 2])
@pytest.mark.parametrize("cfo,ppm", [(0, 0), (60e3, 25), (-60e3, -25)])
def test_beacon_round_trip(rate, cfo, ppm):
    m = synth.beacon("Test net \u00e9", BSSID, 6, "WPA2/WPA3") + bytes([221, 200]) + bytes(200)
    got = decode.dsss(channel(synth.dsss_frame(m, rate), decode.WIFI_FS, cfo, ppm=ppm))
    assert [(g["mpdu"], g["rate"]) for g in got] == [(m, rate)]
    b = decode.parse_beacon(got[0]["mpdu"])
    assert (b["ssid"], b["bssid"], b["channel"], b["security"]) == ("Test net \u00e9", BSSID, 6, "WPA2/WPA3")


@pytest.mark.parametrize("security", ["Open", "WPA2", "WPA3", "WPA2/WPA3"])
def test_security(security):
    assert decode.parse_beacon(synth.beacon("x", BSSID, 1, security))["security"] == security


def test_hidden_network_has_empty_name():
    assert decode.parse_beacon(synth.beacon("", BSSID, 1))["ssid"] == ""


def test_corrupted_beacon_is_rejected():
    x = synth.dsss_frame(synth.beacon("x", BSSID, 1))
    k = 22 * 400                                      # one symbol, well inside the body
    x[k:] *= -1
    assert decode.dsss(channel(x, decode.WIFI_FS)) == []


def test_noise_decodes_to_nothing():
    assert decode.dsss(channel(np.zeros(200_000), decode.WIFI_FS)) == []
    assert decode.ble(channel(np.zeros(200_000), decode.BLE_FS), 37) == []


def test_truncated_elements_do_not_raise():
    m = synth.beacon("Some name", BSSID, 1, "WPA2/WPA3")
    for n in range(len(m)):
        decode.parse_beacon(m[:n])


def test_whitening_matches_published_sequence():
    assert decode.bits_to_bytes(decode.WHITE[37][:64]).hex() == "8dd257a13da766b0"


@pytest.mark.parametrize("ch", [37, 38, 39])
@pytest.mark.parametrize("cfo", [0, 80e3, -80e3])
def test_ble_round_trip(ch, cfo):
    x = synth.ble_adv("c2:01:02:03:04:05", b"\x05\x09Test\x05\xff\x4c\x00\x10\x05", ch)
    got = decode.ble(channel(x, decode.BLE_FS, cfo), ch)
    assert len(got) == 1
    d = decode.parse_adv(got[0])
    assert (d["addr"], d["name"], d["maker"], d["kind"]) == ("c2:01:02:03:04:05", "Test", "Apple", "random static")


def test_extended_advert_is_listed_without_an_address():
    got = decode.ble(channel(synth.ble_packet(b"\x07\x07\x06\x18\x34\x12\x05\x10\x20", 37), decode.BLE_FS), 37)
    assert [decode.parse_adv(g)["addr"] for g in got] == ["not sent"]


def test_malformed_advert_does_not_raise():
    rng = np.random.default_rng(0)
    for n in range(6, 38):
        for t in decode.BLE_TYPES.values():
            decode.parse_adv(dict(type=t, random=True, pdu=rng.bytes(n)))
