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

test('the proxy challenges with Basic so git can authenticate', { skip: !hasOpenSSL() }, async () => {
  const { spawn, execFileSync } = require('node:child_process');
  const fs = require('node:fs');
  const os = require('node:os');
  const path = require('node:path');
  const net = require('node:net');
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'rc-gw-'));
  try {
    execFileSync('openssl', ['req', '-x509', '-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:P-256',
      '-nodes', '-subj', '/CN=api.anthropic.com', '-days', '1',
      '-keyout', path.join(dir, 'k'), '-out', path.join(dir, 'c')], { stdio: 'ignore' });
    const child = spawn(process.execPath, [path.join(__dirname, '..', 'rc_gateway.cjs')],
      { stdio: ['pipe', 'pipe', 'ignore'] });
    child.stdin.write(JSON.stringify({ key: fs.readFileSync(path.join(dir, 'k'), 'utf8'),
      cert: fs.readFileSync(path.join(dir, 'c'), 'utf8'), gateway }) + '\n');
    const address = await new Promise(resolve => child.stdout.once('data', d => resolve(String(d).trim())));
    const { port } = new URL(address);
    const reply = await new Promise((resolve, reject) => {
      const socket = net.connect(Number(port), '127.0.0.1', () =>
        socket.write('CONNECT example.invalid:443 HTTP/1.1\r\nHost: example.invalid:443\r\n\r\n'));
      // The first 407 keeps the connection open for the retry; a second one closes it.
      let data = '';
      let retried = false;
      socket.on('data', d => {
        data += d;
        if (!retried && data.includes('\r\n\r\n')) {
          retried = true;
          socket.write('CONNECT example.invalid:443 HTTP/1.1\r\nHost: example.invalid:443\r\n\r\n');
        }
      });
      socket.on('end', () => resolve(data));
      socket.on('error', reject);
    });
    child.stdin.end();
    assert.equal(reply.match(/HTTP\/1\.1 407 /g).length, 2);
    assert.match(reply, /\r\nProxy-Authenticate: Basic realm="multi-claude"\r\n/i);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

function hasOpenSSL() {
  try { require('node:child_process').execFileSync('openssl', ['version'], { stdio: 'ignore' }); return true; }
  catch { return false; }
}
