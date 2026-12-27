# Wi-Fi spectrum scanner for PlutoSDR - scanner and web server
# Author: Leonardo Capossio - bard0 design - hello@bard0.com
# Copyright (c) 2026 Leonardo Capossio
# SPDX-License-Identifier: MIT
"""Sweep the Wi-Fi bands, identify 2.4 GHz transmitters and serve a live dashboard.

Run `python server.py`, or `python server.py --demo` without a radio, then open http://127.0.0.1:8765
"""
import argparse
import asyncio
import json
import logging
import os
import secrets
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

# No linear algebra is done here, yet OpenBLAS reserves a buffer per CPU thread unless told not to.
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")

import numpy as np
from aiohttp import WSCloseCode, WSMsgType, web
from scipy import fft

import decode
from radio import PlutoRadio, Sweep

log = logging.getLogger("wifi-scan")

SWEEP = Sweep()
NFFT = 512               # 120 kHz bins, 8.3 us per frame
KEEP = 5                 # buffers analysed per step
PEAK_FRAMES = 4          # frames averaged before taking the peak (33 us)
DC_HALF = 3              # bins either side of the LO that are interpolated over
QUIET = 2                # percentile of a channel's frames taken as its floor; higher hides a nearly full channel
BUSY_DB = 4.0            # a frame is "busy" this far above the channel's own floor
LINE_RATIO = 3.0         # bins this far above the channel median are steady lines, not traffic
IDENT_EVERY = 1.5        # seconds of sweeping between identification captures, during the first round
IDENT_SLOW = 10.0        # and after it, because the sweep stops for about a second each time
WIFI_SECS, BLE_SECS = 0.13, 0.35             # one capture spans a whole 102 ms beacon interval
# Channels 1, 6, 11 carry most networks, so they come round more often.
IDENT_PLAN = [("wifi", 1), ("wifi", 6), ("wifi", 11), ("ble", 37), ("wifi", 2), ("wifi", 3), ("wifi", 4), ("ble", 38),
              ("wifi", 1), ("wifi", 6), ("wifi", 11), ("ble", 39), ("wifi", 5), ("wifi", 7), ("wifi", 8), ("ble", 37),
              ("wifi", 1), ("wifi", 6), ("wifi", 11), ("ble", 38), ("wifi", 9), ("wifi", 10), ("wifi", 12), ("ble", 39),
              ("wifi", 13)]
KEEP_WIFI, KEEP_BLE = 1800, 300             # seconds before an unheard device leaves the list
RETRY, RETRY_MAX = 2.0, 30.0                 # seconds before reopening a failed radio; doubles each time
STOP_SECS = 30                              # how long Ctrl+C waits for the radio's settings to be put back
DF = SWEEP.fs / NFFT / 1e6     # MHz per bin

WIN = np.hanning(NFFT).astype(np.float32)
SCALE = float((WIN.sum() * 2048.0) ** 2)   # full-scale tone = 0 dBFS


def db(x):
    return 10 * np.log10(np.maximum(x, 1e-20))


def to_iq(raw):
    a = np.frombuffer(raw, np.int16).astype(np.float32)
    return a[0::2] + 1j * a[1::2]


def spectra(buffers):
    """Raw sweep buffers -> (frames, NFFT) power relative to full scale, and the largest ADC reading."""
    peak = max(int(np.abs(np.frombuffer(b, np.int16).astype(np.int32)).max()) for b in buffers)
    x = to_iq(b"".join(buffers)).reshape(-1, NFFT)
    p = np.abs(fft.fftshift(fft.fft(x * WIN, axis=1), axes=1)) ** 2 / SCALE
    m, h = NFFT // 2, DC_HALF                         # replace the receiver's own DC line by its surroundings
    t = np.linspace(0, 1, 2 * h + 3)[1:-1]
    p[:, m - h:m + h + 1] = p[:, [m - h - 1]] * (1 - t) + p[:, [m + h + 1]] * t
    return p, peak


