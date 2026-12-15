const test = require('node:test');
const assert = require('node:assert/strict');
const { route } = require('../rc_gateway.cjs');

const gateway = { url: 'https://gateway.example/prefix/', token: 'gateway-test' };
const headers = {
  authorization: 'Bearer account-test', cookie: 'private', 'x-api-key': 'private',
  'anthropic-version': '2023-06-01', 'proxy-authorization': 'private',
};

test('registration and session events keep the account and first-party host', () => {
  for (const path of ['/v1/sessions', '/v1/sessions/abc/events?stream=true', '/api/oauth/profile']) {
    const result = route({ url: path, headers }, gateway);
    assert.equal(result.chat, false);
    assert.equal(result.url.href, 'https://api.anthropic.com' + path);
    assert.equal(result.headers.authorization, headers.authorization);
    assert.equal(result.headers['proxy-authorization'], undefined);
  }
});

test('message generation and token counting use only gateway credentials', () => {
  for (const path of ['/v1/messages?beta=true', '/v1/messages/count_tokens']) {
    const result = route({ url: path, headers }, gateway);
    assert.equal(result.chat, true);
    assert.equal(result.url.href, 'https://gateway.example/prefix' + path);
    assert.deepEqual(result.headers, {
      'anthropic-version': '2023-06-01', authorization: 'Bearer gateway-test',
    });
  }
});
