// Shared grading rules, so the retroactive backfill and the live snapshot can never drift.
// Both read the same PLAYS payload out of a built index.html.
function openerOf(playRows) {            // slot code 0 = set-1 opener
  const r = playRows.find(p => p.sl.includes(0));
  return r ? r.sid : null;
}

// Nailed = the official call's set-1 opener was the real opener. Close = the real opener was
// among the five ranked opener candidates committed with it. Matches how the rest of the
// landscape reports an opener hit rate, so the numbers are comparable.
function gradeOpener(entry, realOpener) {
  if (realOpener == null) return null;
  const called = entry.official && entry.official.s1 && entry.official.s1[0];
  if (called === realOpener) return 'nailed';
  if ((entry.open5 || []).includes(realOpener)) return 'close';
  return 'miss';
}

function gradeEntry(entry, playRows) {
  const played = new Set(playRows.map(p => p.sid));
  // set 3 exists only on a NYE call; a Halloween call's set 2 (the costume) is empty by design
  const allOf = [...entry.official.s1, ...entry.official.s2, ...(entry.official.s3 || []), ...entry.official.e];
  return {
    played: played.size,
    hit20: entry.top20.filter(id => played.has(id)).length,
    hitOf: allOf.filter(id => played.has(id)).length,
    nOf: allOf.length,
    open: gradeOpener(entry, openerOf(playRows)),
    realOpen: openerOf(playRows),
  };
}
module.exports = { openerOf, gradeOpener, gradeEntry };

// ---------------------------------------------------------------------------
// TRACK RECORD RULES — shared by snapshot.js, live.js and the tests, so there is one definition.
//
// SHOW DAY. The show dated D is "today's show" until 08:30 UTC on D+1, everywhere: that is
// 1:30am Pacific in summer (12:30am in winter), after any North American show has ended, and it
// is before the daily build at 09:00 UTC. The boundary used to be midnight Mountain time, on the
// claim that every show ends inside its own date there. A West Coast show does not: it runs to
// about 12:20am Mountain, so for its last hour the live poller looked for tomorrow's setlist and
// a rebuild in that hour filed a half-played show as finished. build.py (show_day) and the page
// (showDate) use the same rule; keep the three in step.
// ---------------------------------------------------------------------------
const SHOW_DAY_ENDS_UTC_H = 8.5;
function showDay(nowMs = Date.now()) {
  return new Date(nowMs - SHOW_DAY_ENDS_UTC_H * 3600e3).toISOString().slice(0, 10);
}

// WHEN A CALL IS FINAL. A committed call may be re-made by a build until 17:00 UTC on the day of
// the show (noon Eastern in winter, 1pm in summer; hours before any show starts) and never after.
// Re-making is not a re-roll: the draw is seeded from the show date, so the same model on the
// same data gives the identical call, and only a real change to the model or the data moves it.
// Before this rule a call was frozen the moment it was first made, which for the first show of a
// tour is the morning after the previous tour ends (the 2026-12-30 call was made on 2026-10-13).
const CALL_LOCKS_UTC_H = 17;
function canRefresh(entry, nowMs = Date.now()) {
  if (!entry || entry.graded || entry.skip || entry.backfill) return false;
  return nowMs < Date.parse(entry.date + 'T00:00:00Z') + CALL_LOCKS_UTC_H * 3600e3;
}
// Store a re-made call on its entry. Returns true only if the call changed; then it is re-stamped
// and the stamp of the first version is kept, so the record shows the call was revised.
function refreshEntry(entry, fresh, stamp) {
  const key = x => JSON.stringify([x.official, x.top20, x.open5]);
  if (key(entry) === key(fresh)) return false;
  if (!entry.firstSnapAt) entry.firstSnapAt = entry.snapAt;
  entry.official = fresh.official; entry.top20 = fresh.top20; entry.open5 = fresh.open5;
  entry.snapAt = stamp;
  entry.rev = (entry.rev || 0) + 1;
  return true;
}

// WHEN A GRADE IS FINAL. A grade is taken from the setlist phish.net has at the first build after
// the show, and setlists are sometimes posted late or corrected. For REGRADE_DAYS after the show
// the grade follows the setlist; after that it is never touched again. Rows graded before this
// rule existed carry no `gradedOn` and are left exactly as they are.
const REGRADE_DAYS = 3;
function canRegrade(entry, today) {
  if (!entry || !entry.graded || entry.backfill || entry.skip || !entry.gradedOn) return false;
  return (Date.parse(today + 'T00:00:00Z') - Date.parse(entry.date + 'T00:00:00Z')) / 864e5 <= REGRADE_DAYS;
}

// JSON for writing into the page's <script>. "<" is written as \u003c, which means the same thing
// to JSON and to JavaScript but can never start "</script>" or an HTML tag, whatever a venue or
// song name coming from phish.net contains.
function embedJson(obj) { return JSON.stringify(obj).replace(/</g, '\\u003c'); }

Object.assign(module.exports, { showDay, canRefresh, refreshEntry, canRegrade, embedJson, REGRADE_DAYS });
