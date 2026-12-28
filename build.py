#!/usr/bin/env python3
"""
Build the Phish Setlist Predictor.

Fetches setlist history from the phish.net API and song durations from phish.in,
computes every derived table the app needs, and writes a single self-contained
index.html.

Usage:
    PHISHNET_API_KEY=xxxx python build.py

Run it again any time to refresh with the latest shows; it is fully idempotent.
"""

import json
import math
import os
import sys
import time
import bisect
import statistics
from collections import defaultdict, Counter

# v33 calendar-break hazard. Optional by design: if daygap.py is missing the build
# still succeeds and the site falls back to the one-dimensional gap curve, rather
# than failing a nightly Action over an enhancement.
try:
    from daygap import mine_day_hazard
except Exception as _e:                       # pragma: no cover
    mine_day_hazard = None
    print(f"  ! daygap.py unavailable ({_e}) — shipping without the day hazard")
from datetime import date, datetime, timedelta, timezone
from urllib.request import urlopen, Request
from urllib.error import HTTPError, URLError

# Stage business phish.net files alongside real songs. These are not predictable
# and should never appear in a setlist. "Big Ball Jam" and "Crowd Control" are
# genuine songs despite their names, so they stay in.
NON_SONGS = {
    "Jam", "Banter", "Soundcheck", "Intro", "Rhombus Narration",
    "Secret Language Instructions", "Digital Delay Loop Jam", "Mind Left Body Jam",
    "Rotation Jam", "Costume Contest", "Piano Boogie Woogie Jam", "Flatbed Truck Jam",
    "Merry Pranksters Jam", "Art Jam", "Ambient Jam", "Tower Jam", "Storage Jam",
    "Drive-In Jam", "Woodlands Jam",
}

HERE = os.path.dirname(os.path.abspath(__file__))
TEMPLATE = os.path.join(HERE, "app_template.html")
OUTPUT = os.path.join(HERE, "index.html")
CACHE = os.path.join(HERE, "data")


def assign_run_positions(shows):
    """Tag each show (dict with 'date' and 'venue', chronologically sorted) with its real
    position in a multi-night run: same venue, gaps of <= 3 days. Used for BOTH the historical
    show list and the upcoming schedule, so run position is a known fact — never a guess —
    for any show we actually have a date and venue for."""
    if not shows:
        return shows
    to_d = lambda s: date(*map(int, s.split("-")))
    runs, cur = [], [shows[0]]
    for prev, s in zip(shows, shows[1:]):
        if s["venue"] == prev["venue"] and (to_d(s["date"]) - to_d(prev["date"])).days <= 3:
            cur.append(s)
        else:
            runs.append(cur)
            cur = [s]
    runs.append(cur)
    for run in runs:
        for i, s in enumerate(run):
            s["runN"] = f"night {i + 1} of {len(run)}" if len(run) > 1 else "single night"
            if len(run) < 3:
                s["runPos"] = "none"
            elif i == 0:
                s["runPos"] = "open"
            elif i == len(run) - 1:
                s["runPos"] = "close"
            else:
                s["runPos"] = "middle"
    return shows

NO_TOUR = "Not Part of a Tour"
TOUR_OPEN_GAP_DAYS = 14


def assign_tour_openers(shows):
    """Tag each show (chronological dicts with 'date' and, when known, 'tour') with tourOpen.

    phish.net names every tour ("2026 Fall Tour", "2027 Mexico"), so the opener is the first show of
    a tour name not seen before. One-off shows all share the name "Not Part of a Tour" and count as
    an opener only after TOUR_OPEN_GAP_DAYS off. With no tour name at all (a schedule entry the API
    returned without one) the same day-gap rule stands in. The template applies the identical rule
    when an older build left the flag off, and mine_tour_openers() measures with it."""
    to_d = lambda s: date(*map(int, s.split("-")))
    seen, prev = set(), None
    for s in shows:
        gap = (to_d(s["date"]) - to_d(prev)).days if prev else 10 ** 6
        tour = s.get("tour") or ""
        s["tourOpen"] = (gap >= TOUR_OPEN_GAP_DAYS) if (not tour or tour == NO_TOUR) else (tour not in seen)
        if tour:
            seen.add(tour)
        prev = s["date"]
    return shows


# Date ranges kept OUT of the calibration fit. Deliberately EMPTY.
#
# An earlier version excluded three whole 2026 tour names ("2026 Summer Tour", "2026 Sphere",
# "2026 Mexico") as "themed runs" — which was never principled (2024 Mexico, 2025 Mexico and
# 2024 Sphere were all kept) and discarded every 2026 show but one, leaving the calibration
# anchored on six-month-stale data. Narrowing it to just the 90s-themed MSG run was then
# measured and found to move the calibration by at most 1.5 points on a single mid-tier song.
# Not worth having: themed nights are part of what the band does, they wash out over a 120-show
# window, and discarding inconvenient data is exactly what a sceptical reader should distrust.
# The hook stays for a genuinely unusable stretch (a benefit show with a guest band, say).
EXCLUDED_RANGES = []

# ----------------------------------------------------------------------------
# The NIGHT-SHAPE era. Used by mine_setcounts and mine_longsongs — the tables that
# describe what a modern night LOOKS like (how many songs per set, how many long jams).
#
# This must match the era set_minutes uses (2022+), and for a long time it did not:
# counts and long-song floors were mined 2009+ while minute budgets were mined 2022+.
# Modern shows are materially shorter — set 1 mean 8.85 songs (2022+) vs 10.08 (2009+),
# total 17.97 vs 20.08 — so the builder was asked to fit a 2009-sized song count into a
# 2022-sized minute budget, and could not. That mismatch, not pool starvation, caused most
# of the 44% "set finishes under its drawn count" rate; the two errors cancelled on
# average (count drawn ~1.5 high, fill runs short), which is exactly why it survived
# unnoticed — the mean was right by accident and only the tail nights (10+4) looked wrong.
#
# SONG-BEHAVIOUR miners (reentry, cool-down affinity, run position, segues, closers,
# jam rate, pairs) stay at 2009+ ON PURPOSE: those measure how songs behave, which is
# stable across the modern era, and the 3.3x larger sample matters more than recency.
# Only the night's SHAPE has drifted.
# ----------------------------------------------------------------------------
NIGHT_SHAPE_SINCE = "2022-01-01"


def in_excluded_range(d):
    return any(lo <= d <= hi for lo, hi in EXCLUDED_RANGES)


# ----------------------------------------------------------------------------
# TWO clocks, on purpose. They do different jobs and must not be merged.
#
# DISPLAY = EASTERN. Every clock time a visitor reads is Eastern. It is the band's home zone
# and where most of the audience is, and one zone everywhere beats a mix.
#
# THE SHOW DAY = the date it is 8 hours 30 minutes behind UTC. The show dated D is "tonight's
# show" until 08:30 UTC on D+1, and only then does it count as finished. 08:30 UTC is 1:30am
# Pacific in summer and 12:30am in winter, after any North American show has ended, and it is
# before the daily build at 09:00 UTC, so last night's show is always in this morning's build.
#
# This boundary used to be midnight MOUNTAIN, on the claim that a show anywhere in North America
# ends inside its own date there. A West Coast show does not: it runs to about 12:20am Mountain.
# So a rebuild in that last hour (an upload, a manual run) filed a half-played show as finished
# history: its setlist was graded for good with the encore missing, and the songs played after
# that moment were not ruled out of the next night's call. Midnight Eastern is worse still (the
# v16 bug: mid-show for every time zone but Eastern). The offset is fixed, not a named zone, so
# daylight saving cannot move it across the 09:00 UTC build.
#
# snapshot.js / live.js (showDay in grade.js) and the page (showDate) use the same rule.
# ----------------------------------------------------------------------------
SHOW_DAY_ENDS_UTC = timedelta(hours=8, minutes=30)
DISPLAY_TZ_NAME = "America/New_York"  # every clock time a human sees

try:
    from zoneinfo import ZoneInfo as _ZI
    _DTZ = _ZI(DISPLAY_TZ_NAME)
except Exception:                       # no tzdata — fall back to fixed EST
    _DTZ = timezone(timedelta(hours=-5))
    print(f"  ! {DISPLAY_TZ_NAME} unavailable; falling back to fixed UTC-5", file=sys.stderr)


def show_day(now=None):
    """The SHOW-DAY clock, as an ISO date. Use for 'which shows have finished', never for display."""
    now = now or datetime.now(timezone.utc)
    return (now.astimezone(timezone.utc) - SHOW_DAY_ENDS_UTC).date().isoformat()


def now_et():
    """The DISPLAY clock. Use for anything a visitor reads."""
    return datetime.now(timezone.utc).astimezone(_DTZ)


# ----------------------------------------------------------------------------
# The corpus cutoff: which shows count as HISTORY.
#
# phish.net posts a setlist live, song by song, while the show is still going. A build that
# takes in a show before it has finished puts a partial setlist inside the stats window and
# double-suppresses every song already played that night (the gap multiplier AND the run-repeat
# rule), and anything graded from it is graded short. So history is "shows dated before the
# current show day" (see above): finished shows only, and last night's show is in this morning's
# build, which is what the run-repeat rule needs on a multi-night run.
#
# One constant, used by BOTH the history filter and the upcoming filter — if they disagree,
# a show in progress falls out of both lists and vanishes from the site entirely.
#
# CORPUS_CUTOFF in the environment overrides it (an ISO date), which replaces the manual
# "set the stats cutoff to the prior day" workaround.
# ----------------------------------------------------------------------------
def _cutoff():
    override = os.environ.get("CORPUS_CUTOFF", "").strip()
    if override:
        return override
    return show_day()


CUTOFF = _cutoff()

