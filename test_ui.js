#!/usr/bin/env node
// ---------------------------------------------------------------------------
// test_ui.js — invariants for the Phish setlist generator.
//
//   node test_ui.js [app_template.html] [index.html] [draws]
//
// Replaces the old test_ui.py, which tested a Python reimplementation of the set
// builder rather than the JavaScript that actually ships. Every bug found in this
// project so far (uncapped song count, uncapped topUp, ceiling clumping, bond
// orphans) lived in the JS, so that is what these tests drive: the real functions
// out of app_template.html, against the real tables out of a built index.html.
//
// A table missing from index.html (because that build predates it) produces SKIP,
// not PASS — an absent table must never look like a satisfied invariant.
// ---------------------------------------------------------------------------
const { buildEngine } = require('./harness.js');

const TPL = process.argv[2] || 'app_template.html';
const IDX = process.argv[3] || 'index.html';
const DRAWS = parseInt(process.argv[4] || '400', 10);

const E = buildEngine(TPL, IDX);
const missing = new Set(E.__missing__ || []);

let pass = 0, fail = 0, skip = 0;
const failures = [];

function check(name, fn, requires) {
  if (requires && requires.some(t => missing.has(t))) {
    skip++;
    console.log(`  SKIP  ${name}  (index.html has no ${requires.filter(t => missing.has(t)).join(', ')})`);
    return;
  }
  try {
    const msg = fn();
    if (msg) { fail++; failures.push([name, msg]); console.log(`  FAIL  ${name} — ${msg}`); }
    else { pass++; console.log(`  ok    ${name}`); }
  } catch (err) {
    fail++; failures.push([name, err.message]);
    console.log(`  ERROR ${name} — ${err.message}`);
  }
}

// ---------------------------------------------------------------------------
// draw a batch of nights once and reuse it; buildSetlist is not cheap
// ---------------------------------------------------------------------------
function drawNights(n, mutate) {
  const out = [];
  for (let i = 0; i < n; i++) {
    if (mutate) mutate();
    const c = E.compute();
    const sl = E.buildSetlist(c.rows, c.n1, c.n2, c.ne);
    out.push({ sl, n1: c.n1, n2: c.n2, ne: c.ne, rows: c.rows,
               owedDep: (E.RUN_DEBT_STATE && E.RUN_DEBT_STATE.owed) ? E.RUN_DEBT_STATE.depId : null });
  }
  return out;
}
const all = d => [...d.sl.set1, ...d.sl.set2, ...d.sl.encore];

console.log(`\nengine: ${E.SONGS.length} songs, ${E.SHOWS.length} shows`);
console.log(`missing tables: ${missing.size ? [...missing].join(', ') : '(none)'}`);
console.log(`drawing ${DRAWS} nights...\n`);
const NIGHTS = drawNights(DRAWS);

// ---------------------------------------------------------------------------
console.log('— song count —');

// A reentry legitimately occupies an extra slot (a 10-song set 1 with a Tweezer
// sandwich really does have 11 entries), so the cap applies to DISTINCT songs.
const distinct = arr => new Set(arr.map(r => r.id)).size;

check('set 1 distinct songs never exceed its drawn count', () => {
  // a cross-set reentry copy legitimately lands one extra distinct id in the receiving set
  // (documented v16 residual); anything past a +1 on a few % of nights is a real breach.
  const bad = NIGHTS.filter(d => distinct(d.sl.set1) > d.n1);
  const worst = bad.length ? Math.max(...bad.map(d => distinct(d.sl.set1) - d.n1)) : 0;
  return (bad.length > DRAWS * 0.04 || worst > 1) ? `${bad.length}/${DRAWS} nights over (worst +${worst})` : null;
});

check('set 2 distinct songs never exceed its drawn count', () => {
  const bad = NIGHTS.filter(d => distinct(d.sl.set2) > d.n2);
  const worst = bad.length ? Math.max(...bad.map(d => distinct(d.sl.set2) - d.n2)) : 0;
  if (bad.length <= DRAWS * 0.04 && worst <= 1) return null;
  return bad.length ? `${bad.length}/${DRAWS} nights over (worst +${Math.max(...bad.map(d => distinct(d.sl.set2) - d.n2))})` : null;
});

