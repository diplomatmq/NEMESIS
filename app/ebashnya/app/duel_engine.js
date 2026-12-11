// Runs the game's own fight engine (the <script id="logic"> block of public/index.html) for the duel server.
// stdin: {"mode":"fight","a":save,"b":save,"seed":n}, {"mode":"gr"|"wb","saves":[save,...],"b":bossLevel,"seed":n} or {"mode":"stats","saves":[save,...]}  ->  stdout: JSON
const fs = require('fs'), path = require('path');
const html = fs.readFileSync(path.join(__dirname, 'public', 'index.html'), 'utf8');
const m = /<script id="logic">([\s\S]*?)<\/script>/.exec(html);
if (!m) { process.stdout.write(JSON.stringify({ error: 'logic not found' })); process.exit(0); }
const L = new Function(m[1] + ';return Logic;')();
let raw = '';
process.stdin.on('data', d => raw += d);
process.stdin.on('end', () => {
  try {
    const q = JSON.parse(raw);
    const card = sv => { const s = L.duelHero(sv); return { hp: Math.round(s.hp), atk: Math.round(s.atk), def: Math.round(s.def), power: L.duelPower(s), s }; };
    if (q.mode === 'mkbot') {  // v342 admin test bots: [uid, level, cls, path index] -> a save of epic gear for that floor and skills laid out in order
      const out = (q.specs || []).slice(0, 60).map(([uid, lv, cls, pi]) => {
        lv = Math.max(1, Math.min(3000, lv | 0)); cls = L.CLASSES[cls] ? cls : 'knight';
        const rng = L.mulberry32((uid >>> 0) ^ 0x9e3779b9), il = L.grRoom(lv);
        const inv = L.SLOTS.map((s, k) => L.makeItem(rng, il, 3, null, k + 1, s)), eq = {}; inv.forEach(it => eq[it.slot] = it.uid);
        const P = L.PATHS[cls] || [], pa = P.length ? P[(pi | 0) % P.length] : null, sk = {}; let left = lv;
        for (const n of [...L.classSkills(cls), ...(pa ? Object.values(pa.nodes) : [])].filter(x => x && x.unlock <= lv)) { const k = Math.min(n.max, left); if (k > 0) { sk[n.id] = k; left -= k; } }
        sk.m_str = Math.max(0, left);
        return { uid, save: { v: 1, cls, path: pa ? pa.id : '', level: lv, xp: 0, gold: 0, room: il, maxCleared: il, inv, eq, skills: sk, uid: 20, st: { wins: 0, kills: 0, goldTotal: 0, items: 0 }, mats: { dust: 0, core: 0 }, bot: 1 } };
      });
      process.stdout.write(JSON.stringify({ bots: out }));
      return;
    }
    if (q.mode === 'stats') {
      process.stdout.write(JSON.stringify({ stats: q.saves.map(sv => { const c = card(sv); delete c.s; return c; }) }));
      return;
    }
    if (q.mode === 'gr') {     // a group against a boss: the heroes as their saves have them, one seed for everyone's replay
      const hs = q.saves.map(sv => L.duelHero(sv)), lvs = q.saves.map(sv => (sv.level | 0) || 1), b = q.b | 0, seed = q.seed | 0;
      const r = L.grFight(hs, b, seed, lvs);
      r.hs = hs; r.lvs = lvs; r.seed = seed; r.b = b;
      r.rewards = r.win ? L.grRewards(b, r.dmg, L.mulberry32((seed ^ 0x5bd1e995) >>> 0), r.eff) : null;
      process.stdout.write(JSON.stringify(r));
      return;
    }
    if (q.mode === 'wb') {     // v288 world boss: 8–10 heroes of a wide level range, the boss built for its own level
      const hs = q.saves.map(sv => L.duelHero(sv)), lvs = q.saves.map(sv => (sv.level | 0) || 1), b = q.b | 0, seed = q.seed | 0;
      const r = L.wbFight(hs, b, seed, lvs);
      r.hs = hs; r.lvs = lvs; r.seed = seed; r.b = b;
      r.rewards = r.win ? L.wbRewards(b, r.dmg, L.mulberry32((seed ^ 0x5bd1e995) >>> 0), lvs) : null;
      process.stdout.write(JSON.stringify(r));
      return;
    }
    const A = card(q.a), B = card(q.b);
    const r = L.duelFight(A.s, B.s, q.seed | 0);
    r.hs = [A.s, B.s];          // the player's screen replays the very same fight from these and the seed
    r.seed = q.seed | 0;
    delete A.s; delete B.s;
    r.stats = [A, B];
    process.stdout.write(JSON.stringify(r));
  } catch (e) { process.stdout.write(JSON.stringify({ error: String(e && e.message || e) })); }
});