PHISHNET_KEY = os.environ.get("PHISHNET_API_KEY", "").strip()
FIRST_YEAR = 1983
UA = {"User-Agent": "phish-setlist-predictor (github.com/dill0460)"}


def get_json(url, tries=3):
    for attempt in range(tries):
        try:
            with urlopen(Request(url, headers=UA), timeout=60) as r:
                return json.loads(r.read().decode("utf-8"))
        # TimeoutError: a server that accepts the connection but is slow to answer raises it from
        # r.read(), outside URLError — without it here, a slow phish.in was never retried.
        except (HTTPError, URLError, TimeoutError, ConnectionError) as e:
            if attempt == tries - 1:
                raise
            time.sleep(2 * (attempt + 1))
    return None


# ----------------------------------------------------------------------------
# 1. Fetch setlists
# ----------------------------------------------------------------------------
def fetch_setlists():
    if not PHISHNET_KEY:
        sys.exit("PHISHNET_API_KEY is not set. Get a key at https://phish.net/api/keys")
    rows = []
    this_year = int(show_day()[:4])
    for year in range(FIRST_YEAR, this_year + 1):
        url = f"https://api.phish.net/v5/setlists/showyear/{year}.json?apikey={PHISHNET_KEY}"
        try:
            payload = get_json(url)
        except Exception as e:
            # A year that will not download used to be skipped with a warning, and the site was
            # then built, published and used to lock the next official call from a history with
            # a hole in it (every gap count wrong, last night's show ungradeable). Stopping
            # leaves yesterday's site up, which is correct; tomorrow's build tries again.
            sys.exit(f"phish.net did not return {year} after 3 tries ({e}); refusing to build from a "
                     f"history with a year missing. Nothing was changed. Run the build again later.")
        data = (payload or {}).get("data") or []
        rows.extend(data)
        print(f"  {year}: {len(data)} rows")
    if not rows:
        sys.exit("No setlist rows fetched — check the API key and network access.")
    rows = phish_only(rows)
    rows = drop_non_concerts(rows)
    before = len({r.get("showdate") for r in rows})
    rows = [r for r in rows if (r.get("showdate") or "") < CUTOFF]
    after = len({r.get("showdate") for r in rows})
    if before != after:
        print(f"  corpus cutoff {CUTOFF}: dropped {before - after} show(s) dated on or after it")
    if not rows:
        sys.exit(f"Corpus cutoff {CUTOFF} removed every show; refusing to build an empty site.")
    return rows


def phish_only(rows):
    """The v5 setlists endpoints can return side-project setlists (Trey Anastasio Band,
    Mike Gordon, ...) alongside Phish — which silently doubles the show count and floods
    the model with songs Phish has never played. Keep artistid 1 only. Defensive: if no
    artist field exists on the rows, keep everything rather than nuking the dataset."""
    if not any(("artistid" in r) or ("artist_slug" in r) for r in rows[:200]):
        print("  ! no artist field on setlist rows — skipping artist filter", file=sys.stderr)
        return rows
    out = [r for r in rows
           if str(r.get("artistid", "")) == "1"
           or str(r.get("artist_slug", "")).lower() == "phish"
           or ("artistid" not in r and "artist_slug" not in r)]
    dropped = len(rows) - len(out)
    print(f"  artist filter: kept {len(out)} Phish rows, dropped {dropped} side-project rows")
    if not out:
        sys.exit("Artist filter removed everything — the API's artist fields changed shape; aborting rather than building an empty site.")
    return out


# Soundchecks, TV spots and radio sessions sit in phish.net's setlist data as "shows". They are
# not concerts, and the model was treating them as if they were: the 3-song Moon Palace soundcheck
# the night before every Mexico run made each run look like five nights (night 1 = a soundcheck),
# its songs got the 0.02x already-played-this-run penalty for all four real nights, and every gap
# count shifted by one. Since 2009 there are exactly 20 such entries — Bonnaroo, Bethel Woods,
# Watkins Glen and Dover soundchecks, the Mexico soundchecks, Fallon/Letterman/NPR Tiny Desk, the
# Rock Hall induction — and every one has no second set and at most 8 songs. Every real concert in
# that era has two sets. Two rules, both logged by name so nothing disappears silently:
#   1. phish.net's own flag: rows marked exclude = 1 (its "excluded from stats").
#   2. the measured backstop for anything the flag misses: since 2009, no set 2 and <= 8 songs.
NON_CONCERT_SINCE = "2009-01-01"
NON_CONCERT_MAX_SONGS = 8


def drop_non_concerts(rows):
    by_show = defaultdict(list)
    for r in rows:
        by_show[r.get("showid") or r.get("showdate")].append(r)
    flagged, backstop = {}, {}
    for sid, rs in by_show.items():
        d = rs[0].get("showdate") or ""
        if any(str(r.get("exclude", 0)) == "1" for r in rs):
            flagged[sid] = (d, rs[0].get("venue"), "excluded from stats by phish.net")
        sets = {str(r.get("set", "")).lower() for r in rs}
        n = len({r.get("songid") for r in rs})
        if d >= NON_CONCERT_SINCE and "2" not in sets and n <= NON_CONCERT_MAX_SONGS:
            backstop[sid] = (d, rs[0].get("venue"), f"no second set, {n} song(s)")
    # Same defensive posture as phish_only(): a rule that suddenly removes a large share of the
    # corpus means the data changed shape, and a gutted site is worse than a noisy one. Each rule
    # is capped on its own, so a surprise in phish.net's flag cannot switch off the backstop.
    cap = 0.05 * max(1, len(by_show))
    drop = {}
    for name, found in (("phish.net exclude flag", flagged), ("no-second-set backstop", backstop)):
        if len(found) > cap:
            print(f"  ! {name} would drop {len(found)} of {len(by_show)} shows — skipping that rule",
                  file=sys.stderr)
        else:
            for sid, v in found.items():
                drop.setdefault(sid, v)
    for sid, (d, venue, why) in sorted(drop.items(), key=lambda kv: kv[1][0]):
        print(f"  not a concert, left out: {d} {venue} ({why})")
    return [r for r in rows if (r.get("showid") or r.get("showdate")) not in drop]


def fetch_upcoming(recent_shows=None):
    """Scheduled shows, so the app can offer them directly. Primary route is the shows-by-year
    endpoint — the same family the setlist fetch uses and known to work — with the old
    query-param endpoints kept as fallbacks (they have been flaky across API versions and were
    returning nothing, which left the site claiming no shows were announced). Filtered to
    Phish (artistid 1): the phish.net schedule also carries side-project gigs (Mike Gordon,
    Bob Wagner & Friends, ...) that must not enter the picker."""
    # Same constant as the history filter, deliberately. A show in progress must be absent
    # from the stats window AND still present as the prediction target — using two different
    # notions of "today" here would drop it from both.
    today = CUTOFF
    this_year = int(today[:4])
    raw, failed = [], []
    for year in (this_year, this_year + 1):
        url = f"https://api.phish.net/v5/shows/showyear/{year}.json?apikey={PHISHNET_KEY}&order_by=showdate"
        try:
            payload = get_json(url, tries=2)
        except Exception as e:
            failed.append(f"{year} ({e})")
            continue
        raw.extend((payload or {}).get("data") or [])
    if failed:
        # Half a schedule is worse than yesterday's. With this year's request failing and next
        # year's working, the list began with a show from NEXT year, snapshot.js took it for the
        # next show, and an official call was locked for it with the shows in between unplayed.
        # Keep the last good schedule (minus the shows that have since happened); with none
        # saved, list nothing for a day rather than something wrong.
        prev = saved_table("upcoming") or []
        out = [{k: s.get(k) or "" for k in ("date", "venue", "city", "state", "tour")}
               for s in prev if (s.get("date") or "") >= today]
        print(f"  ! schedule request failed for {', '.join(failed)}: "
              f"{'keeping the last good schedule' if out else 'no saved schedule, listing no upcoming shows'}",
              file=sys.stderr)
        return finish_upcoming(out, recent_shows)
    if not any((r.get("showdate") or "") >= today for r in raw):
        for url in [
            f"https://api.phish.net/v5/shows/showdate_gt/{today}.json?apikey={PHISHNET_KEY}&order_by=showdate",
            f"https://api.phish.net/v5/shows.json?apikey={PHISHNET_KEY}&showdate_gt={today}&order_by=showdate",
        ]:
            try:
                payload = get_json(url, tries=2)
            except Exception:
                continue
            raw.extend((payload or {}).get("data") or [])
    # >= today, not > : on show day the show people most want predicted is TONIGHT'S, and a
    # strict comparison made it vanish from the picker at midnight.
    rows = [r for r in raw
            if (r.get("showdate") or "") >= today
            and str(r.get("artistid", 1)) == "1"
            and not str(r.get("exclude", 0)) == "1"]
    if not rows:
        print("  no upcoming shows found (fine — the picker just stays hidden)")
        return []
    seen, out = set(), []
    for r in sorted(rows, key=lambda x: x["showdate"]):
        d = r["showdate"]
        if d in seen:
            continue
        seen.add(d)
        out.append({"date": d, "venue": r.get("venue") or "", "city": r.get("city") or "",
                    "state": r.get("state") or r.get("country") or "",
                    # the shows endpoint calls it tour_name; the setlists endpoint, tourname
                    "tour": r.get("tour_name") or r.get("tourname") or ""})
    return finish_upcoming(out, recent_shows)


def finish_upcoming(out, recent_shows=None):
    """Run positions for a list of scheduled shows (dicts with date, venue, city, state, tour)."""
    if not out:
        return []
    # Prepend the tail of real history so a run already underway (night 1 already happened)
    # is recognized as continuing rather than mistaken for a fresh opening night.
    context = [{"date": s["date"], "venue": s["venue"]} for s in (recent_shows or [])[-6:]]
    combined = context + out
    assign_run_positions(combined)
    out = combined[len(context):]
    print(f"  {len(out)} upcoming shows through {out[-1]['date']}")
    return out[:40]


