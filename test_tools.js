#!/usr/bin/env node
// ---------------------------------------------------------------------------
// test_tools.js — checks on the build scripts themselves (snapshot.js), run as the Action runs
// them but against a throwaway COPY of the project, so nothing here can touch the real track
// record or the real page.
//
//   node test_tools.js          (about half a minute)
//
// test_ui.js covers the generator and the rules as functions; this file covers what the scripts
// do with the files: which calls get re-made, which stay locked, which grades may be corrected.
// The clock is set with SNAPSHOT_NOW, the override snapshot.js keeps for exactly this.
// ---------------------------------------------------------------------------
const fs = require('fs');
const os = require('os');
const path = require('path');
const { execFileSync } = require('child_process');

const HERE = __dirname;
let pass = 0, fail = 0;
function check(name, fn) {
  try {
    const msg = fn();
    if (msg) { fail++; console.log(`  FAIL  ${name} — ${msg}`); } else { pass++; console.log(`  ok    ${name}`); }
  } catch (err) { fail++; console.log(`  ERROR ${name} — ${err.message.split('\n')[0]}`); }
}

// A fresh copy of the project with its own log, optionally edited before the run.
function sandbox(editLog) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'phish-tools-'));
  for (const f of ['app_template.html', 'index.html', 'harness.js', 'consensus.js', 'grade.js', 'snapshot.js', 'contexts.js', 'backtest.js'])
    fs.copyFileSync(path.join(HERE, f), path.join(dir, f));
  fs.mkdirSync(path.join(dir, 'data'));
  const log = JSON.parse(fs.readFileSync(path.join(HERE, 'data', 'predictions_log.json'), 'utf8'));
  if (editLog) editLog(log);
  fs.writeFileSync(path.join(dir, 'data', 'predictions_log.json'), JSON.stringify(log));
  fs.writeFileSync(path.join(dir, 'data', 'live_setlist.json'), JSON.stringify({ date: null, sids: [], updated: '' }));
  return dir;
}
function snapshotAt(dir, nowIso) {
  const out = execFileSync(process.execPath, ['snapshot.js'], { cwd: dir, env: Object.assign({}, process.env, { SNAPSHOT_NOW: nowIso }), encoding: 'utf8' });
  return { out, log: JSON.parse(fs.readFileSync(path.join(dir, 'data', 'predictions_log.json'), 'utf8')),
           page: fs.readFileSync(path.join(dir, 'index.html'), 'utf8') };
}
const before = JSON.parse(fs.readFileSync(path.join(HERE, 'data', 'predictions_log.json'), 'utf8'));
const pageBefore = fs.readFileSync(path.join(HERE, 'index.html'), 'utf8');
const upcoming = JSON.parse((pageBefore.match(/const UPCOMING = ([\s\S]*?);[ \t\r]*(?:\/\/[^\n]*)?\n/) || [null, '[]'])[1]);
const next = upcoming[0];
const byDate = (log, d) => log.entries.find(e => e.date === d);
const dayBefore = d => new Date(Date.parse(d + 'T00:00:00Z') - 864e5).toISOString().slice(0, 10);
const cleanup = [];

console.log('\n— re-making the next call —');
if (!next) {
  console.log('  SKIP  no upcoming show in index.html: nothing to re-make');
} else {
  const stale = log => {
    // a call made long ago by an older model: wrong songs, old stamp
    let e = byDate(log, next.date);
    if (!e) { e = { date: next.date, venue: next.venue, city: next.city, runN: next.runN || '', graded: false }; log.entries.push(e); }
    e.snapAt = 'OLD STAMP'; e.top20 = [1, 2, 3]; e.open5 = [1]; e.official = { s1: [1, 2], s2: [3], e: [4] };
    delete e.firstSnapAt; delete e.rev;
  };

  const d1 = sandbox(stale); cleanup.push(d1);
  const early = snapshotAt(d1, dayBefore(next.date) + 'T09:00:00Z');
  check('before show day, the next show\'s call is re-made with the current model', () => {
    const e = byDate(early.log, next.date);
    if (e.snapAt === 'OLD STAMP') return 'the stale call was left as it was';
    if (e.firstSnapAt !== 'OLD STAMP') return `the first stamp was not kept (${e.firstSnapAt})`;
    return e.official.s1.length < 5 ? `the re-made call has ${e.official.s1.length} songs in set 1` : null;
  });
  check('re-making touches no other row of the track record', () => {
    for (const b of before.entries) {
      if (b.date === next.date) continue;
      if (JSON.stringify(byDate(early.log, b.date)) !== JSON.stringify(b)) return `${b.date} changed`;
    }
    return null;
  });
  check('the page ships the re-made call, with no raw "<" in the embedded log', () => {
    const m = early.page.match(/const PRED_LOG = ([\s\S]*?);[ \t\r]*(?:\/\/[^\n]*)?\n/);
    if (!m) return 'PRED_LOG not found in the page';
    if (m[1].includes('<')) return 'a raw "<" is embedded';
    return JSON.stringify(byDate(JSON.parse(m[1]), next.date)) !== JSON.stringify(byDate(early.log, next.date)) ? 'page and log disagree' : null;
  });

  const d2 = sandbox(stale); cleanup.push(d2);
  const late = snapshotAt(d2, next.date + 'T17:00:00Z');
  check('from 17:00 UTC on show day the call is locked', () => {
    const e = byDate(late.log, next.date);
    return (e.snapAt !== 'OLD STAMP' || JSON.stringify(e.official) !== JSON.stringify({ s1: [1, 2], s2: [3], e: [4] })) ? 'the call was changed after the lock' : null;
  });

  const d3 = sandbox(log => { stale(log); }); cleanup.push(d3);
  fs.writeFileSync(path.join(d3, 'data', 'live_setlist.json'), JSON.stringify({ date: next.date, sids: [1, 2, 3], updated: 'x' }));
  const started = snapshotAt(d3, next.date + 'T09:00:00Z');
  check('a call is never re-made once the show has songs posted', () => {
    return byDate(started.log, next.date).snapAt !== 'OLD STAMP' ? 'the call was changed while the show was live' : null;
  });
}

