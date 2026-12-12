// The visible half of the snapshot freshness contract (engram#5100 slice 4).
//
// Viz reads only files an owner published, so every page that shows snapshot data must say, in
// the page, WHEN the file was built and whether that is stale or in the future, and must show
// the notes the server attached (for example "shown in place of the refused own view"). One
// snippet for every such page: the graph, health, stats and moments pages each load it and call
//
//     engramSnapshotBanner.show(payload)
//
// with the payload they fetched, BEFORE they branch on an error, so an unavailable seat still
// shows its notes. The payload names the facts as `snapshot.built_at`, `snapshot.stale`,
// `snapshot.future` and `notes` (viz/server.py `Handler._page`).
//
// Everything goes into the DOM through textContent: a note carries text out of a published file
// (a refusal's detail), so it is never HTML. `describe` is pure and is what the cells execute.
(function (root) {
  'use strict';

  var HOST_ID = 'snapshot-banner';

  // [{mark, text}] for one payload: `built_at`, then `stale` and/or `future`, then one `note` per
  // note. An empty list means the payload says nothing about a snapshot.
  function describe(payload) {
    var out = [];
    if (!payload || typeof payload !== 'object') return out;
    var snap = payload.snapshot;
    if (snap && typeof snap === 'object' && snap.built_at) {
      var what = snap.view ? ' (' + snap.view + ' view, the snapshot build, not live)'
                           : ' (the snapshot build, not live)';
      out.push({mark: 'built_at', text: 'As of ' + String(snap.built_at) + what});
      if (snap.stale === true) {
        out.push({mark: 'stale',
                  text: 'STALE: this snapshot is older than twice its publish interval'});
      }
      if (snap.future === true) {
        out.push({mark: 'future',
                  text: 'FUTURE: this snapshot is dated ahead of this clock, so its age is unknown'});
      }
    }
    var notes = Array.isArray(payload.notes) ? payload.notes : [];
    notes.forEach(function (n) {
      if (typeof n === 'string' && n) out.push({mark: 'note', text: n});
    });
    return out;
  }

  var STYLE = {
    built_at: 'color:#7ecfff',
    stale: 'color:#ff9800;font-weight:600',
    future: 'color:#ff5252;font-weight:600',
    note: 'color:#e8d9b5'
  };

  // Put (or replace) the one banner right under the nav bar. No banner when there is nothing to say.
  function show(payload) {
    var old = document.getElementById(HOST_ID);
    if (old) old.remove();
    var lines = describe(payload);
    if (!lines.length) return;
    var host = document.createElement('div');
    host.setAttribute('id', HOST_ID);
    host.setAttribute('role', 'status');
    host.style.cssText = 'font-size:12px;line-height:1.5;padding:4px 24px 8px;flex-shrink:0';
    lines.forEach(function (l) {
      var row = document.createElement('div');
      row.setAttribute('data-mark', l.mark);
      row.style.cssText = STYLE[l.mark] || '';
      row.textContent = l.text;
      host.appendChild(row);
    });
    var nav = document.querySelector('.nav');
    if (nav && nav.insertAdjacentElement) nav.insertAdjacentElement('afterend', host);
    else document.body.insertBefore(host, document.body.firstChild);
  }

  root.engramSnapshotBanner = {describe: describe, show: show};
}(typeof window !== 'undefined' ? window : globalThis));