def fetch_durations():
    """Median song length (minutes) from phish.in, modern era only. Optional.

    Also returns each show's REAL set lengths, {date: [set1, set2, encore]} in minutes, from the same
    tracks (no extra requests). Only shows whose every track has audio and a length, and that have
    both a Set 1 and a Set 2, are kept: a show with missing audio would read as a short night.

    The third value says whether every page came back; when phish.in fails partway, main() fills
    the songs it missed from the last good build."""
    agg = defaultdict(list)
    per_show = defaultdict(lambda: [0.0, 0.0, 0.0])
    broken = set()
    page = 1
    complete = True
    while page <= 60:
        url = f"https://phish.in/api/v2/tracks?per_page=500&page={page}&sort=date:desc"
        try:
            payload = get_json(url, tries=3)
        except Exception as e:
            print(f"  ! durations page {page}: {e}", file=sys.stderr)
            complete = False
            break
        tracks = (payload or {}).get("tracks") or []
        if not tracks:
            break
        stop = False
        for t in tracks:
            d = t.get("show_date")
            if d and d >= "2009-01-01":
                if not t.get("duration") or t.get("audio_status") not in (None, "complete"):
                    broken.add(d)
                else:
                    sn = str(t.get("set_name") or "")
                    k = 0 if sn == "Set 1" else (2 if sn.startswith("Encore") else (1 if sn.startswith("Set") else None))
                    if k is None:
                        broken.add(d)           # soundcheck or an unlabeled track: not a clean night
                    else:
                        per_show[d][k] += t["duration"] / 60000.0
            if not t.get("duration") or not d:
                continue
            if d < "2009-01-01":
                stop = True
                break
            for s in t.get("songs") or []:
                agg[s["title"]].append(t["duration"])
        page += 1
        if stop:
            break
    out = {}
    for title, ds in agg.items():
        if len(ds) < 3:
            continue
        ds.sort()
        mins = [d / 60000.0 for d in ds]

        def q(p):
            """Linear-interpolated quantile."""
            if len(mins) == 1:
                return mins[0]
            i = p * (len(mins) - 1)
            lo = int(i)
            hi = min(lo + 1, len(mins) - 1)
            return mins[lo] + (i - lo) * (mins[hi] - mins[lo])

        med = q(0.5)
        # Five-point summary drives per-night length sampling in the set builder.
        # Songs with too few observations get a flat (degenerate) distribution so
        # they behave exactly like the old fixed-median code path.
        if len(mins) >= 8:
            quants = [round(q(p), 1) for p in (0.10, 0.25, 0.50, 0.75, 0.90)]
        else:
            quants = [round(med, 1)] * 5
        out[title] = {
            "med": round(med, 1),
            "q": quants,
            "n": len(mins),
        }
    print(f"  durations for {len(out)} songs")
    show_min = {d: [round(v, 1) for v in m] for d, m in per_show.items()
                if d not in broken and m[0] > 0 and m[1] > 0}
    print(f"  real set lengths for {len(show_min)} shows")
    return out, show_min, complete


def saved_durations():
    """Song lengths from the last good build (data/songs.json keeps each song's median and spread),
    so a phish.in outage cannot strip every length from the page. Empty on a first-ever build."""
    try:
        with open(os.path.join(CACHE, "songs.json"), encoding="utf-8") as f:
            prev = json.load(f)
    except Exception:
        return {}
    return {s["name"]: {"med": s["dur"], "q": s.get("durq") or [s["dur"]] * 5, "n": 0}
            for s in prev if s.get("dur") is not None}