class Band:
    def __init__(self, key, label, lo, hi, centers, channels, gain, reduce):
        self.key, self.label, self.centers = key, label, centers
        self.gain, self.reduce = gain, reduce
        n = int((hi - lo) / DF) // reduce * reduce
        f = lo + (np.arange(n) + 0.5) * DF
        self.step = np.abs(f[:, None] - np.array(centers)[None, :]).argmin(1)
        # Some slices fall exactly between two bins. The small offset makes them all round the same way; otherwise
        # rounding noise repeats some bins and skips others.
        self.bin = np.floor((f - np.array(centers)[self.step]) / DF + 0.5 - 1e-6).astype(int) + NFFT // 2
        assert self.bin.min() >= 0 and self.bin.max() < NFFT
        self.freq = f.reshape(-1, reduce).mean(1)
        self.avg = np.full(n, np.nan)
        self.peak = np.full(n, np.nan)
        self.channels = []
        for num, fc in channels:
            s = int(np.argmin([abs(fc - c) for c in centers]))
            off = (np.arange(NFFT) - NFFT // 2) * DF + centers[s]
            m = (np.abs(off - fc) <= 8.5) & (np.abs(np.arange(NFFT) - NFFT // 2) > DC_HALF)
            self.channels.append(dict(ch=num, fc=fc, step=s, mask=m, floors=deque(maxlen=60),
                                      busy=None, level=None))
        self.adc_peak = 0
        self.clip = 0.0                               # recent share of captures that hit full scale

    def ingest(self, s, frames, adc_peak):
        """frames: (nframes, NFFT) linear power, DC bins already interpolated."""
        frames = frames[frames.any(1)]                # all zeros is missing data, not a quiet channel
        frames = frames[:len(frames) // PEAK_FRAMES * PEAK_FRAMES]
        if not len(frames):
            return
        sel = self.step == s
        b = self.bin[sel]
        avg = frames.mean(0)
        pk = frames.reshape(-1, PEAK_FRAMES, NFFT).mean(1).max(0)
        old = self.avg[sel]
        self.avg[sel] = np.where(np.isnan(old), avg[b], 0.6 * old + 0.4 * avg[b])
        self.peak[sel] = pk[b]
        self.adc_peak = max(adc_peak, self.adc_peak * 0.9)
        self.clip = 0.99 * self.clip + 0.01 * (adc_peak >= 2040)
        typical = np.median(frames, axis=0)
        for c in self.channels:
            if c["step"] != s:
                continue
            # Steady narrow lines (clock harmonics) would raise the floor and hide weak traffic.
            use = c["mask"] & (typical < LINE_RATIO * np.median(typical[c["mask"]]))
            p = db(frames[:, use].mean(1))
            c["floors"].append(np.percentile(p, QUIET))
            busy = float((p > min(c["floors"]) + BUSY_DB).mean() * 100)
            level = float(db(frames[:, use].mean()))
            c["busy"] = busy if c["busy"] is None else 0.85 * c["busy"] + 0.15 * busy
            c["level"] = level if c["level"] is None else 0.85 * c["level"] + 0.15 * level

    def reset(self):
        self.avg[:] = np.nan
        self.peak[:] = np.nan
        self.adc_peak, self.clip = 0, 0.0
        for c in self.channels:
            c["floors"].clear()
            c["busy"] = c["level"] = None

    def message(self, row):
        def pack(a, red):
            v = db(red(a.reshape(-1, self.reduce), axis=1))
            return [None if np.isnan(x) else round(float(x), 1) for x in v]
        return dict(type="sweep", band=self.key, row=row, t=time.time(), gain=self.gain,
                    adc=round(100 * self.adc_peak / 2048),
                    clip=round(100 * self.clip, 1), avg=pack(self.avg, np.mean),
                    peak=pack(self.peak, np.max),
                    channels=[dict(ch=c["ch"], fc=c["fc"],
                                   busy=None if c["busy"] is None else round(c["busy"], 1),
                                   level=None if c["level"] is None else round(c["level"], 1))
                              for c in self.channels])

    def meta(self):
        return dict(key=self.key, label=self.label, freq=[round(float(x), 3) for x in self.freq],
                    channels=[dict(ch=c["ch"], fc=c["fc"]) for c in self.channels])


BANDS = {
    "2g": Band("2g", "2.4 GHz", 2400, 2484, [2422, 2462],
               [(n, 2407 + 5 * n) for n in range(1, 14)], gain=55, reduce=1),
    "5g": Band("5g", "5 GHz", 5166, 5895, [5190 + 40 * k for k in range(18)],
               [(n, 5000 + 5 * n) for n in [*range(36, 65, 4), *range(100, 145, 4), *range(149, 178, 4)]],
               gain=60, reduce=4),
}


class Scanner(threading.Thread):
    def __init__(self, publish, open_radio, originals=None):
        super().__init__()                            # not a daemon: it must live to put the radio's settings back
        self.publish, self.open_radio = publish, open_radio
        self.originals = {} if originals is None else originals      # settings still owed to a radio
        self.retry = RETRY
        self.usable = list(BANDS)
        self.focus, self.paused, self.naming = "2g", False, True
        self.stop = threading.Event()
        self.status = dict(type="status", state="connecting")
        self.pending_gain = {}
        self.pool = ThreadPoolExecutor(1)
        self.job = None
        self.ident_n, self.ident_t = 0, 0.0
        self.wifi, self.le = {}, {}
        self.no_addr = None                           # when an advert without an address was last heard
        self.lists = threading.Lock()                 # guards the three above: two threads use them
        self.seen_msg = None

    def set_status(self, **kw):
        self.status = dict(type="status", focus=self.focus, paused=self.paused, identify=self.naming,
                           bands=self.usable,
                           gains={k: self.pending_gain.get(k, b.gain) for k, b in BANDS.items()}, **kw)
        self.publish(self.status)

    def identify(self, radio):
        """Take the next identification capture and hand it to the decoder thread."""
        wait = IDENT_EVERY if self.ident_n < len(IDENT_PLAN) else IDENT_SLOW
        if not self.naming or time.time() - self.ident_t < wait or (self.job and not self.job.done()):
            return
        kind, ch = IDENT_PLAN[self.ident_n % len(IDENT_PLAN)]
        self.ident_n += 1
        gain = BANDS["2g"].gain
        if kind == "wifi":
            rec = radio.record(2407 + 5 * ch, gain, decode.WIFI_FS, 20_000_000, WIFI_SECS)
        else:
            rec = radio.record(decode.BLE_CH[ch], gain, decode.BLE_FS, 6_000_000, BLE_SECS)
        self.job = self.pool.submit(self.decode_job, kind, ch, rec)
        self.ident_t = time.time()

    def decode_job(self, kind, ch, raw):
        try:
            x = to_iq(raw)
            now = time.time()
            if kind == "wifi":
                hits = [(self.wifi, "bssid", decode.parse_beacon(f["mpdu"]), f) for f in decode.dsss(x)]
            else:
                hits = [(self.le, "id", decode.parse_adv(f), f) for f in decode.ble(x, ch)]
            with self.lists:
                for table, key, d, f in hits:
                    if not d:
                        continue
                    if kind == "wifi":
                        d["channel"] = d["channel"] or ch
                    elif not d["addr"]:
                        self.no_addr = now            # cannot be told apart, so not listed as a device
                        continue
                    old = table.get(d[key])
                    if old:                           # keep a name learned from an earlier packet
                        for k in ("ssid", "name", "maker", "services"):
                            if k in d:
                                d[k] = d[k] or old[k]
                    d["level"] = round(f["power"] if not old else 0.7 * old["level"] + 0.3 * f["power"], 1)
                    d["count"] = old["count"] + 1 if old else 1
                    d["last"] = now
                    table[d[key]] = d
            self.expire(now)
            self.publish_lists(now)
        except Exception:                             # one bad capture must not end identification
            log.exception("decoding %s channel %s failed", kind, ch)

    def expire(self, now):
        """Drop devices not heard for a while. Returns whether anything went."""
        gone = False
        with self.lists:
            for table, keep in ((self.wifi, KEEP_WIFI), (self.le, KEEP_BLE)):
                for k in [k for k, v in table.items() if now - v["last"] > keep]:
                    del table[k]
                    gone = True
        return gone

    def publish_lists(self, now):
        with self.lists:
            self.seen_msg = dict(type="ident", t=now, rounds=round(self.ident_n / len(IDENT_PLAN), 2),
                                 keep=dict(wifi=KEEP_WIFI, ble=KEEP_BLE), no_addr=self.no_addr,
                                 wifi=sorted(self.wifi.values(), key=lambda d: -d["level"]),
                                 ble=sorted(self.le.values(), key=lambda d: -d["level"]))
            self.publish(self.seen_msg)

    def plan(self):
        """Yield (band, step, end_of_pass). 'both' repeats 2.4 GHz between groups of 5 GHz steps."""
        g2, g5 = BANDS["2g"], BANDS["5g"]
        last2, last5 = len(g2.centers) - 1, len(g5.centers) - 1
        if self.focus == "2g":
            yield from ((g2, s, s == last2) for s in range(last2 + 1))
        elif self.focus == "5g":
            yield from ((g5, s, s == last5) for s in range(last5 + 1))
        else:
            for s in range(last5 + 1):
                if s % 4 == 0:
                    yield from ((g2, k, k == last2) for k in range(last2 + 1))
                yield g5, s, s == last5

    def scan(self, radio):
        """Sweep and identify until told to stop."""
        checked = time.monotonic()
        while not self.stop.is_set():
            now = time.time()
            if self.expire(now):                      # also while paused, on 5 GHz, or with Identify off
                self.publish_lists(now)
            if self.paused:
                self.stop.wait(0.1)
                if time.monotonic() - checked > 2:    # nothing else would notice an unplugged or restarted radio
                    radio.check()
                    checked = time.monotonic()
                continue
            focus = self.focus
            for band, s, done in self.plan():
                if self.stop.is_set() or self.paused or self.focus != focus:
                    break
                g = self.pending_gain.pop(band.key, None)
                if g is not None and g != band.gain:
                    band.gain = g
                    band.reset()                      # old levels are not comparable
                    self.set_status(state="scanning", **radio.info)
                frames, pk = spectra(radio.samples(band.centers[s], band.gain, KEEP))
                band.ingest(s, frames, pk)
                if done or s % 4 == 3:
                    self.publish(band.message(done))
            else:                                     # a whole pass, not one cut short by a stop
                self.retry = RETRY
                if self.focus != "5g" and not self.paused:
                    self.identify(radio)

    def run(self):
        while not self.stop.is_set():
            radio = error = None
            try:
                radio = self.open_radio()
                self.usable = [k for k, b in BANDS.items() if all(radio.can_tune(c) for c in b.centers)]
                if not self.usable:
                    raise RuntimeError("this radio cannot tune to 2.4 or 5 GHz")
                if any(k not in self.usable for k in BANDS):
                    self.focus = self.usable[0]
                self.set_status(state="scanning", **radio.info)
                self.scan(radio)
            except Exception as e:                    # unplugged, busy, timed out: report and retry
                error = str(e) or repr(e)
                log.warning("radio error: %s", repr(e))       # as text: a kept log record must not keep the exception
            # Outside the except block on purpose: the exception would keep the failed buffer open.
            if error is None:
                radio.close()
            else:
                if radio:
                    radio.release()
                radio = None
                self.set_status(state="error", error=error)
                self.stop.wait(self.retry)
                self.retry = min(RETRY_MAX, 2 * self.retry)
        if self.originals:
            self.put_back()
        self.pool.shutdown(cancel_futures=True)       # the last decode still publishes, so it must end first

    def put_back(self):
        """The radio was lost, or refused some of its old settings: try once more before leaving."""
        try:
            self.open_radio().close()
        except Exception as e:
            log.warning("radio error: %s", repr(e))
        if self.originals:
            log.error("The radio's original settings could not be put back. Unplug it and plug it back in to reset it.")

    def command(self, m):
        focus, band, gain = m.get("focus"), m.get("band"), m.get("gain")
        if focus in self.usable or (focus == "both" and len(self.usable) > 1):
            self.focus = focus
        if isinstance(m.get("paused"), bool):
            self.paused = m["paused"]
        if isinstance(m.get("identify"), bool):
            if m["identify"] and not self.naming:
                self.ident_n = 0                      # the lists may be out of date, so do a quick round again
            self.naming = m["identify"]
        if isinstance(band, str) and band in BANDS and isinstance(gain, (int, float)):
            self.pending_gain[band] = int(min(62, max(0, gain)))
        own = ("type", "focus", "paused", "identify", "bands", "gains")
        self.set_status(**{k: v for k, v in self.status.items() if k not in own})


SCANNER = web.AppKey("scanner", Scanner)


@web.middleware
async def local_only(req, handler):
    """Refuse other host names, so a web page cannot reach this server by pointing its own name at 127.0.0.1."""
    if req.host.rsplit(":", 1)[0] not in ("127.0.0.1", "localhost"):
        raise web.HTTPForbidden()
    return await handler(req)


def make_app(open_radio, originals=None):
    clients = {}
    session = secrets.token_hex(8)                    # lets an open page notice that this is a new run
    app = web.Application(middlewares=[local_only])

    async def index(_):
        return web.FileResponse(Path(__file__).with_name("index.html"), headers={"Cache-Control": "no-store"})

    async def ws(req):
        origin = req.headers.get("Origin")
        if origin and origin.split("://")[-1] != req.host:
            raise web.HTTPForbidden()
        sock = web.WebSocketResponse(heartbeat=20)
        await sock.prepare(req)
        q = asyncio.Queue(maxsize=50)
        scanner = app[SCANNER]
        q.put_nowait(json.dumps(dict(type="meta", session=session, bands=[b.meta() for b in BANDS.values()])))
        q.put_nowait(json.dumps(scanner.status))
        if scanner.seen_msg:
            q.put_nowait(json.dumps(scanner.seen_msg))
        clients[sock] = q

        async def pump():
            while True:
                await sock.send_str(await q.get())
        task = asyncio.create_task(pump())
        try:
            async for msg in sock:
                if msg.type == WSMsgType.TEXT:
                    try:
                        m = json.loads(msg.data)
                    except ValueError:
                        continue
                    if isinstance(m, dict):
                        scanner.command(m)
        finally:
            clients.pop(sock, None)
            task.cancel()
        return sock

    async def start(app):
        loop = asyncio.get_running_loop()

        def fanout(s):
            for q in clients.values():
                if not q.full():                      # a slow tab drops frames, it never stalls the radio
                    q.put_nowait(s)

        def publish(m):
            text = json.dumps(m)
            try:
                loop.call_soon_threadsafe(fanout, text)
            except RuntimeError:                      # the web server is gone; the radio still has to be put back
                pass
        app[SCANNER] = Scanner(publish, open_radio, originals)
        app[SCANNER].start()

    async def hang_up(app):                           # open sockets would otherwise hold up Ctrl+C
        app[SCANNER].stop.set()
        for sock in list(clients):
            await sock.close(code=WSCloseCode.GOING_AWAY)

    async def stop(app):
        app[SCANNER].stop.set()
        await asyncio.to_thread(app[SCANNER].join, STOP_SECS)

    app.on_startup.append(start)
    app.on_shutdown.append(hang_up)
    app.on_cleanup.append(stop)
    app.add_routes([web.get("/", index), web.get("/ws", ws)])
    return app


def main():
    ap = argparse.ArgumentParser(description="Wi-Fi spectrum scanner for PlutoSDR")
    ap.add_argument("--uri", help="IIO URI, e.g. usb:2.7.5 or ip:pluto.local (default: auto, USB first)")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--demo", action="store_true", help="use a simulated radio with invented networks")
    a = ap.parse_args()
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(message)s")
    originals = {}
    if a.demo:
        from synth import DemoRadio
        make = DemoRadio
    else:
        def make():
            return PlutoRadio(a.uri, SWEEP, originals)
    app = make_app(make, originals)
    try:
        web.run_app(app, host="127.0.0.1", port=a.port)
    finally:
        if SCANNER in app and app[SCANNER].is_alive():
            log.error("The radio did not answer for %d s, so its settings were not put back. "
                      "Unplug it and plug it back in to reset it.", STOP_SECS)
            os._exit(1)                               # a normal exit would wait for the stuck thread, perhaps for ever


if __name__ == "__main__":
    main()