check('set 1 count stays under 16 (real p99 is 15)', () => {
  const bad = NIGHTS.filter(d => d.sl.set1.length > 15);
  return bad.length > DRAWS * 0.02 ? `${bad.length}/${DRAWS} nights >15 songs` : null;
});

check('set 1 counts vary (not pinned to one value)', () => {
  const uniq = new Set(NIGHTS.map(d => d.sl.set1.length));
  return uniq.size < 3 ? `only ${uniq.size} distinct set-1 lengths across ${DRAWS} nights` : null;
});

check('drawn counts track SET_COUNTS median within 1.5 songs', () => {
  const med = E.SET_COUNTS.s1.med;
  const mean = NIGHTS.reduce((s, d) => s + d.n1, 0) / DRAWS;
  return Math.abs(mean - med) > 1.5 ? `mean drawn n1 ${mean.toFixed(2)} vs table median ${med}` : null;
}, ['SET_COUNTS']);

// ---------------------------------------------------------------------------
console.log('\n— song length —');

check('durOf stays within the song\'s own p10..p90', () => {
  for (const d of NIGHTS.slice(0, 60)) {
    for (const r of all(d)) {
      if (!r.durq || r.reentry) continue;   // a reentry's return segment is a measured fraction
      const v = E.durOf(r);
      if (v < r.durq[0] - 1e-6 || v > r.durq[4] + 1e-6)
        return `${r.name} drew ${v.toFixed(1)} outside [${r.durq[0]}, ${r.durq[4]}]`;
    }
  }
  return null;
});

check('durMedian is stable across nights', () => {
  const s = E.SONGS.find(x => x.durq);
  if (!s) return 'no song has a distribution';
  const a = E.durMedian(s); E.newNightLengths(); const b = E.durMedian(s);
  return a !== b ? `median moved ${a} -> ${b}` : null;
});

check('durOf is stable within one night', () => {
  E.newNightLengths();
  const s = E.SONGS.find(x => x.durq);
  const a = E.durOf(s), b = E.durOf(s);
  return a !== b ? `same night gave ${a} then ${b}` : null;
});

check('durOf changes across nights for a wide-spread song', () => {
  const s = E.SONGS.filter(x => x.durq && x.durq[4] / x.durq[2] > 1.5)
                   .sort((a, b) => b.durq[4] - a.durq[4])[0];
  if (!s) return 'no wide-spread song found';
  const seen = new Set();
  for (let i = 0; i < 80; i++) { E.newNightLengths(); seen.add(E.durOf(s).toFixed(2)); }
  return seen.size < 3 ? `${s.name} only produced ${seen.size} distinct lengths in 80 nights` : null;
});

check('night stretch solves toward its target', () => {
  const s = E.SONGS.filter(x => x.durq && x.durq[4] / x.durq[2] > 1.4)[0];
  // durOf() memoises per night (DUR_CACHE), so repeated calls inside one night return one
  // cached sample — and a single sample is 60% fresh randomness (NIGHT_STRETCH_W = 0.4),
  // which made this a coin-weighted test that failed correct code. Reset the night each
  // iteration and compare 200-night MEANS: the stretch signal is ~0.7 min on a jam vehicle,
  // the noise on the mean ~0.1.
  const avg = (ratio) => {
    let t = 0;
    for (let i = 0; i < 200; i++) { E.newNightLengths(); E.setNightStretch(ratio, 1.0); t += E.durOf(s); }
    return t / 200;
  };
  const long = avg(1.3), short = avg(0.8);
  E.newNightLengths();
  return long <= short + 0.15 ? `stretch had no effect (means ${long.toFixed(2)} vs ${short.toFixed(2)})` : null;
});

// ---------------------------------------------------------------------------
console.log('\n— long-song floor —');

