// Fixed web walkthrough driver for web-record.sh. Never edited by the runner:
// the runner only writes the steps JSON, so `node` itself is never allowlisted.
//
//   node web-record.cjs <steps.json> <video-dir> <timing.json>
//
// Steps (one key per object, run in order):
//   {"goto": "https://app.example.com/home"}           host must match UAT_WEB_ALLOWED_HOSTS
//   {"click": "<playwright selector>"}                   pointer glides to it first
//   {"type": ["<selector>", "text"]}                     click, then type key by key
//   {"press": "Enter"}
//   {"select": ["<selector>", "value or label"]}
//   {"scroll": 600}                                      pixels, negative scrolls up
//   {"wait_for": "<selector>"}                           up to 30s
//   {"wait": 1500} / {"hold": 3000}                      ms; hold = keep the frame still for the viewer
//   {"viewport": [390, 844]}
//   {"say": "chapter label"}                              no-op, logged in the timing file
// Optional first object: {"options": {"viewport": [1280, 800], "slowMo": 250}}
'use strict';
// The timing file and the result line pass through redact.cjs: a step's URL or
// typed text can carry a signed URL or a token, and both end up in evidence.
const fs = require('fs');
const { redact } = require('./redact.cjs');

const [stepsPath, videoDir, timingPath] = process.argv.slice(2);
const pwPath = process.env.UAT_PLAYWRIGHT || require.resolve('playwright-core');
const { chromium } = require(pwPath);
const allowed = (process.env.UAT_WEB_ALLOWED_HOSTS || '')
  .split(',').map((h) => h.trim().toLowerCase()).filter(Boolean);
if (!allowed.length) {
  console.error('UAT_WEB_ALLOWED_HOSTS is empty: set it in qa-runner.env (comma-separated, *.example.com wildcards)');
  process.exit(1);
}
const storage = process.env.UAT_WEB_STORAGE_STATE || '';

function hostAllowed(url) {
  const host = new URL(url).hostname.toLowerCase();
  return allowed.some((p) => (p.startsWith('*.') ? host === p.slice(2) || host.endsWith(p.slice(1)) : host === p));
}

// Playwright videos do not draw the mouse; this dot follows it so viewers see where we click.
const CURSOR = `
  window.addEventListener('DOMContentLoaded', () => {
    const d = document.createElement('div');
    d.style.cssText = 'position:fixed;z-index:2147483647;pointer-events:none;width:18px;height:18px;' +
      'margin:-9px 0 0 -9px;border-radius:50%;background:rgba(255,64,64,.55);border:2px solid #fff;' +
      'box-shadow:0 0 4px rgba(0,0,0,.5);left:-40px;top:-40px;transition:transform .08s';
    document.documentElement.appendChild(d);
    addEventListener('mousemove', (e) => { d.style.left = e.clientX + 'px'; d.style.top = e.clientY + 'px'; }, true);
    addEventListener('mousedown', () => { d.style.transform = 'scale(.7)'; }, true);
    addEventListener('mouseup', () => { d.style.transform = 'scale(1)'; }, true);
  });`;

(async () => {
  let steps = JSON.parse(fs.readFileSync(stepsPath, 'utf8'));
  if (!Array.isArray(steps) || !steps.length) throw new Error('steps must be a non-empty JSON array');
  let opts = {};
  if (steps[0].options) { opts = steps[0].options; steps = steps.slice(1); }
  const [vw, vh] = opts.viewport || [1280, 800];
  const browser = await chromium.launch({ headless: true, slowMo: opts.slowMo ?? 250 });
  const ctx = await browser.newContext({
    viewport: { width: vw, height: vh },
    recordVideo: { dir: videoDir, size: { width: vw, height: vh } },
    ...(storage && fs.existsSync(storage) ? { storageState: storage } : {}),
  });
  await ctx.addInitScript(CURSOR);
  const page = await ctx.newPage();
  const t0 = Date.now();
  const timing = [];
  let pos = { x: vw / 2, y: vh / 2 };
  const glide = async (sel) => {
    const el = page.locator(sel).first();
    await el.scrollIntoViewIfNeeded({ timeout: 30000 });
    const b = await el.boundingBox();
    if (!b) throw new Error(`not visible: ${sel}`);
    const to = { x: b.x + b.width / 2, y: b.y + b.height / 2 };
    await page.mouse.move(to.x, to.y, { steps: 25 });
    pos = to;
    return el;
  };
  let failed = null;
  for (const [i, step] of steps.entries()) {
    const [kind, arg] = Object.entries(step)[0] || [];
    timing.push({ i, at: +((Date.now() - t0) / 1000).toFixed(1), kind, arg });
    try {
      switch (kind) {
        case 'goto':
          if (!hostAllowed(arg)) throw new Error(`host not allowed: ${arg} (UAT_WEB_ALLOWED_HOSTS)`);
          await page.goto(arg, { waitUntil: 'domcontentloaded', timeout: 60000 });
          await page.mouse.move(pos.x, pos.y);
          break;
        case 'click': await glide(arg); await page.mouse.down(); await page.mouse.up(); break;
        case 'type': await glide(arg[0]); await page.mouse.down(); await page.mouse.up();
          await page.keyboard.type(String(arg[1]), { delay: 60 }); break;
        case 'press': await page.keyboard.press(arg); break;
        case 'select': await glide(arg[0]);
          await page.locator(arg[0]).first().selectOption(String(arg[1])).catch(() =>
            page.locator(arg[0]).first().selectOption({ label: String(arg[1]) })); break;
        case 'scroll': await page.mouse.wheel(0, Number(arg)); break;
        case 'wait_for': await page.locator(arg).first().waitFor({ timeout: 30000 }); break;
        case 'wait': case 'hold': await page.waitForTimeout(Number(arg)); break;
        case 'viewport': await page.setViewportSize({ width: arg[0], height: arg[1] }); break;
        case 'say': break;
        default: throw new Error(`unknown step kind: ${kind}`);
      }
    } catch (e) {
      failed = { i, kind, arg, error: String(e.message || e).split('\n')[0] };
      await page.waitForTimeout(2000); // keep the failing frame on film
      break;
    }
  }
  timing.push({ end: +((Date.now() - t0) / 1000).toFixed(1), url: page.url(), failed });
  const video = page.video();
  await ctx.close();
  await browser.close();
  fs.writeFileSync(timingPath, JSON.stringify(redact(timing), null, 1));
  console.log(JSON.stringify(redact({ video: video ? await video.path() : null, failed })));
  process.exit(failed ? 3 : 0);
})().catch((e) => { console.error(redact(String(e.stack || e))); process.exit(1); });
