#!/usr/bin/env python3
"""
Watch JLT (Jönköpings länstrafik) bus 121 on weekday mornings: collect raw
data about how it really runs, and send a live phone notification (via ntfy)
with when the main trip will reach Knektaparken. Terms are defined in
GLOSSARY.md.

Each morning has a main trip (the 07:30 at Knektaparken unless --time says
otherwise) and the next trip after it. Live data is only polled in a window
from 1 h before to 1 h after the main trip's scheduled Knektaparken time.

What it saves (under ./data/ by default):

  static/YYYY-MM-DD_jlt.zip           GTFS timetable, once per day
  raw/YYYY-MM-DD/HH/vp_<ts>.pb.gz     every VehiclePositions snapshot (whole JLT)
  raw/YYYY-MM-DD/HH/tu_<ts>.pb.gz     every TripUpdates snapshot (whole JLT)
  vehicle_positions_121.csv           line 121 GPS positions, one row per snapshot
  trip_updates_121.csv                line 121 predictions, one row per stop
  departures_<stop>.jsonl             Realtime API departure board for the stop
  trips_121.jsonl                     Realtime API full trip (every stop) for 121
  notifications.jsonl                 every notification sent
  incidents.jsonl                     every problem (missing GPS, stale feed,
                                      bus not departed), even with --silent
  schedule_121.json                   cache of each day's 121 timetable

The raw .pb.gz files keep everything, so nothing is lost if we later want
another line or stop. The CSVs are just a convenient head start.

Keys are read from environment variables (or a .env file next to this script):
  GTFS_STATIC_KEY          key for "GTFS Regional Static"     (required)
  GTFS_REALTIME_KEY        key for "GTFS Regional Realtime"   (required)
  TRAFIKLAB_REALTIME_KEY   key for "Trafiklab Realtime APIs"  (optional)
  NTFY_TOPIC               ntfy topic to notify (required unless --silent)

Run:  uv run buswatch.py              (Ctrl-C to stop, safe to restart)
      uv run buswatch.py --time 0800  (main trip = the 121 closest to 08:00)
      uv run buswatch.py --silent     (only collect, no notifications)
      uv run buswatch.py --once       (one round of everything, for testing)
"""

from __future__ import annotations

import argparse
import csv
import gzip
import io
import json
import logging
import math
import os
import signal
import statistics
import sys
import time
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from google.transit import gtfs_realtime_pb2

# ---------------------------------------------------------------- settings --