def saved_table(name):
    """A derived table as the last good build wrote it (None if there is none)."""
    try:
        with open(os.path.join(CACHE, f"{name}.json"), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def realtime_factors(show_min, shows_list, songs, plays, last_n=100):
    """Real track time over the builder's planning minutes, per set, on the last `last_n` shows that
    have clean audio. The builder plans a set as the sum of its songs' MEDIAN lengths; real sets run
    longer because jams stretch past the median (2022+: set 1 x1.09, set 2 x1.16, encore x0.97).
    The page multiplies its displayed minutes by these. Counted exactly the way set_minutes() and the
    template count a set: a song in set 1 at all is set 1; otherwise encore if it closed the night."""
    dur = {s["id"]: s.get("dur") for s in songs}
    model = defaultdict(lambda: [0.0, 0.0, 0.0])
    for p in plays:
        d = dur.get(p["sid"])
        d = d if d is not None else 7.2           # the template's DEFAULT_DUR
        k = 0 if any(c <= 2 for c in p["sl"]) else (2 if 6 in p["sl"] else 1)
        model[p["date"]][k] += d
    dates = [s["date"] for s in shows_list if s["date"] in show_min and model[s["date"]][0] > 0
             and model[s["date"]][1] > 0][-last_n:]
    if len(dates) < 20:
        return None
    out = {"n": len(dates), "since": dates[0]}
    for k, name in ((0, "s1"), (1, "s2"), (2, "e")):
        real = sum(show_min[d][k] for d in dates)
        plan = sum(model[d][k] for d in dates if show_min[d][k] > 0 or k < 2)
        out[name] = round(real / plan, 3) if plan > 0 else 1.0
    print(f"  real-time factors (last {out['n']} shows with audio): set 1 x{out['s1']}, set 2 x{out['s2']}, encore x{out['e']}")
    return out


# ----------------------------------------------------------------------------
# 2. Shape the data
# ----------------------------------------------------------------------------
# Slot codes: 0 S1 open, 1 S1 song, 2 S1 close, 3 S2 open, 4 S2 song, 5 S2 close, 6 encore
def classify_show(entries):
    by_set = defaultdict(list)
    for e in entries:
        by_set[e["set"]].append(e)
    song_slots = defaultdict(set)
    n1 = n2 = ne = 0
    for setname, es in by_set.items():
        es.sort(key=lambda x: x["position"])
        distinct = {x["songid"] for x in es}
        if setname == "1":
            base, n1 = 0, len(distinct)
        elif setname in ("2", "3", "4"):
            base = 3
            n2 += len(distinct) if setname == "2" else 0
        else:
            base, ne = 6, ne + len(distinct)
        if base == 6:
            for x in es:
                song_slots[x["songid"]].add(6)
            continue
        for x in es:
            song_slots[x["songid"]].add(base + 1)
        first, last = es[0]["songid"], es[-1]["songid"]
        song_slots[first].discard(base + 1)
        song_slots[first].add(base)
        if len(es) > 1:
            song_slots[last].discard(base + 1)
            song_slots[last].add(base + 2)
    return song_slots, n1, n2, ne


def shape(raw, durations):
    shows, by_show = {}, defaultdict(list)
    for r in raw:
        sid = r["showid"]
        by_show[sid].append(r)
        if sid not in shows:
            shows[sid] = {
                "id": sid, "date": r["showdate"], "tour": r["tourname"], "tourid": r["tourid"],
                "venue": r["venue"], "city": r["city"], "state": r["state"] or r["country"],
            }
    shows_list = sorted(shows.values(), key=lambda x: x["date"])

    songs, plays = {}, []
    for s in shows_list:
        slots, n1, n2, ne = classify_show(by_show[s["id"]])
        s["n1"], s["n2"], s["ne"] = n1, n2, ne
        for songid, sl in slots.items():
            plays.append({"sid": songid, "date": s["date"], "sl": sorted(sl)})
    for r in raw:
        sid = r["songid"]
        if sid not in songs:
            songs[sid] = {"id": sid, "name": r["song"], "debut": r["showdate"], "last": r["showdate"], "shows": 0}
        songs[sid]["debut"] = min(songs[sid]["debut"], r["showdate"])
        songs[sid]["last"] = max(songs[sid]["last"], r["showdate"])
    # drop stage business before anything downstream sees it
    songs = {k: v for k, v in songs.items() if v["name"] not in NON_SONGS}
    plays = [p for p in plays if p["sid"] in songs]
    seen = defaultdict(set)
    for p in plays:
        seen[p["sid"]].add(p["date"])
    originals = {}
    for r in raw:
        if r.get("is_original") is not None:
            originals[r["songid"]] = r["is_original"]
    for sid, s in songs.items():
        if originals.get(sid) == 0:
            s["cover"] = 1          # phish.net's "not a Phish original" flag
    originals = {}
    for r in raw:
        if r.get("is_original") is not None:
            originals[r["songid"]] = r["is_original"]
    dnorm = {k.lower(): v for k, v in durations.items()}
    for sid, s in songs.items():
        if originals.get(sid) == 0:
            s["cover"] = 1          # phish.net's "not a Phish original" flag
        s["shows"] = len(seen[sid])
        d = dnorm.get(s["name"].lower())
        if d is not None:
            # `dur` stays a scalar median: the odds table displays it and cool-down
            # affinity keys off it. `durq` carries the distribution for the set builder.
            s["dur"] = d["med"]
            if d["q"][0] != d["q"][4]:
                s["durq"] = d["q"]
    for s in shows_list:
        s.pop("tourid", None)
    return shows_list, list(songs.values()), plays


# ----------------------------------------------------------------------------
# 3. Derived tables
# ----------------------------------------------------------------------------
def mine_pairs(raw):
    """Song pairings that hold up across history, with their placement pattern."""
    show_songs = defaultdict(dict)
    names = {}
    for r in raw:
        names[r["songid"]] = r["song"]
        d, sid = r["showdate"], r["songid"]
        if sid not in show_songs[d] or r["position"] < show_songs[d][sid][1]:
            show_songs[d][sid] = (r["set"], r["position"])
    n_with = defaultdict(int)
    ordered = defaultdict(lambda: [0, 0, 0])
    co = defaultdict(int)
    for d, here in show_songs.items():
        for sid in here:
            n_with[sid] += 1
        items = sorted(here.items(), key=lambda kv: kv[1][1])
        for i in range(len(items)):
            for j in range(i + 1, len(items)):
                a, (sa, pa) = items[i]
                b, (sb, pb) = items[j]
                ordered[(a, b)][0] += 1
                if sa == sb:
                    ordered[(a, b)][1] += 1
                    if pb - pa == 1:
                        ordered[(a, b)][2] += 1
                co[frozenset((a, b))] += 1
    rules = []
    for key, nAB in co.items():
        if nAB < 20:
            continue
        a, b = tuple(key)
        if ordered.get((b, a), [0])[0] > ordered.get((a, b), [0])[0]:
            a, b = b, a
        o = ordered[(a, b)]
        if o[0] / nAB < 0.8:
            continue
        pBA, pAB = nAB / n_with[a], nAB / n_with[b]
        if max(pBA, pAB) < 0.65:
            continue
        same, adj = o[1] / o[0], o[2] / o[0]
        rules.append({
            "a": a, "b": b, "an": names[a], "bn": names[b],
            "pBA": round(pBA, 2), "pAB": round(pAB, 2), "n": nAB,
            "place": "adj" if adj >= 0.7 else ("sameset" if same >= 0.7 else "free"),
        })
    rules.sort(key=lambda r: -r["n"])
    print(f"  {len(rules)} pair rules")
    return rules


def mine_longsongs(raw, durations, thresh=10.0, since=None):
    """How many 10+ minute songs each set actually contains.

    Mined over the NIGHT_SHAPE_SINCE era so it describes the same band of shows the
    minute budgets do. (The original 2009+ measurement: 9.4% of first sets and 2.7% of
    second sets have no 10+ min song; modal set 1 has two, modal set 2 has three.) The generator had no notion of this at all, which is
    why a low drawn song count produced a set of medium-length filler instead of the
    handful of long jams a short real set is actually made of.

    Sampling length can't fix that on its own: across the real distributions the
    achievable swing in average length is only about 0.81x to 1.34x, so a 7-song set
    needing 10.4 min/song cannot be reached by stretching an average pool. The songs
    themselves have to be the long ones, which is what this floor forces.
    """
    since = since or NIGHT_SHAPE_SINCE
    dnorm = {k.lower(): v["med"] for k, v in durations.items()}
    shows = defaultdict(lambda: defaultdict(list))
    for r in raw:
        if r["showdate"] < since:
            continue
        st = r["set"]
        key = "e" if st in ("e", "E") else ("s%s" % st if st in ("1", "2") else None)
        if key:
            shows[r["showdate"]][key].append(r["song"])

    out = {}
    for key in ("s1", "s2"):
        c = Counter()
        for d, sets in shows.items():
            ss = sets.get(key)
            if not ss:
                continue
            c[sum(1 for nm in ss if (dnorm.get(nm.lower()) or 0) >= thresh)] += 1
        tot = sum(c.values()) or 1
        cdf, acc = [], 0.0
        for n in sorted(c):
            acc += c[n] / tot
            cdf.append([n, round(acc, 5)])
        out[key] = {"cdf": cdf, "zero": round(c[0] / tot, 4), "n": tot}
        print(f"  {key}: {100 * c[0] / tot:.1f}% of sets have no {thresh:.0f}+ min song")
    out["thresh"] = thresh
    return out


def embed_json(obj):
    """JSON for writing into the page. "<" goes in as \\u003c, which means the same thing to
    JSON.parse and to JavaScript but can never start "</script>", "<!--" or an HTML tag, whatever
    a song or venue name coming from phish.net contains. Used for EVERY value put in the page:
    only three of them used to be escaped (and only "</"), while venue names in the schedule and
    the prediction log, and song names in the pair tables, went into the script as they came."""
    return json.dumps(obj, separators=(",", ":")).replace("<", "\\u003c")


def build_stamp(template_text):
    """Timestamp + a short hash of the template source. NOT shown to visitors any more —
    it renders into an HTML comment (see the template footer).

    It still has to exist: the template filename never changes, so a CDN-cached index.html is
    otherwise indistinguishable from a fresh one, and the hash catches template-only edits that
    would not move a timestamp on their own if the data fetch were skipped. This has been the
    only reliable deploy check the project has.
    """
    import hashlib
    h = hashlib.sha256(template_text.encode("utf-8")).hexdigest()[:8]
    n = now_et()
    return n.strftime("%Y-%m-%d %H:%M ") + n.strftime("%Z") + " · " + h


def updated_line():
    """The human-facing 'last updated', Eastern, no hash and no jargon."""
    n = now_et()
    return "Updated " + n.strftime("%b %-d, %-I:%M %p ").replace(" 0", " ") + n.strftime("%Z")


def mine_setcounts(raw, since=None):
    """Empirical distribution of distinct songs per set (NIGHT_SHAPE_SINCE era).

    The generator previously targeted the MEDIAN of the last 50 shows — a fixed
    10/8/2 with no variance — and then ignored it anyway, filling each set to a
    minute budget instead. With a short-song pool (a 1996-themed night) that
    produced 15-song first sets, which sit at the 98th percentile of reality.
    Sampling from this table instead gives the real spread, including the short
    jam-heavy second sets the old code could never generate.
    """
    since = since or NIGHT_SHAPE_SINCE
    shows = defaultdict(lambda: defaultdict(set))
    for r in raw:
        if r["showdate"] < since:
            continue
        st = r["set"]
        key = "e" if st in ("e", "E") else ("s%s" % st if st in ("1", "2") else None)
        if key:
            shows[r["showdate"]][key].add(r["songid"])

    out = {}
    for key in ("s1", "s2", "e"):
        c = Counter()
        for d, sets in shows.items():
            n = len(sets.get(key, ()))
            if n:
                c[n] += 1
        tot = sum(c.values()) or 1
        # cumulative CDF as [count, cumulative_probability] pairs
        cdf, acc = [], 0.0
        for n in sorted(c):
            acc += c[n] / tot
            cdf.append([n, round(acc, 5)])
        med = sorted(c.elements())[tot // 2] if tot else 0
        out[key] = {"cdf": cdf, "med": med, "n": tot}
        print(f"  {key}: median {med}, {len(cdf)} distinct counts, n={tot}")
    return out


def mine_segues(raw, modern="2009-01-01"):
    """How songs are joined: ", " (full stop) vs "> " (segue) vs "-> " (seamless segue).

    phish.net carries this per performance in `trans_mark`, so none of it is guessed.

    MEASURED 2009+, excluding the last song of each set (it has no successor, and counting its
    blank mark drags every rate down and understates the difference between sets):

        set 1   30.9% segue  (28.6% ">", 2.3% "->")
        set 2   74.9% segue  (62.4% ">", 12.5% "->")
        encore  53.7% segue

    The set is by far the dominant term — set 2 segues at 2.4x the rate of set 1, and carries
    5.4x the share of seamless "->" arrows. Position matters too but much less: set 2 opens at
    84% and decays to 66% by its close, while set 1 is roughly flat with a bump at the end.

    Median longest unbroken chain: set 1 = 2 songs with 7 breaks; set 2 = 5 songs (p90 = 8)
    with just 2 breaks. That is the "second set is one long segue with a couple of breaks"
    shape, and it falls out of the per-set rate on its own — no chain logic needed.

    The breather effect is real but MILD and is measured here rather than assumed: a transition
    INTO a ballad segues 66.9% of the time against 75.5% into anything else. An 8.6-point dip,
    not a rule, so it is carried as a per-song multiplier and never as a hard break.

    Specific pairs override everything: Mike's Song > I Am Hydrogen and I Am Hydrogen >
    Weekapaug Groove are 100% over 45+ and 47+ observations. Those must not be left to a rate.
    """
    def key(setname):
        s = str(setname)
        return "e" if s.lower().startswith("e") else ("s" + s if s in ("1", "2") else None)

    shows = defaultdict(lambda: defaultdict(list))
    for r in raw:
        if r["showdate"] < modern:
            continue
        k = key(r["set"])
        if k:
            shows[r["showdate"]][k].append(r)

    SEG = (">", "->")
    is_seg = lambda m: (m or "").strip() in SEG
    is_arrow = lambda m: (m or "").strip() == "->"

    # If the field is missing entirely (an API shape change), ship no segues rather than
    # ship wrong ones — same defensive posture as phish_only().
    if not any((r.get("trans_mark") or "").strip() for r in raw[:2000]):
        print("  ! no trans_mark field on setlist rows — segues disabled", file=sys.stderr)
        return {"has": 0}

    base = defaultdict(lambda: [0, 0, 0])          # setkey -> [segues, arrows, n]
    quint = defaultdict(lambda: defaultdict(lambda: [0, 0]))
    pair = defaultdict(lambda: [0, 0, 0])
    out_c, in_c = defaultdict(lambda: [0, 0]), defaultdict(lambda: [0, 0])
    names = {}

    for d, sets in shows.items():
        for k, rs in sets.items():
            rs.sort(key=lambda x: int(x["position"]))
            n = len(rs) - 1
            if n < 1:
                continue
            for i, (a, b) in enumerate(zip(rs, rs[1:])):
                names[a["songid"]] = a["song"]
                names[b["songid"]] = b["song"]
                s = 1 if is_seg(a["trans_mark"]) else 0
                base[k][0] += s
                base[k][1] += 1 if is_arrow(a["trans_mark"]) else 0
                base[k][2] += 1
                q = min(4, int(5 * i / n))
                quint[k][q][0] += s
                quint[k][q][1] += 1
                p = pair[(a["songid"], b["songid"])]
                p[0] += s
                p[1] += 1 if is_arrow(a["trans_mark"]) else 0
                p[2] += 1
                out_c[a["songid"]][0] += s
                out_c[a["songid"]][1] += 1
                in_c[b["songid"]][0] += s
                in_c[b["songid"]][1] += 1

    if not base:
        return {"has": 0}

    overall = sum(v[0] for v in base.values()) / max(1, sum(v[2] for v in base.values()))
    out = {
        "has": 1,
        "base": {k: {"p": round(v[0] / v[2], 4),
                     "arrow": round(v[1] / max(1, v[0]), 4),   # share of segues that are "->"
                     "n": v[2]}
                 for k, v in base.items()},
        "quint": {k: [round(q[b][0] / q[b][1], 4) if q[b][1] else None for b in range(5)]
                  for k, q in quint.items()},
    }

    # Pairs: only where the habit is both frequent enough and decisive enough to beat the set
    # rate. n>=6 with a rate at least 25 points away from the set's own base.
    pairs = {}
    for (a, b), v in pair.items():
        if v[2] < 6:
            continue
        p = v[0] / v[2]
        if abs(p - overall) < 0.25:
            continue
        pairs[f"{a}|{b}"] = [round(p, 3), round(v[1] / max(1, v[0]), 3), v[2]]
    out["pairs"] = pairs

    # Per-song tendencies, as a RESIDUAL against what the set already predicts.
    #
    # The obvious version — each song's raw rate divided by the global rate — is wrong, and
    # measurably so: it double-counts the set. A song that lives in set 2 gets a high raw rate
    # *because set 2 segues*, so multiplying the set-2 base by it again pushed generated set 2
    # to 83.7% against a real 74.9%, and dragged set 1 down to 24.5% against a real 30.9%.
    #
    # So the baseline for each transition is the rate its own set-and-quintile already implies,
    # and the multiplier is how far the song departs from THAT. Empirical-Bayes shrunk, so a
    # song with nine observations cannot swing a transition on its own.
    exp_out, exp_in = defaultdict(float), defaultdict(float)
    for d, sets in shows.items():
        for k, rs in sets.items():
            rs.sort(key=lambda x: int(x["position"]))
            n = len(rs) - 1
            if n < 1:
                continue
            q = quint[k]
            for i, (a, b) in enumerate(zip(rs, rs[1:])):
                qi = min(4, int(5 * i / n))
                e = (q[qi][0] / q[qi][1]) if q[qi][1] else base[k][0] / base[k][2]
                exp_out[a["songid"]] += e
                exp_in[b["songid"]] += e

    alpha = 12
    def resid(counts, expected):
        got, n = counts
        e = expected
        if n < 8 or e <= 0:
            return None
        # shrink toward 1.0 (i.e. toward "behaves exactly like its slot suggests")
        return round(max(0.15, min(2.6, (got + alpha) / (e + alpha))), 3)

    out["outMult"] = {str(s): m for s, c in out_c.items()
                      if (m := resid(c, exp_out[s])) is not None}
    out["inMult"] = {str(s): m for s, c in in_c.items()
                     if (m := resid(c, exp_in[s])) is not None}

    for k in ("s1", "s2", "e"):
        if k in out["base"]:
            b = out["base"][k]
            print(f"  {k}: {100 * b['p']:.1f}% segue ({100 * b['arrow']:.0f}% of those seamless), n={b['n']:,}")
    print(f"  {len(pairs)} decisive song-pair transitions, "
          f"{len(out['outMult'])} out / {len(out['inMult'])} in tendencies")
    return out


def mine_reentry(raw):
    """Songs that appear more than once in a single night, and where the repeat lands.

    Measured 2009+: ~22% of shows contain a reentrant song, but the behaviour is
    confined to a short list (Tweezer, Hold Your Head Up, Alumni Blues, TMWSIY,
    Down with Disease ...) and the placement is overwhelmingly a same-set sandwich
    2-4 slots after the first pass, not a free-floating second appearance.
    """
    shows = defaultdict(list)
    for r in raw:
        if r["showdate"] < "2009-01-01":
            continue
        shows[r["showdate"]].append(r)

    n_shows = len(shows)
    appears = Counter()      # shows the song appeared in at all
    reenters = Counter()     # shows the song reentered in
    place = defaultdict(Counter)
    sid_of = {}

    for d, rs in shows.items():
        rs = sorted(rs, key=lambda r: int(r["position"]))
        idx = defaultdict(list)
        for i, r in enumerate(rs):
            idx[r["song"]].append((i, r["set"]))
            sid_of[r["song"]] = r["songid"]
        for nm, occ in idx.items():
            appears[nm] += 1
            if len(occ) < 2:
                continue
            reenters[nm] += 1
            for a, b in zip(occ, occ[1:]):
                gap = b[0] - a[0]
                same = a[1] == b[1]
                if gap == 1:
                    k = "adj"
                elif same and gap <= 4:
                    k = "sandwich"
                elif same:
                    k = "far"
                else:
                    k = "crossset"
                place[nm][k] += 1

    out = []
    for nm, n in reenters.items():
        if n < 2:                      # need a repeated habit, not a one-off
            continue
        tot = sum(place[nm].values())
        out.append({
            "sid": sid_of.get(nm),
            "name": nm,
            # P(reenters | played) — the rate the set builder rolls against
            "rate": round(n / max(1, appears[nm]), 3),
            "n": n,
            "place": {k: round(v / tot, 3) for k, v in place[nm].items()},
        })
    out.sort(key=lambda r: -r["n"])
    print(f"  {len(out)} reentrant songs ({sum(r['n'] for r in out)} events / {n_shows} shows)")
    return out


def mine_cool_affinity(raw, durations):
    """How much more often a song follows a 10+ min jam in a set-2 mid slot."""
    # durations values are now {"med","q","n"} dicts; this pass only needs the median
    dnorm = {k.lower(): v["med"] for k, v in durations.items()}
    dur = lambda n: dnorm.get(n.lower())
    seqs = defaultdict(list)
    for r in raw:
        if r["showdate"] < "2009-01-01" or r["set"] != "2":
            continue
        seqs[r["showdate"]].append((r["position"], r["song"], r["songid"]))
    after, total, sid_of = defaultdict(int), defaultdict(int), {}
    n_after = n_mid = 0
    for d, items in seqs.items():
        items.sort()
        for i in range(1, len(items) - 1):
            _, nm, sid = items[i]
            sid_of[nm] = sid
            total[nm] += 1
            n_mid += 1
            pd = dur(items[i - 1][1])
            if pd is not None and pd >= 10:
                after[nm] += 1
                n_after += 1
    if not n_mid or not n_after:
        return {}                   # no song lengths at all: nothing to measure against
    base = n_after / n_mid
    alpha = 6
    out = {}
    for nm, t in total.items():
        if t < 6:
            continue
        out[str(sid_of[nm])] = round(((after[nm] + alpha * base) / (t + alpha)) / base, 3)
    print(f"  cool-down affinity for {len(out)} songs (base rate {base:.1%})")
    return out


def mine_date_locked(raw):
    """Songs essentially only ever played on one calendar date (e.g. Auld Lang Syne)."""
    by_song, names = defaultdict(set), {}
    for r in raw:
        names[r["songid"]] = r["song"]
        by_song[r["songid"]].add(r["showdate"])
    out = {}
    for sid, ds in by_song.items():
        if len(ds) < 3:
            continue
        md = defaultdict(int)
        for d in ds:
            md[d[5:]] += 1
        top, n = max(md.items(), key=lambda x: x[1])
        if n / len(ds) >= 0.7:
            out[str(sid)] = top
            print(f"  date-locked: {names[sid]} -> {top} ({n}/{len(ds)})")
    return out


def set_minutes(shows_list, songs, plays, since="2022-01-01"):
    dur = {s["id"]: s.get("dur") for s in songs}
    by_date = defaultdict(list)
    for p in plays:
        by_date[p["date"]].append(p)
    s1, s2, e, total = [], [], [], []
    for s in shows_list:
        if s["date"] < since:
            continue
        tot = defaultdict(float)
        miss = defaultdict(int)
        for p in by_date[s["date"]]:
            d = dur.get(p["sid"])
            grp = "s1" if 0 in p["sl"] or 1 in p["sl"] or 2 in p["sl"] else ("e" if 6 in p["sl"] else "s2")
            if d is None:
                miss[grp] += 1
            else:
                tot[grp] += d
        if miss["s1"] <= 2 and tot["s1"]:
            s1.append(tot["s1"])
        if miss["s2"] <= 2 and tot["s2"]:
            s2.append(tot["s2"])
        if miss["e"] <= 1 and tot["e"]:
            e.append(tot["e"])
        if miss["s1"] <= 2 and miss["s2"] <= 2 and tot["s1"] and tot["s2"]:
            total.append(tot["s1"] + tot["s2"] + (tot["e"] if miss["e"] <= 1 else 0))
    med = lambda a: round(statistics.median(a)) if a else 0
    sd = lambda a: round(statistics.pstdev(a), 1) if len(a) > 1 else 0
    pct = lambda a, p, lo, hi: (round(sorted(a)[max(0, min(len(a) - 1, int(len(a) * p)))])
                                if a else round((lo + hi) / 2))
    out = {
        "s1": med(s1) or 73, "s2": med(s2) or 67, "e": med(e) or 15,
        "s1Sd": sd(s1) or 12, "s2Sd": sd(s2) or 12, "eSd": sd(e) or 5,
        "bounds": {
            "s1": [pct(s1, 0.05, 50, 70), pct(s1, 0.95, 90, 100)],
            "s2": [pct(s2, 0.05, 45, 65), pct(s2, 0.95, 85, 95)],
            "e": [pct(e, 0.05, 5, 10), pct(e, 0.95, 20, 30)],
            "total": [pct(total, 0.05, 120, 140), pct(total, 0.95, 175, 200)],
        },
    }
    print(f"  set minutes: {out}")
    return out


def fit_static_calibration(shows_list, songs, plays, gap_mult):
    """Seed calibration curve; the app refits this dynamically in the browser."""
    dates = [s["date"] for s in shows_list]
    didx = {d: i for i, d in enumerate(dates)}
    by = defaultdict(list)
    for p in plays:
        by[p["sid"]].append(didx[p["date"]])
    for k in by:
        by[k].sort()
    debut = {s["id"]: didx[s["debut"]] for s in songs}
    # Calibration exclusions are a DATE RANGE, not tour names. Only one stretch qualifies:
    # the 2026 90s-themed MSG run plus the shows immediately before it, which leaned on newer
    # material to keep the older songs fresh for the theme. Everything else — Sphere runs,
    # Mexico runs, NYE runs — is a normal run with a normal setlist and belongs in the fit.
    # (The old list excluded all three 2026 tour names, which threw out every 2026 show but
    # one and left the calibration anchored on data six months stale.)
    test = [i for i, s in enumerate(shows_list)
            if i > 200 and not in_excluded_range(s["date"])][-143:]
    if len(test) < 40:
        return [[0, 0], [0.2, 0.25], [0.6, 0.75]]
    hl = 100.0
    edges = [0, .01, .02, .03, .05, .075, .10, .125, .15, .20, 1.01]
    bins = [[0, 0.0, 0] for _ in edges[:-1]]
    for T in test:
        A = T - 1
        d = dates[T]
        ws = bisect.bisect_left(dates, f"{int(d[:4]) - 5}{d[4:]}")
        W = [0.5 ** ((A - i) / hl) for i in range(A + 1)]
        PW = [0.0] * (A + 2)
        for i in range(A + 1):
            PW[i + 1] = PW[i] + W[i]
        played = set()
        for sid, idxs in by.items():
            j = bisect.bisect_left(idxs, T)
            if j < len(idxs) and idxs[j] == T:
                played.add(sid)
        for sid, idxs in by.items():
            eff = max(ws, debut[sid])
            if eff > A:
                continue
            lo, hi = bisect.bisect_left(idxs, eff), bisect.bisect_right(idxs, A)
            num = sum(W[i] for i in idxs[lo:hi])
            den = PW[A + 1] - PW[eff]
            f = num / den if den > 0 else 0
            j = bisect.bisect_left(idxs, T)
            p = min(1.0, f * gap_mult[min(max(A - idxs[j - 1] + 1, 1), 20)]) if j > 0 else f
            if p <= 0:
                continue
            for b in range(len(edges) - 1):
                if edges[b] <= p < edges[b + 1]:
                    bins[b][0] += 1
                    bins[b][1] += p
                    bins[b][2] += 1 if sid in played else 0
                    break
    blocks = [[b[1] / b[0], b[2] / b[0], b[0]] for b in bins if b[0] >= 30]
    i = 0
    while i < len(blocks) - 1:  # pool adjacent violators
        if blocks[i][1] > blocks[i + 1][1]:
            x1, y1, w1 = blocks[i]
            x2, y2, w2 = blocks[i + 1]
            blocks[i:i + 2] = [[(x1 * w1 + x2 * w2) / (w1 + w2), (y1 * w1 + y2 * w2) / (w1 + w2), w1 + w2]]
            i = max(0, i - 1)
        else:
            i += 1
    pts = [[0.0, 0.0]] + [[round(b[0], 4), round(b[1], 4)] for b in blocks]
    if len(pts) >= 3:
        (xa, ya), (xb, yb) = pts[-2], pts[-1]
        slope = (yb - ya) / max(1e-9, xb - xa)
        pts.append([0.6, round(min(0.9, yb + slope * (0.6 - xb)), 3)])
    print(f"  calibration seed fit on {len(test)} shows")
    return pts


def mine_run_position(raw, modern="2009-01-01"):
    """Opening- and closing-night effects across multi-night runs at one venue.

    Normalised on a share-of-slots basis, because closing nights genuinely run
    longer (21.4 songs vs 18.0 on openers) and would otherwise inflate everything.
    """
    venues, songs_at, names = {}, defaultdict(set), {}
    for r in raw:
        if r["showdate"] < modern:
            continue
        names[r["songid"]] = r["song"]
        venues[r["showdate"]] = r["venue"]
        songs_at[r["showdate"]].add(r["songid"])
    dates = sorted(venues)
    if not dates:
        return {"open": {}, "close": {}}
    to_d = lambda s: date(*map(int, s.split("-")))
    runs, cur = [], [dates[0]]
    for prev, d in zip(dates, dates[1:]):
        if venues[d] == venues[prev] and (to_d(d) - to_d(prev)).days <= 3:
            cur.append(d)
        else:
            runs.append(cur)
            cur = [d]
    runs.append(cur)
    multi = [r for r in runs if len(r) >= 3]
    first, last, mid = Counter(), Counter(), Counter()
    tf = tl = tm = 0
    for r in multi:
        for s in songs_at[r[0]]:
            first[s] += 1
        tf += len(songs_at[r[0]])
        for s in songs_at[r[-1]]:
            last[s] += 1
        tl += len(songs_at[r[-1]])
        for d in r[1:-1]:
            for s in songs_at[d]:
                mid[s] += 1
            tm += len(songs_at[d])
    skip = NON_SONGS | {"Auld Lang Syne"}   # date-locked handled separately
    out = {"open": {}, "close": {}}
    for key, cnt, tot, others in [("close", last, tl, [(first, tf), (mid, tm)]),
                                  ("open", first, tf, [(last, tl), (mid, tm)])]:
        for s in cnt:
            if names.get(s) in skip:
                continue
            oc = sum(c[s] for c, _ in others)
            ot = sum(x for _, x in others)
            if cnt[s] < 8 or oc + cnt[s] < 12 or ot <= 0:
                continue
            base = oc / ot
            if base <= 0:
                continue
            exp = base * tot
            z = (cnt[s] - exp) / math.sqrt(max(exp, 1e-9))
            if z < 3.0:                       # strict: ~500 songs tested per position
                continue
            out[key][str(s)] = round(min(2.2, cnt[s] / exp), 2)
    print(f"  run position: {len(out['open'])} opening-night, {len(out['close'])} closing-night effects")
    return out


def mine_run_debt(raw, modern="2009-01-01", anchor="Tweezer", dep="Tweezer Reprise",
                  upcoming=None, today=None):
    """Run-level Reprise debt: what happens to a Tweezer that was NOT closed with its Reprise.

    The same-night bond (Reprise only ever follows a Tweezer played the same night) is a
    one-night view of something the band actually does across a venue run: a Tweezer that
    goes unpaid on night k leaves the Reprise outstanding, and it is collected later in the
    run, overwhelmingly on the closing night and overwhelmingly as the encore finale.
    Dick's 2026 (Tweezer 9/5, Reprise 9/6 encore) is a clean instance.

    State machine per multi-night run (same venue, gaps <= 3 days, matching
    assign_run_positions): `owed` turns on after a night with the anchor and no dep, turns off
    when the dep is played. For every night entered while owed, tally P(dep played) by nights
    remaining after that night (0 = closing night, 1 = one more to go, 2+ = earlier), and for
    every paid night, how often it landed in the encore.

    A run that is still IN PROGRESS must not be tallied: its newest night in the corpus is not a
    closing night, and counting it as one books an unpaid night-2-of-3 as a failed closing night
    (found in testing: it dragged the closing-night rate 0.889 -> 0.842 the morning after night 2).
    The last run is therefore dropped when an upcoming show continues it (same venue, <= 3 days
    on), or, if the schedule fetch came back empty, when it ended within 3 days of today.

    Returns raw [hits, trials] pairs, NOT rates: the template smooths them (Laplace) so a
    15-trial cell is never read as a certainty, and the page can quote the real counts.
    Also reports the same-night orphan rate (dep without anchor) the old hardwired bond
    denied existed, for the record in the methodology.
    """
    venues, songs_at, enc_at = {}, defaultdict(set), defaultdict(set)
    for r in raw:
        if r["showdate"] < modern:
            continue
        venues[r["showdate"]] = r["venue"]
        songs_at[r["showdate"]].add(r["song"])
        if str(r["set"]).startswith("e"):
            enc_at[r["showdate"]].add(r["song"])
    dates = sorted(venues)
    if not dates:
        return None
    to_d = lambda s: date(*map(int, s.split("-")))
    runs, cur = [], [dates[0]]
    for prev, d in zip(dates, dates[1:]):
        if venues[d] == venues[prev] and (to_d(d) - to_d(prev)).days <= 3:
            cur.append(d)
        else:
            runs.append(cur)
            cur = [d]
    runs.append(cur)
    last = runs[-1]
    cont = any(u.get("venue") == venues[last[-1]] and 0 < (to_d(u["date"]) - to_d(last[-1])).days <= 3
               for u in (upcoming or []))
    if not upcoming:
        t = today or to_d(show_day())
        cont = (t - to_d(last[-1])).days <= 3
    if cont:
        runs = runs[:-1]
    tally = {"final": [0, 0], "one": [0, 0], "early": [0, 0], "enc": [0, 0]}
    orphan = [0, 0]                       # [dep-without-anchor nights, dep nights]
    for d in dates:
        if dep in songs_at[d]:
            orphan[1] += 1
            if anchor not in songs_at[d]:
                orphan[0] += 1
    for run in runs:
        if len(run) < 2:
            continue
        owed = False
        for k, d in enumerate(run):
            T, R = anchor in songs_at[d], dep in songs_at[d]
            if owed:
                left = len(run) - k - 1
                key = "final" if left == 0 else ("one" if left == 1 else "early")
                tally[key][1] += 1
                if R:
                    tally[key][0] += 1
                    tally["enc"][1] += 1
                    if dep in enc_at[d]:
                        tally["enc"][0] += 1
            if R:
                owed = False
            elif T:
                owed = True
    out = {"anchor": anchor, "dep": dep, "since": modern, "orphan": orphan, **tally}
    print(f"  run debt ({anchor} -> {dep}): closing night {tally['final']}, one-left {tally['one']}, "
          f"earlier {tally['early']}, paid-in-encore {tally['enc']}, same-night orphans {orphan}")
    return out


def mine_set_affinity(raw, pair_rules, modern="2009-01-01"):
    """Pairs that turn up in the same set well beyond chance (excluding the hard pairs)."""
    existing = {frozenset((r["a"], r["b"])) for r in pair_rules}
    per_set, names = defaultdict(lambda: defaultdict(set)), {}
    for r in raw:
        if r["showdate"] < modern:
            continue
        names[r["songid"]] = r["song"]
        grp = "1" if r["set"] == "1" else ("e" if r["set"].startswith("e") else "2")
        per_set[r["showdate"]][grp].add(r["songid"])
    sc, pc, nsets = Counter(), Counter(), 0
    for d, grps in per_set.items():
        for g, ss in grps.items():
            if g == "e":
                continue
            nsets += 1
            ss = list(ss)
            for s in ss:
                sc[s] += 1
            for i in range(len(ss)):
                for j in range(i + 1, len(ss)):
                    pc[frozenset((ss[i], ss[j]))] += 1
    out = []
    for pr, n in pc.items():
        if n < 12 or pr in existing:
            continue
        a, b = tuple(pr)
        if names.get(a) in NON_SONGS or names.get(b) in NON_SONGS:
            continue
        ea, eb = sc[a] / nsets, sc[b] / nsets
        exp = ea * eb * nsets
        if exp < 4:
            continue
        z = (n - exp) / math.sqrt(exp * (1 - ea * eb))
        if z > 4.5 and n / exp > 1.6:
            out.append({"a": a, "b": b, "an": names[a], "bn": names[b],
                        "lift": round(n / exp, 2), "n": n})
    out.sort(key=lambda x: -x["lift"])
    print(f"  {len(out)} within-set affinity pairs")
    return out


SONG_POS_SINCE = "2009-01-01"
SONG_POS_PRIOR = 4          # pseudo-observations at the middle of the set (0.5)


def mine_song_positions(raw, since=None):
    """Where in a set each song is usually played — the running order beyond opener and closer.

    For every set 1 and set 2 with 4+ songs, each MIDDLE song (not the opener, not the closer —
    those slots are chosen separately) gets a relative position r = 0 for the slot right after the
    opener through r = 1 for the slot right before the closer. Per song and set: the mean r, shrunk
    toward 0.5 by SONG_POS_PRIOR pseudo-observations so a song seen three times cannot pin itself to
    one end, and the number of observations. A repeat later in the same set (a reentry) is not a
    position of its own; the first appearance is used.

    Returns {songid: {"1": [mean, n], "2": [mean, n]}} with a set present only when observed."""
    since = since or SONG_POS_SINCE
    sets = defaultdict(list)
    for r in raw:
        st = str(r.get("set", ""))
        if r["showdate"] < since or st not in ("1", "2"):
            continue
        sets[(r["showdate"], st)].append((int(r["position"]), r["songid"]))
    acc = defaultdict(lambda: [0.0, 0])
    for (d, st), rs in sets.items():
        order, seen = [], set()
        for _, sid in sorted(rs):
            if sid not in seen:
                seen.add(sid)
                order.append(sid)
        n = len(order)
        if n < 4:
            continue
        for i in range(1, n - 1):
            a = acc[(order[i], st)]
            a[0] += (i - 1) / (n - 3)
            a[1] += 1
    out = defaultdict(dict)
    for (sid, st), (tot, n) in acc.items():
        out[str(sid)][st] = [round((tot + 0.5 * SONG_POS_PRIOR) / (n + SONG_POS_PRIOR), 3), n]
    print(f"  running-order profiles for {len(out)} songs (since {since})")
    return dict(out)


def mine_tour_openers(raw, openers=None, modern="2009-01-01"):
    """Warm-up songs: set 1 of the first show of a tour, after time off.

    `openers` is the set of tour-opener dates from assign_tour_openers(), the same rule the site
    uses to flag the night being predicted. (It used to take the earliest date of each tour name,
    which counted only one "Not Part of a Tour" show in all of 2009+ as an opener.)"""
    tours, s1, names = defaultdict(list), defaultdict(set), {}
    for r in raw:
        if r["showdate"] < modern:
            continue
        names[r["songid"]] = r["song"]
        tours[r["tourname"]].append(r["showdate"])
        if r["set"] == "1":
            s1[r["showdate"]].add(r["songid"])
    firsts = set(openers) if openers is not None else {min(ds) for ds in tours.values()}
    fc, oc, tf, to = Counter(), Counter(), 0, 0
    for d, ss in s1.items():
        if d in firsts:
            for x in ss:
                fc[x] += 1
            tf += len(ss)
        else:
            for x in ss:
                oc[x] += 1
            to += len(ss)
    out = {}
    for x in fc:
        if names.get(x) in NON_SONGS or fc[x] < 5 or fc[x] + oc[x] < 10 or to <= 0:
            continue
        base = oc[x] / to
        if base <= 0:
            continue
        exp = base * tf
        z = (fc[x] - exp) / math.sqrt(max(exp, 1e-9))
        if z > 2.5:
            out[str(x)] = round(min(2.5, fc[x] / exp), 2)
    print(f"  {len(out)} tour-opener warm-up songs")
    return out


# Ballads and low-energy songs — the pool a set-2 breather is drawn from. This is the one
# curated list in the build, and deliberately so: tempo and mood appear in no dataset, and the
# structural signals cannot tell a ballad from a short fast song (NICU sits 98.6% mid-set,
# exactly like Lifeboy; Poor Heart is 100% mid-set but is a bluegrass sprint). Edit freely.
BREATHER_SONGS = [
    # Ballads and low-energy songs — the pool a set-2 breather is drawn from.
    "Waste", "Shade", "Lonely Trip", "Lifeboy", "Leaves", "Dirt", "Strange Design",
    "Wading in the Velvet Sea", "Brian and Robert", "Billy Breathes", "Fast Enough for You",
    "Bug", "Farmhouse", "Joy", "Miss You", "If I Could", "Mountains in the Mist", "Driver",
    "Anything But Me", "Sea and Sand", "Bliss", "Winterqueen", "Beauty of a Broken Heart",
    "Let Me Lie", "All of These Dreams", "Army of One", "Evening Song", "Corinna",
    "Secret Smile", "The Connection", "Olivia's Pool", "Bittersweet Motel", "Sleep",
    "Roggae", "Wingsuit", "The Horse", "Silent in the Morning", "Devotion to a Dream",
    "Dancing in Midair",
    # Ruled out as not mellow: NICU, My Friend My Friend, Tela, Waking Up Dead, Show of Life,
    #   Frankie Says, Everything Is Hollow, Death Don't Hurt Very Long, Poor Heart, Cities,
    #   Plasma, Sample in a Jar. Ruled out as finales: Tweezer Reprise, Shine a Light.
    # Still undecided: Prince Caspian, The Lizards, A Song I Heard the Ocean Sing,
    #   Halfway to the Moon, Sweet Adeline, Sleeping Monkey, Ass Handed, Sanity, Horn,
    #   Steep, Swept Away, Dogs Stole Things, Sing Monica.
]


def breather_ids(songs):
    by = {s["name"].lower(): s["id"] for s in songs}
    ids = sorted({by[n.lower()] for n in BREATHER_SONGS if n.lower() in by})
    print(f"  {len(ids)} breather songs matched")
    return ids


def mine_jam_rate(raw, modern="2009-01-01"):
    """Share of performances flagged as a notable jam — a usable proxy for intensity.
    It cleanly separates a breather (Lifeboy 0.07, Waste 0.01) from a hard-edged song that
    merely tends to follow jams (My Friend, My Friend 0.17, Cities 0.30)."""
    jam, tot = Counter(), Counter()
    for r in raw:
        if r["showdate"] < modern:
            continue
        tot[r["songid"]] += 1
        if r.get("isjamchart"):
            jam[r["songid"]] += 1
    out = {str(s): round((jam[s] + 0.5) / (tot[s] + 6), 3) for s in tot if tot[s] >= 5}
    print(f"  jam rate for {len(out)} songs")
    return out


def mine_closers(raw, modern="2009-01-01"):
    """P(song ends the night | it was played) — the last song is always a banger."""
    names, seen, last = {}, defaultdict(set), {}
    for r in raw:
        if r["showdate"] < modern:
            continue
        names[r["songid"]] = r["song"]
        seen[r["showdate"]].add(r["songid"])
        rank = (1 if r["set"].startswith("e") else 0, r["set"], r["position"])
        cur = last.get(r["showdate"])
        if cur is None or rank > cur[0]:
            last[r["showdate"]] = (rank, r["songid"])
    if not seen:
        return {}
    played = Counter()
    for d, ss in seen.items():
        for s in ss:
            played[s] += 1
    closes = Counter(v[1] for v in last.values())
    n_shows = len(last)
    base = 1.0 / (sum(len(s) for s in seen.values()) / n_shows)
    alpha = 8
    out = {}
    for s in played:
        if played[s] < 5 or names.get(s) in NON_SONGS:
            continue
        out[str(s)] = round((closes[s] + alpha * base) / (played[s] + alpha), 4)
    print(f"  closer scores for {len(out)} songs")
    return out


GAP_MULT = [None, 0.445, 0.782, 0.935, 1.049, 1.12, 1.116, 1.088, 1.06, 0.972, 0.979,
            0.892, 0.864, 0.789, 0.733, 0.746, 0.742, 0.666, 0.663, 0.644, 0.222]


def main():
    print("Fetching setlists from phish.net...")
    raw = fetch_setlists()
    print(f"  {len(raw)} song-performance rows")

    print("Fetching song durations from phish.in...")
    try:
        durations, show_min, complete = fetch_durations()
    except Exception as e:
        print(f"  ! durations unavailable ({e})", file=sys.stderr)
        durations, show_min, complete = {}, {}, False
    if not complete:
        # phish.in is down or slow: keep the lengths the last good build had for any song it missed
        prev = saved_durations()
        kept = {k: v for k, v in prev.items() if k not in durations}
        durations = {**kept, **durations}
        print(f"  ! phish.in incomplete: reusing last build's lengths for {len(kept)} songs", file=sys.stderr)

    # Dump the duration distributions to a plain CSV next to index.html. This is a
    # diagnostic artifact, not an input: it makes the sampled-length tuning inspectable
    # without needing a local Python install. Safe to delete; the build never reads it.
    try:
        import csv as _csv
        with open("durations.csv", "w", newline="", encoding="utf-8") as fh:
            w = _csv.writer(fh)
            w.writerow(["song", "observations", "p10", "p25", "p50", "p75", "p90"])
            for name in sorted(durations):
                v = durations[name]
                w.writerow([name, v["n"]] + list(v["q"]))
        print(f"  wrote durations.csv ({len(durations)} songs)")
    except Exception as e:
        print(f"  ! could not write durations.csv ({e})", file=sys.stderr)

    print("Shaping...")
    shows_list, songs, plays = shape(raw, durations)
    assign_run_positions(shows_list)   # every historical show gets its real run position — known, not guessed
    assign_tour_openers(shows_list)    # and whether it opened a tour — from phish.net's tour names
    print(f"  {len(shows_list)} shows, {len(songs)} songs, {len(plays)} (song, show) records")

    print("Fetching upcoming shows...")
    try:
        upcoming = fetch_upcoming(shows_list)
    except Exception as e:
        print(f"  ! upcoming unavailable ({e})", file=sys.stderr)
        upcoming = []
    # Tour openers on the schedule, judged against the WHOLE history (a tour name seen before is
    # not new). Re-running over history leaves its flags unchanged; only the upcoming ones are new.
    assign_tour_openers(shows_list + upcoming)
    for u in upcoming:
        if u.get("tourOpen"):
            print(f"  tour opener ahead: {u['date']} {u['venue']} ({u.get('tour') or 'no tour name'})")

    print("Mining patterns...")
    pairs = mine_pairs(raw)
    runpos = mine_run_position(raw)
    rundebt = mine_run_debt(raw, upcoming=upcoming)
    setaff = mine_set_affinity(raw, pairs)
    cool = mine_cool_affinity(raw, durations)
    print("Mining reentrant songs...")
    reentry = mine_reentry(raw)
    print("Mining segues...")
    segues = mine_segues(raw)
    print("Mining set-count distributions...")
    setcounts = mine_setcounts(raw)
    print("Mining long-song floors...")
    longsongs = mine_longsongs(raw, durations)
    touropen = mine_tour_openers(raw, {s["date"] for s in shows_list if s.get("tourOpen")})
    songpos = mine_song_positions(raw)
    closer = mine_closers(raw)
    jamrate = mine_jam_rate(raw)
    breathers = breather_ids(songs)
    locked = mine_date_locked(raw)
    minutes = set_minutes(shows_list, songs, plays)
    realtime = realtime_factors(show_min, shows_list, songs, plays)
    if realtime is None:
        realtime = saved_table("realtime")      # too few real set lengths this run: keep the last ones
        if realtime:
            print(f"  ! real-time factors: reusing last build's (since {realtime.get('since')})", file=sys.stderr)
    cal = fit_static_calibration(shows_list, songs, plays, GAP_MULT)
    # Day-aware gap residual. Fit on 2019+ on purpose — the effect is a property of
    # MODERN touring (short segments, destination runs, residencies) and is absent
    # in 2015-2018. Same era-scoping reasoning as NIGHT_SHAPE_SINCE.
    print("Mining calendar-break hazard...")
    dayhaz = mine_day_hazard(shows_list, plays) if mine_day_hazard else {}
    if dayhaz:
        print(f"  day hazard: {len(dayhaz['mult'])} cells from {dayhaz['n']:,} "
              f"opportunity pairs since {dayhaz['since']}")

    os.makedirs(CACHE, exist_ok=True)
    for name, obj in [("shows", shows_list), ("songs", songs), ("plays", plays),
                      ("pair_rules", pairs), ("cool_affinity", cool), ("run_position", runpos), ("run_debt", rundebt),
                      ("set_affinity", setaff), ("tour_opener", touropen), ("closer_score", closer), ("jam_rate", jamrate), ("breathers", breathers),
                      ("date_locked", locked), ("set_minutes", minutes), ("calibration", cal),
                      ("day_hazard", dayhaz), ("realtime", realtime), ("song_positions", songpos),
                      ("upcoming", upcoming)]:
        with open(os.path.join(CACHE, f"{name}.json"), "w") as f:
            json.dump(obj, f, separators=(",", ":"))

    # The public track record. This file is OWNED by snapshot.js (run by the Action right
    # after this script): build.py only reads whatever is committed and bakes it into the
    # page. Missing file -> empty log, page shows the "nothing committed yet" state.
    predlog = {"v": 1, "entries": []}
    try:
        with open(os.path.join(HERE, "data", "predictions_log.json"), encoding="utf-8") as f:
            predlog = json.load(f)
        print(f"  predictions log: {len(predlog.get('entries', []))} entries")
    except FileNotFoundError:
        print("  predictions log: none yet (data/predictions_log.json)")
    except Exception as e:
        sys.exit(f"data/predictions_log.json is unreadable ({e}) — fix or delete it; refusing to build without the committed track record.")

    # Tonight's in-progress setlist, if the show-night poll has written one. OWNED by live.js,
    # exactly as the predictions log is owned by snapshot.js — build.py only reads it.
    #
    # Deliberately NOT merged into `raw`: a partial setlist inside the stats window is the v16
    # double-suppression bug (gap 0.445x AND run-repeat 0.02x land on every song already played
    # tonight, scoring the songs that actually hit at ~zero). CUTOFF exists precisely to keep
    # today's show out of history, and this payload does not go around it — it is display-only.
    #
    # Stale-guard: a file left from an earlier show date is dropped here rather than shipped, so
    # a poll that stopped running cannot leave last night's ticks sitting on tonight's call.
    live = {"date": None, "sids": [], "updated": ""}
    try:
        with open(os.path.join(HERE, "data", "live_setlist.json"), encoding="utf-8") as f:
            cand = json.load(f)
        if cand.get("date") == show_day():
            live = cand
            print(f"  live setlist: {len(live.get('sids') or [])} songs so far ({live['date']})")
        else:
            print(f"  live setlist: ignoring stale file dated {cand.get('date')}")
    except FileNotFoundError:
        pass
    except Exception as e:
        print(f"  ! live setlist unreadable ({e}) — continuing without it", file=sys.stderr)

    print("Rendering index.html...")
    j = embed_json
    html = open(TEMPLATE, encoding="utf-8").read()
    for k, v in {
        "__SHOWS_JSON__": j(shows_list),
        "__SONGS_JSON__": j(songs),
        "__PLAYS_JSON__": j(plays),
        "__PAIRS_JSON__": j(pairs),
        "__COOL_JSON__": j(cool),
        "__BUILD_STAMP__": build_stamp(html),
        "__UPDATED_LINE__": updated_line(),
        "__REENTRY_JSON__": j(reentry),
        "__SEGUES_JSON__": j(segues),
        "__SETCOUNTS_JSON__": j(setcounts),
        "__LONGSONGS_JSON__": j(longsongs),
        "__DATELOCK_JSON__": j(locked),
        "__RUNPOS_JSON__": j(runpos),
        "__RUNDEBT_JSON__": j(rundebt),
        "__SETAFF_JSON__": j(setaff),
        "__TOUROPEN_JSON__": j(touropen),
        "__CLOSER_JSON__": j(closer),
        "__JAMRATE_JSON__": j(jamrate),
        "__BREATHERS_JSON__": j(breathers),
        "__UPCOMING_JSON__": j(upcoming),
        "__PREDLOG_JSON__": j(predlog),
        "__LIVE_JSON__": j(live),
        "__SETMIN_JSON__": j(minutes),
        "__STATIC_CAL_JSON__": j(cal),
        "__DAYHAZ_JSON__": j(dayhaz),
        "__REALTIME_JSON__": j(realtime),
        "__SONGPOS_JSON__": j(songpos),
        # filled in by contexts.js, which runs after this script (it needs the built page)
        "__CONTEXTCORR_JSON__": "null",
        "__LATEST_DATE__": shows_list[-1]["date"],
        "__SHOW_COUNT__": f"{len(shows_list):,}",
        "__SONG_COUNT__": f"{len(songs):,}",
    }.items():
        html = html.replace(k, v)
    with open(OUTPUT, "w", encoding="utf-8") as f:
        f.write(html)
    print(f"Done — {OUTPUT} ({os.path.getsize(OUTPUT) / 1048576:.2f} MB), "
          f"latest show {shows_list[-1]['date']}")


if __name__ == "__main__":
    main()
