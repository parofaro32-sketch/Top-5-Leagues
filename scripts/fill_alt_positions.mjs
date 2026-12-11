#!/usr/bin/env node
/**
 * Fetch actual secondary positions from Transfermarkt (via transfermarkt-api.fly.dev)
 * for all players in bundled league JSON files and free_agents.json.
 *
 * Usage:
 *   node scripts/fill_alt_positions.mjs            # fetch + apply
 *   node scripts/fill_alt_positions.mjs --apply    # apply from cache only
 *   node scripts/fill_alt_positions.mjs --dry-run  # fetch but don't write JSON files
 *
 * Cache: data/bundled/alt_positions_cache.jsonl (resumable)
 */
import fs from 'fs';
import path from 'path';

const ROOT = process.cwd();
const LEAGUES_DIR = path.join(ROOT, 'data/bundled/leagues');
const FREE_AGENTS = path.join(ROOT, 'data/bundled/free_agents.json');
const CACHE_FILE = path.join(ROOT, 'data/bundled/alt_positions_cache.jsonl');
const REPORT_FILE = path.join(ROOT, 'data/bundled/alt_positions_report.json');

const APPLY_ONLY = process.argv.includes('--apply');
const DRY_RUN = process.argv.includes('--dry-run');
const CONCURRENCY = Number(process.env.CONCURRENCY || 4);
const DELAY_MS = Number(process.env.DELAY_MS || 180);

const TM_MAP = {
  'Goalkeeper': 'GK',
  'Centre-Back': 'CB',
  'Left-Back': 'LB',
  'Right-Back': 'RB',
  'Defensive Midfield': 'CDM',
  'Central Midfield': 'CM',
  'Attacking Midfield': 'CAM',
  'Left Midfield': 'LM',
  'Right Midfield': 'RM',
  'Left Winger': 'LW',
  'Right Winger': 'RW',
  'Centre-Forward': 'CF',
  'Second Striker': 'SS',
  'Left Wing-Back': 'LWB',
  'Right Wing-Back': 'RWB',
  // sometimes seen
  'Sweeper': 'CB',
  'N/A': null,
};

function mapTmPos(name) {
  if (!name) return null;
  const s = String(name).trim();
  if (TM_MAP[s] !== undefined) return TM_MAP[s];
  // fallback: return as-is if looks like a code
  if (/^[A-Z]{2,3}$/.test(s)) return s;
  return null;
}

function stripAccents(s) {
  return String(s || '').normalize('NFKD').replace(/[\u0300-\u036f]/g, '');
}
function normName(s) {
  return stripAccents(s).toLowerCase().replace(/[^a-z0-9\s]/g, ' ').replace(/\s+/g, ' ').trim();
}
function tokens(s) {
  return new Set(normName(s).split(' ').filter(Boolean));
}
function jaccard(a, b) {
  const A = tokens(a), B = tokens(b);
  if (!A.size || !B.size) return 0;
  let inter = 0;
  for (const t of A) if (B.has(t)) inter++;
  return inter / (A.size + B.size - inter);
}
function nameScore(query, candidate) {
  const nq = normName(query);
  const nc = normName(candidate);
  if (!nq || !nc) return 0;
  if (nq === nc) return 1.0;
  // last name match bonus
  const qParts = nq.split(' ');
  const cParts = nc.split(' ');
  const qLast = qParts[qParts.length - 1];
  const cLast = cParts[cParts.length - 1];
  let s = jaccard(nq, nc);
  if (qLast && qLast === cLast) s = Math.max(s, 0.75);
  // containment
  if (nc.includes(nq) || nq.includes(nc)) s = Math.max(s, 0.85);
  // all query tokens present
  if (qParts.every(t => nc.includes(t))) s = Math.max(s, 0.9);
  return s;
}

function sleep(ms) { return new Promise(r => setTimeout(r, ms)); }