def load_dotenv(path: Path) -> None:
    """Minimal .env reader so no extra package is needed."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        # Drop an inline comment, then surrounding quotes.
        v = v.split(" #", 1)[0].strip().strip('"').strip("'")
        os.environ.setdefault(k.strip(), v)


# Load .env before reading the settings below, so overrides there apply.
load_dotenv(Path(__file__).resolve().parent / ".env")


TZ = ZoneInfo("Europe/Stockholm")
OPERATOR = "jlt"
LINE = os.environ.get("LINE", "121")
STOP_NAME = os.environ.get("STOP_NAME", "Knektaparken")
AREA_ID = os.environ.get("AREA_ID")  # set to skip the stop lookup

# Live data is only polled in the window around the main trip (see
# Watcher.window). Outside it nothing is fetched except the daily timetable,
# to save quota.
WINDOW_BEFORE = WINDOW_AFTER = timedelta(hours=1)
# TripUpdates is rebuilt about every 15 s, so polling faster than that mostly
# re-downloads the same feed.
GTFS_RT_BUSY_SECONDS = int(os.environ.get("GTFS_RT_BUSY_SECONDS", "15"))
REALTIME_API_SECONDS = int(os.environ.get("REALTIME_API_SECONDS", "60"))

NTFY_SERVER = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "")

STATIC_URL = "https://opendata.samtrafiken.se/gtfs/{op}/{op}.zip?key={key}"
RT_URL = "https://opendata.samtrafiken.se/gtfs-rt/{op}/{feed}.pb?key={key}"
API = "https://realtime-api.trafiklab.se/v1"

log = logging.getLogger("buswatch")

# ---------------------------------------------------------------- geometry --
# Places, as (lat, lon). The Stand is measured from 121's GPS tracks; the
# timetable's coordinates for platform Y are only the station's centre.
RESECENTRUM_NAME = "Jönköping Resecentrum"
STAND = (57.78410, 14.16362)
TERMINAL_MAX_LON = 14.1642  # west of this = inside the Resecentrum terminal
KNEKTAPARKEN_A = (57.779174, 14.188452)  # platform A, towards Gränna
PASSED_MIN_LON = 14.1895  # east of this = past Knektaparken
DEPARTURE_M = 60  # Departure = this far from the Stand
ARRIVAL_M = 40  # Arrival = this close to Knektaparken A
# Departure only counts from this long before the scheduled departure: the
# bus moves around the terminal before that.
DEPARTURE_EARLIEST_S = 180
# History only uses trips sampled at least this often around Departure and
# Arrival (before Dec 2026 the feed was saved only every 5 min off-peak).
MAX_HISTORY_GAP_S = 60

# Problem message thresholds, relative to each trip's scheduled departure.
# The 07:30's bus logged on 07:20-07:25 (25 Nov-3 Dec), and the 08:00's often
# only after its scheduled departure, so "no GPS" waits until just after it.
NO_GPS_AFTER_S = 120
NOT_DEPARTED_AFTER_S = 600
STALE_FEED_S = 120

PROBLEM_NAMES = {
    "no_gps": "no GPS",
    "stale_feed": "live feed not updating",
    "not_departed": "bus not departed",
    "window_ended": "window ended before Arrival",
}

# Built-in numbers for a trip with no history (from 25 Nov-3 Dec 2026, all
# morning 121 trips): seconds late at Departure, and Departure to Arrival.
# Only min, median and max matter (see spread).
FALLBACK_DELAYS_S = [51.0, 115.0, 137.0, 270.0, 556.0]
FALLBACK_DRIVES_S = [218.0, 335.0, 363.0, 397.0, 457.0]
MIN_HISTORY_DAYS = 2


# ----------------------------------------------------------------- helpers --


def now() -> datetime:
    return datetime.now(TZ)


def dist_m(lat: float, lon: float, p: tuple[float, float]) -> float:
    """Distance in metres (flat-earth, fine over a few km)."""
    dx = (lon - p[1]) * 111_320 * math.cos(math.radians(p[0]))
    dy = (lat - p[0]) * 111_320
    return math.hypot(dx, dy)


def hm(ts: float) -> str:
    return datetime.fromtimestamp(ts, TZ).strftime("%H:%M")


def hms(ts: float) -> str:
    return datetime.fromtimestamp(ts, TZ).strftime("%H:%M:%S")


def spread(xs: list[float]) -> tuple[float, float, float]:
    """(low, median, high): 5th/95th percentile with enough data, else
    min/max, so a small sample never gives a falsely narrow range."""
    xs = sorted(xs)
    if len(xs) >= 20:
        q = statistics.quantiles(xs, n=20)
        return q[0], statistics.median(xs), q[-1]
    return xs[0], statistics.median(xs), xs[-1]


def safe_url(url: str) -> str:
    """URL with the key hidden, for log messages."""
    return url.split("key=")[0] + "key=***" if "key=" in url else url


def fmt_ts(epoch: int | None) -> str:
    if not epoch:
        return ""
    return datetime.fromtimestamp(epoch, TZ).isoformat(timespec="seconds")


class CsvLog:
    """Append-only CSV that writes its header once."""

    def __init__(self, path: Path, fields: list[str]):
        self.path, self.fields = path, fields
        new = not path.exists() or path.stat().st_size == 0
        self.f = path.open("a", newline="", encoding="utf-8")
        self.w = csv.DictWriter(self.f, fieldnames=fields)
        if new:
            self.w.writeheader()

    def write(self, rows: list[dict]) -> None:
        self.w.writerows(rows)
        self.f.flush()


def append_jsonl(path: Path, obj: dict) -> None:
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")


# ---------------------------------------------------------------- schedule --


@dataclass
class Trip:
    """A line LINE trip towards Gränna: Resecentrum, then Knektaparken."""

    trip_id: str
    sched_dep: float  # scheduled departure from the Stand (epoch s)
    sched_arr: float  # scheduled time at Knektaparken (epoch s)

    @property
    def label(self) -> str:  # named by its time at Knektaparken, e.g. 07:30
        return hm(self.sched_arr)


def gtfs_time(day: str, hhmmss: str) -> float:
    """GTFS time on a service day (may exceed 24:00:00) to epoch seconds."""
    h, m, s = (int(x) for x in hhmmss.split(":"))
    noon = datetime.strptime(day, "%Y-%m-%d").replace(hour=12, tzinfo=TZ)
    # GTFS times count from "noon minus 12 h", which is midnight except on
    # DST change days.
    return (
        noon - timedelta(hours=12) + timedelta(hours=h, minutes=m, seconds=s)
    ).timestamp()


def read_line_schedule(path: Path, day: str) -> list[Trip]:
    """Line LINE trips towards Gränna that run on `day`, from a GTFS zip."""
    ymd = day.replace("-", "")
    weekday = datetime.strptime(day, "%Y-%m-%d").strftime("%A").lower()
    with zipfile.ZipFile(path) as z:

        def rows(name: str):
            if name not in z.namelist():
                return
            with z.open(name) as f:
                yield from csv.DictReader(io.TextIOWrapper(f, "utf-8-sig"))

        routes = {
            r["route_id"]
            for r in rows("routes.txt")
            if r.get("route_short_name", "").strip() == LINE
        }
        services = {
            r["service_id"]
            for r in rows("calendar.txt")
            if r.get(weekday) == "1" and r["start_date"] <= ymd <= r["end_date"]
        }
        for r in rows("calendar_dates.txt"):
            if r["date"] == ymd:
                if r["exception_type"] == "1":
                    services.add(r["service_id"])
                else:
                    services.discard(r["service_id"])
        trip_ids = {
            r["trip_id"]
            for r in rows("trips.txt")
            if r["route_id"] in routes and r["service_id"] in services
        }
        names = {r["stop_id"]: r["stop_name"] for r in rows("stops.txt")}
        times: dict[str, dict[str, tuple[int, str]]] = {}
        for r in rows("stop_times.txt"):
            if r["trip_id"] not in trip_ids:
                continue
            name = names.get(r["stop_id"])
            if name in (RESECENTRUM_NAME, STOP_NAME):
                key = "dep" if name == RESECENTRUM_NAME else "arr"
                t = r["departure_time"] if key == "dep" else r["arrival_time"]
                times.setdefault(r["trip_id"], {})[key] = (
                    int(r["stop_sequence"]),
                    t,
                )
    trips = []
    for trip_id, t in times.items():
        if "dep" in t and "arr" in t and t["dep"][0] < t["arr"][0]:
            dep, arr = gtfs_time(day, t["dep"][1]), gtfs_time(day, t["arr"][1])
            trips.append(Trip(trip_id, dep, arr))
    return sorted(trips, key=lambda t: t.sched_arr)


# ------------------------------------------------------------ trip tracker --


@dataclass
class TripTracker:
    """Follows one trip's GPS fixes and detects Departure and Arrival. Used
    live, and replayed over collected data to build the history."""

    trip: Trip
    seen_at: float | None = None  # first fix: the bus logged on to the trip
    in_terminal: bool = False
    departed: float | None = None
    arrived: float | None = None
    last_ts: float = 0.0
    last_d_kn: float | None = None
    moving: list[tuple[float, float]] = field(default_factory=list)
    gap: float = 0.0  # longest time between fixes at Departure or Arrival

    def update(self, ts: float, lat: float, lon: float) -> None:
        if ts <= self.last_ts or self.arrived is not None:
            return
        prev_ts, prev_d = self.last_ts, self.last_d_kn
        d_kn = dist_m(lat, lon, KNEKTAPARKEN_A)
        self.last_ts, self.last_d_kn = ts, d_kn
        if self.seen_at is None:
            self.seen_at = ts
        if lon < TERMINAL_MAX_LON:
            self.in_terminal = True

        if self.departed is None:
            if ts < self.trip.sched_dep - DEPARTURE_EARLIEST_S:
                return
            if self.in_terminal and dist_m(lat, lon, STAND) > DEPARTURE_M:
                self.departed = ts
            elif not self.in_terminal and d_kn < 1400:
                # Never seen in the terminal (logged on late): it's clearly
                # on its way, but we know the Departure only roughly.
                self.departed = ts
                self.gap = math.inf
            else:
                return
            self.gap = max(self.gap, ts - prev_ts)

        if d_kn <= ARRIVAL_M:
            self.arrived = ts
        elif lon > PASSED_MIN_LON and prev_d is not None:
            # Passed Knektaparken between two fixes: interpolate.
            self.arrived = prev_ts + (ts - prev_ts) * prev_d / (prev_d + d_kn)
        else:
            self.moving.append((ts, d_kn))
            return
        self.gap = max(self.gap, ts - prev_ts)


# ----------------------------------------------------------------- history --


@dataclass
class History:
    """What earlier mornings say, per scheduled departure (HH:MM) and pooled
    over all trips by distance left to Knektaparken (100 m bins)."""

    delays: dict[str, list[float]] = field(default_factory=dict)
    drives: dict[str, list[float]] = field(default_factory=dict)
    remaining: dict[int, list[float]] = field(default_factory=dict)
    days: dict[str, set[str]] = field(default_factory=dict)

    def add(self, tr: TripTracker, day: str) -> None:
        if tr.departed is None or tr.arrived is None:
            return
        if tr.gap > MAX_HISTORY_GAP_S:
            return
        key = hm(tr.trip.sched_dep)
        self.delays.setdefault(key, []).append(tr.departed - tr.trip.sched_dep)
        self.drives.setdefault(key, []).append(tr.arrived - tr.departed)
        self.days.setdefault(key, set()).add(day)
        for ts, d in tr.moving:
            self.remaining.setdefault(int(d // 100), []).append(tr.arrived - ts)

    def has(self, trip: Trip) -> bool:
        return len(self.days.get(hm(trip.sched_dep), ())) >= MIN_HISTORY_DAYS


def load_schedules(out: Path, days: list[str]) -> dict[str, list[Trip]]:
    """Each day's line LINE trips, from data/schedule_LINE.json, reading
    that day's timetable zip only for days not cached yet."""
    cache_path = out / f"schedule_{LINE}.json"
    try:
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cache = {}
    changed = False
    for day in days:
        if day in cache:
            continue
        path = out / "static" / f"{day}_{OPERATOR}.zip"
        if not path.exists():
            continue
        try:
            trips = read_line_schedule(path, day)
        except (zipfile.BadZipFile, KeyError, ValueError) as e:
            log.warning("Can't read %s for history (%s)", path.name, e)
            continue
        cache[day] = [[t.trip_id, t.sched_dep, t.sched_arr] for t in trips]
        changed = True
    if changed:
        tmp = cache_path.with_suffix(".part")
        tmp.write_text(json.dumps(cache), encoding="utf-8")
        tmp.replace(cache_path)
    return {d: [Trip(*t) for t in cache[d]] for d in days if d in cache}


