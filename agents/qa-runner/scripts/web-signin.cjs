// Fixed web sign-in driver for web-signin.sh. Never edited or run by the runner.
//
//   node web-signin.cjs signin <base_url> <state_out> <account> <idp_host>   (password on stdin)
//   node web-signin.cjs probe  <base_url> <state_in>  <idp_host>
//
// signin: opens base_url in a fresh headless context with NO video, trace or
// screenshot, completes the identifier-first Okta widget, and writes the
// context's storageState to <state_out> (mode 600, atomic rename).
// probe: loads <state_in> and reports whether base_url still redirects to the IdP.
//
// Prints one line: "ok ..." or "<reason>: <detail>". Never prints the password,
// page text near the password field, or the state file's contents.
// Exit: 0 ok, 2 challenge (MFA/extra factor), 3 rejected, 4 unreachable/unknown page,
//       5 needs sign-in (probe), 1 usage.
'use strict';
const fs = require('fs');
const path = require('path');

const [mode, baseUrl, statePath, a4, a5] = process.argv.slice(2);
const idpHost = (mode === 'signin' ? a5 : a4) || process.env.QA_RUNNER_IDP_HOST || '';

let secret = '';
// Belt and braces: no line leaves this process holding the password.
function out(code, line) {
  const safe = secret ? String(line).split(secret).join('***') : String(line);
  process.stdout.write(safe + '\n');
  process.exit(code);
}
if (!['signin', 'probe'].includes(mode) || !baseUrl || !statePath || !idpHost) out(1, 'usage: web-signin.cjs signin|probe ...');

const onIdp = (u) => { try { const h = new URL(u).hostname; return h === idpHost || /(^|\.)okta(preview)?\.com$/.test(h); } catch { return false; } };

const CHALLENGE = /(verify with|okta verify|enter (the )?code|security question|select an authenticator|send (me )?(a )?(code|push)|set up (multifactor|security methods))/i;
const REJECTED = /(password is incorrect|unable to sign in|incorrect username or password|user is not assigned|account is locked|locked out)/i;

// UAT_PLAYWRIGHT names a playwright-core (or playwright) install; else whatever
// node can resolve from here.
function playwrightPath() {
  if (process.env.UAT_PLAYWRIGHT) return process.env.UAT_PLAYWRIGHT;
  for (const m of ['playwright-core', 'playwright']) { try { return require.resolve(m); } catch { /* next */ } }
  return out(4, 'unreachable: Playwright not found; set UAT_PLAYWRIGHT in qa-runner.env');
}

async function readStdin() {
  const chunks = [];
  for await (const c of process.stdin) chunks.push(c);
  return Buffer.concat(chunks).toString('utf8').replace(/\n$/, '');
}

async function settle(page, ms = 20000) {
  // Wait until we are either on the IdP or the app has stopped redirecting.
  const end = Date.now() + ms;
  let last = page.url();
  while (Date.now() < end) {
    await page.waitForTimeout(1000);
    const u = page.url();
    if (onIdp(u)) {
      await page.waitForLoadState('domcontentloaded').catch(() => {});
      return u;
    }
    if (u === last) {
      await page.waitForLoadState('networkidle', { timeout: 5000 }).catch(() => {});
      if (page.url() === u) return u;
    }
    last = u;
  }
  return page.url();
}

async function bodyText(page) {
  return (await page.locator('body').innerText({ timeout: 3000 }).catch(() => '')) || '';
}