async function fetchJson(url, tries = 3) {
  for (let i = 0; i < tries; i++) {
    try {
      const res = await fetch(url, {
        headers: {
          'accept': 'application/json',
          'user-agent': 'alt-positions-sync/1.0'
        }
      });
      if (res.status === 429) {
        const wait = 1500 * (i + 1);
        await sleep(wait);
        continue;
      }
      if (!res.ok) {
        if (i === tries - 1) return null;
        await sleep(500 * (i + 1));
        continue;
      }
      const text = await res.text();
      try { return JSON.parse(text); } catch { return null; }
    } catch (e) {
      if (i === tries - 1) return null;
      await sleep(500 * (i + 1));
    }
  }
  return null;
}

async function searchPlayer(name) {
  const url = `https://transfermarkt-api.fly.dev/players/search/${encodeURIComponent(name)}?page_number=1`;
  return await fetchJson(url);
}

async function getProfile(id) {
  const url = `https://transfermarkt-api.fly.dev/players/${encodeURIComponent(String(id))}/profile`;
  return await fetchJson(url);
}

function pickBestResult(player, results) {
  if (!Array.isArray(results) || !results.length) return null;
  const pName = player.name || '';
  const pFirst = player.firstname || '';
  const pLast = player.lastname || '';
  const pAge = Number(player.age) || null;
  const pNat = stripAccents(String(player.nationality || '')).toLowerCase();
  const pPos = String(player.detailed_position || player.position || '').toUpperCase();

  let best = null;
  let bestScore = -1;
  for (const r of results) {
    const rName = r.name || '';
    let sc = nameScore(pName, rName) * 10;
    // also try firstname+lastname
    const full = `${pFirst} ${pLast}`.trim();
    if (full) sc = Math.max(sc, nameScore(full, rName) * 10);

    // age bonus/penalty (transfermarkt age can differ by 1)
    if (pAge && r.age) {
      const diff = Math.abs(Number(r.age) - pAge);
      if (diff === 0) sc += 2.0;
      else if (diff === 1) sc += 1.2;
      else if (diff === 2) sc += 0.2;
      else if (diff >= 5) sc -= 2.0;
    }

    // nationality bonus
    const nats = (r.nationalities || []).map(n => stripAccents(String(n)).toLowerCase());
    if (pNat && nats.length) {
      if (nats.some(n => n === pNat || n.includes(pNat) || pNat.includes(n))) sc += 1.5;
    }

    // position group sanity
    const rPos = String(r.position || '').toUpperCase();
    if (pPos && rPos) {
      const pg = groupOf(pPos);
      const rg = groupOf(rPos);
      if (pg && rg && pg === rg) sc += 0.5;
      else if (pg && rg && pg !== rg) sc -= 2.0;
    }

    if (sc > bestScore) { bestScore = sc; best = r; }
  }
  // threshold
  if (bestScore < 7.5) return null;
  return { result: best, score: bestScore };
}

function groupOf(code) {
  const c = String(code || '').toUpperCase();
  if (['GK','GOALKEEPER'].includes(c)) return 'GK';
  if (['CB','LB','RB','LWB','RWB','DEF','DEFENDER'].includes(c)) return 'DEF';
  if (['CDM','CM','CAM','LM','RM','MID','MIDFIELDER','DM','AM'].includes(c)) return 'MID';
  if (['ST','CF','SS','LW','RW','FWD','ATTACK','ATTACKER','STRIKER'].includes(c)) return 'FWD';
  return null;
}

function loadCache() {
  const map = new Map();
  if (!fs.existsSync(CACHE_FILE)) return map;
  const lines = fs.readFileSync(CACHE_FILE, 'utf8').split(/\n/).filter(Boolean);
  for (const line of lines) {
    try {
      const obj = JSON.parse(line);
      const id = Number(obj.api_id);
      if (id) map.set(id, obj);
    } catch {}
  }
  return map;
}

function appendCache(obj) {
  fs.appendFileSync(CACHE_FILE, JSON.stringify(obj) + '\n');
}

function readJson(file) { return JSON.parse(fs.readFileSync(file, 'utf8')); }
function writeJson(file, data) { fs.writeFileSync(file, JSON.stringify(data, null, 2) + '\n'); }

