#!/usr/bin/env python3
"""Checks on build.py that need no network and no API key.

    python -m unittest test_build        (a second or two)

The phish.net calls are replaced by canned answers, so these cover what the build DOES with a
good answer, a failed one, and awkward text, not whether phish.net is up.
"""
import datetime as dt
import json
import unittest
from unittest import mock

import build

UTC = dt.timezone.utc


def setlist_row(year, set_name="1", song=1):
    return {"showid": year, "showdate": f"{year}-06-01", "artistid": 1, "set": set_name,
            "songid": song, "song": f"Song {song}", "venue": "Somewhere", "position": song}


class ShowDay(unittest.TestCase):
    def test_a_west_coast_show_is_still_tonight_after_midnight_mountain(self):
        # 07:10 UTC = ten past midnight Mountain; a show dated the 30th on the West Coast is still on
        self.assertEqual(build.show_day(dt.datetime(2026, 12, 31, 7, 10, tzinfo=UTC)), "2026-12-30")
        self.assertEqual(build.show_day(dt.datetime(2026, 7, 19, 6, 50, tzinfo=UTC)), "2026-07-18")

    def test_the_daily_build_sees_last_night_as_finished(self):
        self.assertEqual(build.show_day(dt.datetime(2026, 12, 31, 9, 0, tzinfo=UTC)), "2026-12-31")


class FetchSetlists(unittest.TestCase):
    def fetch(self, fail_year=None):
        def fake(url, tries=3):
            year = int(url.split("/showyear/")[1].split(".")[0])
            if year == fail_year:
                raise OSError("phish.net did not answer")
            return {"data": [setlist_row(year, "1", 1), setlist_row(year, "2", 2)]}
        with mock.patch.object(build, "get_json", fake), mock.patch.object(build, "PHISHNET_KEY", "k"):
            return build.fetch_setlists()

    def test_every_year_answering_gives_every_year(self):
        years = {r["showdate"][:4] for r in self.fetch()}
        self.assertIn("1997", years)

    def test_one_year_failing_stops_the_build(self):
        # a history with a year missing must never be published or used to lock a call
        with self.assertRaises(SystemExit):
            self.fetch(fail_year=1997)


class FetchUpcoming(unittest.TestCase):
    SAVED = [{"date": d, "venue": "Madison Square Garden", "city": "New York", "state": "NY", "tour": "NYE Run"}
             for d in ("2026-12-28", "2026-12-30", "2026-12-31", "2027-01-01", "2027-01-02")]

    def upcoming(self, fail_year=None, saved=SAVED):
        def fake(url, tries=2):
            year = int(url.split("/showyear/")[1].split(".")[0])
            if year == fail_year:
                raise OSError("phish.net did not answer")
            return {"data": [{"showdate": s["date"], "artistid": 1, "venue": s["venue"], "city": s["city"],
                              "state": s["state"], "tour_name": s["tour"]}
                             for s in self.SAVED if s["date"].startswith(str(year))]}
        with mock.patch.object(build, "get_json", fake), mock.patch.object(build, "PHISHNET_KEY", "k"), \
                mock.patch.object(build, "CUTOFF", "2026-12-29"), \
                mock.patch.object(build, "saved_table", lambda name: saved if name == "upcoming" else None):
            return build.fetch_upcoming([])

    def test_a_full_answer_lists_the_next_show_first(self):
        out = self.upcoming()
        self.assertEqual([s["date"] for s in out], ["2026-12-30", "2026-12-31", "2027-01-01", "2027-01-02"])
        self.assertEqual(out[0]["runN"], "night 1 of 4")

    def test_this_year_failing_keeps_the_last_good_schedule(self):
        # used to return only the 2027 shows, so 2027-01-01 looked like the next show
        out = self.upcoming(fail_year=2026)
        self.assertEqual(out[0]["date"], "2026-12-30")
        self.assertEqual(out[2]["runN"], "night 3 of 4")

    def test_a_failed_year_with_no_saved_schedule_lists_nothing(self):
        # better no "next show" for a day than a wrong one that gets a call locked to it
        self.assertEqual(self.upcoming(fail_year=2026, saved=None), [])


class EmbedJson(unittest.TestCase):
    def test_text_from_phish_net_cannot_open_or_close_a_tag(self):
        value = {"venue": "</script><img src=x onerror=alert(1)>", "note": "<!-- x"}
        out = build.embed_json(value)
        self.assertNotIn("<", out)
        self.assertEqual(json.loads(out), value)


if __name__ == "__main__":
    unittest.main()
