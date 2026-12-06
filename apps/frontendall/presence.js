/*
 * Presence beacon (Agents page, Stan 2026-12-06): tells the portal which page this
 * user has open, so a super_admin sees "Lead Manager · 20 s ago". Loaded on every
 * portal page by prefs-extras.js and by the /sms app's index.html (like
 * meeting-reminder.js). Sends path + hash + title on load, on every hash change or
 * tab show/hide, and every 30 s while the tab is visible. Nothing is shown to the user.
 */
;(function () {
  "use strict";
  if (window.__ebPresence) return;
  window.__ebPresence = true;

  var isLocal = location.hostname === "localhost" || location.hostname === "127.0.0.1";
  var API = ((isLocal && location.port === "13000")
    ? location.protocol + "//" + location.hostname + ":18000" : location.origin) + "/api/v1";
  var EVERY = 30000;

  function token() { try { return localStorage.getItem("access_token"); } catch (e) { return null; } }

  function beat() {
    var t = token();
    if (!t || /\/login/i.test(location.pathname)) return;
    try {
      fetch(API + "/presence", {
        method: "POST",
        keepalive: true,
        headers: { "Content-Type": "application/json", Authorization: "Bearer " + t },
        body: JSON.stringify({
          page: (location.pathname + location.hash).slice(0, 300),
          title: (document.title || "").slice(0, 200),
          visible: document.visibilityState !== "hidden"
        })
      }).catch(function () {});
    } catch (e) { /* never break the page */ }
  }

  window.addEventListener("hashchange", beat);
  document.addEventListener("visibilitychange", beat);
  setInterval(function () { if (document.visibilityState !== "hidden") beat(); }, EVERY);
  beat();
})();