function collectPlayers() {
  const sources = [];
  const leagueFiles = fs.readdirSync(LEAGUES_DIR).filter(f => f.endsWith('.json')).sort();
  for (const f of leagueFiles) {
    const full = path.join(LEAGUES_DIR, f);
    const data = readJson(full);
    sources.push({ type: 'league', file: full, data });
  }
  if (fs.existsSync(FREE_AGENTS)) {
    sources.push({ type: 'free_agents', file: FREE_AGENTS, data: readJson(FREE_AGENTS) });
  }

  // unique players by api_id, but keep first representative with team context
  const byId = new Map();
  for (const src of sources) {
    const teams = Array.isArray(src.data.teams) ? src.data.teams : null;
    const topPlayers = Array.isArray(src.data.players) ? src.data.players : null;
    if (teams) {
      for (const team of teams) {
        for (const p of (team.players || [])) {
          const id = Number(p.api_id);
          if (!id) continue;
          if (!byId.has(id)) byId.set(id, { player: p, teamName: team.name || '', teamApiId: team.api_id, leagueFile: path.basename(src.file) });
        }
      }
    } else if (topPlayers) {
      for (const p of topPlayers) {
        const id = Number(p.api_id);
        if (!id) continue;
        if (!byId.has(id)) byId.set(id, { player: p, teamName: '', teamApiId: null, leagueFile: path.basename(src.file) });
      }
    }
  }
  return { sources, players: [...byId.entries()].map(([api_id, v]) => ({ api_id, ...v })) };
}

async function mapLimit(items, limit, fn) {
  const results = new Array(items.length);
  let idx = 0;
  let active = 0;
  return await new Promise((resolve) => {
    const next = () => {
      while (active < limit && idx < items.length) {
        const cur = idx++;
        active++;
        Promise.resolve(fn(items[cur], cur))
          .then(v => { results[cur] = v; })
          .catch(e => { results[cur] = { error: String(e) }; })
          .finally(() => { active--; if (idx >= items.length && active === 0) resolve(results); else next(); });
      }
      if (idx >= items.length && active === 0) resolve(results);
    };
    next();
  });
}

async function resolveOne(entry) {
  const p = entry.player;
  const query = (p.name || `${p.firstname || ''} ${p.lastname || ''}`.trim()).trim();
  if (!query) {
    return { api_id: entry.api_id, status: 'no_name', alt_positions: [], tm_id: null };
  }
  await sleep(DELAY_MS);
  let search = await searchPlayer(query);
  let results = (search && search.results) || [];
  let picked = pickBestResult(p, results);

  // retry with stripped accent name
  if (!picked) {
    const alt = stripAccents(query);
    if (alt !== query) {
      await sleep(DELAY_MS);
      search = await searchPlayer(alt);
      results = (search && search.results) || [];
      picked = pickBestResult(p, results);
    }
  }
  // retry with lastname only for long names
  if (!picked && p.lastname && normName(p.lastname).length >= 4) {
    const alt = `${p.firstname || ''} ${p.lastname}`.trim();
    if (alt && normName(alt) !== normName(query)) {
      await sleep(DELAY_MS);
      search = await searchPlayer(alt);
      results = (search && search.results) || [];
      picked = pickBestResult(p, results);
    }
  }

  if (!picked) {
    return { api_id: entry.api_id, status: 'not_found', alt_positions: [], tm_id: null, query };
  }

  await sleep(DELAY_MS);
  const profile = await getProfile(picked.result.id);
  if (!profile) {
    return { api_id: entry.api_id, status: 'profile_failed', alt_positions: [], tm_id: picked.result.id, query, match_score: picked.score };
  }

  const main = (profile.position && profile.position.main) || null;
  const other = ((profile.position && profile.position.other) || []).filter(Boolean);
  const mainCode = mapTmPos(main);
  const altCodes = [];
  for (const o of other) {
    const code = mapTmPos(o);
    if (!code) continue;
    // don't duplicate main or duplicates
    if (mainCode && code === mainCode) continue;
    if (!altCodes.includes(code)) altCodes.push(code);
  }

  return {
    api_id: entry.api_id,
    status: 'ok',
    alt_positions: altCodes,
    tm_id: String(picked.result.id),
    tm_name: profile.name || picked.result.name || null,
    tm_main: main,
    tm_other: other,
    match_score: picked.score,
    query,
  };
}

