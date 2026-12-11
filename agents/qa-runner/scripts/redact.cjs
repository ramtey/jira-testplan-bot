// Strip credentials from anything a qa-runner script writes as evidence.
// The Python twin is src/uat_mcp/redact.py (its docstring lists what goes);
// both are tested against tests/fixtures/evidence_redaction_cases.json, so
// change them together.
//
//   const { redact } = require('./redact.cjs');
//   fs.writeFileSync(file, JSON.stringify(redact(record)));
'use strict';

const MASK = 'REDACTED';

const SECRET_KEY = /^(authorization|proxy-authorization|cookie|set-cookie|x-api-key|x-amz-security-token|_ssptoken|access_token|id_token|refresh_token)$/i;
const ALREADY = new Set([null, undefined, '', MASK, '<redacted>']);

const PATTERNS = [
  // query parameters: ?X-Amz-Signature=…&sig=…#access_token=…
  [/([?&;#](?:x-amz-[a-z0-9-]+|signature|sig|_ssptoken|access_token|id_token|refresh_token)=)(?!REDACTED\b)([^\s"'&;#<>\\]+)/gi,
    (_m, head) => `${head}${MASK}`],
  // unambiguous names in any name=value / name: value / "name": "value" form
  [/(?<![A-Za-z0-9_-])(x-amz-security-token|x-amz-signature|x-amz-credential|_ssptoken|access_token|id_token|refresh_token)(?![A-Za-z0-9_-])("?\s*[:=]\s*"?)(?!REDACTED\b)([^\s"'&;,<>}\]\\]+)/gi,
    (_m, k, sep) => `${k}${sep}${MASK}`],
  // Authorization: [scheme] credential (the scheme stays)
  [/(?<![A-Za-z0-9_-])((?:proxy-)?authorization"?\s*[:=]\s*"?)(?:(bearer|basic|token|digest)\s+)?(?!REDACTED\b)([^\s"',;}<>\\]{8,})/gi,
    (_m, head, scheme) => `${head}${scheme ? `${scheme} ` : ''}${MASK}`],
  // Bearer <token> anywhere (prose like "Bearer token for user A" is too short to match)
  [/\b(bearer)\s+(?!REDACTED\b)[A-Za-z0-9._~+/-]{16,}=*/gi, (_m, b) => `${b} ${MASK}`],
  // JWTs
  [/\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}/g, () => MASK],
  // KEY20…-style keys (KEY + a 20xx date stamp + random tail)
  [/\bKEY20[A-Za-z0-9_-]{8,}/g, () => MASK],
];

function redactText(text) {
  let s = String(text);
  for (const [re, fn] of PATTERNS) s = s.replace(re, fn);
  return s;
}

function redact(value) {
  if (typeof value === 'string') return redactText(value);
  if (Array.isArray(value)) return value.map(redact);
  if (value && typeof value === 'object') {
    const out = {};
    for (const [k, v] of Object.entries(value)) {
      out[k] = SECRET_KEY.test(k) && !ALREADY.has(v) ? MASK : redact(v);
    }
    return out;
  }
  return value;
}

module.exports = { redact, redactText, MASK };
