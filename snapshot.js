#!/usr/bin/env node
// ---------------------------------------------------------------------------
// snapshot.js — the track record's only writer. Runs in the Action AFTER build.py:
//
//     python build.py
//     node snapshot.js
//     git commit index.html data/predictions_log.json ...
//
// Two jobs, both idempotent:
//   GRADE     any ungraded entry whose show now has real setlist data. For three days after the
//             show the grade follows phish.net's setlist (posted late, or corrected); after
//             that a graded entry is never touched again — that invariant is the whole point
//             of the scoreboard.
//   SNAPSHOT  the next upcoming show: commit the consensus official call (500 seeded draws,
//             default settings) plus the ranked top-20. Until 17:00 UTC on the day of the show
//             each build re-makes that call with the current model and data; from then on it
//             is locked for good. (See TRACK RECORD RULES in grade.js.)
//
// It then patches the freshly built index.html in place so the page ships the same log
// that gets committed. Determinism: the PRNG is seeded from the show date, so re-running
// the Action on the same data and the same model re-makes the identical call — re-making is
// never a re-roll.
// ---------------------------------------------------------------------------
const fs = require('fs');
const path = require('path');
const { buildEngine } = require('./harness.js');
const { buildConsensus, hashSeed, enforceChains, completePairs, officialArrays } = require('./consensus.js');
const { gradeEntry, showDay, canRefresh, refreshEntry, canRegrade, embedJson } = require('./grade.js');

const HERE = __dirname;
const TPL = path.join(HERE, 'app_template.html');
const IDX = path.join(HERE, 'index.html');
const LOG = path.join(HERE, 'data', 'predictions_log.json');