def build_history(out: Path, before_day: str) -> History:
    """Replay the collected GPS fixes of earlier days through TripTracker."""
    hist = History()
    path = out / f"vehicle_positions_{LINE}.csv"
    if not path.exists():
        return hist
    fixes: dict[tuple[str, str], list[tuple[float, float, float]]] = {}
    with path.open(encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f):
            vt = r.get("vehicle_time") or ""
            if not vt or vt[:10] >= before_day or not r.get("trip_id"):
                continue
            try:
                ts = datetime.fromisoformat(vt).timestamp()
                lat, lon = float(r["lat"]), float(r["lon"])
            except ValueError:  # e.g. a half-written last line
                continue
            fixes.setdefault((vt[:10], r["trip_id"]), []).append((ts, lat, lon))
    days = sorted({d for d, _ in fixes})
    schedules = load_schedules(out, days)
    for day, trips in schedules.items():
        for trip in trips:
            tr = TripTracker(trip)
            for ts, lat, lon in sorted(fixes.get((day, trip.trip_id), [])):
                tr.update(ts, lat, lon)
            hist.add(tr, day)
    return hist


def estimate(
    tr: TripTracker, hist: History, now_ts: float
) -> tuple[float, float, float, bool]:
    """(estimate, low, high, rough) for the Arrival at Knektaparken. Rough
    means there was no history for this trip, so built-in numbers were used.
    """
    key = hm(tr.trip.sched_dep)
    rough = not hist.has(tr.trip)
    delays = FALLBACK_DELAYS_S if rough else hist.delays[key]
    drives = FALLBACK_DRIVES_S if rough else hist.drives[key]
    d_lo, d_mid, d_hi = spread(delays)
    r_lo, r_mid, r_hi = spread(drives)

    if tr.departed is None:
        sched = tr.trip.sched_dep

        def at(delay: float, drive: float) -> float:
            return max(now_ts, sched + delay) + drive

        return at(d_mid, r_mid), at(d_lo, r_lo), at(d_hi, r_hi), rough

    left = hist.remaining.get(int((tr.last_d_kn or 0) // 100), [])
    if len(left) >= 5:
        lo, mid, hi = spread(left)
        base = tr.last_ts
    else:
        lo, mid, hi = r_lo, r_mid, r_hi
        base = tr.departed
    return (
        max(now_ts, base + mid),
        max(now_ts, base + lo),
        max(now_ts, base + hi),
        rough,
    )


# -------------------------------------------------------------------- ntfy --


class Ntfy:
    """Sends (and updates, via a sequence id) ntfy notifications, logging
    each one to notifications.jsonl."""

    def __init__(self, http: requests.Session, topic: str, log_path: Path):
        self.http, self.url, self.log_path = (
            http,
            f"{NTFY_SERVER}/{topic}",
            log_path,
        )

    def send(
        self,
        seq: str,
        title: str,
        text: str,
        priority: int,
        tags: str = "",
    ) -> bool:
        headers = {
            "Title": title,
            "Priority": str(priority),
            "X-Sequence-ID": seq,
        }
        if tags:
            headers["Tags"] = tags
        ok, err = False, ""
        try:
            r = self.http.post(
                self.url, data=text.encode("utf-8"), headers=headers, timeout=10
            )
            ok = r.status_code == 200
            if not ok:
                err = f"HTTP {r.status_code}: {r.text[:200]}"
        except requests.RequestException as e:
            err = str(e)
        if not ok:
            log.warning("ntfy failed for %s: %s", seq, err)
        append_jsonl(
            self.log_path,
            {
                "sent_at": now().isoformat(timespec="seconds"),
                "seq": seq,
                "priority": priority,
                "title": title,
                "text": text,
                "ok": ok,
                "error": err,
            },
        )
        return ok


# ----------------------------------------------------------------- watcher --


@dataclass
class Target:
    tracker: TripTracker
    is_main: bool
    shown: str = ""  # text of the live notification as last sent
    problems: set[str] = field(default_factory=set)


class Watcher:
    """Picks the main and next trip each day, follows them in the live feed,
    keeps their live notifications up to date and reports problems."""

    def __init__(self, out: Path, ntfy: Ntfy | None, want: str):
        self.out, self.ntfy, self.want = out, ntfy, want  # want = "HHMM"
        self.day = ""
        self.targets: list[Target] = []
        self.hist = History()
        self.notify_today = False
        self.last_good_feed = 0.0
        self.stale = False
        self.window_end_logged = False
        self.window_seen = False
        self.started = False

    # ---- daily set-up ----
    def new_day(self, day: str, static_path: Path) -> None:
        self.day = day
        self.targets, self.stale, self.window_end_logged = [], False, False
        self.window_seen = False  # was running at some point in the window
        self.last_good_feed = 0.0
        is_weekday = datetime.strptime(day, "%Y-%m-%d").weekday() < 5
        self.notify_today = self.ntfy is not None and is_weekday
        try:
            trips = read_line_schedule(static_path, day)
        except (zipfile.BadZipFile, KeyError, ValueError) as e:
            log.error("Can't read today's %s trips (%s)", LINE, e)
            trips = []
        want_ts = gtfs_time(day, f"{self.want[:2]}:{self.want[2:]}:00")
        if trips:
            main = min(
                trips, key=lambda t: (abs(t.sched_arr - want_ts), t.sched_arr)
            )
            later = [t for t in trips if t.sched_arr > main.sched_arr]
            self.targets = [Target(TripTracker(main), True)]
            if later:
                self.targets.append(Target(TripTracker(later[0]), False))
        if self.targets:
            self.window_center = self.targets[0].tracker.trip.sched_arr
        else:
            self.window_center = want_ts
        self.hist = build_history(self.out, day)
        start, end = self.window()
        log.info(
            "%s: main trip %s, next trip %s, window %s-%s, %s",
            day,
            self.describe(0),
            self.describe(1),
            start.strftime("%H:%M"),
            end.strftime("%H:%M"),
            "notifying" if self.notify_today else "not notifying",
        )
        for t in self.targets:
            key = hm(t.tracker.trip.sched_dep)
            log.info(
                "History for %s: %d day(s)%s",
                t.tracker.trip.label,
                len(self.hist.days.get(key, ())),
                ""
                if self.hist.has(t.tracker.trip)
                else ", using built-in numbers",
            )
        if self.ntfy and not self.started:
            self.started = True
            self.ntfy.send(
                "buswatch-start",
                "buswatch started",
                f"Main trip {self.describe(0)}, next {self.describe(1)}. "
                f"Live data {start:%H:%M}-{end:%H:%M} on weekdays.",
                3,
                "bus",
            )

    def describe(self, i: int) -> str:
        if i >= len(self.targets):
            return "none"
        return self.targets[i].tracker.trip.label

    def window(self) -> tuple[datetime, datetime]:
        c = datetime.fromtimestamp(self.window_center, TZ)
        return c - WINDOW_BEFORE, c + WINDOW_AFTER

    def in_window(self, t: datetime) -> bool:
        if not self.day:
            return False
        start, end = self.window()
        return start <= t < end

    # ---- live feed ----
    def on_vehicle_positions(self, msg) -> None:
        if msg is None:
            return
        if time.time() - msg.header.timestamp < STALE_FEED_S:
            self.last_good_feed = time.time()
        by_trip = {t.tracker.trip.trip_id: t for t in self.targets}
        for e in msg.entity:
            if e.HasField("vehicle") and e.vehicle.trip.trip_id in by_trip:
                v = e.vehicle
                tr = by_trip[v.trip.trip_id].tracker
                was_departed, was_arrived = tr.departed, tr.arrived
                tr.update(
                    float(v.timestamp),
                    v.position.latitude,
                    v.position.longitude,
                )
                if was_departed is None and tr.departed is not None:
                    log.info(
                        "%s departed at %s", tr.trip.label, hms(tr.departed)
                    )
                if was_arrived is None and tr.arrived is not None:
                    log.info("%s arrived at %s", tr.trip.label, hms(tr.arrived))

    # ---- every second ----
    def tick(self, t: datetime) -> None:
        if not self.day:
            return
        now_ts = t.timestamp()
        start, end = self.window()
        if not (start <= t < end):
            if t >= end and self.window_seen and not self.window_end_logged:
                self.window_end_logged = True
                for tg in self.targets:
                    if tg.tracker.arrived is None:
                        self.incident(
                            tg,
                            "window_ended",
                            "the window ended before it arrived",
                        )
            return
        self.window_seen = True
        active = [tg for tg in self.targets if tg.tracker.arrived is None]
        self.check_feed(now_ts, active)
        for tg in self.targets:
            self.check_trip(tg, now_ts)
            self.update_live(tg, now_ts)

    def check_feed(self, now_ts: float, active: list[Target]) -> None:
        start = self.window()[0].timestamp()
        since = self.last_good_feed or start
        stale = bool(active) and now_ts - since >= STALE_FEED_S
        if stale and not self.stale:
            main_waiting = any(tg.is_main for tg in active)
            mins = int((now_ts - since) // 60)
            text = (
                f"Live feed hasn't updated for {mins} min (since {hm(since)})"
            )
            self.problem(None, "stale_feed", text, main_waiting)
        elif self.stale and not stale:
            self.resolved(None, "stale_feed")
        self.stale = stale

    def check_trip(self, tg: Target, now_ts: float) -> None:
        tr = tg.tracker
        dep = tr.trip.sched_dep
        no_gps = tr.seen_at is None and now_ts >= dep + NO_GPS_AFTER_S
        late = (
            tr.departed is None
            and tr.arrived is None
            and now_ts >= dep + NOT_DEPARTED_AFTER_S
        )
        late_text = (
            f"still hasn't departed, {NOT_DEPARTED_AFTER_S // 60} min "
            f"after its scheduled departure {hm(dep)}"
        )
        for kind, on, text in (
            ("no_gps", no_gps, f"no GPS for the bus yet ({hm(now_ts)})"),
            ("not_departed", late, late_text),
        ):
            if on and kind not in tg.problems:
                tg.problems.add(kind)
                self.problem(tg, kind, f"{tr.trip.label}: {text}", tg.is_main)
            elif not on and kind in tg.problems:
                tg.problems.discard(kind)
                self.resolved(tg, kind)

    def update_live(self, tg: Target, now_ts: float) -> None:
        tr = tg.tracker
        if tr.seen_at is None:
            return
        if tr.arrived is not None:
            text = f"Arrived {STOP_NAME} {hms(tr.arrived)}"
        else:
            est, lo, hi, rough = estimate(tr, self.hist, now_ts)
            if tr.departed is None:
                where = (
                    "At the Stand"
                    if tr.in_terminal
                    else "On its way to the Stand"
                )
                status = f"{where}, not departed"
            else:
                status = f"Departed {hms(tr.departed)}"
            text = f"{status} · {STOP_NAME} ≈{hm(est)} ({hm(lo)}–{hm(hi)})"
            if rough:
                text += " (no history, rough)"
        if text == tg.shown:
            return
        # Vibrate once: when the main trip's Departure first shows.
        leave_now = (
            tg.is_main
            and tr.departed is not None
            and "Departed" not in tg.shown
            and "Arrived" not in tg.shown
        )
        tg.shown = text
        log.info("Live %s: %s", tr.trip.label, text)
        if self.notify_today:
            self.ntfy.send(
                f"{LINE}-{self.day}-{tr.trip.label.replace(':', '')}",
                f"Bus {LINE} · {tr.trip.label}",
                text,
                4 if leave_now else 2,
                "bus",
            )

    # ---- problems ----
    def seq(self, tg: Target | None, kind: str) -> str:
        who = tg.tracker.trip.label.replace(":", "") if tg else "feed"
        return f"{LINE}-{self.day}-{who}-{kind}"

    def problem(
        self, tg: Target | None, kind: str, text: str, loud: bool
    ) -> None:
        log.warning("Problem: %s", text)
        self.incident(tg, kind, text)
        if self.notify_today:
            self.ntfy.send(
                self.seq(tg, kind),
                f"Bus {LINE}: problem",
                text,
                3 if loud else 2,
                "warning",
            )

    def resolved(self, tg: Target | None, kind: str) -> None:
        text = f"Resolved at {hm(time.time())}: {PROBLEM_NAMES[kind]}"
        if tg:
            text = f"{tg.tracker.trip.label}: {text}"
        log.info(text)
        self.incident(tg, kind, text, resolved=True)
        if self.notify_today:
            self.ntfy.send(
                self.seq(tg, kind),
                f"Bus {LINE}: problem resolved",
                text,
                2,
                "white_check_mark",
            )

    def incident(
        self, tg: Target | None, kind: str, text: str, resolved: bool = False
    ) -> None:
        tr = tg.tracker if tg else None
        append_jsonl(
            self.out / "incidents.jsonl",
            {
                "logged_at": now().isoformat(timespec="seconds"),
                "date": self.day,
                "kind": kind,
                "resolved": resolved,
                "message": text,
                "trip": tr.trip.label if tr else None,
                "trip_id": tr.trip.trip_id if tr else None,
                "main_trip": tg.is_main if tg else None,
                "sched_dep": hms(tr.trip.sched_dep) if tr else None,
                "seen_at": hms(tr.seen_at) if tr and tr.seen_at else None,
                "departed": hms(tr.departed) if tr and tr.departed else None,
                "last_fix": hms(tr.last_ts) if tr and tr.last_ts else None,
                "last_good_feed": hms(self.last_good_feed)
                if self.last_good_feed
                else None,
            },
        )


# --------------------------------------------------------------- collector --


class Collector:
    def __init__(
        self,
        out: Path,
        static_key: str,
        gtfs_rt_key: str,
        rt_api_key: str | None,
        watcher: Watcher,
    ):
        self.out = out
        self.watcher = watcher
        self.static_key = static_key
        self.gtfs_rt_key = gtfs_rt_key
        self.rt_api_key = rt_api_key
        self.http = requests.Session()
        self.http.headers["Accept-Encoding"] = "gzip"
        self.http.headers["User-Agent"] = "buswatch/1.0"

        (out / "static").mkdir(parents=True, exist_ok=True)
        (out / "raw").mkdir(parents=True, exist_ok=True)

        self.static_day: str | None = None
        self.static_retry_at = 0.0
        self.line_trip_ids: set[str] = set()
        self.line_route_ids: set[str] = set()
        self.stop_names: dict[str, str] = {}

        self.area_id = AREA_ID
        self.stop_slug = STOP_NAME.lower().replace(" ", "_")
        self.seen_trips: dict[tuple[str, str], datetime] = {}

        self.vp_csv = CsvLog(
            out / f"vehicle_positions_{LINE}.csv",
            [
                "fetched_at",
                "feed_time",
                "vehicle_time",
                "vehicle_id",
                "trip_id",
                "start_date",
                "route_id",
                "direction_id",
                "lat",
                "lon",
                "bearing",
                "speed_mps",
                "current_stop_sequence",
                "stop_id",
                "stop_name",
                "current_status",
                "occupancy_status",
            ],
        )
        self.tu_csv = CsvLog(
            out / f"trip_updates_{LINE}.csv",
            [
                "fetched_at",
                "feed_time",
                "update_time",
                "trip_id",
                "start_date",
                "route_id",
                "trip_relationship",
                "vehicle_id",
                "stop_sequence",
                "stop_id",
                "stop_name",
                "arrival_time",
                "arrival_delay_s",
                "arrival_uncertainty",
                "departure_time",
                "departure_delay_s",
                "stop_relationship",
            ],
        )

    # ---- HTTP with retries ----
    def get(self, url: str, timeout: int = 30) -> requests.Response | None:
        for attempt in range(3):
            try:
                r = self.http.get(url, timeout=timeout)
                if r.status_code == 200:
                    return r
                if r.status_code == 429:
                    log.warning(
                        "Rate limited (429) on %s, backing off", safe_url(url)
                    )
                    time.sleep(60)
                    continue
                if r.status_code in (401, 403):
                    log.error(
                        "HTTP %s on %s: check that the key is right and "
                        "added for this API",
                        r.status_code,
                        safe_url(url),
                    )
                    return None
                log.warning("HTTP %s on %s", r.status_code, safe_url(url))
            except requests.RequestException as e:
                log.warning("Request failed (%s) on %s", e, safe_url(url))
            time.sleep(5 * (attempt + 1))
        return None

    # ---- static GTFS, once per day ----
    def ensure_static(self) -> None:
        today = now().strftime("%Y-%m-%d")
        if self.static_day == today or time.monotonic() < self.static_retry_at:
            return
        path = self.out / "static" / f"{today}_{OPERATOR}.zip"
        if not path.exists():
            # Samtrafiken publishes new files roughly 03:00-07:00. Use the
            # newest file we have if today's download fails.
            log.info("Downloading static GTFS for %s", today)
            r = self.get(
                STATIC_URL.format(op=OPERATOR, key=self.static_key), timeout=180
            )
            if r is not None:
                # Write to a temp file and rename, so a crash mid-write never
                # leaves a broken zip under the final name.
                tmp = path.with_suffix(".zip.part")
                tmp.write_bytes(r.content)
                tmp.replace(path)
            else:
                older = sorted((self.out / "static").glob(f"*_{OPERATOR}.zip"))
                if not older:
                    raise SystemExit(
                        "Could not download static GTFS and none saved yet."
                    )
                path = older[-1]
                log.warning("Using older static file %s", path.name)
        try:
            self.load_static(path)
        except (zipfile.BadZipFile, KeyError) as e:
            # Corrupt or incomplete file: delete it and retry in 10 min.
            # Live feeds keep being saved meanwhile (raw files are complete;
            # only the line filter for the CSVs needs the timetable).
            log.error("Bad static file %s (%s), deleting it", path.name, e)
            path.unlink(missing_ok=True)
            self.static_retry_at = time.monotonic() + 600
            return
        self.static_day = today
        self.watcher.new_day(today, path)

    def load_static(self, path: Path) -> None:
        with zipfile.ZipFile(path) as z:

            def rows(name: str):
                with z.open(name) as f:
                    yield from csv.DictReader(io.TextIOWrapper(f, "utf-8-sig"))

            self.line_route_ids = {
                r["route_id"]
                for r in rows("routes.txt")
                if r.get("route_short_name", "").strip() == LINE
            }
            self.line_trip_ids = {
                r["trip_id"]
                for r in rows("trips.txt")
                if r["route_id"] in self.line_route_ids
            }
            self.stop_names = {
                r["stop_id"]: r.get("stop_name", "") for r in rows("stops.txt")
            }
        log.info(
            "Static %s: line %s = %d route(s), %d trip(s)",
            path.name,
            LINE,
            len(self.line_route_ids),
            len(self.line_trip_ids),
        )
        if not self.line_route_ids:
            log.warning(
                "Line %s not found in routes.txt. Raw feeds are still saved.",
                LINE,
            )

    def is_line(self, trip) -> bool:
        return trip.trip_id in self.line_trip_ids or (
            trip.route_id and trip.route_id in self.line_route_ids
        )

    # ---- GTFS Realtime ----
    def fetch_feed(self, feed: str, short: str, t: datetime):
        r = self.get(
            RT_URL.format(op=OPERATOR, feed=feed, key=self.gtfs_rt_key)
        )
        if r is None:
            return None
        d = self.out / "raw" / t.strftime("%Y-%m-%d") / t.strftime("%H")
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{short}_{t.strftime('%Y%m%dT%H%M%S')}.pb.gz").write_bytes(
            gzip.compress(r.content)
        )
        msg = gtfs_realtime_pb2.FeedMessage()
        msg.ParseFromString(r.content)
        return msg

    def poll_gtfs_rt(self) -> None:
        t = now()
        fetched = t.isoformat(timespec="seconds")

        vp = self.fetch_feed("VehiclePositions", "vp", t)
        if vp is not None:
            rows = []
            for e in vp.entity:
                if not e.HasField("vehicle"):
                    continue
                v = e.vehicle
                if not self.is_line(v.trip):
                    continue
                rows.append(
                    {
                        "fetched_at": fetched,
                        "feed_time": fmt_ts(vp.header.timestamp),
                        "vehicle_time": fmt_ts(v.timestamp),
                        "vehicle_id": v.vehicle.id,
                        "trip_id": v.trip.trip_id,
                        "start_date": v.trip.start_date,
                        "route_id": v.trip.route_id,
                        "direction_id": v.trip.direction_id
                        if v.trip.HasField("direction_id")
                        else "",
                        "lat": v.position.latitude,
                        "lon": v.position.longitude,
                        "bearing": v.position.bearing
                        if v.position.HasField("bearing")
                        else "",
                        "speed_mps": v.position.speed
                        if v.position.HasField("speed")
                        else "",
                        "current_stop_sequence": v.current_stop_sequence
                        if v.HasField("current_stop_sequence")
                        else "",
                        "stop_id": v.stop_id,
                        "stop_name": self.stop_names.get(v.stop_id, ""),
                        "current_status": gtfs_realtime_pb2.VehiclePosition.VehicleStopStatus.Name(
                            v.current_status
                        )
                        if v.HasField("current_status")
                        else "",
                        "occupancy_status": gtfs_realtime_pb2.VehiclePosition.OccupancyStatus.Name(
                            v.occupancy_status
                        )
                        if v.HasField("occupancy_status")
                        else "",
                    }
                )
            self.vp_csv.write(rows)
            self.watcher.on_vehicle_positions(vp)
            log.info(
                "VehiclePositions: %d vehicles, %d on line %s",
                len(vp.entity),
                len(rows),
                LINE,
            )

        tu = self.fetch_feed("TripUpdates", "tu", t)
        if tu is not None:
            rows = []
            n_trips = 0
            for e in tu.entity:
                if not e.HasField("trip_update"):
                    continue
                u = e.trip_update
                if not self.is_line(u.trip):
                    continue
                n_trips += 1
                base = {
                    "fetched_at": fetched,
                    "feed_time": fmt_ts(tu.header.timestamp),
                    "update_time": fmt_ts(u.timestamp),
                    "trip_id": u.trip.trip_id,
                    "start_date": u.trip.start_date,
                    "route_id": u.trip.route_id,
                    "trip_relationship": gtfs_realtime_pb2.TripDescriptor.ScheduleRelationship.Name(
                        u.trip.schedule_relationship
                    ),
                    "vehicle_id": u.vehicle.id,
                }
                if not u.stop_time_update:  # e.g. a cancelled trip
                    rows.append(base)
                for s in u.stop_time_update:
                    a = s.arrival if s.HasField("arrival") else None
                    dp = s.departure if s.HasField("departure") else None
                    rows.append(
                        {
                            **base,
                            "stop_sequence": s.stop_sequence
                            if s.HasField("stop_sequence")
                            else "",
                            "stop_id": s.stop_id,
                            "stop_name": self.stop_names.get(s.stop_id, ""),
                            "arrival_time": fmt_ts(a.time)
                            if a and a.HasField("time")
                            else "",
                            "arrival_delay_s": a.delay
                            if a and a.HasField("delay")
                            else "",
                            "arrival_uncertainty": a.uncertainty
                            if a and a.HasField("uncertainty")
                            else "",
                            "departure_time": fmt_ts(dp.time)
                            if dp and dp.HasField("time")
                            else "",
                            "departure_delay_s": dp.delay
                            if dp and dp.HasField("delay")
                            else "",
                            "stop_relationship": gtfs_realtime_pb2.TripUpdate.StopTimeUpdate.ScheduleRelationship.Name(
                                s.schedule_relationship
                            ),
                        }
                    )
            self.tu_csv.write(rows)
            log.info(
                "TripUpdates: %d trips, %d on line %s",
                len(tu.entity),
                n_trips,
                LINE,
            )

    # ---- Trafiklab Realtime API (JSON) ----
    def lookup_area(self) -> None:
        if self.area_id or not self.rt_api_key:
            return
        r = self.get(
            f"{API}/stops/name/{requests.utils.quote(STOP_NAME)}?key={self.rt_api_key}"
        )
        if r is None:
            return
        groups = r.json().get("stop_groups", [])
        (self.out / "stop_lookup.json").write_text(
            json.dumps(r.json(), ensure_ascii=False, indent=2), encoding="utf-8"
        )
        if not groups:
            log.warning(
                "No stop found for '%s'. Set AREA_ID manually.", STOP_NAME
            )
            return
        g = groups[0]
        self.area_id = str(g["id"])
        log.info(
            "Stop '%s' -> area %s (%s). All matches in stop_lookup.json",
            STOP_NAME,
            self.area_id,
            g.get("name"),
        )

    def poll_realtime_api(self) -> None:
        if not self.rt_api_key:
            return
        self.lookup_area()
        if not self.area_id:
            return
        t = now()
        r = self.get(f"{API}/departures/{self.area_id}?key={self.rt_api_key}")
        if r is None:
            return
        data = r.json()
        append_jsonl(
            self.out / f"departures_{self.stop_slug}.jsonl",
            {"fetched_at": t.isoformat(timespec="seconds"), "data": data},
        )

        for d in data.get("departures", []):
            if str(d.get("route", {}).get("designation")) == LINE:
                trip = d.get("trip", {})
                key = (trip.get("trip_id"), trip.get("start_date"))
                if all(key):
                    self.seen_trips[key] = t

        # Follow each line-LINE trip along its whole route until ~2 h after
        # we last saw it on the departure board, so arrival further down the
        # line is captured too.
        for (trip_id, start_date), last in list(self.seen_trips.items()):
            if t - last > timedelta(hours=2):
                del self.seen_trips[(trip_id, start_date)]
                continue
            r = self.get(
                f"{API}/trips/{trip_id}/{start_date}?key={self.rt_api_key}"
            )
            if r is not None:
                append_jsonl(
                    self.out / f"trips_{LINE}.jsonl",
                    {
                        "fetched_at": t.isoformat(timespec="seconds"),
                        "trip_id": trip_id,
                        "start_date": start_date,
                        "data": r.json(),
                    },
                )
        log.info(
            "Realtime API: %d departures, following %d line %s trip(s)",
            len(data.get("departures", [])),
            len(self.seen_trips),
            LINE,
        )

    # ---- main loop ----
    def run(self, once: bool = False) -> None:
        next_rt = next_api = 0.0
        stop = {"flag": False}
        signal.signal(signal.SIGINT, lambda *_: stop.update(flag=True))
        signal.signal(signal.SIGTERM, lambda *_: stop.update(flag=True))

        while not stop["flag"]:
            t = now()
            try:
                self.ensure_static()
                busy = self.watcher.in_window(t)
                if (busy or once) and time.monotonic() >= next_rt:
                    # Schedule first, so an error can't cause a tight retry.
                    next_rt = time.monotonic() + GTFS_RT_BUSY_SECONDS
                    self.poll_gtfs_rt()
                if (busy or once) and time.monotonic() >= next_api:
                    next_api = time.monotonic() + REALTIME_API_SECONDS
                    self.poll_realtime_api()
                self.watcher.tick(now())
            except SystemExit:
                raise
            except Exception:  # keep running for days; log and continue
                log.exception("Unexpected error, continuing")
            if once:
                break
            time.sleep(1)
        log.info("Stopped.")


def main() -> None:
    here = Path(__file__).resolve().parent

    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--out", default=str(here / "data"), help="output folder")
    p.add_argument("--once", action="store_true", help="one round, then exit")
    p.add_argument(
        "--time",
        default="0730",
        help="main trip: the 121 whose time at Knektaparken is closest to "
        "this HHMM (default 0730)",
    )
    p.add_argument(
        "--silent", action="store_true", help="only collect, don't notify"
    )
    args = p.parse_args()
    want = args.time.replace(":", "")
    if not (len(want) == 4 and want.isdigit() and int(want[:2]) < 24):
        p.error("--time must be HHMM, e.g. 0800")
    if not args.silent and not NTFY_TOPIC:
        p.error("Set NTFY_TOPIC in .env (see README), or run with --silent.")

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler(out / "collect.log", encoding="utf-8"),
        ],
    )

    old = os.environ.get("GTFS_REGIONAL_KEY")  # older single-key name
    static_key = os.environ.get("GTFS_STATIC_KEY") or old
    gtfs_rt_key = os.environ.get("GTFS_REALTIME_KEY") or old
    rt_key = os.environ.get("TRAFIKLAB_REALTIME_KEY")
    missing = [
        n
        for n, v in (
            ("GTFS_STATIC_KEY", static_key),
            ("GTFS_REALTIME_KEY", gtfs_rt_key),
        )
        if not v
    ]
    if missing:
        raise SystemExit(f"Set {', '.join(missing)} in .env (see README).")
    if not rt_key:
        log.warning(
            "No TRAFIKLAB_REALTIME_KEY: skipping departure board and trip data."
        )

    collector = Collector(out, static_key, gtfs_rt_key, rt_key, None)
    ntfy = None
    if not args.silent:
        ntfy = Ntfy(collector.http, NTFY_TOPIC, out / "notifications.jsonl")
    collector.watcher = Watcher(out, ntfy, want)
    collector.run(once=args.once)


if __name__ == "__main__":
    main()
