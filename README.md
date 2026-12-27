# Wi-Fi spectrum scanner for PlutoSDR

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

Turns a PlutoSDR-class radio into a Wi-Fi band scanner with a live dashboard in your browser. It sweeps the
2.4 GHz and 5 GHz bands, shows how busy each channel is, and names the Wi-Fi networks and Bluetooth LE devices
it hears on 2.4 GHz. It only receives: the transmit oscillator is powered down while scanning, and the radio's own
transmitter calibration, which would switch it on briefly, is disabled (see [How it works](#how-it-works)).

## Index

- [Features](#features)
- [Install](#install)
- [Use](#use)
- [Reading the dashboard](#reading-the-dashboard)
- [Test](#test)
- [How it works](#how-it-works)
- [Performance](#performance)
- [Limits](#limits)
- [Privacy](#privacy)
- [Author](#author)
- [License](#license)

## Features

- Spectrum (average and max hold), waterfall and per-channel airtime for 2400-2484 MHz and 5166-5895 MHz
- Zoom into any part of a band, down to 2 MHz at 2.4 GHz, to see single Bluetooth hops
- Wi-Fi access points on 2.4 GHz: name, channel, level, security, standard and address, from their beacons and probe responses
- Bluetooth LE devices: name or maker, level and address type, from their adverts
- Only packets whose own checksum is valid are listed
- Finds the radio by itself (USB first, then network) and reconnects if it drops out
- Puts the radio's settings back when stopped with Ctrl+C, also after a dropout, and says so if it cannot
- Demo mode with a simulated radio, so you can try it without hardware
- Light and dark themes; channel airtime and level are also in a table

## Install

Needs Python 3.10 or later.

    python -m pip install -r requirements-radio.txt

A real radio also needs the **libiio 0.x** library (0.25 or 0.26) from the
[libiio releases](https://github.com/analogdevicesinc/libiio/releases) or your package manager, on the library
search path (`PATH` on Windows). libiio 1.x and pylibiio 1.x have a different interface and do not work.

For demo mode only, `requirements.txt` is enough and libiio is not needed.

## Use

    python server.py                       # find the radio by itself
    python server.py --uri ip:pluto.local  # or name it, e.g. usb:1.4.5
    python server.py --demo                # simulated radio, invented networks

Then open http://127.0.0.1:8765 (`--port` changes the port). It opens on 2.4 GHz; the buttons switch bands. Only
one program can use the radio at a time. The server answers on this computer only.

Stop it with Ctrl+C. If the program is killed instead, the radio keeps the scanner's settings, with its transmit
oscillator and transmitter calibration off, until another program changes them or it is unplugged.

## Reading the dashboard

- **Zoom**: drag across the chart, or use the buttons above it. Double-click for the full band. With the chart
  focused, plus and minus zoom, the arrow keys inspect and pan, and Escape returns to the full band.
- **Last 2 s, fading** appears when zoomed in: the recent signals above the noise, so short bursts can be seen
  before only max hold remembers them.
- **Identify** names Wi-Fi networks and Bluetooth LE devices on 2.4 GHz. The radio cannot sweep while it records a
  channel, so the chart stops for about a second each time: every few seconds during the first round, about a
  minute, then 10 seconds after the last one. Switch it off for a chart without pauses; switching it on starts a new first round.
- **Levels** are dBFS at the gain shown, not calibrated dBm.
- **Airtime** is the share of sampled moments with energy at least 4 dB above the channel's quietest level. It
  counts any signal, not only Wi-Fi, and overlapping 2.4 GHz channels share energy. A channel that is never quiet reads
  too low, because there is no quiet level to compare with.
- **Steady narrow lines**, usually clock harmonics from nearby electronics, are left out of airtime and level.
- **Clipping** means a signal was too strong for the receiver. Its energy smears over the 40 MHz slice being
  received and can leave a block with sharp edges in max hold and the waterfall.

## Test

    python -m pip install -r requirements-dev.txt
    python -m ruff check .
    python -m pytest              # no radio needed
    python -m pytest --hardware   # also run the tests on a connected PlutoSDR (needs requirements-radio.txt)

## How it works

| File | Purpose |
|---|---|
| `server.py` | sweep, airtime statistics, identification schedule, web server |
| `radio.py` | the only hardware-specific code; replace it to support another receiver |
| `decode.py` | 802.11b (1 and 2 Mbit/s) and Bluetooth LE advertising decoders |
| `synth.py` | signal generator for the tests and demo mode |
| `index.html` | dashboard, with no external dependencies |

The radio samples at 61.44 MSPS and steps in 40 MHz slices, dropping the buffers queued before each retune.
Between 2.4 GHz sweeps it takes one gap-free recording of a single channel, 130 ms for Wi-Fi so that it spans a
whole 102.4 ms beacon interval, and decodes it in a second thread. The signal processing runs on the PC. The
radio keeps its stock firmware and FPGA image; this project contains no FPGA design, so it has no resource usage or clock
frequency to report.

By default the radio's Linux driver recalibrates the transmitter whenever the sample rate or bandwidth changes, and turns
the transmit oscillator on for that moment even if it was powered down. The scanner therefore selects the driver's
`manual_tx_quad` calibration mode first and refuses to run without it. This rests on the driver source for firmware
v0.39 and on rate changes becoming 60-90 ms shorter on the test radio; the antenna output was not measured.

## Performance

Measured on Windows 11, Python 3.12 and libiio 0.26, with a HamGeek PlutoSDR clone (Zynq 7010, AD9364,
firmware v0.39) on USB 2.0:

| Measurement | Result | Conditions |
|---|---|---|
| 2.4 GHz sweep | 0.10 s | 2.4 GHz only, median of 195 sweeps |
| 2.4 GHz sweep | 0.35 s | both bands, median of 46 sweeps |
| 5 GHz sweep | 2.7 s | both bands, median of 9 sweeps, including one identification recording |
| First identification round | 61 s | 25 recordings, one roughly every 2.5 s |
| Pause in the sweep per recording | 0.93 s | median of 28, longest 1.13 s |
| Share of time the sweep is stopped | 40%, 9%, 0% | first round, after it, Identify off; 2.4 GHz only |
| Share of time actually sampled | 6% | sweeping, 32768-sample buffers, limited by USB |

## Limits

- Networks that beacon only at OFDM rates (6 Mbit/s and up) are not listed.
- 5 GHz networks are not named, only shown as spectrum.
- Classic Bluetooth and proprietary wireless mice or keyboards show in the spectrum but cannot be named.
- 6 GHz Wi-Fi (6E and 7) is above the radio's range.
- An ADALM-Pluto as sold, set up as an AD9363, is refused: that setting limits it to 20 MHz of bandwidth and the scanner
  needs 56 MHz. Radios set up as an AD9364 work. The refusal is tested with a simulated radio, not on hardware.
- Known issue: the radio dropped off USB three times in a 16-hour run and twice in later runs. The scanner
  reconnected by itself within seconds each time. The cause is not known yet.
- Known issue: once, the radio chip stopped answering while the board itself stayed connected, and the dashboard
  kept showing an error. Restarting the scanner does not clear this; unplug the radio and plug it back in. The
  cause is not known yet.
- Tested on hardware only with the radio and system listed under Performance.

## Privacy

The scanner lists what devices announce about themselves: Wi-Fi beacons and probe responses, and Bluetooth LE adverts.
To find them it decodes every 1 and 2 Mbit/s Wi-Fi frame and every Bluetooth LE advertising packet in its recordings;
all other packets are discarded. A probe response is addressed to one device but is not encrypted. The scanner does not
join networks, decrypt anything, store results on disk or send them anywhere. Lists stay in memory until a device has been
silent for 30 minutes (Wi-Fi) or 5 minutes (Bluetooth), or the program ends. Names and addresses of your neighbours'
equipment will appear on screen, so take care with screenshots, and check the rules on radio reception where you live.

## Author

Leonardo Capossio - [bard0 design](https://www.bard0.com) - hello@bard0.com

## License

MIT, see [LICENSE](LICENSE). The license covers the code, not the bard0 name and logo, which remain reserved.
The logo is embedded in `index.html` as the page icon; replace it if you publish a modified version.