console.log('\n— grading —');
{
  const gradedLive = before.entries.filter(e => e.graded && !e.backfill && e.res);
  const sample = gradedLive[gradedLive.length - 1];
  if (!sample) {
    console.log('  SKIP  no live-graded row to test with');
  } else {
    const twoDaysOn = new Date(Date.parse(sample.date + 'T00:00:00Z') + 2 * 864e5).toISOString().slice(0, 10) + 'T09:00:00Z';
    const weekOn = new Date(Date.parse(sample.date + 'T00:00:00Z') + 7 * 864e5).toISOString().slice(0, 10) + 'T09:00:00Z';

    const d4 = sandbox(log => { const e = byDate(log, sample.date); e.graded = false; delete e.res; }); cleanup.push(d4);
    const g = snapshotAt(d4, twoDaysOn);
    check('a finished show is graded and the day of grading is recorded', () => {
      const e = byDate(g.log, sample.date);
      if (!e.graded || !e.res) return 'not graded';
      if (e.res.hitOf !== sample.res.hitOf) return `graded ${e.res.hitOf}, the record says ${sample.res.hitOf}`;
      return e.gradedOn ? null : 'gradedOn was not recorded';
    });

    // a grade taken from a half-posted setlist: too few hits, graded the morning after
    const partial = log => { const e = byDate(log, sample.date); e.gradedOn = sample.date; e.res = Object.assign({}, e.res, { hitOf: 0, played: 3 }); };
    const d5 = sandbox(partial); cleanup.push(d5);
    const fixed = snapshotAt(d5, twoDaysOn);
    check('within three days, a grade is corrected when the setlist turns out different', () => {
      const e = byDate(fixed.log, sample.date);
      return e.res.hitOf !== sample.res.hitOf ? `still ${e.res.hitOf}, the full setlist gives ${sample.res.hitOf}` : null;
    });
    const d6 = sandbox(partial); cleanup.push(d6);
    const final = snapshotAt(d6, weekOn);
    check('after three days a grade is final', () => {
      return byDate(final.log, sample.date).res.hitOf !== 0 ? 'an old grade was changed' : null;
    });
    check('rows graded before this rule (no grading date) are never re-graded', () => {
      const d7 = sandbox(log => { const e = byDate(log, sample.date); delete e.gradedOn; e.res = Object.assign({}, e.res, { hitOf: 0 }); }); cleanup.push(d7);
      return byDate(snapshotAt(d7, twoDaysOn).log, sample.date).res.hitOf !== 0 ? 'an old-rule row was changed' : null;
    });
  }
}

console.log('\n— backtest —');
{
  // Learn from a short recent stretch only, so this takes seconds, not the full replay.
  const shows = JSON.parse(pageBefore.match(/id=['"]shows-data['"][^>]*>([\s\S]*?)<\/script>/)[1]);
  const since = shows[shows.length - 30].date, firstTest = shows[shows.length - 8].date;
  const corrOf = page => (page.match(/const CONTEXT_CORR = ([\s\S]*?);[ \t\r]*(?:\/\/[^\n]*)?\n/) || [null, 'missing'])[1];
  const files = dir => ['index.html', 'data/predictions_log.json'].map(f => fs.readFileSync(path.join(dir, f), 'utf8')).join('\u0000')
    + fs.readdirSync(path.join(dir, 'data')).sort().join(',');
  const run = (dir, args) => {
    execFileSync(process.execPath, ['backtest.js', '--quick', '--shows', '8', '--json', 'out.json', ...args],
      { cwd: dir, env: Object.assign({}, process.env, { CONTEXT_SINCE: since }), encoding: 'utf8' });
    return JSON.parse(fs.readFileSync(path.join(dir, 'out.json'), 'utf8'));
  };

  const d8 = sandbox(); cleanup.push(d8);
  const snap = files(d8);
  const honest = run(d8, []);
  check('by default the backtest learns its corrections only from shows before the test window', () => {
    if (honest.corrections !== `learned from shows before ${firstTest}`) return `reported: ${honest.corrections}`;
    const used = path.join(d8, '.backtest-cache', 'index.walkforward.html');
    if (!fs.existsSync(used)) return 'no walk-forward copy of the page was made';
    return corrOf(fs.readFileSync(used, 'utf8')) === corrOf(pageBefore) ? 'the copy carries the same corrections as the published page' : null;
  });
  check('a backtest leaves the real page and the data folder exactly as they were', () => {
    return files(d8) !== snap ? 'index.html or data/ changed' : null;
  });
  check('--in-sample scores the page as published, and says so', () => {
    const d9 = sandbox(); cleanup.push(d9);
    const o = run(d9, ['--in-sample']);
    return o.corrections !== 'as published (learned from every show, including the ones tested)' ? `reported: ${o.corrections}` : null;
  });
}

for (const d of cleanup) fs.rmSync(d, { recursive: true, force: true });
console.log(`\n${'='.repeat(58)}\n${pass} passed, ${fail} failed\n`);
process.exit(fail ? 1 : 0);
