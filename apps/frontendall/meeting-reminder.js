/*
 * Meeting reminder (loaded on every portal page + the /sms app, like announcements.js).
 *
 * A small card, bottom left, from 10 minutes before a meeting the signed-in user is
 * invited to until its planned end. It never blocks the page: the agent may be on a
 * call. GET /meetings/reminders decides who and when; "Dismiss" hides the card, and it
 * comes back once when the meeting starts or if the time or the link changes.
 */
;(function () {
  "use strict";
  if (window.__ebMeetingReminder) return;
  window.__ebMeetingReminder = true;

  var isLocal = location.hostname === "localhost" || location.hostname === "127.0.0.1";
  var API = ((isLocal && location.port === "13000")
    ? location.protocol + "//" + location.hostname + ":18000" : location.origin) + "/api/v1";
  var KEY = "ebMeetingDismissed";

  function token() { try { return localStorage.getItem("access_token"); } catch (e) { return null; } }
  function dismissed() { try { return JSON.parse(localStorage.getItem(KEY) || "[]"); } catch (e) { return []; } }
  function dismiss(k) { try { localStorage.setItem(KEY, JSON.stringify(dismissed().concat(k).slice(-40))); } catch (e) {} }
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
    "html[data-mode='dark'] #mtgCard .m-when{color:#9CC3FF}html[data-mode='dark'] #mtgCard .m-hint{color:#8B95A5}";

  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text) n.textContent = text;
    return n;
  }
  function remove() { var c = document.getElementById("mtgCard"); if (c) c.remove(); }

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
    if (!document.getElementById("mtgStyle")) {
      var st = el("style"); st.id = "mtgStyle"; st.textContent = CSS; document.head.appendChild(st);
    }
    var card = el("div");
    card.id = "mtgCard"; card.setAttribute("data-k", k); card.setAttribute("role", "status");
    card.appendChild(el("div", "m-when", when));
    card.appendChild(el("div", "m-title", m.title));
    card.appendChild(el("div", "m-hint", "If you take calls or leads, finish yours and go Offline in Lead Manager first."));
    var row = el("div", "m-row"), join = el("a", "", "Join meeting"), no = el("button", "", "Dismiss");
    join.href = m.link; join.target = "_blank"; join.rel = "noopener noreferrer"; no.type = "button";
    function hide() { dismiss(k); remove(); check(); }
    no.addEventListener("click", hide);
    // Joined: no second card when the start time comes.
    join.addEventListener("click", function () { dismiss(k.replace(/\|soon$/, "|now")); setTimeout(hide, 0); });
    row.appendChild(join); row.appendChild(no); card.appendChild(row);
    document.body.appendChild(card);
  }

  function check() {
    if (!token()) return remove();
    fetch(API + "/meetings/reminders", { headers: { Authorization: "Bearer " + token() }, cache: "no-store" })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (list) { if (Array.isArray(list)) render(list); })
      .catch(function () {});
  }

  function start() {
    if (!token()) return;
    check();
    setInterval(check, 30000);
    window.addEventListener("focus", check);
    window.addEventListener("launchpad:realtime:inapp_message", function (ev) {
      if (((ev && ev.detail) || {}).kind === "meeting") check();
    });
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
  else start();
})();
