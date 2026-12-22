// The send guard for scripts that send requests from inside a page
// (api-check.cjs). The same floor as src/app/send_guard.py: a test compares
// the two and runs tests/fixtures/send_guard_cases.json through both.
// Never edited by the runner.
//
// refusal(method, url, extra) -> reason string, or null when the request
// cannot notify anyone. See send_guard.py for the three rules and why an
// anonymous write to a send route is refused too.
'use strict';

const READ_METHODS = ['GET', 'HEAD', 'OPTIONS'];

const ACTION_SEGMENTS = [
  'send', 'resend', 'sendnow', 'sendall', 'sendreminder', 'sendreminders', 'remind', 'reminders:send',
  'notify', 'notification', 'notifications', 'emails', 'sendemail', 'sendemails', 'sms', 'text',
  'invite', 'invites', 'invitation', 'invitations', 'signnow', 'inperson', 'inpersonsession',
  'inpersonverificationcode', 'verificationcode', 'signingsession', 'signersession', 'signertoken',
  'deliver', 'dispatch', 'publish', 'broadcast',
];

const NOTIFY_WORDS = [
  'send', 'remind', 'email', 'notif', 'sms', 'text-message', 'textmessage', 'invite', 'invitation',
  'signnow', 'sign-now', 'inperson', 'in-person', 'signingsession', 'verificationcode', 'signertoken',
  'cancel', 'correct', 'void', 'share', 'signer', 'recipient', 'deliver', 'dispatch', 'publish',
];

const QUERY_SWITCH = '(?i)^(send|notify|email|sms|remind)[a-z_]*$|notif|sendemail|sendnotification';
const QUERY_SWITCH_RE = new RegExp(QUERY_SWITCH.replace('(?i)', ''), 'i');
const FALSE_VALUES = ['', 'false', '0', 'no', 'off', 'none'];

const FLOOR = { action_segments: ACTION_SEGMENTS, notify_words: NOTIFY_WORDS, query_switch: QUERY_SWITCH,
  read_methods: [...READ_METHODS].sort() };

function decode(s) { try { return decodeURIComponent(s); } catch { return s; } }
function norm(seg) { return decode(seg).toLowerCase().replace(/[-_.]/g, ''); }

function split(url) {
  // Absolute or a bare path; never throws.
  let path = String(url || '');
  let query = '';
  const m = /^[a-z][a-z0-9+.-]*:\/\/[^/?#]*/i.exec(path);
  if (m) path = path.slice(m[0].length);
  const hash = path.indexOf('#');
  if (hash >= 0) path = path.slice(0, hash);
  const q = path.indexOf('?');
  if (q >= 0) { query = path.slice(q + 1); path = path.slice(0, q); }
  return { path, query };
}

function refusal(method, url, extra) {
  method = String(method || 'GET').toUpperCase();
  const { path, query } = split(url);
  const lowered = decode(path).toLowerCase();
  const segments = path.split('/').filter(Boolean);
  const actions = new Set(ACTION_SEGMENTS.map(norm));
  for (const seg of segments) {
    if (actions.has(norm(seg))) return `send guard: path segment '${seg}' is a notify action (${method} ${path})`;
  }
  if (!READ_METHODS.includes(method)) {
    const squashed = lowered.replace(/[-_.]/g, '');
    for (const word of NOTIFY_WORDS) {
      if (lowered.includes(word) || squashed.includes(word.replace(/[-_.]/g, ''))) {
        return `send guard: ${method} on a path with '${word}' in it could notify someone (${method} ${path})`;
      }
    }
  }
  for (const pair of query.split('&').filter(Boolean)) {
    const eq = pair.indexOf('=');
    const key = decode((eq >= 0 ? pair.slice(0, eq) : pair).replace(/\+/g, ' '));
    const value = decode((eq >= 0 ? pair.slice(eq + 1) : '').replace(/\+/g, ' '));
    if (QUERY_SWITCH_RE.test(key) && !FALSE_VALUES.includes(value.trim().toLowerCase())) {
      return `send guard: query switch ${key}=${value} could notify someone`;
    }
  }
  for (const pattern of extra || []) {
    let re;
    try { re = new RegExp(pattern, 'i'); } catch {
      return `send guard: configured pattern '${pattern}' is not a valid regex, so every request is refused`;
    }
    if (re.test(path)) return `send guard: path matches the configured pattern '${pattern}' (${method} ${path})`;
  }
  return null;
}

module.exports = { refusal, FLOOR };
