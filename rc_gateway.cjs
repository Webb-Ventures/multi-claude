// Private HTTPS proxy for one foreground Claude Remote Control process.
// Only api.anthropic.com is terminated here. Other HTTPS connections stay encrypted.
const http = require('node:http');
const https = require('node:https');
const net = require('node:net');
const readline = require('node:readline');
const { randomBytes } = require('node:crypto');

const api = 'api.anthropic.com';
const messageHeaders = new Set([
  'accept', 'accept-encoding', 'anthropic-beta', 'anthropic-version', 'content-encoding',
  'content-length', 'content-type', 'user-agent', 'x-app', 'x-client-request-id',
]);

function route(req, gateway) {
  const url = new URL('https://' + api + req.url);
  if (/^\/v1\/messages(?:\/count_tokens)?\/?$/.test(url.pathname)) {
    // Never send the account's OAuth, cookies, or device headers to the gateway.
    const headers = Object.fromEntries(Object.entries(req.headers).filter(([key]) => messageHeaders.has(key)));
    headers.authorization = 'Bearer ' + gateway.token;
    return { url: new URL(gateway.url + url.pathname.slice(1) + url.search), headers, chat: true };
  }
  const headers = { ...req.headers };
  delete headers['proxy-authorization'];
  delete headers['proxy-connection'];
  delete headers.host;
  return { url, headers, chat: false };
}

function forward(req, res, gateway) {
  if (!req.url.startsWith('/') || ![api, api + ':443'].includes(req.headers.host)) {
    return res.writeHead(400).end();
  }
  const { url, headers, chat } = route(req, gateway);
  const client = url.protocol === 'https:' ? https : http;
  const upstream = client.request(url, { method: req.method, headers }, (reply) => {
    if (chat && reply.statusCode >= 300 && reply.statusCode < 400) {
      reply.destroy();
      return res.writeHead(502).end();
    }
    if (chat) delete reply.headers['set-cookie'];
    res.writeHead(reply.statusCode, reply.headers);
    reply.on('error', () => res.destroy());
    reply.pipe(res);
  });
  upstream.on('error', () => {
    if (res.headersSent) res.destroy();
    else res.writeHead(502).end();
  });
  res.on('close', () => upstream.destroy());
  req.pipe(upstream);
}

function start({ key, cert, gateway }) {
  const credentials = 'rc:' + randomBytes(32).toString('hex');
  const auth = 'Basic ' + Buffer.from(credentials).toString('base64');
  const local = https.createServer({ key, cert }, (req, res) => forward(req, res, gateway));
  // An RC WebSocket on the API host uses the account connection, never the gateway.
  local.on('upgrade', (req, socket, head) => {
    if (!req.url.startsWith('/') || req.headers.upgrade?.toLowerCase() !== 'websocket') return socket.destroy();
    const { url, headers, chat } = route(req, gateway);
    if (chat) return socket.destroy();
    const upstream = https.request(url, { headers });
    upstream.on('upgrade', (reply, remote, rest) => {
      socket.write('HTTP/1.1 101 Switching Protocols\r\n');
      for (const [name, value] of Object.entries(reply.headers)) socket.write(name + ': ' + value + '\r\n');
      socket.write('\r\n');
      if (rest.length) socket.write(rest);
      if (head.length) remote.write(head);
      remote.on('error', () => socket.destroy());
      socket.on('close', () => remote.destroy());
      socket.pipe(remote).pipe(socket);
    });
    upstream.on('response', reply => { reply.destroy(); socket.destroy(); });
    upstream.on('error', () => socket.destroy());
    socket.on('error', () => upstream.destroy());
    upstream.end();
  });
  const proxy = http.createServer((req, res) => res.writeHead(405).end());
  proxy.on('connect', (req, socket, head) => {
    socket.on('error', () => socket.destroy());
    if (req.headers['proxy-authorization'] !== auth) {
      // git (curl anyauth) sends credentials only after a challenge that names a
      // scheme, and retries on the same connection, so keep it open for the retry.
      socket.write('HTTP/1.1 407 Proxy Authentication Required\r\n' +
        'Proxy-Authenticate: Basic realm="multi-claude"\r\nContent-Length: 0\r\n\r\n');
      if (socket.challenged) return socket.end();
      socket.challenged = true;
      if (head.length) socket.unshift(head);
      proxy.emit('connection', socket);
      return;
    }
    const connected = 'HTTP/1.1 200 Connection Established\r\n\r\n';
    if (req.url.toLowerCase() === api + ':443') {
      socket.write(connected);
      if (head.length) socket.unshift(head);
      local.emit('connection', socket);
      return;
    }
    const target = /^([a-zA-Z0-9_.-]+|\[[0-9a-fA-F:]+\]):(\d+)$/.exec(req.url);
    if (!target || Number(target[2]) > 65535) return socket.destroy();
    const remote = net.connect(Number(target[2]), target[1].replace(/[\[\]]/g, ''), () => {
      socket.write(connected);
      if (head.length) remote.write(head);
      socket.pipe(remote).pipe(socket);
    });
    remote.on('error', () => socket.destroy());
    socket.on('close', () => remote.destroy());
  });
  proxy.listen(0, '127.0.0.1', () => {
    process.stdout.write('http://' + credentials + '@127.0.0.1:' + proxy.address().port + '\n');
  });
}

if (require.main === module) {
  // The Python launcher owns the pipe. Never log traffic or the startup secrets.
  process.stdin.on('end', () => process.exit(0));
  readline.createInterface({ input: process.stdin }).once('line', line => start(JSON.parse(line)));
}

module.exports = { route };