function applyToSources(sources, cache) {
  let updatedPlayers = 0;
  let changedPlayers = 0;
  let withAlt = 0;
  for (const src of sources) {
    const teams = Array.isArray(src.data.teams) ? src.data.teams : null;
    const topPlayers = Array.isArray(src.data.players) ? src.data.players : null;
    const applyToList = (list) => {
      for (const p of (list || [])) {
        const id = Number(p.api_id);
        const rec = cache.get(id);
        if (!rec) continue;
        updatedPlayers++;
        const newAlt = Array.isArray(rec.alt_positions) ? rec.alt_positions : [];
        const oldAlt = Array.isArray(p.alt_positions) ? p.alt_positions : [];
        if (JSON.stringify(oldAlt) !== JSON.stringify(newAlt)) {
          p.alt_positions = newAlt;
          changedPlayers++;
        }
        if ((p.alt_positions || []).length > 0) withAlt++;
      }
    };
    if (teams) {
      for (const team of teams) applyToList(team.players || []);
    } else if (topPlayers) {
      applyToList(topPlayers);
    }
  }
  return { updatedPlayers, changedPlayers, withAlt };
}

async function main() {
  const { sources, players } = collectPlayers();
  console.log(`Loaded ${players.length} unique players from bundled data`);

  const cache = loadCache();
  console.log(`Cache entries: ${cache.size}`);

  if (!APPLY_ONLY) {
    const todo = players.filter(p => !cache.has(p.api_id));
    console.log(`To fetch: ${todo.length} (concurrency=${CONCURRENCY}, delay=${DELAY_MS}ms)`);

    let done = 0;
    let ok = 0;
    let notFound = 0;
    let failed = 0;
    const started = Date.now();

    await mapLimit(todo, CONCURRENCY, async (entry) => {
      try {
        const rec = await resolveOne(entry);
        cache.set(entry.api_id, rec);
        appendCache(rec);
        done++;
        if (rec.status === 'ok') ok++;
        else if (rec.status === 'not_found') notFound++;
        else failed++;
      } catch (e) {
        const rec = { api_id: entry.api_id, status: 'error', alt_positions: [], error: String(e) };
        cache.set(entry.api_id, rec);
        appendCache(rec);
        done++; failed++;
      }
      if (done % 25 === 0 || done === todo.length) {
        const elapsed = ((Date.now() - started) / 1000).toFixed(1);
        const rate = done ? (done / ((Date.now() - started) / 1000)).toFixed(2) : '0';
        console.log(`[${done}/${todo.length}] ok=${ok} not_found=${notFound} failed=${failed} elapsed=${elapsed}s rate=${rate}/s`);
      }
    });
  }

  // Apply
  const stats = applyToSources(sources, cache);

  if (!DRY_RUN) {
    for (const src of sources) {
      writeJson(src.file, src.data);
      console.log(`Wrote ${path.relative(ROOT, src.file)}`);
    }
  } else {
    console.log('Dry run: no files written');
  }

  // Report
  const report = {
    generated_at: new Date().toISOString(),
    total_unique_players: players.length,
    cache_entries: cache.size,
    ...stats,
    status_counts: {},
  };
  for (const rec of cache.values()) {
    const s = rec.status || 'unknown';
    report.status_counts[s] = (report.status_counts[s] || 0) + 1;
  }
  fs.writeFileSync(REPORT_FILE, JSON.stringify(report, null, 2) + '\n');
  console.log('Report:', JSON.stringify(report));
}

main().catch(e => { console.error(e); process.exit(1); });
