// Local test for edge/edge-auth.js with a mocked CloudFront key value store.
// Run: node local/test-edge-auth.cjs
const fs = require('fs');
const path = require('path');
const crypto = require('crypto');
const assert = require('assert');

const raw = fs.readFileSync(path.join(__dirname, '..', 'edge', 'edge-auth.js'), 'utf8');

// Node accepts syntax that the CloudFront Functions JS 2.0 runtime rejects at run time
// (FunctionExecutionError, HTTP 503). Fail on the known cases before running the logic tests.
const code = raw.replace(/\/\/.*$/gm, '');
const unsupported = [
  [/\bfor\s*\([^)]*\bof\b/, 'for...of'],
  [/\bclass\s+\w/, 'class declarations'],
  [/\bfunction\s*\*/, 'generators'],
  [/\.(map|forEach|filter|reduce|some|every|find)\s*\(\s*async\b/, 'async callbacks'],
];
for (const [re, name] of unsupported) {
  assert(!re.test(code), `edge-auth.js uses ${name}, which CloudFront Functions JS 2.0 does not support`);
}
console.log('ok  no unsupported syntax for cloudfront-js-2.0');

const src = raw.replace("import cf from 'cloudfront';", '');
const sha = (s) => crypto.createHash('sha256').update(s).digest('hex');
const store = { 'token-metrics': sha('metrics-token'), 'token-events': sha('events-token') };
const cf = { kvs: () => ({ get: async (k) => { if (!(k in store)) throw new Error('KeyNotFound'); return store[k]; } }) };
const handler = new Function('cf', 'require', `${src}\nreturn handler;`)(cf, require);

const req = (method, uri, auth) => ({ request: { method, uri, headers: auth ? { authorization: { value: auth } } : {} } });

(async () => {
  const cases = [
    ['POST', '/v1/metrics', 'Bearer metrics-token', 'pass'],
    ['POST', '/v1/logs', 'Bearer events-token', 'pass'],
    ['POST', '/v1/logs', 'Bearer wrong', 401],
    ['POST', '/v1/metrics', undefined, 401],
    ['POST', '/v1/metrics', 'Basic abc', 401],
    ['GET', '/v1/metrics', 'Bearer metrics-token', 404],
    ['POST', '/v1/traces', 'Bearer metrics-token', 404],
    ['POST', '/', 'Bearer metrics-token', 404],
  ];
  for (const [m, u, a, want] of cases) {
    const r = await handler(req(m, u, a));
    const got = r.statusCode ? r.statusCode : 'pass';
    assert.strictEqual(got, want, `${m} ${u} ${a}: got ${got}, want ${want}`);
    console.log(`ok  ${m} ${u} ${a || '(no auth)'} -> ${got}`);
  }
})().catch((e) => { console.error(e.message); process.exit(1); });
