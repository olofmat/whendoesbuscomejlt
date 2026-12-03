# buswatch: bus 121 at Knektaparken (Jönköping / JLT)

`buswatch.py` watches JLT bus 121 on weekday mornings and sends a live phone
notification with when the 07:30 will *really* reach Knektaparken. JLT's own
predictions are unreliable, so it uses the bus's GPS position instead. It
also keeps collecting the raw data (GPS positions, the timetable and JLT's
predictions) so the estimates get better over time. Terms like *Stand*,
*Departure* and *main trip* are defined in [GLOSSARY.md](GLOSSARY.md).

All data comes from **Trafiklab** (run by Samtrafiken) and is **free**.

---

## 1. Get the three API keys

You need **three** keys. All are free and come from the same Trafiklab project.
Each API in the project gets its own key, so one key won't work for another API
(that gives HTTP 403).

| API name in Trafiklab's dropdown | `.env` variable | What it gives | Needed? |
|---|---|---|---|
| **GTFS Regional Static** | `GTFS_STATIC_KEY` | The timetable: routes, stops, trips, scheduled times (zip, once a day) | **Yes** |
| **GTFS Regional Realtime** | `GTFS_REALTIME_KEY` | Live feeds: bus GPS positions and JLT's predictions for every trip | **Yes** (the main data) |
| **Trafiklab Realtime APIs** | `TRAFIKLAB_REALTIME_KEY` | Easy JSON: departure board for Knektaparken and every stop of a given trip | Recommended (handy for cross-checking) |

### Steps

1. **Create an account** at <https://developer.trafiklab.se/register>.
   You can use email or GitHub. Confirm the email address from the link they send.
2. **Create a project** at <https://developer.trafiklab.se/project/list>.
   Click the purple **New project** button, give it a name (e.g. "Bus 121"),
   choose a type and write a short description. Save.
3. **Add the three APIs.** In the project, pick each of these in the API
   dropdown and click **Add API key to project** after each one:
   - GTFS Regional Static
   - GTFS Regional Realtime
   - Trafiklab Realtime APIs
4. **Copy the keys into `.env`.** Copy `.env.example` to `.env` (next to
   `buswatch.py`) and paste each key after the matching name:

   ```
   GTFS_STATIC_KEY=key-from-GTFS-Regional-Static
   GTFS_REALTIME_KEY=key-from-GTFS-Regional-Realtime
   TRAFIKLAB_REALTIME_KEY=key-from-Trafiklab-Realtime-APIs
   ```

   Keep `.env` private and don't commit it. It's already in `.gitignore`.

New keys start on the **Bronze** level, which is enough for this. If you ever
need more, click **Upgrade quota** next to the key. That's free too and takes
1 to 2 workdays.

### Limits (Bronze)

| API | Per minute | Per month |
|---|---|---|
| GTFS Regional Realtime | 50 | 30,000 |
| GTFS Regional Static | 10 | **50** |
| Trafiklab Realtime APIs | 25 | 100,000 |

The default settings use about **960 live-feed calls a day** (2 feeds every
15 s, only in the 06:30–08:30 window), **1 timetable download a day**, and
a few hundred **Realtime API calls a day**. That's about 8 live-feed calls a
minute and under 30,000 a month, so Bronze is enough to run every day. If you
poll more often, upgrade the GTFS Regional Realtime key to Silver (free).
Nothing is polled outside the window except the daily timetable.

Polling faster than 15 s gains little: TripUpdates is rebuilt about every 15 s,
and the Realtime API is cached for 60 s.

---

## 2. What each source contains

### GTFS Regional (the main data)

| Feed | URL (`jlt` = JLT) | Updated | Contents |
|---|---|---|---|
| Timetable | `https://opendata.samtrafiken.se/gtfs/jlt/jlt.zip?key=KEY` | daily, ~03–07 | All routes, stops, trips and scheduled times (CSV files in a zip) |
| VehiclePositions | `https://opendata.samtrafiken.se/gtfs-rt/jlt/VehiclePositions.pb?key=KEY` | ~every 2 s | Every bus: lat/lon, trip id, current stop, timestamp |
| TripUpdates | `https://opendata.samtrafiken.se/gtfs-rt/jlt/TripUpdates.pb?key=KEY` | every 15 s | JLT's predicted arrival/departure time and delay per stop |
| ServiceAlerts | `https://opendata.samtrafiken.se/gtfs-rt/jlt/ServiceAlerts.pb?key=KEY` | every 15 s | Disruption messages (not collected) |

The live feeds are binary (Protocol Buffers, "GTFS Realtime"). The script
decodes them for you.

**The GPS positions are the key to good predictions.** They show where the
bus actually is, so we can build our own arrival estimate instead of copying
JLT's number.

### Trafiklab Realtime APIs (JSON)

| What | URL |
|---|---|
| Find a stop | `https://realtime-api.trafiklab.se/v1/stops/name/Knektaparken?key=KEY` |
| Departures (next 60 min) | `https://realtime-api.trafiklab.se/v1/departures/{area_id}?key=KEY` |
| Departures from a time | `https://realtime-api.trafiklab.se/v1/departures/{area_id}/2026-11-25T07:20?key=KEY` |
| Arrivals | same as departures with `/arrivals/` |
| Whole trip (beta) | `https://realtime-api.trafiklab.se/v1/trips/{trip_id}/{start_date}?key=KEY` |

Each departure has `scheduled`, `realtime`, `delay` (seconds), `canceled`,
`is_realtime`, `route.designation` (e.g. `121`), platform and
`trip.trip_id`/`trip.start_date`. The trip endpoint lists every stop with
scheduled and predicted arrival/departure. Results are cached for 60 s, so
polling faster than once a minute gives nothing new. When `is_realtime` is
false, `realtime` is just the timetable time.