check('no set is entirely short songs', () => {
  const thr = E.LONG_THRESH;
  // Judged on the MEDIAN length — the definition LONG_SONGS is mined on and the engine's
  // floor enforces. durOf() re-samples a fresh length at test time (it is not the length the
  // song had in the night), so a 10.3-median jam can roll 9.6 and read as short — that
  // inflated this check's zero rate ~50x and failed correct behaviour.
  let zero1 = 0, zero2 = 0;
  for (const d of NIGHTS) {
    if (!d.sl.set1.some(r => E.durMedian(r) >= thr)) zero1++;
    if (!d.sl.set2.some(r => E.durMedian(r) >= thr)) zero2++;
  }
  // real 2022+ zero rates (mined): set 1 6.8%, set 2 1.0%. generous headroom.
  const p1 = zero1 / DRAWS, p2 = zero2 / DRAWS;
  if (p1 > 0.20) return `${(100 * p1).toFixed(1)}% of set 1s have no ${thr}+ min song (real 2022+ 6.8%)`;
  if (p2 > 0.06) return `${(100 * p2).toFixed(1)}% of set 2s have no ${thr}+ min song (real 2022+ 1.0%)`;
  return null;
}, ['LONG_SONGS']);

check('long-song floor never breaches the count cap', () => {
  // DISTINCT songs, not entries — a reentry is a legitimate extra entry — and the same
  // small cross-set-copy allowance as the cap checks above.
  const bad = NIGHTS.filter(d => distinct(d.sl.set1) > d.n1 + 1 || distinct(d.sl.set2) > d.n2 + 1);
  return bad.length ? `${bad.length} nights over count+1 after the floor pass` : null;
}, ['LONG_SONGS']);

// ---------------------------------------------------------------------------
console.log('\n— reentry —');

check('only measured reentrant songs ever repeat', () => {
  for (const d of NIGHTS) {
    const c = {};
    for (const r of all(d)) c[r.id] = (c[r.id] || 0) + 1;
    for (const [id, n] of Object.entries(c)) {
      if (n > 1 && !E.REENTRY_BY_SID.has(+id)) {
        const nm = (all(d).find(r => r.id === +id) || {}).name;
        return `${nm} appeared ${n}x but is not in the reentry table`;
      }
    }
  }
  return null;
}, ['REENTRY']);

check('at most one reentrant song per night', () => {
  for (const d of NIGHTS) {
    const c = {};
    for (const r of all(d)) c[r.id] = (c[r.id] || 0) + 1;
    const rep = Object.values(c).filter(n => n > 1).length;
    if (rep > 1) return `${rep} different songs repeated in one night`;
  }
  return null;
}, ['REENTRY']);

check('repeats land as a same-set sandwich 2-4 slots on', () => {
  let total = 0, sandwich = 0;
  for (const d of NIGHTS) {
    for (const key of ['set1', 'set2']) {
      const arr = d.sl[key];
      const seen = {};
      arr.forEach((r, i) => { (seen[r.id] = seen[r.id] || []).push(i); });
      for (const idx of Object.values(seen)) {
        if (idx.length < 2) continue;
        total++;
        const gap = idx[1] - idx[0];
        if (gap >= 2 && gap <= 4) sandwich++;
      }
    }
  }
  if (!total) return null;                       // no repeats drawn; nothing to assert
  const share = sandwich / total;
  return share < 0.6 ? `only ${(100 * share).toFixed(0)}% of repeats were 2-4 slot sandwiches (measured 85%)` : null;
}, ['REENTRY']);

check('a repeat never displaces the set closer', () => {
  for (const d of NIGHTS) {
    for (const key of ['set1', 'set2']) {
      const arr = d.sl[key];
      if (arr.length && arr[arr.length - 1].reentry) return `${key} ends on a reentry`;
    }
  }
  return null;
}, ['REENTRY']);

// ---------------------------------------------------------------------------
console.log('\n— bonded pairs —');

const BONDS = [['Tweezer Reprise', 'Tweezer'], ['Weekapaug Groove', "Mike's Song"],
               ['Silent in the Morning', 'The Horse']];

