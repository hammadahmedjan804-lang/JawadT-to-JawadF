// TikTok -> Facebook Reels bot (GitHub Actions). Node 22+, koi npm package nahi.
// Editor (editor/edit.py) isi runner par child process ki tarah chalta hai: koi job file / token repo mein nahi likhi jati.
// PUBLIC REPO: logs sab dekh sakte hain. Log mein koi naam, link, key ya error body NAHI. Tafseel sirf Google Sheet mein.
import crypto from 'node:crypto';
import { spawn } from 'node:child_process';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const E = process.env;
const HERE = path.dirname(fileURLToPath(import.meta.url));
const num = (k, d) => (E[k] === undefined || E[k] === '' ? d : Number(E[k]));
const MODE = ['dry_run', 'test', 'live'].includes(E.MODE) ? E.MODE : 'live';
const CFG = {
  mode: MODE,
  maxPages: num('MAX_PAGES', 5), daysWindow: num('DAYS_WINDOW', 365),
  minDur: num('MIN_DURATION_SEC', 3), maxDur: num('MAX_DURATION_SEC', 200), maxFail: num('MAX_FAIL_RETRIES', 3),
  editTimeoutMin: num('EDIT_TIMEOUT_MIN', 20), editConcurrency: num('EDIT_CONCURRENCY', 2),
  ccPolls: num('MAX_COPYRIGHT_POLLS', 15), ccWaitSec: num('CC_WAIT_SEC', 15),
  pubPolls: num('MAX_POLLS', 8), pubWaitSec: num('PUB_WAIT_SEC', 15),
  concurrency: num('CONCURRENCY', 3), fb: E.FB_VERSION || 'v26.0',
  python: E.EDITOR_PYTHON || 'python3',
  aiLabel: String(E.AI_LABEL || 'auto').toLowerCase(),   // auto = AI lage to label | always = har video par | off = kabhi nahi
  previewDir: E.PREVIEW_DIR || path.join(os.homedir(), 'reel-previews'),
};

let step = 'start';
const crash = e => {
  console.log(`Run ruk gaya. Step: ${step}. ${e?.safe ? e.message : 'Type: ' + (e?.name || 'Error') + (String(e?.message).match(/HTTP \d{3}/)?.[0] ? ', ' + String(e.message).match(/HTTP \d{3}/)[0] : '')}`);
  process.exit(1);
};
process.on('uncaughtException', crash);
process.on('unhandledRejection', crash);
const safeError = m => Object.assign(new Error(m), { safe: true });
step = 'secrets check';
for (const k of ['GOOGLE_SERVICE_ACCOUNT_JSON', 'SHEET_ID', 'TIKWM_KEY', ...(MODE === 'dry_run' ? [] : ['GEMINI_API_KEY'])])
  if (!E[k]) throw safeError('Secret missing: ' + k);

const sleep = ms => new Promise(r => setTimeout(r, ms));
const mask = v => { if (v && E.GITHUB_ACTIONS && !/[\r\n]/.test(v)) console.log('::add-mask::' + v); };
const log = (...a) => console.log(...a);
const up = v => String(v || '').trim().toUpperCase();
const short = v => (typeof v === 'string' ? v : JSON.stringify(v)).replace(/\s+/g, ' ').slice(0, 300);
const toMs = x => { const t = Number(x); return !t ? 0 : t < 1e12 ? t * 1000 : t; };
let problems = 0;

// ---------- HTTP
async function http(url, { retries = 0, timeout = 30000, ...opts } = {}) {
  for (let i = 0; ; i++) {
    try {
      const r = await fetch(url, { ...opts, signal: AbortSignal.timeout(timeout) });
      const text = await r.text();
      let body; try { body = JSON.parse(text); } catch { body = text; }
      if ((r.status === 429 || r.status >= 500) && i < retries) { await sleep(3000 * (i + 1)); continue; }
      return { status: r.status, body };
    } catch (e) {
      if (i >= retries) throw e;
      await sleep(3000 * (i + 1));
    }
  }
}
async function ok(label, url, opts) {
  const r = await http(url, opts);
  if (r.status >= 400) throw new Error(`[${label}] HTTP ${r.status}: ${short(r.body)}`);
  return r.body;
}
const JSONH = { 'Content-Type': 'application/json' };

