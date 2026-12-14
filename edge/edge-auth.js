// Kiro Insights PoC - CloudFront Function (cloudfront-js-2.0), viewer request.
//
// Rejects at the edge every request that is not an OTLP POST carrying one of the two bearer
// tokens stored in Kiro's secrets. Requests without a valid token never reach the origin.
//
// The key value store holds SHA-256 hex digests (never the tokens themselves):
//   token-metrics  sha256(<token in kiro-insights/otel-metrics>)
//   token-events   sha256(<token in kiro-insights/otel-events>)
// scripts/kiro_poc.py sync-kiro-secrets writes these keys.
//
// Runtime limits (CloudFront Functions JS 2.0): no for...of, no async closures or async callbacks.
// Use plain for loops and await only directly inside handler().
import cf from 'cloudfront';

const crypto = require('crypto');
const kvs = cf.kvs();
const KEYS = ['token-metrics', 'token-events'];
const PATHS = { '/v1/metrics': true, '/v1/logs': true };

function reject(code, text) {
  return { statusCode: code, statusDescription: text };
}

async function handler(event) {
  const request = event.request;
  if (request.method !== 'POST' || !PATHS[request.uri]) {
    return reject(404, 'Not Found');
  }
  const header = request.headers.authorization;
  if (!header || header.value.indexOf('Bearer ') !== 0) {
    return reject(401, 'Unauthorized');
  }
  const digest = crypto.createHash('sha256').update(header.value.substring(7)).digest('hex');
  for (let i = 0; i < KEYS.length; i++) {
    let stored = null;
    try {
      stored = await kvs.get(KEYS[i]);
    } catch (e) {
      stored = null; // key not present: try the next one
    }
    if (stored === digest) {
      return request;
    }
  }
  return reject(401, 'Unauthorized');
}