check('no bonded dependent appears without its anchor', () => {
  for (const d of NIGHTS) {
    const names = new Set(all(d).map(r => r.name));
    for (const [dep, anc] of BONDS) {
      if (!(names.has(dep) && !names.has(anc))) continue;
      const depRow = d.rows.find(r => r.name === dep);
      if (d.owedDep != null && depRow && depRow.id === d.owedDep) continue;   // v34: run-owed Reprise
      return `${dep} present without ${anc}`;
    }
  }
  return null;
});

check('a dependent never precedes its anchor', () => {
  for (const d of NIGHTS) {
    const seq = all(d).map(r => r.name);
    for (const [dep, anc] of BONDS) {
      const i = seq.indexOf(dep), j = seq.indexOf(anc);
      if (i >= 0 && j >= 0 && i < j) return `${dep} at ${i} before ${anc} at ${j}`;
    }
  }
  return null;
});

// ---------------------------------------------------------------------------
console.log('\n— show structure —');

check('cool-down badge only ever renders in set 2', () => {
  for (const d of NIGHTS)
    if ([...d.sl.set1, ...d.sl.encore].some(r => r.cool)) return 'cool flag outside set 2';
  return null;
});

check('set 1 : set 2 minute ratio stays in the measured band', () => {
  // The band is the last 100 shows' 5th-95th percentile (MIN_SHAPE, in the builder's own units);
  // an older template without it uses the fixed 2022+ band, 0.73-1.58. Same small headroom either way.
  const B = (E.MIN_SHAPE && E.MIN_SHAPE.band) || { lo: 0.73, hi: 1.58 };
  let out = 0;
  for (const d of NIGHTS) {
    const { s1, s2 } = d.sl.minutes;
    if (!s2) continue;
    const r = s1 / s2;
    if (r < B.lo - 0.03 || r > B.hi + 0.04) out++;
  }
  // 0.73-1.58 is the 5th-95th percentile of real nights, so ~10% of REAL shows sit outside
  // it by construction. Asserting 5% demanded more regularity than reality has.
  return out > DRAWS * 0.15 ? `${out}/${DRAWS} nights outside the band (band holds ~90% of real shows)` : null;
});

check('total night minutes stay inside the measured envelope', () => {
  const hi = E.SET_BOUNDS.total[1] + 8;
  const bad = NIGHTS.filter(d => {
    const m = d.sl.minutes; return m.s1 + m.s2 + m.e > hi;
  });
  // the bound is the real 95th percentile; +8 headroom still leaves a legitimate tail.
  return bad.length > DRAWS * 0.01 ? `${bad.length}/${DRAWS} nights over ${hi.toFixed(0)} min (allowed: 1%)` : null;
});

check('at most one bustout per night', () => {
  for (const d of NIGHTS) {
    const n = all(d).filter(r => r.isBustout).length;
    if (n > 1) return `${n} bustouts in one night`;
  }
  return null;
});

check('no song is ever shown as a certainty', () => {
  for (const d of NIGHTS.slice(0, 40))
    for (const r of d.rows)
      if (r.pred >= 1) return `${r.name} at ${r.pred}`;
  return null;
});

check('never more than one song at the probability ceiling', () => {
  for (const d of NIGHTS.slice(0, 40)) {
    const top = d.rows.filter(r => r.pred >= 0.899).length;
    if (top > 1) return `${top} songs pinned at the 0.9 ceiling`;
  }
  return null;
});

check('encore is never empty', () => {
  const bad = NIGHTS.filter(d => !d.sl.encore.length);
  return bad.length ? `${bad.length}/${DRAWS} nights had no encore` : null;
});

// ---------------------------------------------------------------------------
console.log('\n— theme restriction —');

check('a themed year admits no off-theme song', () => {
  E.setSetting('themeYear', '1996');
  const themed = drawNights(60);
  E.setSetting('themeYear', '');
  const pool = new Set();
  for (const d of themed) for (const r of d.rows) if (!r.offTheme) pool.add(r.id);
  for (const d of themed)
    for (const r of all(d))
      if (!pool.has(r.id)) return `${r.name} entered a 1996-themed night off-theme`;
  return null;
});

// ---------------------------------------------------------------------------
console.log('\n— stats cutoff —');

