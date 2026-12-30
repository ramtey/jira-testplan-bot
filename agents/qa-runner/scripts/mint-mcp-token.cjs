#!/usr/bin/env node
// mint-mcp-token.cjs: the browser half of mint-mcp-token.sh. Do not run it by hand.
//
//   node mint-mcp-token.cjs <creds dir> <out file>
//
// Reads login / password / totp from <creds dir> (mode-600 files written by
// mint-mcp-token.sh) and deletes them at once. Signs in on the MCP
// authorization server with authorization code + PKCE (a public client, no
// secret), in headless Chromium, through api-check.cjs's widget driver
// (password and authenticator app only: email/SMS/push are never chosen, and
// any authenticator call the driver did not choose is blocked). On Okta's
// consent page it presses "Allow Access" only when every scope shown is one
// this script requested ("openid" + QA_RUNNER_MCP_SCOPES), else it stops. The callback
// is answered inside the browser, so no local port is opened. The access
// token goes to <out file> (mode 600, created new) and is never printed.
//
// Settings (environment, from qa-runner.env via the .sh):
//   QA_RUNNER_MCP_AUTH_SERVER  issuer base, e.g. https://id.example.com/oauth2/<server id>
//   QA_RUNNER_MCP_CLIENT_ID    the allow-listed public client id
//   QA_RUNNER_MCP_REDIRECT_URI that client's registered redirect URI
//   QA_RUNNER_MCP_RESOURCE     the MCP resource (RFC 8707), e.g. https://mcp.example.com/mcp
//   QA_RUNNER_MCP_SCOPES       space-separated scopes ("openid" is added)
//   UAT_PLAYWRIGHT             a playwright-core install
//
// Prints one line of JSON: {"ok":true,"exp_in":…,"scopes":n,"aud":…} or
// {"ok":false,"stage":"signin"|"token"|"setup","reason":…} (secrets masked).
// Exit 0 ok · 5 sign-in stopped (policy, enrollment, refused) · 6 token
// exchange failed · 7 setup (Playwright, files, settings).
'use strict';
const crypto = require('crypto');
const fs = require('fs');
const path = require('path');
const { driveWidget, idxChallenge, playwrightPath } = require('./api-check.cjs');

const out = (o, code) => { process.stdout.write(JSON.stringify(o) + '\n'); process.exit(code); };
const b64url = (b) => Buffer.from(b).toString('base64').replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
const hostOf = (u) => { try { return new URL(u).hostname; } catch { return ''; } };

function readCreds(dir) {
  const creds = {};
  for (const k of ['login', 'password', 'totp']) {
    const f = path.join(dir, k);
    try {
      const st = fs.statSync(f);
      if ((st.mode & 0o077) !== 0) throw new Error(`${k} file is not mode 600`);
      creds[k] = fs.readFileSync(f, 'utf8').replace(/\r?\n$/, '');
    } finally {
      try { fs.unlinkSync(f); } catch { /* already gone */ }
    }
  }
  return creds;
}

