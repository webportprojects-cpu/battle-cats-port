/* relay/worker.js - the static-host relay for this port.

GitHub Pages (and any other static host) can serve the files but cannot do the two things index.html asks a server
for, because it runs no code:

  /proxy?url=...   the game's own network traffic (first-run asset download, online features). The game's servers
                   send no CORS headers, so the page cannot call them directly.
  /wv/<host>/...   the game's in-game web pages (WebView), so the overlay can look inside them; and /wv-api/, the
                   page a ponos-api:// jump lands on, which tells the game about it.

Both routes answer with the same shapes serve_game.py produces, so index.html needs only this file's address (the
RELAY line near its top). Deploy this file anywhere that runs a Worker fetch handler; nothing else is needed.
*/

const API_SCHEME = 'ponos-api://';
const API_PATH = '/wv-api/';

/* ---- who may use this relay -------------------------------------------------------------------------------------
 * The port on GitHub Pages is the client; localhost is here so the same files can be run and tested locally. The
 * relay's own origin is allowed as well, because the pages it serves (/wv/, /wv-api/) load their own scripts and
 * links through it.
 *
 * A browser reports the caller in Origin (a fetch) or Referer (a page, script or image load), and a program outside
 * a browser can simply write those headers, so this keeps other *sites*, stray embeds and crawlers off the shared
 * daily quota - it is not a login and it is not what stops a determined person. Adding one would mean accounts or a
 * secret, and a secret shipped in the page is not one either. */
const CLIENTS = ['https://webportprojects-cpu.github.io'];
const LOCAL_HOSTS = ['localhost', '127.0.0.1'];   /* any port, so the local test server works */

function caller(request) {
  const origin = request.headers.get('Origin');
  if (origin) return origin;
  const referer = request.headers.get('Referer');
  if (!referer) return '';
  try { return new URL(referer).origin; } catch (e) { return ''; }
}

/* the caller's origin when it may use the relay, '' when it may not */
function permitted(request, self) {
  const origin = caller(request);
  if (!origin || origin === 'null') return '';
  if (origin === self || CLIENTS.indexOf(origin) >= 0) return origin;
  try { if (LOCAL_HOSTS.indexOf(new URL(origin).hostname) >= 0) return origin; } catch (e) {}
  return '';
}

const BASE_CORS = {
  'Access-Control-Allow-Methods': 'GET, HEAD, POST, PUT, PATCH, DELETE, OPTIONS',
  'Access-Control-Allow-Headers': '*',
  'Access-Control-Expose-Headers': 'X-Proxy-Status, X-Proxy-Headers, X-Proxy-Error',
  'Access-Control-Max-Age': '86400',
};
/* the page is cross-origin isolated (COOP/COEP), so everything it embeds has to opt in: a Cross-Origin-Resource-Policy
   header is what lets the isolated page frame a page from here. */
const RESOURCE = { 'Cross-Origin-Resource-Policy': 'cross-origin' };
/* A page served into that frame must be isolated too: with the resource policy alone a browser running the game under
   COEP: require-corp drops the frame (net::ERR_BLOCKED_BY_RESPONSE) - measured, not assumed. */
const FRAME_DOC = {
  'Cross-Origin-Resource-Policy': 'cross-origin',
  'Cross-Origin-Embedder-Policy': 'require-corp',
};
/* a request the browser shaped must not drag its own connection headers along (same list as serve_game.py) */
const DROP = new Set(['host', 'connection', 'content-length', 'accept-encoding', 'origin', 'referer',
                      'sec-fetch-mode', 'sec-fetch-site', 'sec-fetch-dest',
                      'x-proxy-method', 'x-proxy-headers']);
const SCRIPT_SRC = /(<script\b[^>]*\bsrc=["'])([^"']+)(["'])/gi;

/* answers go only to the origin that was allowed to ask; no other site can read them */
function cors(origin, extra) {
  return Object.assign({}, BASE_CORS, RESOURCE, {
    'Access-Control-Allow-Origin': origin,
    'Vary': 'Origin',
  }, extra || {});
}

/* a WebView page's jump to the app's own scheme becomes a load of /wv-api/, which reports it to the game (Chrome
   silently drops a custom scheme inside a frame). Script URLs get a new query so a copy the browser cached before
   this rewrite cannot keep the dead jump alive. */