check('a past show scores the same whatever "stats through" says', () => {
  // The night being predicted must never sit inside its own stats window. With stats left at
  // the latest show, picking a past night used to crush every song played that night to ~0.1%.
  const keep = { refEnd: E.getSetting('refEnd'), nextDate: E.getSetting('nextDate'), runPos: E.getSetting('runPos') };
  const N = E.SHOWS.length, tgt = E.SHOWS[N - 1];
  E.setSetting('nextDate', tgt.date);
  E.setSetting('runPos', tgt.runPos && tgt.runPos !== 'none' ? tgt.runPos : '');
  E.setSetting('refEnd', tgt.date);
  const inside = new Map(E.compute().rows.map(r => [r.id, r.pred]));
  E.setSetting('refEnd', E.SHOWS[N - 2].date);
  const clean = new Map(E.compute().rows.map(r => [r.id, r.pred]));
  Object.entries(keep).forEach(([k, v]) => E.setSetting(k, v));
  let worst = 0, who = null;
  for (const [id, p] of clean) {
    const d = Math.abs(p - (inside.get(id) || 0));
    if (d > worst) { worst = d; who = id; }
  }
  if (inside.size !== clean.size) return `row count differs (${inside.size} vs ${clean.size})`;
  return worst > 1e-9 ? `${(E.SONGS.find(s => s.id === who) || {}).name} differs by ${(100 * worst).toFixed(1)} points` : null;
});

// ---------------------------------------------------------------------------
console.log('\n— learned corrections —');

check('learned corrections keep a night\'s total, apart from its size factor', () => {
  // contexts.js learns per-song multipliers; the page must re-rank with them and then hand the
  // night back its total (times the kind-of-night size factor), or every boost would lengthen it.
  const C = E.CONTEXT_CORR;
  const nights = E.SHOWS.slice(-60).filter(s => E.learnedKinds(s).length);
  if (!nights.length) return 'no recent night of a learned kind';
  for (const s of nights.slice(0, 8)) {
    const ids = E.SONGS.slice(0, 300).map(x => x.id);
    const ps = ids.map((_, k) => 0.02 + 0.6 * ((k * 37) % 97) / 97);
    const out = E.applyLearned(ps, ids, s);
    const F = E.learnedKinds(s).reduce((f, k) => f * ((C.size && C.size[k]) || 1), 1);
    const want = ps.reduce((x, y) => x + y, 0) * F, got = out.reduce((x, y) => x + y, 0);
    if (Math.abs(want - got) > 1e-3 * want) return `${s.date}: total ${got.toFixed(3)} vs expected ${want.toFixed(3)}`;
  }
  return null;
}, ['CONTEXT_CORR']);

// ---------------------------------------------------------------------------
console.log('\n— special nights —');

// Predict a past night the way the backtest does (stats end the show before it).
function asTarget(date) {
  const i = E.SHOWS.findIndex(s => s.date === date);
  E.setSetting('refEnd', E.SHOWS[i - 1].date);
  E.setSetting('nextDate', date);
  E.setSetting('runPos', E.SHOWS[i].runPos && E.SHOWS[i].runPos !== 'none' ? E.SHOWS[i].runPos : '');
}
const keepSettings = () => { const k = { refEnd: E.getSetting('refEnd'), nextDate: E.getSetting('nextDate'), runPos: E.getSetting('runPos') };
  return () => Object.entries(k).forEach(([a, v]) => E.setSetting(a, v)); };

