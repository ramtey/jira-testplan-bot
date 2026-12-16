// Read-only account snapshot for the dispatcher's account guard (n35).
// Never edited or run by the runner.
//
//   node account-read.cjs <base_url> <state_in> <match_regex> <field,field,...> [idp_host]
//
// Loads the saved session <state_in> in a fresh headless context (no video,
// trace or screenshot), opens <base_url>, and waits for the first GET response
// whose URL matches <match_regex> (the profile request the app itself makes on
// load, e.g. Forms' /users/api/user-profiles/<id>). Prints one JSON line:
//   {"ok": true, "fields": {"licenseNumber": "..."}, "url_path": "/users/api/..."}
// or {"ok": false, "error": "<reason>"}. Only the named fields leave this
// process, never a token, cookie or the rest of the response.
// It sends nothing but page loads: every non-GET request to anything but the
// identity provider (whose token exchange is a POST) is aborted, so the app
// cannot save anything while it is open.
// Exit: 0 ok · 1 usage · 4 unreachable / no matching response · 5 needs sign-in
'use strict';
const fs = require('fs');

const [baseUrl, statePath, matchRe, fieldList, idpArg] = process.argv.slice(2);
const idpHost = idpArg || process.env.QA_RUNNER_IDP_HOST || '';
function out(code, obj) { process.stdout.write(JSON.stringify(obj) + '\n'); process.exit(code); }
if (!baseUrl || !statePath || !matchRe || !fieldList) out(1, { ok: false, error: 'usage: account-read.cjs <base_url> <state> <match_regex> <fields> [idp_host]' });
if (!/^https:\/\/[A-Za-z0-9.-]+(\/.*)?$/.test(baseUrl)) out(1, { ok: false, error: 'base_url must be an https URL' });
if (!fs.existsSync(statePath)) out(5, { ok: false, error: `needs sign-in: no session file at ${statePath}` });
const fields = fieldList.split(',').map((s) => s.trim()).filter(Boolean);
let match;
try { match = new RegExp(matchRe); } catch (e) { out(1, { ok: false, error: `bad match regex: ${e.message}` }); }
const onIdp = (u) => { try { const h = new URL(u).hostname; return (idpHost && h === idpHost) || /(^|\.)okta(preview)?\.com$/.test(h); } catch { return false; } };

function playwrightPath() {
  if (process.env.UAT_PLAYWRIGHT) return process.env.UAT_PLAYWRIGHT;
  for (const m of ['playwright-core', 'playwright']) { try { return require.resolve(m); } catch { /* next */ } }
  return out(4, { ok: false, error: 'unreachable: Playwright not found; set UAT_PLAYWRIGHT in qa-runner.env' });
}

function pick(obj, path) {
  return path.split('.').reduce((o, k) => (o && typeof o === 'object' ? o[k] : undefined), obj);
}

async function read(browser) {
  const context = await browser.newContext({ storageState: statePath });
  // Read-only toward the app: abort anything that could write. The one
  // exception is the identity provider (the OAuth code-for-token exchange is a
  // POST), which changes no account data and without which the app never
  // gets a token to fetch the profile with.
  await context.route('**/*', (route) => {
    const req = route.request();
    return (['GET', 'HEAD', 'OPTIONS'].includes(req.method()) || onIdp(req.url())) ? route.continue() : route.abort();
  });
  const page = await context.newPage();
  const got = page.waitForResponse((r) => r.request().method() === 'GET' && match.test(new URL(r.url()).pathname)
    && r.status() === 200, { timeout: 45000 }).catch(() => null);
  await page.goto(baseUrl, { waitUntil: 'domcontentloaded', timeout: 45000 }).catch(() => {});
  const resp = await got;
  if (!resp) {
    if (onIdp(page.url())) return [5, { ok: false, error: 'needs sign-in: the session redirected to the sign-in page' }];
    return [4, { ok: false, error: `no GET response matching ${matchRe} within 45s (landed on ${new URL(page.url()).hostname})` }];
  }
  let body;
  try { body = await resp.json(); } catch { return [4, { ok: false, error: 'matching response was not JSON' }]; }
  const picked = {};
  for (const f of fields) {
    const v = pick(body, f);
    picked[f] = v === undefined ? null : v;
  }
  return [0, { ok: true, fields: picked, url_path: new URL(resp.url()).pathname.replace(/\/[^/]+$/, '/<id>') }];
}

(async () => {
  const { chromium } = require(playwrightPath());
  const browser = await chromium.launch({ headless: true });
  let result;
  try {
    result = await read(browser);
  } catch (e) {
    result = [4, { ok: false, error: `unreachable: ${String((e && e.message) || e).split('\n')[0].slice(0, 200)}` }];
  } finally {
    await browser.close().catch(() => {});
  }
  out(result[0], result[1]);
})().catch((e) => out(4, { ok: false, error: `unreachable: ${String((e && e.message) || e).split('\n')[0].slice(0, 200)}` }));