function rewritePage(text) {
  text = text.split(API_SCHEME).join(API_PATH + API_SCHEME);
  return text.replace(SCRIPT_SRC, (match, before, src, after) => {
    if (/^(data:|javascript:|#)/i.test(src) || src.indexOf('?') >= 0) return match;
    return before + src + '?wv=1' + after;
  });
}

/* ---- /proxy?url=...: the game's network traffic, with the answer's status and headers in X-Proxy-* -------------- */
async function proxy(url, request, origin) {
  const target = url.searchParams.get('url');
  if (!target) return new Response('missing url', { status: 400, headers: cors(origin) });

  let headers = {};
  const raw = request.headers.get('X-Proxy-Headers');
  if (raw) {
    try { headers = JSON.parse(decodeURIComponent(raw)); } catch (e) { headers = {}; }
  }
  if (!headers || typeof headers !== 'object') headers = {};
  const clean = {};
  for (const name in headers) {
    if (DROP.has(String(name).toLowerCase())) continue;
    clean[name] = String(headers[name]);
  }

  const method = (request.headers.get('X-Proxy-Method') || request.method || 'GET').toUpperCase();
  let body;
  if (method !== 'GET' && method !== 'HEAD') {
    const bytes = await request.arrayBuffer();
    if (bytes && bytes.byteLength) body = bytes;
  }

  try {
    const answer = await fetch(target, { method, headers: clean, body, redirect: 'manual' });
    const seen = {};
    answer.headers.forEach((value, name) => { seen[name] = value; });
    return new Response(answer.body, {
      status: 200,   // the real status travels in X-Proxy-Status; the page maps it back for the game
      headers: cors(origin, {
        'X-Proxy-Status': String(answer.status),
        'X-Proxy-Headers': encodeURIComponent(JSON.stringify(seen)),
        'Content-Type': answer.headers.get('content-type') || 'application/octet-stream',
        'Cache-Control': 'no-store',
      }),
    });
  } catch (e) {
    // the page turns X-Proxy-Status 0 into a failed request for the game
    return new Response('', {
      status: 200,
      headers: cors(origin, { 'X-Proxy-Status': '0', 'X-Proxy-Error': String((e && e.message) || e).slice(0, 300) }),
    });
  }
}

/* ---- /wv/<host>/<path>: an in-game web page, served from here so the overlay can look inside it ---------------- */
async function webview(url, origin) {
  const rest = url.pathname.slice('/wv/'.length);
  const slash = rest.indexOf('/');
  const host = slash < 0 ? rest : rest.slice(0, slash);
  if (!host) return new Response('no host', { status: 404, headers: cors(origin) });
  const target = 'https://' + host + (slash < 0 ? '/' : rest.slice(slash)) + url.search;

  let answer;
  try { answer = await fetch(target, { redirect: 'follow' }); }
  catch (e) { return new Response('cannot load ' + target, { status: 502, headers: cors(origin) }); }

  const type = (answer.headers.get('content-type') || '').toLowerCase();
  const headers = cors(origin, {
    'Content-Type': answer.headers.get('content-type') || 'text/html; charset=utf-8',
    'Cache-Control': 'no-store',
  });
  if (/html|javascript|ecmascript/.test(type)) {
    return new Response(rewritePage(await answer.text()), { status: answer.status, headers: Object.assign(headers, FRAME_DOC) });
  }
  return new Response(answer.body, { status: answer.status, headers });
}

/* ---- /wv-api/<the ponos-api:// url>: tell the game, then step back so the frame shows the page it was on ------ */
function apiPage(url, origin) {
  const html = '<!doctype html><meta charset="utf-8"><title></title><script>\n' +
    'var u = location.pathname.slice(' + API_PATH.length + ') + location.search + location.hash;\n' +
    "try { parent.postMessage({ arecompApi: u }, '*'); } catch (e) {}\n" +
    'setTimeout(function () { try { history.back(); } catch (e) {} }, 60);\n' +
    '<' + '/script>';
  return new Response(html, {
    status: 200,
    headers: cors(origin, Object.assign({ 'Content-Type': 'text/html; charset=utf-8', 'Cache-Control': 'no-store' },
                                        FRAME_DOC)),
  });
}

export default {
  async fetch(request) {
    const url = new URL(request.url);

    /* An in-game page that jumps to ponos-api:// lands here: a navigation inside a frame we did not write, so its
       Referer is the page's own business (a page that sets no-referrer sends none). Nothing is fetched for this
       answer - it is a few lines of script that post one message - so it is served without asking who called. */
    if (url.pathname.indexOf(API_PATH) === 0) return apiPage(url, url.origin);

    const origin = permitted(request, url.origin);
    if (!origin) {
      return new Response('this relay serves https://webportprojects-cpu.github.io/battle-cats-port/ only\n',
                          { status: 403, headers: { 'Content-Type': 'text/plain; charset=utf-8', 'Cache-Control': 'no-store' } });
    }
    if (request.method === 'OPTIONS') return new Response(null, { status: 204, headers: cors(origin) });
    if (url.pathname === '/proxy' || url.pathname === '/proxy/') return proxy(url, request, origin);
    if (url.pathname.indexOf('/wv/') === 0) return webview(url, origin);
    return new Response('battle-cats-port relay: /proxy?url=... and /wv/<host>/<path>\n',
                        { status: 200, headers: cors(origin, { 'Content-Type': 'text/plain; charset=utf-8' }) });
  },
};