(async () => {
  const [dir, outFile] = process.argv.slice(2);
  if (!dir || !outFile) out({ ok: false, stage: 'setup', reason: 'usage: mint-mcp-token.cjs <creds dir> <out file>' }, 7);
  const env = process.env;
  const cfg = {
    as: (env.QA_RUNNER_MCP_AUTH_SERVER || '').replace(/\/+$/, ''), client: env.QA_RUNNER_MCP_CLIENT_ID || '',
    redirect: env.QA_RUNNER_MCP_REDIRECT_URI || '', resource: env.QA_RUNNER_MCP_RESOURCE || '',
    scopes: (env.QA_RUNNER_MCP_SCOPES || '').split(/\s+/).filter(Boolean),
  };
  let creds;
  try { creds = readCreds(dir); } catch (e) { out({ ok: false, stage: 'setup', reason: String(e.message || e) }, 7); }
  const secrets = Object.values(creds).filter((v) => v && v.length >= 3);
  const mask = (s) => secrets.reduce((a, x) => a.split(x).join('***'), String(s || '')).slice(0, 240);
  for (const [k, v] of Object.entries({ QA_RUNNER_MCP_AUTH_SERVER: cfg.as, QA_RUNNER_MCP_CLIENT_ID: cfg.client,
    QA_RUNNER_MCP_REDIRECT_URI: cfg.redirect, QA_RUNNER_MCP_RESOURCE: cfg.resource })) {
    if (!v) out({ ok: false, stage: 'setup', reason: `${k} is not set` }, 7);
  }
  const pw = playwrightPath();
  if (!pw) out({ ok: false, stage: 'setup', reason: 'Playwright not found; set UAT_PLAYWRIGHT' }, 7);
  const { chromium } = require(pw);

  const idp = hostOf(cfg.as);
  const plan = { idp_hosts: [idp], _idxArmed: 0 };
  const verifier = b64url(crypto.randomBytes(48));
  const challenge = b64url(crypto.createHash('sha256').update(verifier).digest());
  const state = b64url(crypto.randomBytes(16));
  const q = new URLSearchParams({ client_id: cfg.client, response_type: 'code', redirect_uri: cfg.redirect,
    scope: ['openid'].concat(cfg.scopes).filter((v, i, a) => a.indexOf(v) === i).join(' '), state,
    code_challenge: challenge, code_challenge_method: 'S256', resource: cfg.resource });

  const browser = await chromium.launch({ headless: true });
  let code = null;
  let callbackError = null;
  let signinFail = null;
  const blocked = [];
  try {
    const ctx = await browser.newContext({ acceptDownloads: false, serviceWorkers: 'block' });
    // The IdP reaches the redirect URI through a 302 (/login/token/redirect), and a
    // Playwright route never sees a redirect hop, so the code is read from the
    // request event too (it fires for every hop). Live 2026-12-30: without this the
    // callback went to the network and the sign-in ended "no authorization code".
    const takeCallback = (url) => {
      if (code || callbackError || !url.startsWith(cfg.redirect)) return;
      const u = new URL(url);
      if (u.searchParams.get('state') !== state) return;
      code = u.searchParams.get('code');
      callbackError = u.searchParams.get('error');
    };
    ctx.on('request', (req) => { try { takeCallback(req.url()); } catch { /* not a URL */ } });
    await ctx.route(() => true, async (route) => {
      const req = route.request();
      const url = req.url();
      if (url.startsWith(cfg.redirect)) {
        takeCallback(url);
        return route.fulfill({ status: 200, contentType: 'text/html', body: '<!doctype html><title>minted</title>' });
      }
      if (idxChallenge(plan, req.method(), url)) {
        if (!(plan._idxArmed > 0)) { blocked.push('an authenticator the driver did not choose'); return route.abort('blockedbyclient'); }
        plan._idxArmed -= 1;
      }
      // The sign-in host and its own asset CDN; GETs elsewhere are harmless
      // (fonts, beacons), anything else that writes is blocked.
      if (hostOf(url) !== idp && req.method() !== 'GET') { blocked.push(`${req.method()} ${hostOf(url)}`); return route.abort('blockedbyclient'); }
      return route.continue();
    });
    const page = await ctx.newPage();
    await page.goto(`${cfg.as}/v1/authorize?${q}`, { waitUntil: 'domcontentloaded', timeout: 45000 });
    let stuck;
    try {
      stuck = await driveWidget(page, (u) => hostOf(u) === idp, creds, plan,
        { allowedScopes: ['openid'].concat(cfg.scopes).filter((v, i, a) => a.indexOf(v) === i) });
    } catch (e) { stuck = String(e && e.message || e).split('\n')[0]; }
    if (!code && !callbackError) {
      for (let i = 0; i < 20 && !code && !callbackError; i++) await page.waitForTimeout(250);
    }
    if (callbackError) signinFail = `authorize answered ${mask(callbackError)}`;
    else if (!code) signinFail = mask(stuck || 'no authorization code came back') + (blocked.length ? `; blocked: ${blocked.slice(0, 3).join(', ')}` : '');
  } finally {
    await browser.close().catch(() => {});
  }
  if (signinFail) out({ ok: false, stage: 'signin', reason: signinFail }, 5);

  let r;
  try {
    r = await fetch(`${cfg.as}/v1/token`, { method: 'POST', headers: { 'content-type': 'application/x-www-form-urlencoded' },
      body: new URLSearchParams({ grant_type: 'authorization_code', client_id: cfg.client, code, redirect_uri: cfg.redirect, code_verifier: verifier }) });
  } catch (e) { out({ ok: false, stage: 'token', reason: `token endpoint unreachable (${mask(e.message)})` }, 6); }
  const t = await r.json().catch(() => ({}));
  if (!t.access_token) out({ ok: false, stage: 'token', reason: `token endpoint answered ${r.status} ${mask(t.error || '')} ${mask(t.error_description || '')}`.trim() }, 6);
  try {
    const fd = fs.openSync(outFile, fs.constants.O_WRONLY | fs.constants.O_CREAT | fs.constants.O_EXCL, 0o600);
    fs.writeSync(fd, t.access_token);
    fs.closeSync(fd);
  } catch (e) { out({ ok: false, stage: 'setup', reason: `could not write the token file (${e.code || e.message})` }, 7); }
  let claims = {};
  try { claims = JSON.parse(Buffer.from(t.access_token.split('.')[1], 'base64url').toString()); } catch { /* opaque */ }
  out({ ok: true, aud: claims.aud || null, exp_in: claims.exp ? claims.exp - Math.floor(Date.now() / 1000) : null,
    scopes: Array.isArray(claims.scp) ? claims.scp.length : null }, 0);
})().catch((e) => out({ ok: false, stage: 'setup', reason: String(e && e.message || e).split('\n')[0].slice(0, 200) }, 7));