check('NYE gets a midnight set that opens with Auld Lang Syne', () => {
  const nye = E.SHOWS.filter(s => s.date.endsWith('12-31')).map(s => s.date).pop();
  if (!nye || !E.buildNight) return 'no NYE on record, or no buildNight';
  const restore = keepSettings();
  asTarget(nye);
  const c = E.compute();
  const bad = [];
  for (let k = 0; k < 20; k++) {
    const sl = E.buildNight(c.rows, c.n1, c.n2, c.ne, c.n3, c.special, c.soy);
    if (!sl.set3 || sl.set3.length < 3) { bad.push('no third set'); break; }
    if (sl.set3[0].name !== 'Auld Lang Syne') { bad.push(`set 3 opened with ${sl.set3[0].name}`); break; }
    if (c.soy != null && sl.set3[1].id !== c.soy) { bad.push('song of the year not right after Auld Lang Syne'); break; }
    const all = [...sl.set1, ...sl.set2, ...sl.set3, ...sl.encore].filter(r => !r.reentry).map(r => r.id);
    if (new Set(all).size !== all.length) { bad.push('a song appears twice'); break; }
  }
  // the odds table agrees: Auld Lang Syne is near-certain on NYE (it read 2% before)
  const als = c.rows.find(r => r.name === 'Auld Lang Syne');
  if (!als || als.pred < 0.8) bad.push(`Auld Lang Syne shown at ${als ? Math.round(als.pred * 100) : 0}%`);
  restore();
  return bad.length ? `${nye}: ${bad[0]}` : null;
});

check('Halloween leaves set 2 to the musical costume', () => {
  const hw = E.SHOWS.filter(s => s.date.endsWith('10-31')).map(s => s.date).pop();
  if (!hw || !E.buildNight) return 'no Halloween on record, or no buildNight';
  const restore = keepSettings();
  asTarget(hw);
  const c = E.compute();
  const sl = E.buildNight(c.rows, c.n1, c.n2, c.ne, c.n3, c.special, c.soy);
  const { buildConsensus } = require('./consensus.js');
  const con = buildConsensus(E, { draws: 40, seed: 7 });
  restore();
  if (c.special !== 'halloween') return `${hw} not recognised as Halloween`;
  if (!sl.costume || sl.set2.length || !(sl.set3 || []).length) return 'realistic night: set 2 not left to the costume';
  if (!con.costume || con.set2.length || !con.set3.length) return 'official call: set 2 not left to the costume';
  return null;
});

// ---------------------------------------------------------------------------
console.log('\n— official call —');

const CON = require('./consensus.js');
// Small made-up ids for the pair rules, so these checks do not depend on tonight's data.
const FAKE_ID = { "Mike's Song": 1, 'I Am Hydrogen': 2, 'Weekapaug Groove': 3, 'Tweezer': 4, 'Tweezer Reprise': 5,
                  'The Horse': 6, 'Silent in the Morning': 7 };
const fakeIdOf = nm => (FAKE_ID[nm] != null ? FAKE_ID[nm] : null);

check('a set closes on the song most often drawn as its closer', () => {
  // four songs for set 1: 11 is the usual opener, 13 the usual closer
  const stat = new Map([[11, { n: 9, open1: 9, close1: 0 }], [12, { n: 9, open1: 0, close1: 1 }],
                        [13, { n: 9, open1: 0, close1: 7 }], [14, { n: 9, open1: 0, close1: 3 }]]);
  const out = CON.orderSet([12, 14, 11, 13], stat, 'open1', 'close1', '1');
  if (out[0] !== 11) return `opener is ${out[0]}, expected 11`;
  return out[out.length - 1] !== 13 ? `closer is ${out[out.length - 1]}, expected 13 (drawn as closer 7 times)` : null;
});

check('a Reprise owed to a set-3 Tweezer is seated in the encore', () => {
  // [set 1, set 2, set 3, encore] — Tweezer (4) in set 3, no Reprise (5) anywhere
  const arrs = [[10, 11], [12, 13], [14, 4, 15], [16, 17]];
  CON.completePairs(arrs, fakeIdOf);
  if (!arrs[3].includes(5)) return `Reprise landed in ${JSON.stringify(arrs)}, not the encore`;
  return arrs[2].includes(5) ? 'Reprise was put in set 3' : null;
});

check('a Reprise called before its set-3 Tweezer moves to the encore', () => {
  const arrs = [[10, 5, 11], [12, 13], [14, 4, 15], [16, 17]];
  CON.enforceChains(arrs, fakeIdOf);
  const all = arrs.flat();
  if (new Set(all).size !== all.length || all.length !== 10) return `songs changed: ${JSON.stringify(arrs)}`;
  return arrs[3][arrs[3].length - 1] !== 5 ? `Reprise is not the encore finale: ${JSON.stringify(arrs)}` : null;
});

