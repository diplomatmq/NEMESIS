// v384: the duel engine kept running — the game's logic is read and compiled once, then one JSON question per line, one answer per line.
// Duels, strength cards, group and world bosses; only the admin's test bots (mkbot) still start duel_engine.js.
const fs = require('fs'), path = require('path'), readline = require('readline');
const html = fs.readFileSync(path.join(__dirname, 'public', 'index.html'), 'utf8');
const m = /<script id="logic">([\s\S]*?)<\/script>/.exec(html);
const L = m ? new Function(m[1] + ';return Logic;')() : null;
const card = sv => { const s = L.duelHero(sv); return { hp: Math.round(s.hp), atk: Math.round(s.atk), def: Math.round(s.def), power: L.duelPower(s), s }; };
function answer(q) {
  if (!L) return { error: 'logic not found' };
  if (q.mode === 'stats') return { stats: q.saves.map(sv => { const c = card(sv); delete c.s; return c; }) };
  if (q.mode === 'fight') {
    const A = card(q.a), B = card(q.b);
    const r = L.duelFight(A.s, B.s, q.seed | 0);
    r.hs = [A.s, B.s]; r.seed = q.seed | 0;
    delete A.s; delete B.s; r.stats = [A, B];
    return r;
  }
  if (q.mode === 'gr') {     // a group against a boss (as duel_engine.js)
    const hs = q.saves.map(sv => L.duelHero(sv)), lvs = q.saves.map(sv => (sv.level | 0) || 1), b = q.b | 0, seed = q.seed | 0;
    const r = L.grFight(hs, b, seed, lvs);
    r.hs = hs; r.lvs = lvs; r.seed = seed; r.b = b;
    r.rewards = r.win ? L.grRewards(b, r.dmg, L.mulberry32((seed ^ 0x5bd1e995) >>> 0), r.eff) : null;
    return r;
  }
  if (q.mode === 'wb') {     // the world boss (as duel_engine.js)
    const hs = q.saves.map(sv => L.duelHero(sv)), lvs = q.saves.map(sv => (sv.level | 0) || 1), b = q.b | 0, seed = q.seed | 0;
    const r = L.wbFight(hs, b, seed, lvs);
    r.hs = hs; r.lvs = lvs; r.seed = seed; r.b = b;
    r.rewards = r.win ? L.wbRewards(b, r.dmg, L.mulberry32((seed ^ 0x5bd1e995) >>> 0), lvs) : null;
    return r;
  }
  return { error: 'mode' };
}
readline.createInterface({ input: process.stdin }).on('line', line => {
  let out;
  try { out = answer(JSON.parse(line)); } catch (e) { out = { error: String(e && e.message || e) }; }
  process.stdout.write(JSON.stringify(out) + '\n');
});