You can paste any of these URLs (with your key) into a browser to see the data.

---

## 3. Run the collector

Uses [uv](https://docs.astral.sh/uv/). Install it once if you don't have it:
`curl -LsSf https://astral.sh/uv/install.sh | sh` (macOS/Linux) or
`powershell -c "irm https://astral.sh/uv/install.ps1 | iex"` (Windows).
uv fetches Python 3.10+ and the dependencies by itself (from `pyproject.toml` / `uv.lock`).

```bash
git clone https://github.com/olofmat/whendoesbuscomejlt.git
cd whendoesbuscomejlt
uv sync                      # create .venv and install dependencies
uv run buswatch.py --once    # quick test: one round, then exit
uv run buswatch.py           # run for real; Ctrl-C to stop
```

`--once` should log a line like `VehiclePositions: 180 vehicles, 3 on line 121`.
If it logs HTTP 401/403, the key in that variable is wrong or belongs to a
different API. The log line shows which URL failed: `/gtfs/` is the Static key,
`/gtfs-rt/` the GTFS Realtime key, `realtime-api` the Trafiklab Realtime key.

**It must keep running for ~5 days.** Use a computer that stays on and
doesn't sleep, such as a desktop, a Raspberry Pi or a cheap VPS. It's safe to
stop and restart: everything is appended, nothing is overwritten.

To keep it running after you close the terminal (macOS/Linux):

```bash
nohup uv run buswatch.py > /dev/null 2>&1 &
```

### Options

| Option | Meaning |
|---|---|
| `--time HHMM` | Main trip: the 121 (towards Gränna) whose time at Knektaparken is closest to this. Default `0730`. Lasts until you restart. |
| `--silent` | Only collect, no notifications |
| `--once` | One round of everything, then exit (for testing) |

Live data is polled from 1 h before to 1 h after the main trip's scheduled
time at Knektaparken: 06:30–08:30 for the 07:30. With `--time` the window
moves with it.

### Settings (change in `.env` if you like)

| Setting | Default | Meaning |
|---|---|---|
| `NTFY_TOPIC` | (none) | ntfy topic for notifications, see section 5 |
| `GTFS_RT_BUSY_SECONDS` | 15 | Live feeds in the window (not polled outside it) |
| `REALTIME_API_SECONDS` | 60 | Departure board + trips (window only) |
| `LINE` / `STOP_NAME` | `121` / `Knektaparken` | What to filter on |
| `AREA_ID` | (looked up) | Set this if the stop lookup picks the wrong Knektaparken |

---

## 4. What you get

Everything goes into `data/`:

| File | What |
|---|---|
| `static/YYYY-MM-DD_jlt.zip` | The timetable for each day |
| `raw/DATE/HOUR/vp_*.pb.gz`, `tu_*.pb.gz` | **Every** live snapshot for all of JLT, untouched (~100–150 MB/day) |
| `vehicle_positions_121.csv` | Line 121 only: time, vehicle, trip, lat/lon, speed, current stop |
| `trip_updates_121.csv` | Line 121 only: JLT's predicted time and delay for each stop, each poll |
| `departures_knektaparken.jsonl` | Departure board every minute in the window |
| `trips_121.jsonl` | Full stop-by-stop data for each 121 trip seen at Knektaparken |
| `stop_lookup.json` | Which stops matched "Knektaparken" (check it's the right one) |
| `collect.log` | What happened, including any errors |
| `notifications.jsonl` | Every notification sent: time, text, priority |
| `incidents.jsonl` | Every problem (no GPS, stale feed, bus not departed), also with `--silent` |
| `schedule_121.json` | Cache of each day's 121 timetable, used for the history |

After ~5 days, share the `data/` folder (or at least the CSV/JSONL files and
one `static/*.zip`) and we'll analyse it. We'll compare JLT's predictions with
when the bus actually passed each stop (from GPS), and find a better way to
predict the 07:30 arrival.

Data licence: GTFS Regional is CC0. The Realtime APIs are CC-BY 4.0
(credit Trafiklab.se).

For analysing the collected data, see [ANALYSIS.md](ANALYSIS.md).

---

## 5. Notifications on your phone (ntfy)

1. Install **ntfy** on the phone (Google Play or F-Droid).
2. Tap **+**, enter the `NTFY_TOPIC` from `.env` and keep the server
   `ntfy.sh`. Anyone who knows the topic can read it, so keep it secret.
3. Start `uv run buswatch.py`. It sends a "buswatch started" message right
   away, so you can check the phone gets it.

On weekdays (Monday to Friday) you then get:

| When | What | Sound |
|---|---|---|
| The main trip's bus logs on (about 10 min before it leaves) | Live notification: `At the Stand, not departed · Knektaparken ≈07:34 (07:33–07:37)` | Silent |
| **Departure** (the bus has moved 60 m from the Stand) | `Departed 07:26:54 · Knektaparken ≈07:33 (07:32–07:34)` | **Vibrates once** |
| Until Arrival | The same notification, updated with the latest estimate | Silent |
| Arrival | `Arrived Knektaparken 07:32:32` | Silent |
| The next trip (the 121 after the main one) | Its own live notification | Always silent |
| Something is wrong | A separate problem message: no GPS for the bus 2 min after it should have left, live feed not updating for 2 min, or not departed 10 min after its scheduled departure | Vibrates for the main trip |

The time in brackets is the range seen on earlier mornings. Estimates are
learnt from the collected data each morning; a trip with less than 2 days of
history uses built-in numbers and says "(no history, rough)". Notifications
follow the phone's silent and Do Not Disturb settings.