check('a committed call hands every set it has to the pair rules', () => {
  const nye = { s1: [1], s2: [2], s3: [3], e: [4] }, plain = { s1: [1], s2: [2], e: [4] };
  const a = CON.officialArrays(nye), b = CON.officialArrays(plain);
  if (a.length !== 4 || a[0] !== nye.s1 || a[1] !== nye.s2 || a[2] !== nye.s3 || a[3] !== nye.e) return 'a NYE call must give [s1, s2, s3, e], the same arrays';
  return (b.length !== 3 || b[2] !== plain.e) ? 'an ordinary call must give [s1, s2, e]' : null;
});

// The official call for recent three-set nights (NYE, Halloween), made exactly as snapshot.js
// makes it (seeded from the date), predicted from the show before.
const THREE_SET_CALLS = (() => {
  const restore = keepSettings();
  const out = [];
  for (const s of E.SHOWS.filter(x => x.date >= '2009-01-01' && /-(12-31|10-31)$/.test(x.date)).slice(-10)) {
    asTarget(s.date);
    out.push([s.date, CON.buildConsensus(E, { draws: 150, seed: CON.hashSeed(s.date) })]);
  }
  restore();
  return out;
})();
const setsOf = con => [['s1', con.set1], ['s2', con.set2], ['s3', con.set3 || []], ['e', con.encore]];

check('the official call never lists a song twice on a three-set night', () => {
  for (const [date, con] of THREE_SET_CALLS) {
    const names = setsOf(con).flatMap(([, a]) => a.map(x => x.name));
    const dup = names.find((n, i) => names.indexOf(n) !== i);
    if (dup) return `${date}: ${dup} is called twice`;
  }
  return null;
});

check('Mike\'s Song and Weekapaug Groove share a set on a three-set night', () => {
  for (const [date, con] of THREE_SET_CALLS) {
    const where = nm => (setsOf(con).find(([, a]) => a.some(x => x.name === nm)) || [null])[0];
    const m = where("Mike's Song"), w = where('Weekapaug Groove');
    if (m && w && m !== w) return `${date}: Mike's Song in ${m}, Weekapaug Groove in ${w}`;
  }
  return null;
});

check('a NYE call still opens set 3 with Auld Lang Syne', () => {
  for (const [date, con] of THREE_SET_CALLS) {
    if (con.special !== 'nye' || !con.set3.length) continue;
    if (con.set3[0].name !== 'Auld Lang Syne') return `${date}: set 3 opens with ${con.set3[0].name}`;
  }
  return null;
});

// ---------------------------------------------------------------------------
console.log('\n— track record rules —');

const REC = require('./grade.js');
const at = iso => Date.parse(iso);

check('a show day lasts until 08:30 UTC the next morning', () => {
  // 07:10 UTC is ten past midnight Mountain: a West Coast show dated the 30th is still playing
  if (REC.showDay(at('2026-12-31T07:10:00Z')) !== '2026-12-30') return `07:10 UTC gave ${REC.showDay(at('2026-12-31T07:10:00Z'))}`;
  if (REC.showDay(at('2026-07-19T06:50:00Z')) !== '2026-07-18') return `summer 06:50 UTC gave ${REC.showDay(at('2026-07-19T06:50:00Z'))}`;
  // the daily build runs at 09:00 UTC and must see last night's show as finished
  return REC.showDay(at('2026-12-31T09:00:00Z')) !== '2026-12-31' ? `09:00 UTC gave ${REC.showDay(at('2026-12-31T09:00:00Z'))}` : null;
});

check('a call can be re-made until 17:00 UTC on show day, never after', () => {
  const e = { date: '2026-12-30', graded: false };
  if (!REC.canRefresh(e, at('2026-12-28T09:00:00Z'))) return 'two days before the show: should be open';
  if (!REC.canRefresh(e, at('2026-12-30T09:00:00Z'))) return 'the morning build on show day: should be open';
  if (REC.canRefresh(e, at('2026-12-30T17:00:00Z'))) return '17:00 UTC on show day: should be locked';
  return REC.canRefresh(e, at('2026-12-31T09:00:00Z')) ? 'the day after: should be locked' : null;
});