const E = buildEngine(TPL, IDX);
const idx = fs.readFileSync(IDX, 'utf8');
const PLAYS = JSON.parse(idx.match(/id=['"]plays-data['"][^>]*>([\s\S]*?)<\/script>/)[1]);
const UPCOMING = (() => {
  const m = idx.match(/const UPCOMING = ([\s\S]*?);[ \t\r]*(?:\/\/[^\n]*)?\n/);   // \r: CRLF-safe
  return m ? JSON.parse(m[1]) : [];
})();

const byDate = new Map();   // date -> raw play rows; slot codes are needed to grade the opener
for (const p of PLAYS) { if (!byDate.has(p.date)) byDate.set(p.date, []); byDate.get(p.date).push(p); }

// One clock for the whole run. SNAPSHOT_NOW overrides it for tests (test_tools.js).
const nowMs = process.env.SNAPSHOT_NOW ? Date.parse(process.env.SNAPSHOT_NOW) : Date.now();
const today = showDay(nowMs);      // the show day: a show dated D is "tonight" until 08:30 UTC on D+1
let liveFile = null;
try { liveFile = JSON.parse(fs.readFileSync(path.join(HERE, 'data', 'live_setlist.json'), 'utf8')); } catch (x) { /* none */ }
const hasStarted = date => date < today || !!(liveFile && liveFile.date === date && (liveFile.sids || []).length > 0);

let log = { v: 1, entries: [] };
try { log = JSON.parse(fs.readFileSync(LOG, 'utf8')); } catch (e) { /* first run */ }
let changed = false;

// ---- REPAIR ---------------------------------------------------------------
// Structure-only fix for committed-but-UNGRADED calls that violate the same-set bond
// invariant (consensus.js could split Mike's Groove across sets before 2026-08-01 — modal-set
// aggregation; observed live that night). The SONG LIST is untouched: the same ids, so the
// grade (hitOf counts flattened ids) and the opener call (s1[0] is never displaced) cannot
// change — this repairs an impossible structure, it does not re-roll a prediction. Graded
// entries are never touched, same as everywhere else.
{
  const idOfName = nm => { const x = E.SONGS.find(s2 => s2.name === nm); return x ? x.id : null; };
  for (const e of log.entries) {
    if (e.graded || e.skip || !e.official) continue;
    // every set the call has, set 3 included (NYE / Halloween), or a song seated there is seated twice
    const arrs = officialArrays(e.official);
    const beforeJson = JSON.stringify(arrs);

    // v34: an anchor with no dependent (Mike's Song without Weekapaug, Tweezer without Reprise)
    // is a structurally impossible call too (96% / 78-85% real conditionals) and is the one
    // repair that changes the SONG LIST, so it is fenced hard:
    //   - never once the show has begun (data/live_setlist.json carries tonight's songs, or the
    //     date is already past): after the first song, editing a call is editing the answer key;
    //   - never when the dependent was already played earlier in the run;
    //   - the displaced song is the weakest by the entry's own committed top-20 (absent = weakest),
    //     never the set-1 opener (the graded call) nor a set's closer.
    // Reported loudly, every time, so the change is never silent.
    if (!hasStarted(e.date)) {
      const top = e.top20 || [];
      // same run rule as runMateSongs in app_template.html (a residency counts as one run)
      const runMates = new Set();
      {
        const j0 = E.SHOWS.findIndex(s2 => s2.date === e.date);
        const isRun = (j) => E.SHOWS[j] && E.SHOWS[j].venue === e.venue;
        for (let j = (j0 >= 0 ? j0 : E.SHOWS.length) - 1; j >= 0 && isRun(j) &&
             (new Date(E.SHOWS[j + 1] ? E.SHOWS[j + 1].date : e.date) - new Date(E.SHOWS[j].date)) / 864e5 <= 14; j--)
          for (const p of (byDate.get(E.SHOWS[j].date) || [])) runMates.add(p.sid);
      }
      const added = completePairs(arrs, idOfName, {
        weak: id => { const k = top.indexOf(id); return k < 0 ? 0 : 21 - k; },
        protect: (id, arr) => (arr === arrs[0] && arr[0] === id) || arr[arr.length - 1] === id,
        blocked: id => runMates.has(id),
      });
      for (const a of added) console.log(`REPAIRED ${e.date}: committed call had ${a.anchor} without ${a.dep}; ${a.dep} seated (weakest unprotected song displaced)`);
    }
    enforceChains(arrs, idOfName);
    if (JSON.stringify(arrs) !== beforeJson) {
      changed = true;
      console.log(`repaired committed call for ${e.date}: ${JSON.stringify(arrs.map(a => a.length))} songs per set`);
    }
  }
}

// ---- GRADE ----------------------------------------------------------------
for (const e of log.entries) {
  if (e.graded || e.skip) continue;
  const rows = byDate.get(e.date);
  if (!rows || rows.length < 6) continue;      // setlist not posted yet (or partial stub)
  e.res = gradeEntry(e, rows);
  e.graded = true;
  e.gradedOn = today;
  changed = true;
  console.log(`graded ${e.date} ${e.venue}: official ${e.res.hitOf}/${e.res.nOf}, top20 ${e.res.hit20}, opener ${e.res.open}`);
}
// A grade follows the setlist for three days, then it is final (canRegrade). phish.net posts a
// setlist song by song and corrects it afterwards; a grade taken from a half-posted one used to
// be frozen with too few hits. The CALL is never touched here, only its score, and every
// correction is reported.
for (const e of log.entries) {
  if (!canRegrade(e, today)) continue;
  const rows = byDate.get(e.date);
  if (!rows || rows.length < 6) continue;
  const res = gradeEntry(e, rows);
  if (JSON.stringify(res) === JSON.stringify(e.res)) continue;
  console.log(`RE-GRADED ${e.date} ${e.venue}: the setlist changed after grading — official ${e.res.hitOf}/${e.res.nOf} -> ${res.hitOf}/${res.nOf}, top20 ${e.res.hit20} -> ${res.hit20}`);
  e.res = res;
  e.regradedOn = today;
  changed = true;
}

// ---- SNAPSHOT --------------------------------------------------------------
// ONLY the immediate next show — never walk the announced schedule. Each show gets its call on
// the first build where it IS the next show (the morning after the previous one), and every
// build after that re-makes it, until it locks at 17:00 UTC on show day (canRefresh). So the
// first show of a tour, first called months ahead, is graded on what the model said that
// morning, not on what an older model said the day the last tour ended; a night in the middle
// of a run is called once, that morning, exactly as before.
const next = UPCOMING.length ? UPCOMING[0] : null;
const entry = next ? log.entries.find(e => e.date === next.date) : null;
const makeCall = () => {
  E.setSetting('nextDate', next.date);
  E.setSetting('runPos', next.runPos && next.runPos !== 'none' ? next.runPos : '');
  const con = buildConsensus(E, { draws: 500, seed: hashSeed(next.date) });
  return {
    con, top20: con.top20.map(x => x.id), open5: con.open5,
    official: Object.assign(
      { s1: con.set1.map(x => x.id), s2: con.set2.map(x => x.id), e: con.encore.map(x => x.id) },
      // NYE: the midnight set. Halloween: set 2 is the musical costume, deliberately not called.
      (con.set3 || []).length ? { s3: con.set3.map(x => x.id) } : {},
      con.costume ? { costume: true } : {}),
  };
};
// The build stamp moved out of the visible footer into an HTML comment (visitors never cared;
// it stays in the source as the only reliable fresh-vs-cached check). Read the comment first,
// keep the old footer form as a fallback so this script works against either template.
const stampM = idx.match(/<!-- Build: ([^>]+?) -->/) || idx.match(/Build <code>([^<]+)<\/code>/);
const stamp = stampM ? stampM[1] : 'unknown build';
if (next && !entry) {
  const call = makeCall();
  log.entries.push({
    date: next.date, venue: next.venue, city: next.city, runN: next.runN || '',
    graded: false, snapAt: stamp, top20: call.top20, open5: call.open5, official: call.official,
  });
  changed = true;
  console.log(`snapshotted ${next.date} ${next.venue} (official ${call.con.set1.length}+${call.con.set2.length}+${call.con.encore.length}, seed ${hashSeed(next.date)})`);
} else if (next && canRefresh(entry, nowMs) && !hasStarted(next.date)) {
  if (E.CONTEXT_CORR == null) {
    // contexts.js failed this build: a call made without the learned corrections must not replace one made with them
    console.log(`kept the committed call for ${next.date}: this build has no learned corrections`);
  } else {
    const call = makeCall();
    if (refreshEntry(entry, call, stamp)) {
      Object.assign(entry, { venue: next.venue, city: next.city, runN: next.runN || '' });
      changed = true;
      console.log(`RE-MADE the call for ${next.date} ${next.venue} with the current model and data (first made ${entry.firstSnapAt}); it locks at 17:00 UTC on ${next.date}`);
    } else {
      console.log(`the call for ${next.date} is unchanged (it locks at 17:00 UTC on ${next.date})`);
    }
  }
} else if (next) {
  console.log(`the call for ${next.date} is locked`);
} else {
  console.log('no upcoming show on the schedule');
}

// ---- WRITE -----------------------------------------------------------------
if (changed) {
  log.entries.sort((a, b) => a.date < b.date ? -1 : 1);
  fs.mkdirSync(path.dirname(LOG), { recursive: true });
  fs.writeFileSync(LOG, JSON.stringify(log));
  // Patch the built page so it ships what was committed. Anchored to the const declaration;
  // fails loudly if the template shape changes rather than shipping a stale log.
  const re = /const PRED_LOG = [\s\S]*?;[ \t\r]*(?:\/\/[^\n]*)?\n/;   // \r: CRLF-safe
  if (!re.test(idx)) { console.error('FATAL: PRED_LOG declaration not found in index.html'); process.exit(1); }
  // embedJson: no venue or city name can break out of the page's <script>; a function, not a
  // string, as the replacement, so a "$" in a name is not read as a replace pattern.
  fs.writeFileSync(IDX, idx.replace(re, () => `const PRED_LOG = ${embedJson(log)};\n`));
  console.log(`wrote ${LOG} (${log.entries.length} entries) and patched index.html`);
} else {
  console.log('nothing to do');
}