// ---------- Google Sheets (service account)
let gTok = null;
async function sheetToken() {
  if (gTok && Date.now() < gTok.exp) return gTok.value;
  const sa = JSON.parse(E.GOOGLE_SERVICE_ACCOUNT_JSON);
  const b64 = o => Buffer.from(JSON.stringify(o)).toString('base64url');
  const now = Math.floor(Date.now() / 1000);
  const unsigned = b64({ alg: 'RS256', typ: 'JWT' }) + '.' + b64({ iss: sa.client_email, scope: 'https://www.googleapis.com/auth/spreadsheets',
    aud: 'https://oauth2.googleapis.com/token', iat: now, exp: now + 3600 });
  const sig = crypto.createSign('RSA-SHA256').update(unsigned).sign(sa.private_key, 'base64url');
  const b = await ok('google-login', 'https://oauth2.googleapis.com/token', { method: 'POST', retries: 2,
    body: new URLSearchParams({ grant_type: 'urn:ietf:params:oauth:grant-type:jwt-bearer', assertion: unsigned + '.' + sig }) });
  mask(b.access_token);
  gTok = { value: b.access_token, exp: Date.now() + 50 * 60000 };
  return gTok.value;
}
const sheetUrl = p => `https://sheets.googleapis.com/v4/spreadsheets/${E.SHEET_ID}/values${p}`;
const sheetCall = async (path, method = 'GET', body) => ok('sheet', sheetUrl(path), { method, retries: 3,
  headers: { Authorization: 'Bearer ' + await sheetToken(), ...JSONH }, body: body && JSON.stringify(body) });

const headers = {};
async function readTab(tab, required) {
  const v = (await sheetCall('/' + tab)).values || [];
  headers[tab] = (v[0] || []).map(h => String(h).trim());
  const missing = required.filter(h => !headers[tab].includes(h));
  if (missing.length) throw safeError(`Sheet "${tab}" mein ye column nahi: ${missing.join(', ')}`);
  return v.slice(1).map((row, i) => ({ _row: i + 2, ...Object.fromEntries(headers[tab].map((h, c) => [h, row[c] ?? ''])) }));
}
const colName = i => (i >= 26 ? colName(Math.floor(i / 26) - 1) : '') + String.fromCharCode(65 + (i % 26));
async function updateRow(tab, row, obj) {
  const data = Object.entries(obj).filter(([k]) => headers[tab].includes(k))
    .map(([k, v]) => ({ range: `${tab}!${colName(headers[tab].indexOf(k))}${row}`, values: [[String(v ?? '')]] }));
  if (data.length) await sheetCall(':batchUpdate', 'POST', { valueInputOption: 'RAW', data });
}
async function appendRow(tab, obj) {
  const r = await sheetCall(`/${tab}:append?valueInputOption=RAW&insertDataOption=INSERT_ROWS`, 'POST',
    { values: [headers[tab].map(h => String(obj[h] ?? ''))] });
  return Number(r.updates.updatedRange.match(/![A-Z]+(\d+)/)[1]);
}

