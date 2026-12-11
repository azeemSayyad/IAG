/* Call-recording controls for the Deals pages' mini-player (#recPlayer / #recAudio)
   (Stan, 2026-12-11): play / pause, back 10 s, forward 10 s, seek bar with times,
   speed 1x-2x, download. Same player as the React one (sms-ui AudioPlayer.tsx).
   The page sets #recAudio's src and its data-download (the download link).
   Keys while the player has focus: space, ← / →. */
(function () {
  var JUMP = 10, SPEEDS = [1, 1.25, 1.5, 2];
  function fmt(s) {
    if (!isFinite(s) || s < 0) return '0:00';
    var m = Math.floor(s / 60), x = Math.floor(s % 60);
    return m + ':' + (x < 10 ? '0' : '') + x;
  }
  var ICON_PLAY = '<svg viewBox="0 0 24 24" width="12" height="12" fill="currentColor"><path d="M7 4.5v15l12-7.5z"/></svg>';
  var ICON_PAUSE = '<svg viewBox="0 0 24 24" width="12" height="12" fill="currentColor"><path d="M6 4h4v16H6zM14 4h4v16h-4z"/></svg>';
  function skip(back) {
    var flip = back ? '' : ' style="transform:scaleX(-1)"';
    var tflip = back ? '' : ' style="transform:scaleX(-1);transform-origin:12px 12px"';
    return '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"' + flip + '>'
      + '<path d="M3 12a9 9 0 1 0 3-6.7L3 8"/><path d="M3 3v5h5"/>'
      + '<text x="12" y="15.5" text-anchor="middle" font-size="7.5" font-weight="700" fill="currentColor" stroke="none"' + tflip + '>10</text></svg>';
  }
  var ICON_DL = '<svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4M7 10l5 5 5-5M12 15V3"/></svg>';

  function init() {
    var rp = document.getElementById('recPlayer'), ra = document.getElementById('recAudio');
    if (!rp || !ra || rp.getAttribute('data-rp')) return;
    rp.setAttribute('data-rp', '1');
    rp.tabIndex = 0;
    ra.removeAttribute('controls');
    ra.style.display = 'none';

    var css = document.createElement('style');
    css.textContent =
      '#recPlayer .rp-c{display:flex;align-items:center;gap:4px;min-width:0}'
      + '#recPlayer .rp-b{display:grid;place-items:center;width:30px;height:30px;border:0;border-radius:50%;background:transparent;color:var(--muted,#667);cursor:pointer;flex-shrink:0;padding:0}'
      + '#recPlayer .rp-b:hover{background:rgba(0,0,0,.06);color:var(--accent,#2563eb)}'
      + '#recPlayer .rp-play{background:var(--accent,#2563eb);color:#fff}'
      + '#recPlayer .rp-play:hover{background:var(--accent,#2563eb);color:#fff;filter:brightness(1.1)}'
      + '#recPlayer .rp-t{font:600 .7rem/1 ui-monospace,monospace;color:var(--muted,#667);width:38px;flex-shrink:0;font-variant-numeric:tabular-nums}'
      + '#recPlayer .rp-t.l{text-align:right}'
      + '#recPlayer .rp-seek{width:220px;max-width:30vw;accent-color:var(--accent,#2563eb);cursor:pointer}'
      + '#recPlayer .rp-sp{height:24px;padding:0 7px;border:1px solid var(--border,#dde);border-radius:999px;background:transparent;color:var(--muted,#667);font-size:.7rem;font-weight:700;line-height:1;cursor:pointer;flex-shrink:0}'
      + '#recPlayer .rp-sp:hover{border-color:var(--accent,#2563eb);color:var(--accent,#2563eb)}'
      + '#recPlayer:focus-visible{outline:2px solid var(--accent,#2563eb);outline-offset:2px}'
      + 'html[data-mode="dark"] #recPlayer .rp-b:hover{background:rgba(255,255,255,.08)}';
    document.head.appendChild(css);

    var c = document.createElement('div');
    c.className = 'rp-c';
    c.innerHTML =
      '<button type="button" class="rp-b rp-play" title="Play (space)">' + ICON_PLAY + '</button>'
      + '<button type="button" class="rp-b rp-back" title="Back 10 seconds (←)">' + skip(true) + '</button>'
      + '<button type="button" class="rp-b rp-fwd" title="Forward 10 seconds (→)">' + skip(false) + '</button>'
      + '<span class="rp-t l rp-cur">0:00</span>'
      + '<input type="range" class="rp-seek" min="0" max="0" step="0.1" value="0" aria-label="Position" disabled>'
      + '<span class="rp-t rp-dur">0:00</span>'
      + '<button type="button" class="rp-sp" title="Playback speed">1x</button>'
      + '<a class="rp-b rp-dl" title="Download recording">' + ICON_DL + '</a>';
    ra.parentNode.insertBefore(c, ra.nextSibling);

    var q = function (s) { return c.querySelector(s); };
    var play = q('.rp-play'), cur = q('.rp-cur'), dur = q('.rp-dur'), seek = q('.rp-seek'), sp = q('.rp-sp'), dl = q('.rp-dl');
    var speed = 1, dragging = false;

    function toggle() { if (!ra.getAttribute('src')) return; if (ra.paused) { var p = ra.play(); if (p && p.catch) p.catch(function () {}); } else ra.pause(); }
    function jump(by) {
      var end = isFinite(ra.duration) ? ra.duration : Infinity;
      ra.currentTime = Math.max(0, Math.min(end, ra.currentTime + by));
    }
    function readDur() {
      if (isFinite(ra.duration) && ra.duration > 0) { seek.max = ra.duration; seek.disabled = false; dur.textContent = fmt(ra.duration); }
    }
    play.addEventListener('click', toggle);
    q('.rp-back').addEventListener('click', function () { jump(-JUMP); });
    q('.rp-fwd').addEventListener('click', function () { jump(JUMP); });
    sp.addEventListener('click', function () {
      speed = SPEEDS[(SPEEDS.indexOf(speed) + 1) % SPEEDS.length];
      ra.playbackRate = speed; sp.textContent = speed + 'x';
    });
    seek.addEventListener('input', function () { dragging = true; cur.textContent = fmt(+seek.value); });
    seek.addEventListener('change', function () { ra.currentTime = +seek.value; dragging = false; });

    ra.addEventListener('play', function () { play.innerHTML = ICON_PAUSE; play.title = 'Pause (space)'; });
    ra.addEventListener('pause', function () { play.innerHTML = ICON_PLAY; play.title = 'Play (space)'; });
    ra.addEventListener('ended', function () { play.innerHTML = ICON_PLAY; });
    ra.addEventListener('timeupdate', function () { if (!dragging) { seek.value = ra.currentTime; cur.textContent = fmt(ra.currentTime); } });
    ra.addEventListener('loadedmetadata', readDur);
    ra.addEventListener('durationchange', readDur);
    // A new recording: keep the chosen speed, reset the bar, point Download at it.
    ra.addEventListener('loadstart', function () {
      ra.playbackRate = speed;
      seek.value = 0; seek.max = 0; seek.disabled = true; cur.textContent = '0:00'; dur.textContent = '0:00';
      var u = ra.getAttribute('data-download');
      if (u) { dl.href = u; dl.style.display = ''; } else { dl.removeAttribute('href'); dl.style.display = 'none'; }
    });

    rp.addEventListener('keydown', function (e) {
      var tag = e.target.tagName;   // a focused button / link already acts on space itself
      if ((tag === 'BUTTON' || tag === 'A') && e.key === ' ') return;
      if (e.target === seek && e.key !== ' ') return;
      if (e.key === ' ') { e.preventDefault(); toggle(); }
      else if (e.key === 'ArrowLeft') { e.preventDefault(); jump(-JUMP); }
      else if (e.key === 'ArrowRight') { e.preventDefault(); jump(JUMP); }
    });
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init); else init();
})();