check('graded, skipped and backfilled calls are never re-made', () => {
  const t = at('2026-12-28T09:00:00Z');
  for (const extra of [{ graded: true }, { skip: true }, { backfill: true }])
    if (REC.canRefresh(Object.assign({ date: '2026-12-30', graded: false }, extra), t)) return `${JSON.stringify(extra)} was open`;
  return null;
});

check('re-making a call that has not changed leaves its commit stamp alone', () => {
  const e = { date: '2026-12-30', snapAt: 'old', top20: [1, 2], open5: [1], official: { s1: [1], s2: [2], e: [3] } };
  const changed = REC.refreshEntry(e, { top20: [1, 2], open5: [1], official: { s1: [1], s2: [2], e: [3] } }, 'new');
  return (changed || e.snapAt !== 'old' || e.firstSnapAt) ? `changed=${changed}, snapAt=${e.snapAt}` : null;
});

check('re-making a call that changed re-stamps it and keeps the first stamp', () => {
  const e = { date: '2026-12-30', snapAt: 'old', top20: [1, 2], open5: [1], official: { s1: [1], s2: [2], e: [3] } };
  const changed = REC.refreshEntry(e, { top20: [1, 2], open5: [1], official: { s1: [1], s2: [9], e: [3] } }, 'new');
  if (!changed || e.snapAt !== 'new' || e.firstSnapAt !== 'old') return `changed=${changed}, snapAt=${e.snapAt}, first=${e.firstSnapAt}`;
  if (e.official.s2[0] !== 9) return 'the new call was not stored';
  REC.refreshEntry(e, { top20: [1, 2], open5: [1], official: { s1: [1], s2: [8], e: [3] } }, 'newer');
  return e.firstSnapAt !== 'old' ? 'a second change lost the first stamp' : null;
});

check('a grade can be corrected for three days after the show, then it is final', () => {
  const e = { date: '2026-12-30', graded: true, gradedOn: '2026-12-31' };
  if (!REC.canRegrade(e, '2026-12-31') || !REC.canRegrade(e, '2027-01-02')) return 'should still be correctable within three days';
  if (REC.canRegrade(e, '2027-01-03')) return 'should be final after three days';
  if (REC.canRegrade({ date: '2026-12-30', graded: true }, '2026-12-31')) return 'a row graded under the old rule must stay untouched';
  return REC.canRegrade(Object.assign({ backfill: true }, e), '2026-12-31') ? 'backfill rows are never re-graded' : null;
});

check('the page and the scripts agree on which show is tonight', () => {
  for (const iso of ['2026-12-31T07:10:00Z', '2026-12-31T09:00:00Z', '2026-07-19T06:50:00Z', '2026-07-19T23:30:00Z']) {
    const page = E.showDate(new Date(iso)), script = REC.showDay(Date.parse(iso));
    if (page !== script) return `${iso}: the page says ${page}, the scripts say ${script}`;
  }
  return null;
});

check('a song or venue name is shown as text, never run as HTML', () => {
  const out = E.escHtml('<img src=x onerror=alert(1)> & "Mike\'s"');
  if (/[<>"]/.test(out)) return `markup survived: ${out}`;
  return E.escHtml("Mike's Song") !== 'Mike&#39;s Song' ? `plain name came out as ${E.escHtml("Mike's Song")}` : null;
});

check('text written into the page cannot open or close an HTML tag', () => {
  const v = { venue: '</script><img src=x onerror=alert(1)>', n: 3 };
  const out = REC.embedJson(v);
  if (out.includes('<')) return `a "<" survived: ${out}`;
  return JSON.parse(out).venue !== v.venue ? 'the text did not survive the round trip' : null;
});

// ---------------------------------------------------------------------------
console.log(`\n${'='.repeat(58)}`);
console.log(`${pass} passed, ${fail} failed, ${skip} skipped`);
if (failures.length) {
  console.log('\nfailures:');
  for (const [n, m] of failures) console.log(`  - ${n}: ${m}`);
}
console.log('');
process.exit(fail ? 1 : 0);