(async () => {
  const { chromium } = require(playwrightPath());
  const password = mode === 'signin' ? await readStdin() : '';
  secret = password;
  if (mode === 'signin' && !password) out(1, 'usage: no password on stdin');
  if (mode === 'probe' && !fs.existsSync(statePath)) out(5, `needs sign-in: no session file at ${statePath}`);

  // UAT_SIGNIN_HEADED=1 shows the window, for a watched sign-in only.
  const browser = await chromium.launch({ headless: process.env.UAT_SIGNIN_HEADED !== '1' });
  const ctx = await browser.newContext(mode === 'probe' ? { storageState: statePath } : {});
  const page = await ctx.newPage();
  const close = async () => { await ctx.close().catch(() => {}); await browser.close().catch(() => {}); };
  try {
    try {
      await page.goto(baseUrl, { waitUntil: 'domcontentloaded', timeout: 45000 });
    } catch (e) {
      await close();
      out(4, `unreachable: ${baseUrl} did not load (${String(e.message).split('\n')[0].slice(0, 160)})`);
    }
    let u = await settle(page);

    if (mode === 'probe') {
      await close();
      if (onIdp(u)) out(5, `needs sign-in: ${baseUrl} redirected to ${new URL(u).hostname}`);
      out(0, `ok: session valid (${new URL(u).hostname}${new URL(u).pathname})`);
    }

    // Some apps show a landing page with a sign-in button before redirecting.
    if (!onIdp(u)) {
      const btn = page.getByRole('button', { name: /^(log ?in|sign ?in)$/i })
        .or(page.getByRole('link', { name: /^(log ?in|sign ?in)$/i })).first();
      if (await btn.isVisible({ timeout: 3000 }).catch(() => false)) {
        await btn.click();
        u = await settle(page);
      }
    }
    if (!onIdp(u)) {
      // Already signed in (no IdP hop): the fresh context had no cookies, so
      // this is unexpected; save nothing and say where we ended up.
      await close();
      out(4, `unreachable: ${baseUrl} never reached the IdP (ended on ${new URL(u).hostname}${new URL(u).pathname})`);
    }

    const account = a4;
    const form = page.locator('form').first();
    const idField = form.getByLabel(/username|email/i)
      .or(form.getByPlaceholder(/username|email/i))
      .or(form.locator("input[name='identifier']")).first();
    await idField.waitFor({ state: 'visible', timeout: 30000 });
    await idField.fill(account);
    await form.getByRole('button', { name: /^(next|sign in)$/i }).first().click();

    const pwField = form.getByLabel(/password/i)
      .or(form.getByPlaceholder(/password/i))
      .or(form.locator("input[type='password']")).first();
    const appeared = await pwField.waitFor({ state: 'visible', timeout: 20000 }).then(() => true).catch(() => false);
    if (!appeared) {
      const t = await bodyText(page);
      await close();
      if (REJECTED.test(t)) out(3, `rejected: ${t.match(REJECTED)[0]}`);
      if (CHALLENGE.test(t)) out(2, `challenge: ${t.match(CHALLENGE)[0]} (before the password step)`);
      out(4, 'unreachable: the IdP never showed a password field');
    }
    await pwField.fill(password);
    await form.getByRole('button', { name: /^(next|sign in|verify)$/i }).first().click();

    // Leave the IdP, or find out why not.
    const end = Date.now() + 45000;
    while (Date.now() < end && onIdp(page.url())) {
      await page.waitForTimeout(1000);
      const t = await bodyText(page);
      if (REJECTED.test(t)) { await close(); out(3, `rejected: ${t.match(REJECTED)[0]}`); }
      if (CHALLENGE.test(t)) { await close(); out(2, `challenge: ${t.match(CHALLENGE)[0]}`); }
    }
    if (onIdp(page.url())) { await close(); out(4, 'unreachable: still on the IdP 45s after the password'); }
    u = await settle(page);
    if (onIdp(u)) { await close(); out(4, 'unreachable: the app sent us back to the IdP'); }

    fs.mkdirSync(path.dirname(statePath), { recursive: true, mode: 0o700 });
    const tmp = `${statePath}.tmp-${process.pid}`;
    const state = await ctx.storageState();
    fs.writeFileSync(tmp, JSON.stringify(state), { mode: 0o600 });
    fs.renameSync(tmp, statePath);
    await close();
    out(0, `ok: signed in, session saved (${state.cookies.length} cookies, landed on ${new URL(u).hostname}${new URL(u).pathname})`);
  } catch (e) {
    await close();
    // Playwright errors name selectors and URLs, never filled values.
    out(4, `unreachable: ${String(e.message).split('\n')[0].slice(0, 200)}`);
  }
})();
