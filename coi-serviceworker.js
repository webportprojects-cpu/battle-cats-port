/* coi-serviceworker.js - makes the page cross-origin isolated on hosts that cannot send headers (GitHub Pages, ...).
 *
 * The threaded build needs SharedArrayBuffer, which browsers only enable when the page is served with
 *   Cross-Origin-Opener-Policy: same-origin  and  Cross-Origin-Embedder-Policy: require-corp.
 * serve_game.py sends them; a static host usually cannot. This one file does both jobs:
 *  - loaded by the page (<script src="coi-serviceworker.js">, first thing in <head>): if the page is not isolated yet,
 *    it registers itself as a service worker and reloads once, so the worker controls the page;
 *  - running as that service worker: it passes every request through and adds the two headers (plus
 *    Cross-Origin-Resource-Policy) to each response, the page included.
 * Does nothing when the page is already isolated (a server that sends the headers). ?coi=0 turns it off.
 */
(function () {
    'use strict';

    if (typeof window === 'undefined') {
        /* ---------------- service worker ---------------- */
        self.addEventListener('install', function () { self.skipWaiting(); });
        self.addEventListener('activate', function (e) { e.waitUntil(self.clients.claim()); });
        self.addEventListener('message', function (e) {
            if (e.data === 'coi-unregister') self.registration.unregister();
        });
        self.addEventListener('fetch', function (e) {
            var req = e.request;
            /* a request the browser could only answer from cache for another origin: leave it alone */
            if (req.cache === 'only-if-cached' && req.mode !== 'same-origin') return;
            /* A static host fails a request now and then (GitHub Pages answers with edge errors while it publishes a
             * deploy, which used to leave the tab on "Failed to fetch" instead of the page). A read is simply asked
             * for again; anything that changes state is not repeated. */
            var pull = function () {
                return fetch(req).catch(function (err) {
                    if (req.method !== 'GET' && req.method !== 'HEAD') throw err;
                    return new Promise(function (go) { setTimeout(go, 400); }).then(function () { return fetch(req); });
                });
            };
            e.respondWith(pull().then(function (res) {
                if (res.status === 0) return res;   /* opaque (no-cors cross-origin): headers cannot be changed */
                var h = new Headers(res.headers);
                h.set('Cross-Origin-Opener-Policy', 'same-origin');
                h.set('Cross-Origin-Embedder-Policy', 'require-corp');
                h.set('Cross-Origin-Resource-Policy', 'cross-origin');
                return new Response(res.body, { status: res.status, statusText: res.statusText, headers: h });
            }).catch(function (err) {
                console.error('[coi] fetch failed', req.url, err);
                throw err;
            }));
        });
        return;
    }

    /* ---------------- page ---------------- */
    var KEY = 'coiReloadedOnce';
    if (/[?&]coi=0\b/.test(location.search)) return;
    if (window.crossOriginIsolated) { sessionStorage.removeItem(KEY); return; }   /* the server already did it */
    if (!window.isSecureContext || !('serviceWorker' in navigator)) {
        console.warn('[coi] cannot enable threads: needs https (or localhost) and service workers');
        return;
    }
    var src = document.currentScript && document.currentScript.src;
    if (!src) return;
    navigator.serviceWorker.register(src).then(function (reg) {
        /* the worker is installed but does not control this load yet: reload once so it does */
        var reload = function () {
            if (sessionStorage.getItem(KEY)) {
                console.warn('[coi] still not cross-origin isolated after a reload; threads will not work here');
                return;
            }
            sessionStorage.setItem(KEY, '1');
            location.reload();
        };
        if (navigator.serviceWorker.controller) { reload(); return; }   /* controlled but not isolated: old worker */
        var w = reg.installing || reg.waiting || reg.active;
        if (w && w.state === 'activated') { reload(); return; }
        if (w) w.addEventListener('statechange', function () { if (w.state === 'activated') reload(); });
        else navigator.serviceWorker.addEventListener('controllerchange', reload);
    }).catch(function (err) {
        console.error('[coi] service worker registration failed', err);
    });
})();
