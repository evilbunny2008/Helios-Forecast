<div align="center">

<img src="https://raw.githubusercontent.com/ReikanYsora/Helios-Forecast/main/images/helios-forecast-logo.svg" alt="" width="84">

# HELIOS FORECAST, STANDALONE

**A solar forecast that learns from your panels, with no Home Assistant required.**

A small Python service that predicts your PV production, corrects itself against what your
installation really produces, and serves the result as a web UI, a JSON API and a
Solcast-compatible feed.

[**Setup guide**](STANDALONE.md) &nbsp;&nbsp; [**Example config**](config.example.toml) &nbsp;&nbsp; [**Changelog**](CHANGELOG.md)

[![License](https://img.shields.io/github/license/ReikanYsora/Helios-Forecast?style=for-the-badge&color=blue)](https://www.gnu.org/licenses/gpl-3.0)
[![Python](https://img.shields.io/badge/Python-3.13-e0a106.svg?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)

</div>

---

This is the `standalone` branch of a fork of [ReikanYsora/Helios-Forecast](https://github.com/ReikanYsora/Helios-Forecast),
the Home Assistant integration. It runs the integration's own forecast model on its own: **no Home Assistant, no HACS,
no recorder, no MQTT**. All it needs is Python and `aiohttp`.

The model itself is not copied or rewritten. `helios_standalone/` imports the pure-Python core from
`custom_components/helios_forecast` (the physics, the learning, the battery projection, the Open-Meteo client), none of
which imports Home Assistant. So the numbers match what the integration would publish for the same site and history,
and every forecast improvement upstream arrives here with a merge.

If you do run Home Assistant, use [the upstream integration](https://github.com/ReikanYsora/Helios-Forecast) instead:
it is in the HACS default store and feeds the Energy dashboard directly.

---

## Quick start

```sh
git clone -b standalone https://github.com/evilbunny2008/Helios-Forecast && cd Helios-Forecast
python3 -m venv .venv && .venv/bin/pip install -r helios_standalone/requirements.txt
cp config.example.toml config.toml                           # then edit: location, panels, history source
.venv/bin/python -m helios_standalone check -c config.toml   # proves the history source
.venv/bin/python -m helios_standalone -c config.toml         # serves http://localhost:8099/
```

| Command | What it does |
| :-- | :-- |
| `serve` (the default) | refreshes on a timer (every 30 minutes) and serves the web UI and API |
| `once` | runs one refresh, writes the output files and prints the daily totals |
| `check` | prints the resolved panel layout and proves the source: one FoxESS call, or one MariaDB query |

[STANDALONE.md](STANDALONE.md) covers running it as a systemd service, every configuration key, and AC-coupled arrays.

---

## Where it learns from

The forecast starts from physics and learns how your installation departs from it. For that it needs your measured
production, from one of these sources:

- **A local MariaDB or MySQL table**: per-minute readings, such as a Node-RED flow writes when it polls the inverter
  over Modbus TCP. Nothing leaves your network and there is no API quota. It also supplies the battery's state of
  charge and the house load.
- **FoxESS Cloud**: an Open API key from foxesscloud.com (User Profile > API Management). The first start downloads the
  60-day learning window (about four minutes); finished days are cached, so later refreshes cost a few calls. With a
  battery configured, it also reads the live state of charge and the house load.
- **CSV files**: hourly `start,kwh` rows, for any inverter FoxESS does not cover.
- **None**: the physical model alone, with no learning.

---

## What you get

**A web UI** at `http://localhost:8099/`: power now with its likely range, the rest of today, tomorrow, the next seven
days, the reliability index, and how today's outlook has moved since the morning. Charts of the forecast against
measured production, with the P10 to P90 band and the model before learning. A table view for every chart, and light
and dark themes.

**A battery projection** over the next 48 hours, when a battery is configured, run against your home's own consumption.

**A check-up** that flags configuration and data problems: a peak power typed in watts, coordinates far from the
home, a production reading that counts at night.

**A JSON API, and the same documents as files** under `data/out/` after every refresh:

| Endpoint | Content |
| :-- | :-- |
| `GET /api/summary` | headline figures, the 7 days, reliability, trend, battery, weather, problems |
| `GET /api/series?day=YYYY-MM-DD&days=N` | the 15-minute power curve, measured hours, battery projection |
| `GET /api/daily` | forecast against measured, per day, over the learning window |
| `GET /api/solcast.json` | the forecast in Solcast's rooftop `forecasts` shape |
| `POST /api/refresh` | refreshes now and returns the summary |
| `GET /health` | 200 once a forecast exists, 503 before |

**A drop-in for Solcast.** `/api/solcast.json` has the shape of Solcast's `rooftop_sites/{id}/forecasts` answer, so a
tool that reads Solcast (FreePowerMaximiser among them) can read this instead, with no API key and no daily call limit.

---

## How it learns

It starts from physics: irradiance from [Open-Meteo](https://open-meteo.com/), averaged over four weather services,
transposed onto each panel line, with the direct and diffuse split, the snow lying on the panels, a cell-temperature
derate, and what a low sun usually loses to roofs, trees and haze.

Then it learns a correction from your own production history. It matches past hours on the light, the sun's position
and the temperature, and reads each as the ratio between what your panels made and what the physics said they would.
Over time the forecast absorbs what no generic model knows about your site: shading, soiling, an orientation a few
degrees off. Hours when a full battery held the inverter back are left out, so a limit is not learned as a dark sky.

Everything runs on your machine. The only outside calls are to Open-Meteo for the weather and, if you use it, to
FoxESS for your history; with the MariaDB source, your history never leaves your network. The weather is kept on
disk and only the missing hours are asked for, at most once an hour.

---

## Keeping up with upstream

This branch never edits `custom_components/`, so the upstream integration's changes merge in there without conflicts.
`README.md` is the one file both sides rewrite: when it conflicts, keep this branch's version
(`git checkout --ours README.md`).

```sh
git fetch https://github.com/ReikanYsora/Helios-Forecast.git main
git merge FETCH_HEAD
.venv/bin/python -m pytest -q tests --ignore=tests/ha   # the core and standalone suites, no Home Assistant needed
```

When upstream changes a function the engine calls, the standalone tests are where it shows.
[STANDALONE.md](STANDALONE.md) maps each part of the integration to its standalone counterpart.

---

## Documentation

| | |
| :-- | :-- |
| [STANDALONE.md](STANDALONE.md) | Setup, configuration, the API, AC-coupled arrays, running as a service |
| [config.example.toml](config.example.toml) | Every configuration key, commented |
| [CONTRACT.md](CONTRACT.md) | The series format the API follows (from the integration's websocket) |
| [CHANGELOG.md](CHANGELOG.md) | The upstream model's changes, release by release |

Issues with the standalone runner belong [on this fork](https://github.com/evilbunny2008/Helios-Forecast/issues).
Issues with the forecast model itself, reproducible in the integration too, belong
[upstream](https://github.com/ReikanYsora/Helios-Forecast/issues).

---

## Credits and license

The forecast model is [Helios Forecast](https://github.com/ReikanYsora/Helios-Forecast), built and maintained by
Jérôme CREMOUX (ReikanYsora). If it is useful to you, consider
[supporting the original project](https://www.buymeacoffee.com/reikanysora).

Copyright (C) 2026 Jérôme CREMOUX (ReikanYsora). The standalone runner is a derivative work under the same license:
the GNU General Public License v3.0, see [LICENSE](LICENSE).