// ---------- TikTok (TikWM): ek waqt mein sirf ek call, 2 second ke waqfe se
let gate = Promise.resolve();
const tikwmGate = () => { const mine = gate; gate = mine.then(() => sleep(2000)); return mine; };
async function fetchVideos(username) {
  const videos = []; let cursor = 0, err = ''; const started = Date.now();
  const oldest = Date.now() - CFG.daysWindow * 86400000;
  for (let p = 0; p < CFG.maxPages && Date.now() - started < 900000; p++) {
    let res = null;
    for (let i = 0; i < 3 && !res; i++) {
      await tikwmGate();
      try {
        const r = await http('https://api.tikwmapi.com/user/posts?' + new URLSearchParams({ unique_id: username, count: 35, cursor }),
          { timeout: 60000, headers: { 'x-tikwmapi-key': E.TIKWM_KEY, Accept: 'application/json' } });
        if (r.status === 200 && Number(r.body?.code) === 0) res = r.body;
        else err = 'TikWM error: ' + short(r.body?.msg || r.body);
      } catch (e) { err = 'TikWM request failed: ' + e.message; }
    }
    if (!res) break;
    const page = res.data?.videos || [];
    videos.push(...page);
    if (!res.data?.hasMore || res.data.cursor == null) break;
    if (page.length && page.every(v => toMs(v.create_time) < oldest)) break;
    cursor = res.data.cursor;
  }
  if (!videos.length) throw new Error(err || 'Is profile se koi video nahi mili');
  return videos;
}
// TikTok caption mein AI ka zikr (hashtag / alfaz) = AI content ka ishara
const AI_HINT = /#(ai\w*|sora\w*|veo3?|kling\w*|midjourney|runway\w*|deepfake)|\bai[- ]?(generated|video|art|image|voice|animation)\b|made (with|by) ai|(created|generated) (with|by) ai/i;
// Pehle latest, warna sab se viral, phir us se kam viral
function pickVideo(list, username, history) {
  const fails = {}, done = new Set();
  for (const h of history) {
    const id = String(h.tiktok_video_id || '').trim();
    if (!id) continue;
    if (up(h.result) === 'FAILED') fails[id] = (fails[id] || 0) + 1; else done.add(id);
  }
  const abs = u => !u ? '' : String(u).startsWith('http') ? String(u) : 'https://www.tikwm.com' + (String(u).startsWith('/') ? '' : '/') + u;
  const seen = new Set(), vids = [];
  for (const v of list) {
    if (!v?.video_id || seen.has(String(v.video_id)) || v.images?.length) continue;
    seen.add(String(v.video_id));
    const created = toMs(v.create_time);
    if (!created || Date.now() - created > CFG.daysWindow * 86400000) continue;
    const dur = Number(v.duration || 0);
    if (dur && (dur < CFG.minDur || dur > CFG.maxDur)) continue;
    const media = abs(v.play) || abs(v.hdplay);
    if (!media) continue;
    const n = k => Number(v[k] || 0);
    vids.push({ key: 'tt_' + v.video_id, created, media, plays: n('play_count'),
      aiHint: AI_HINT.test(String(v.title || '')) || !!(v.aigc_info?.created_by_ai || Number(v.aigc_info?.aigc_label_type) > 0 || v.created_by_ai === true || v.is_ai === true),
      url: `https://www.tiktok.com/@${username}/video/${v.video_id}`,
      score: n('play_count') + n('digg_count') * 2 + n('comment_count') * 3 + n('share_count') * 5 + n('collect_count') * 2,
      topic: String(v.title || '').replace(/#[\p{L}\p{N}_]+/gu, '').replace(/@[\w.]+/g, '').replace(/https?:\/\/\S+/g, '').replace(/\s+/g, ' ').trim().slice(0, 160) });
  }
  const eligible = v => !done.has(v.key) && (fails[v.key] || 0) < CFG.maxFail;
  const newest = [...vids].sort((a, b) => b.created - a.created)[0];
  if (newest && eligible(newest)) return { ...newest, reason: 'LATEST' };
  const best = vids.filter(eligible).sort((a, b) => b.score - a.score)[0];
  return best ? { ...best, reason: 'VIRAL' } : null;
}

// ---------- Editor (isi machine par): job stdin se jati hai, result.json wapas aata hai
// Editor ki tez raftar settings. Workflow mein koi value set ho to wohi chalti hai (ye sirf default hain).
const EDITOR_DEFAULTS = { PYTHONUNBUFFERED: '1', WHISPER_MODEL: 'base', SUPERSAMPLE: '1.0',
  OCR_MAX_FPS: '0.5', OCR_SIDE: '480', OCR_MAX_REGIONS: '8' };
const slots = { n: 0, q: [] };
const acquire = async () => { if (slots.n < CFG.editConcurrency) { slots.n++; return; } await new Promise(r => slots.q.push(r)); };
const release = () => { const next = slots.q.shift(); if (next) next(); else slots.n--; };

async function runEditor(a, video, uploadUrl, test) {
  const id = 'j' + Date.now().toString(36) + Math.random().toString(36).slice(2, 8);
  const job = { job_id: id, media_url: video.media, upload_url: uploadUrl, page_access_token: a.page_access_token,
    brand: a.page_name, hook: video.topic, test_mode: test };
  const env = { ...EDITOR_DEFAULTS, ...E, PREVIEW_DIR: CFG.previewDir };
  for (const k of ['GOOGLE_SERVICE_ACCOUNT_JSON', 'GEMINI_API_KEY', 'TIKWM_KEY']) delete env[k];   // editor ko inki zaroorat nahi
  await acquire();
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'reel-'));
  try {
    let timedOut = false;
    await new Promise(resolve => {
      const p = spawn(CFG.python, [path.join(HERE, 'editor', 'edit.py')], { cwd: dir, env, stdio: ['pipe', 'inherit', 'inherit'] });
      const timer = setTimeout(() => { timedOut = true; p.kill('SIGKILL'); }, CFG.editTimeoutMin * 60000);
      const started = Date.now();
      const beat = setInterval(() => log(`Editor chal raha hai: ${Math.round((Date.now() - started) / 60000)} min`), 60000);
      const stop = () => { clearTimeout(timer); clearInterval(beat); resolve(); };
      p.on('error', stop);
      p.on('close', stop);
      p.stdin.on('error', () => {});
      p.stdin.end(JSON.stringify(job));
    });
    if (timedOut) return null;
    try { return JSON.parse(await fs.readFile(path.join(dir, 'result.json'), 'utf8')); }
    catch { return { ok: false, upload_ok: false, stage: 'start', error: 'editor result nahi bana (python/ffmpeg install check karein: EDITOR_PYTHON)' }; }
  } finally {
    await fs.rm(dir, { recursive: true, force: true }).catch(() => {});
    release();
  }
}

// ---------- Gemini title
const prompt = (page, topic, transcript) => `You write Facebook Reels titles for the page below.

PAGE NAME (niche and tone only): ${page}
VIDEO CAPTION (facts): ${topic}
SPOKEN WORDS in English (facts): ${String(transcript || '').slice(0, 700)}

Write ONE short, natural, clickable, searchable English title with exactly 2 relevant emojis, main keyword first.
Use only facts found in VIDEO CAPTION or SPOKEN WORDS. Never invent events, names, quotes, results or reactions. If both are empty, write a broad title for the page niche.
After the title, on the same line, add exactly 6 unique hashtags: 4 from #reels #fyp #viralreels #reelsfb #foryoupage #reelsvideo #viralpost #trendingreels #trending, and 2 about this video's real topic.
content_category is one of: BEAUTY_FASHION, BUSINESS, CARS_TRUCKS, COMEDY, CUTE_ANIMALS, ENTERTAINMENT, FAMILY, FOOD_HEALTH, HOME, LIFESTYLE, MUSIC, NEWS, POLITICS, SCIENCE, SPORTS, TECHNOLOGY, VIDEO_GAMING, OTHER.
ai_generated: look at the attached video frames. true ONLY if the video is clearly photorealistic or realistic-looking content created or heavily altered with AI (AI-generated real-looking people, scenes or voices, deepfake-style edits). false for real camera footage, cartoons, animation, stickman, anime, illustrations, games, screen recordings or normal editing. If unsure, false.
Return ONLY JSON: {"title": "...", "content_category": "...", "ai_generated": false}`;
async function makeTitle(page, topic, transcript, frames = []) {
  let r = {};
  for (const fr of (frames.length ? [frames, []] : [[]])) try {
    const b = await ok('gemini', 'https://generativelanguage.googleapis.com/v1beta/models/gemini-flash-lite-latest:generateContent', {
      method: 'POST', retries: 4, timeout: 60000, headers: { 'x-goog-api-key': E.GEMINI_API_KEY, ...JSONH },
      body: JSON.stringify({ contents: [{ parts: [{ text: prompt(page, topic, transcript) }, ...fr.map(d => ({ inline_data: { mime_type: 'image/jpeg', data: d } }))] }] }) });
    r = JSON.parse((String(b.candidates?.[0]?.content?.parts?.[0]?.text || '').match(/\{[\s\S]*\}/) || ['{}'])[0]);
    break;
  } catch { log('Gemini fail, simple title use hoga'); }
  const re = /#[\p{L}\p{N}_]+/gu;
  const title = String(r.title || '');
  const tags = [...new Set((title.match(re) || []).map(t => t.toLowerCase()))].slice(0, 6);
  for (const t of ['#reels', '#viralreels', '#fyp', '#trendingreels', '#reelsvideo', '#foryoupage']) {
    if (tags.length >= 6) break;
    if (!tags.includes(t)) tags.push(t);
  }
  const clean = title.replace(re, '').replace(/\s+/g, ' ').trim() || topic || String(transcript || '').split(' ').slice(0, 10).join(' ') || (page + ' Moments');
  const cats = ['BEAUTY_FASHION', 'BUSINESS', 'CARS_TRUCKS', 'COMEDY', 'CUTE_ANIMALS', 'ENTERTAINMENT', 'FAMILY', 'FOOD_HEALTH', 'HOME', 'LIFESTYLE', 'MUSIC', 'NEWS', 'POLITICS', 'SCIENCE', 'SPORTS', 'TECHNOLOGY', 'VIDEO_GAMING', 'OTHER'];
  const cat = String(r.content_category || '').toUpperCase();
  return { title: clean, description: clean + ' ' + tags.join(' '), category: cats.includes(cat) ? cat : 'ENTERTAINMENT',
    ai: r.ai_generated === true || String(r.ai_generated).toLowerCase() === 'true' };
}

// ---------- Facebook
const fb = (path, q) => `https://graph.facebook.com/${CFG.fb}/${path}` + (q ? '?' + new URLSearchParams(q) : '');
const lc = x => String(x || '').toLowerCase();

// ---------- Ek account ka poora kaam
async function pipeline(a, c, video, end) {
  const test = CFG.mode === 'test';
  // 1) Facebook upload session
  const s = await http(fb(`${a.page_id}/video_reels`), { method: 'POST', retries: 1, timeout: 60000, headers: JSONH,
    body: JSON.stringify({ access_token: a.page_access_token, upload_phase: 'start' }) });
  if (s.status >= 400 || !s.body?.video_id || !s.body?.upload_url) {
    const m = short(s.body);
    return /OAuthException|"code":\s?190|access token/i.test(m)
      ? end('TOKEN_INVALID', 'Facebook page token expire/kharab hai: ' + m)
      : end('FAILED', 'Reel session failed: ' + m, true);
  }
  c.fbId = s.body.video_id;

  // 2) Edit + upload (isi machine par)
  const res = await runEditor(a, video, s.body.upload_url, test);
  if (!res) return end('FAILED', `Edit job timed out after ${CFG.editTimeoutMin} min.`, true);
  if (!(res.ok === true && res.upload_ok === true))
    return end('FAILED', `Edit/upload job failed at ${res.stage || '?'}: ${res.error || 'unknown'}`, true);
  if (test) return end('TEST_OK', 'Test passed, NOT published. Edited video runner machine par: ' + (res.preview || '(preview save nahi hua)'));

  // 3) Title
  const t = await makeTitle(a.page_name, video.topic, res.transcript, Array.isArray(res.frames) ? res.frames : []);
  const ai = CFG.aiLabel === 'always' || (CFG.aiLabel !== 'off' && (video.aiHint || t.ai));
  c.title = t.title; c.category = t.category;

  // 4) Copyright check
  let clean = false;
  for (let n = 1; n <= CFG.ccPolls && !clean; n++) {
    await sleep(CFG.ccWaitSec * 1000);
    let info = {};
    try {
      const r = await http(fb(c.fbId, { fields: 'copyright_check_information', access_token: a.page_access_token }));
      info = r.body?.copyright_check_information?.status || {};
    } catch { /* agli koshish */ }
    c.cc = info.status || ''; c.matches = info.matches_found ?? '';
    if (lc(info.status) === 'complete') {
      if (info.matches_found === false) clean = true;
      else if (info.matches_found === true) return end('BLOCKED_COPYRIGHT', 'Facebook found a copyright match. NOT published.', true);
    }
  }
  if (!clean) return end('FAILED', 'Copyright check not finished, NOT published.', true);

  // 5) Publish. Pehle row likho: run beech mein ruk jaye to ye video dobara post nahi hogi
  c.row = await appendRow('History', { posted_at: new Date().toISOString(), account_key: a.account_key, page_name: a.page_name,
    facebook_video_id: c.fbId, result: 'PUBLISHING', result_message: 'Agar ye yahin atki ho to Facebook page check karein',
    selection_reason: c.reason, title: c.title, content_category: c.category, copyright_check_status: c.cc, matches_found: c.matches,
    tiktok_video_id: c.key, tiktok_video_url: c.url });
  const fq = { access_token: a.page_access_token, video_id: c.fbId, upload_phase: 'finish',
    video_state: 'PUBLISHED', title: t.title, description: t.description, content_category: t.category };
  if (ai) fq.is_ai_generated = 'true';   // Facebook ka "AI info" label (Graph API: is_ai_generated)
  const sendFinish = q => http(fb(`${a.page_id}/video_reels`, q), { method: 'POST', timeout: 60000 });
  let p = await sendFinish(fq), aiNote = ai ? ' (AI label laga)' : '';
  if (ai && (p.status >= 400 || p.body?.success === false) && /is_ai_generated/i.test(short(p.body))) {
    delete fq.is_ai_generated;   // Facebook ne ye field qabool nahi kiya: video label ke baghair hi jaye, post na ruke
    aiNote = ' (AI label NAHI laga: Facebook ne is_ai_generated qabool nahi kiya)';
    p = await sendFinish(fq);
  }
  c.ai = ai && aiNote.startsWith(' (AI label laga');
  if (p.status >= 400 || p.body?.success === false) return end('FAILED', 'Publish failed: ' + short(p.body), true);

  // 6) Publish status
  for (let n = 1; n <= CFG.pubPolls; n++) {
    await sleep(CFG.pubWaitSec * 1000);
    let st = {};
    try { st = (await http(fb(c.fbId, { fields: 'status', access_token: a.page_access_token }))).body?.status || {}; } catch { /* agli koshish */ }
    const proc = lc(st.processing_phase?.status), pub = lc(st.publishing_phase?.status);
    if (lc(st.publishing_phase?.publish_status) === 'published' || (proc === 'complete' && pub === 'complete')) return end('PUBLISHED', 'Published successfully' + aiNote);
    if (['error', 'expired'].includes(lc(st.video_status)) || proc === 'error' || pub === 'error')
      return end('FAILED', 'Facebook processing error', true);
  }
  return end('PUBLISHED_UNVERIFIED', 'Still processing; counted as posted to avoid duplicates' + aiNote, true);
}

async function runAccount(a, history, n) {
  const c = { key: '', url: '', reason: '', title: '', category: '', fbId: '', cc: '', matches: '', row: 0, ai: false };
  let result = 'ERROR', msg = '', hist = false;
  const end = (r, m, h = false) => { result = r; msg = m; hist = h; };
  try {
    mask(a.page_access_token);
    const video = pickVideo(await fetchVideos(a.username), a.username, history.filter(h => String(h.account_key).trim() === a.account_key));
    if (!video) end('SKIPPED', 'Koi nayi video nahi (sab post ho chuki ya fail ho chuki)');
    else {
      Object.assign(c, { key: video.key, url: video.url, reason: video.reason });
      if (CFG.mode === 'dry_run') end('DRY_RUN', `${video.reason} ${video.url}`);
      else await pipeline(a, c, video, end);
    }
  } catch (e) { end(e.result || 'ERROR', e.message); }

  log(`Account #${n}: ${result}${c.ai ? ' (AI label)' : ''}`);
  if (['FAILED', 'ERROR', 'TOKEN_INVALID'].includes(result)) problems++;
  try {
    const fields = { result, result_message: short(msg), facebook_video_id: c.fbId, copyright_check_status: c.cc, matches_found: c.matches };
    if (c.row) await updateRow('History', c.row, fields);
    else if (hist && c.key) await appendRow('History', { posted_at: new Date().toISOString(), account_key: a.account_key, page_name: a.page_name,
      ...fields, selection_reason: c.reason, title: c.title, content_category: c.category, tiktok_video_id: c.key, tiktok_video_url: c.url });
    await updateRow('Sheet1', a._row, { last_run: new Date().toISOString(), last_result: result, last_message: short(msg), last_tiktok_video_id: c.key });
  } catch { log(`Account #${n}: sheet update fail`); problems++; }
}

// ---------- Main
step = 'accounts sheet read';
const accounts = [];
for (const r of await readTab('Sheet1', ['account_key', 'page_id', 'page_access_token', 'tiktok_url'])) {
  const v = k => String(r[k] || '').trim();
  if (!v('account_key') || !v('page_id') || !v('page_access_token') || !v('tiktok_url')) continue;
  if (['PAUSED', 'STOP', 'STOPPED', 'OFF', 'DISABLED', 'INACTIVE'].includes(up(v('status')))) continue;
  const raw = v('tiktok_url');
  const m = raw.match(/tiktok\.com\/@([A-Za-z0-9._]+)/i) || (/tiktok\.com/i.test(raw) ? null : raw.match(/^@?([A-Za-z0-9._]{2,24})$/));
  const username = m ? m[1].replace(/\.+$/, '') : '';
  if (username.length < 2) continue;
  accounts.push({ _row: r._row, account_key: v('account_key'), page_name: v('page_name'), page_id: v('page_id'),
    page_access_token: v('page_access_token'), username });
}
for (const a of accounts) mask(a.page_access_token);
step = 'history sheet read';
const history = await readTab('History', ['account_key', 'tiktok_video_id', 'result']);   // parh na sake to yahin ruk jayega (duplicate se bachao)
log(`Accounts: ${accounts.length}, mode: ${CFG.mode}${CFG.mode === 'dry_run' ? ' (kuch post nahi hoga)' : CFG.mode === 'test' ? ' (edit hoga, publish nahi)' : ''}`);
step = 'processing';
let next = 0;
await Promise.all(Array.from({ length: Math.min(CFG.concurrency, accounts.length) }, async () => {
  while (next < accounts.length) { const i = next++; await runAccount(accounts[i], history, i + 1); }
}));
if (problems) process.exitCode = 1;
