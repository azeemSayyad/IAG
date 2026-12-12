/*
 * Meetings on every portal page + the /sms app (like announcements.js). One poll of
 * GET /meetings/open (meetings of mine that aren't over) drives three things:
 *  - "You're invited" popup: once per meeting (again if its time or link changes), with
 *    the details, who created it and when. Not for the person who created it.
 *  - Sidebar badge on Meetings: how many are open; "Live" while one is running.
 *  - Reminder card, bottom left, from 10 minutes before until the planned end. It never
 *    blocks the page: the agent may be on a call. "Dismiss" hides it, and it comes back
 *    once when the meeting starts or if the time or the link changes.
 */
;(function () {
  "use strict";
  if (window.__ebMeetingReminder) return;
  window.__ebMeetingReminder = true;

  var isLocal = location.hostname === "localhost" || location.hostname === "127.0.0.1";
  var API = ((isLocal && location.port === "13000")
    ? location.protocol + "//" + location.hostname + ":18000" : location.origin) + "/api/v1";
  var KEY = "ebMeetingDismissed", SEEN = "ebMeetingSeen";

  function token() { try { return localStorage.getItem("access_token"); } catch (e) { return null; } }
  function dismissed() { try { return JSON.parse(localStorage.getItem(KEY) || "[]"); } catch (e) { return []; } }
  function dismiss(k) { try { localStorage.setItem(KEY, JSON.stringify(dismissed().concat(k).slice(-40))); } catch (e) {} }
  function seen() { try { return JSON.parse(localStorage.getItem(SEEN) || "[]"); } catch (e) { return []; } }
  function markSeen(k) { try { localStorage.setItem(SEEN, JSON.stringify(seen().concat(k).slice(-80))); } catch (e) {} }
  // Zoom meetings open inside the portal (/sms/#/meetings?join=<id>); Google Meet in a new tab.
  function setJoin(a, m) {
    var url = m.join_url || m.link;
    a.href = url;
    if (/^https?:/i.test(url)) { a.target = "_blank"; a.rel = "noopener noreferrer"; }
  }
  function seenKey(m) { return [m.id, m.starts_at, m.link].join("|"); }
  function keyOf(m) { return [m.id, m.starts_at, m.link, m.starts_in > 0 ? "soon" : "now"].join("|"); }

  var CSS =
    "#mtgCard{position:fixed;left:20px;bottom:20px;z-index:9300;width:min(340px,calc(100vw - 40px));padding:16px;border-radius:16px;" +
      "background:#fff;color:#0F172A;border:1px solid rgba(15,23,42,.1);border-left:4px solid var(--accent,#1E3A8A);" +
      "box-shadow:0 16px 40px rgba(15,23,42,.22);font:500 13px/1.45 Inter,system-ui,sans-serif}" +
    "@media(min-width:900px){#mtgCard{left:240px}}" +   // clear of the sidebar's Settings / Log out
    "#mtgCard .m-when{font-weight:700;color:var(--accent,#1E3A8A)}" +
    "#mtgCard .m-title{margin:2px 0 4px;font-size:15px;font-weight:700;overflow-wrap:anywhere}" +
    "#mtgCard .m-hint{color:#64748B}" +
    "#mtgCard .m-row{display:flex;gap:8px;margin-top:12px}" +
    "#mtgCard .m-row>*{flex:1;padding:9px 12px;border-radius:10px;font:700 13px Inter,system-ui,sans-serif;text-align:center;text-decoration:none;cursor:pointer}" +
    "#mtgCard a{background:var(--accent,#1E3A8A);color:#fff;border:1px solid transparent}" +
    "#mtgCard button{background:transparent;color:inherit;border:1px solid rgba(100,116,139,.35)}" +
    "html[data-mode='dark'] #mtgCard{background:#161A22;color:#EEF1F5;border-color:rgba(255,255,255,.1);border-left-color:var(--accent,#1E3A8A)}" +
    "html[data-mode='dark'] #mtgCard .m-when{color:#9CC3FF}html[data-mode='dark'] #mtgCard .m-hint{color:#8B95A5}" +
    ".sb-badge.mtg-live{background:#16A34A}" +
    "#mtgPop{position:fixed;inset:0;z-index:9200;display:flex;align-items:center;justify-content:center;padding:20px;background:rgba(15,23,42,.45)}" +
    "#mtgPop .p-box{width:min(440px,100%);max-height:calc(100vh - 40px);overflow:auto;padding:22px;border-radius:18px;background:#fff;color:#0F172A;" +
      "box-shadow:0 24px 60px rgba(15,23,42,.35);font:500 14px/1.5 Inter,system-ui,sans-serif}" +
    "#mtgPop .p-tag{font-size:12px;font-weight:700;letter-spacing:.04em;text-transform:uppercase;color:var(--accent,#1E3A8A)}" +
    "#mtgPop h2{margin:4px 0 14px;font-size:19px;line-height:1.3;font-weight:800;overflow-wrap:anywhere}" +
    "#mtgPop dl{display:grid;grid-template-columns:auto 1fr;gap:8px 14px;margin:0}" +
    "#mtgPop dt{color:#64748B;font-weight:600}#mtgPop dd{margin:0;overflow-wrap:anywhere}" +
    "#mtgPop .p-notes{margin-top:14px;padding:10px 12px;border-radius:10px;background:#F1F5F9;white-space:pre-wrap;overflow-wrap:anywhere}" +
    "#mtgPop .p-row{display:flex;flex-wrap:wrap;gap:8px;margin-top:18px}" +
    "#mtgPop .p-row>*{flex:1;min-width:120px;padding:10px 12px;border-radius:10px;font:700 13px Inter,system-ui,sans-serif;text-align:center;text-decoration:none;cursor:pointer}" +
    "#mtgPop .p-main{background:var(--accent,#1E3A8A);color:#fff;border:1px solid transparent}" +
    "#mtgPop .p-alt{background:transparent;color:inherit;border:1px solid rgba(100,116,139,.35)}" +
    "html[data-mode='dark'] #mtgPop .p-box{background:#161A22;color:#EEF1F5}" +
    "html[data-mode='dark'] #mtgPop .p-tag{color:#9CC3FF}html[data-mode='dark'] #mtgPop dt{color:#8B95A5}" +
    "html[data-mode='dark'] #mtgPop .p-notes{background:#0F1218}";

  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text) n.textContent = text;
    return n;
  }
  function remove() { var c = document.getElementById("mtgCard"); if (c) c.remove(); }
  function style() {
    if (document.getElementById("mtgStyle")) return;
    var st = el("style"); st.id = "mtgStyle"; st.textContent = CSS; document.head.appendChild(st);
  }

  // ---- sidebar badge (static sidebar: prefs-extras.js link; SPA: PortalShell NavLink) ----
  var badge = { n: 0, live: false };
  function paintBadge() {
    document.querySelectorAll('.sidebar a.sb-item[href$="#/meetings"]').forEach(function (a) {
      var b = a.querySelector(".mtg-badge");
      if (!badge.n) { if (b) b.remove(); return; }
      if (!b) { b = el("span", "sb-badge mtg-badge"); a.appendChild(b); }
      b.classList.toggle("mtg-live", badge.live);
      b.textContent = badge.live ? "Live" : (badge.n > 9 ? "9+" : String(badge.n));
      a.title = badge.live ? "A meeting is on now" : badge.n + (badge.n === 1 ? " meeting" : " meetings") + " coming up";
    });
  }

  // ---- "You're invited" popup, one meeting at a time ----
  var seenIds = {};
  function fmt(d, withDay) {
    return d.toLocaleString("en-US", withDay
      ? { weekday: "short", month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }
      : { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
  }
  function popup(list) {
    if (document.getElementById("mtgPop")) return;
    var all = seen();
    all.forEach(function (k) { seenIds[k.split("|")[0]] = true; });
    var m = list.filter(function (x) { return !x.by_me && all.indexOf(seenKey(x)) < 0; })[0];
    if (!m) return;
    style();
    var changed = !!seenIds[m.id];
    var pop = el("div"); pop.id = "mtgPop";
    var box = el("div", "p-box");
    box.setAttribute("role", "dialog"); box.setAttribute("aria-modal", "true"); box.setAttribute("aria-labelledby", "mtgPopTitle");
    box.appendChild(el("div", "p-tag", m.live ? "Meeting on now" : changed ? "Meeting changed" : "You're invited to a meeting"));
    var h = el("h2", "", m.title); h.id = "mtgPopTitle"; box.appendChild(h);
    var dl = el("dl");
    function row(k, v) { if (v) { dl.appendChild(el("dt", "", k)); dl.appendChild(el("dd", "", v)); } }
    row("When", fmt(new Date(m.starts_at), true) + " (your time)");
    row("Length", m.minutes + " minutes");
    row("Created by", m.host || "An admin");
    if (m.created_at) row("Created", fmt(new Date(m.created_at), false));
    row("Who", m.everyone ? "Everyone" : "You were invited");
    box.appendChild(dl);
    if (m.notes) box.appendChild(el("div", "p-notes", m.notes));
    var btns = el("div", "p-row");
    function close() { markSeen(seenKey(m)); seenIds[m.id] = true; pop.remove(); document.removeEventListener("keydown", esc); popup(list); }
    function esc(e) { if (e.key === "Escape") close(); }
    if (m.remind) {
      var j = el("a", "p-main", "Join meeting");
      setJoin(j, m);
      j.addEventListener("click", function () { dismiss(keyOf(m)); dismiss(keyOf(m).replace(/\|soon$/, "|now")); remove(); setTimeout(close, 0); });
      btns.appendChild(j);
    } else {
      var v = el("a", "p-alt", "Open Meetings"); v.href = "/sms/#/meetings";
      v.addEventListener("click", function () { setTimeout(close, 0); });
      btns.appendChild(v);
    }
    var ok = el("button", m.remind ? "p-alt" : "p-main", "Got it"); ok.type = "button";
    ok.addEventListener("click", close);
    btns.appendChild(ok); box.appendChild(btns);
    pop.addEventListener("click", function (e) { if (e.target === pop) close(); });
    document.addEventListener("keydown", esc);
    pop.appendChild(box); document.body.appendChild(pop);
    ok.focus();
  }

  // ---- reminder card ----
  function render(list) {
    var gone = dismissed();
    var m = list.filter(function (x) { return gone.indexOf(keyOf(x)) < 0; })[0];
    if (!m) return remove();
    var k = keyOf(m);
    var mins = Math.ceil(m.starts_in / 60);
    var when = m.starts_in > 0 ? "Meeting in " + mins + (mins === 1 ? " minute" : " minutes") : "Meeting started";
    var old = document.getElementById("mtgCard");
    if (old && old.getAttribute("data-k") === k) {      // same card: only the countdown moves
      old.querySelector(".m-when").textContent = when;
      old.querySelector(".m-title").textContent = m.title;
      return;
    }
    remove();
    style();
    var card = el("div");
    card.id = "mtgCard"; card.setAttribute("data-k", k); card.setAttribute("role", "status");
    card.appendChild(el("div", "m-when", when));
    card.appendChild(el("div", "m-title", m.title));
    card.appendChild(el("div", "m-hint", "If you take calls or leads, finish yours and go Offline in Lead Manager first."));
    var row = el("div", "m-row"), join = el("a", "", "Join meeting"), no = el("button", "", "Dismiss");
    setJoin(join, m); no.type = "button";
    function hide() { dismiss(k); remove(); check(); }
    no.addEventListener("click", hide);
    // Joined: no second card when the start time comes.
    join.addEventListener("click", function () { dismiss(k.replace(/\|soon$/, "|now")); setTimeout(hide, 0); });
    row.appendChild(join); row.appendChild(no); card.appendChild(row);
    document.body.appendChild(card);
  }

  function check() {
    if (!token()) { badge.n = 0; paintBadge(); return remove(); }
    fetch(API + "/meetings/open", { headers: { Authorization: "Bearer " + token() }, cache: "no-store" })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (list) {
        if (!Array.isArray(list)) return;
        style();
        badge = { n: list.length, live: list.some(function (x) { return x.live; }) };
        paintBadge();
        render(list.filter(function (x) { return x.remind; }));
        popup(list);
      })
      .catch(function () {});
  }

  function start() {
    if (!token()) return;
    check();
    setInterval(check, 30000);
    // The sidebar link is added after this runs on some pages / re-rendered by the SPA.
    setTimeout(paintBadge, 1500);
    window.addEventListener("hashchange", function () { setTimeout(paintBadge, 50); });
    window.addEventListener("focus", check);
    window.addEventListener("launchpad:realtime:inapp_message", function (ev) {
      if (((ev && ev.detail) || {}).kind === "meeting") check();
    });
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
  else start();
})();
