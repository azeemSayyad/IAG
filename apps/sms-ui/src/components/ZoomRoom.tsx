/* A Zoom meeting inside the portal (Meeting SDK, component view), 2026-12-11.
 * The SDK is loaded from Zoom's CDN on first use, not bundled: the npm package needs
 * React 18 and this app runs React 19. Its own React copy lives on window, apart from ours.
 * The server signs the join (GET /meetings/{id}/zoom-join); a super_admin joins as host. */
import { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { api } from "../lib/api";

const SDK = "6.10.5";
const BASE = `https://source.zoom.us/${SDK}/`;
const FILES = ["lib/vendor/react.min.js", "lib/vendor/react-dom.min.js", "lib/vendor/redux.min.js",
  "lib/vendor/redux-thunk.min.js", "lib/vendor/lodash.min.js", `zoom-meeting-embedded-${SDK}.min.js`];

type Join = {
  signature: string; meeting_number: string; password: string; user_name: string;
  user_email: string; zak: string; title: string; host: boolean; join_url?: string;
};
type Client = {
  init(o: Record<string, unknown>): Promise<unknown>;
  join(o: Record<string, unknown>): Promise<unknown>;
  leaveMeeting(): Promise<unknown>;
  updateVideoOptions(o: Record<string, unknown>): unknown;
  on(ev: string, cb: (p: { state?: string; reason?: string }) => void): void;
  getCurrentUser?(): { audio?: string } | undefined;
};
type Embedded = { createClient(): Client; destroyClient(): void };
declare global { interface Window { ZoomMtgEmbedded?: Embedded } }

/** Phone or tablet (iPadOS reports itself as a Mac, so also check for touch). Zoom's browser
 *  version is made for computers; on these the Zoom app is the real experience (2026-12-14: on an
 *  iPad the mic and the buttons didn't work in the browser). */
function isTouchDevice(): boolean {
  const ua = navigator.userAgent;
  if (localStorage.getItem("ebForceTouch") === "1") return true;   // testing on a computer
  return /iPhone|iPad|iPod|Android|Mobile/i.test(ua) || (/Macintosh/.test(ua) && navigator.maxTouchPoints > 1);
}

const ZOOM_MIN_WIDTH = 480;

let loading: Promise<Embedded> | null = null;
function loadSdk(): Promise<Embedded> {
  if (window.ZoomMtgEmbedded) return Promise.resolve(window.ZoomMtgEmbedded);
  loading ??= FILES.reduce<Promise<void>>((p, f) => p.then(() => new Promise<void>((ok, bad) => {
    const s = document.createElement("script");
    s.src = BASE + f;
    s.onload = () => ok();
    s.onerror = () => bad(new Error("Couldn't load Zoom. Check the connection and try again."));
    document.head.appendChild(s);
  })), Promise.resolve()).then(() => {
    if (!window.ZoomMtgEmbedded) throw new Error("Couldn't start Zoom.");
    return window.ZoomMtgEmbedded;
  }).catch((e) => { loading = null; throw e; });
  return loading;
}

function message(e: unknown): string {
  const any = e as { reason?: string; message?: string; errorCode?: number } | null;
  const text = any?.reason || any?.message || "";
  try {
    const d = JSON.parse(text.slice(text.indexOf("{"))).detail;
    if (typeof d === "string") return d;
  } catch { /* not the API's JSON */ }
  if (/other meetings in progress/i.test(text))
    return "Another meeting is still running on our Zoom account (it can run one at a time). End or leave that one, then join again.";
  return text || "Couldn't join the meeting.";
}

/** The meeting window. Mounted once in PortalShell (components/LiveMeeting.tsx), so moving
 *  between portal screens never leaves the meeting. */
export default function ZoomRoom({ meetingId, onClose }: { meetingId: string; onClose: () => void }) {
  const root = useRef<HTMLDivElement>(null);
  // Zoom's side panels (chat, people, settings…) open from here: the video's right edge,
  // so they sit over the video instead of hanging off to the left over the sidebar.
  const anchor = useRef<HTMLDivElement>(null);
  const client = useRef<Client | null>(null);
  const [state, setState] = useState<"joining" | "choose" | "in" | "error">("joining");
  // Phones / tablets first get the "Open in Zoom app" card; the browser only if they ask.
  const [useBrowser, setUseBrowser] = useState(() => !isTouchDevice());
  const [err, setErr] = useState("");
  const [title, setTitle] = useState("");
  const [note, setNote] = useState("");
  const [zoomLink, setZoomLink] = useState("");
  // Zoom's browser version doesn't connect your audio until you press its 🎧 "Join Audio"
  // button, and a browser may block meeting sound until you click (2026-12-14: at the first
  // training nobody could hear each other). Both get a clear prompt until they're fixed.
  const [audioOn, setAudioOn] = useState(true);
  const [soundBlocked, setSoundBlocked] = useState(false);
  // Full screen is asked for the WHOLE page (not this panel): in browser full screen only the
  // full-screen element shows, and our title bar + Zoom's pop-outs live on <body> outside it.
  // Joining opens the meeting full screen (owner, 2026-12-12). The browser allows full screen
  // only right after a click: Join is that click; if refused, the video fills the window instead.
  const [big, setBig] = useState(true);
  // Zoom's own window is at least ~470 px wide; on a phone it spilled off both sides (toolbar
  // buttons cut off). Narrower than that, the whole Zoom window is scaled down to fit.
  const [fitZoom, setFitZoom] = useState(1);
  const box = useRef<HTMLElement>(null);

  /** 16:9 video that fits the panel, or the whole window when maximized. */
  const size = (max: boolean) => {
    // Small window: the corner box's width. Full view: the whole window.
    const w = max ? window.innerWidth - 48 : (box.current?.clientWidth || 520) - 24;
    // Full view: room for our title card (top) and Zoom's own bars above/below the video.
    const hMax = max ? Math.max(180, window.innerHeight - 300) : Math.min(290, Math.round(window.innerHeight * 0.4));
    let width = Math.max(240, w), height = Math.round(width * 9 / 16);
    if (height > hMax) { height = hMax; width = Math.round(hMax * 16 / 9); }
    return { width, height };
  };
  useEffect(() => {
    if (state !== "in") return;
    const fit = () => {
      try { client.current?.updateVideoOptions({ viewSizes: { default: size(big) } }); } catch { /* older SDK */ }
      const avail = (box.current?.clientWidth || window.innerWidth) - (big ? 16 : 24);
      setFitZoom(Math.min(1, Math.max(0.5, avail / ZOOM_MIN_WIDTH)));
    };
    fit();
    window.addEventListener("resize", fit);
    const esc = (e: KeyboardEvent) => { if (e.key === "Escape" && big && !document.fullscreenElement) setBig(false); };
    window.addEventListener("keydown", esc);
    return () => { window.removeEventListener("resize", fit); window.removeEventListener("keydown", esc); };
  }, [big, state]); // eslint-disable-line react-hooks/exhaustive-deps
  // Zoom's pop-out panels (breakout rooms, chat, settings…) are attached to <body> at z-index 2:
  // under our full view, and some always open LEFT of the video, over the sidebar. Lift them
  // above everything, and slide a panel's CONTENT (not the panel: Zoom re-positions that all
  // the time) back inside our meeting area. Checked live 2026-12-12.
  useEffect(() => {
    if (state !== "in") return;
    const css = document.createElement("style");
    css.textContent = ".zoom-MuiPopper-root{z-index:9395!important}"
      + ".zoom-MuiPopper-root>*{transform:translateX(var(--iag-shift,0px))}";
    document.head.appendChild(css);
    const iv = window.setInterval(() => {
      const b = box.current?.getBoundingClientRect();
      if (!b) return;
      document.querySelectorAll<HTMLElement>(".zoom-MuiPopper-root").forEach((el) => {
        const r = el.getBoundingClientRect();
        const room = b.right - 12 - r.right;              // don't push it past the right edge
        const shift = Math.max(0, Math.min(b.left + 12 - r.left, room));
        const px = `${Math.round(shift)}px`;
        if (el.style.getPropertyValue("--iag-shift") !== px) el.style.setProperty("--iag-shift", px);
      });
    }, 150);
    return () => { window.clearInterval(iv); css.remove(); };
  }, [state]);
  useEffect(() => {
    if (state !== "in") return;
    // Zoom's toolbar shows a headphone button titled "Audio" until audio is connected (then it
    // becomes Mute / Unmute). getCurrentUser() doesn't report it (checked 2026-12-14).
    const check = () => {
      setAudioOn(!document.querySelector('button[title="Audio"]'));
    };
    check();
    const iv = window.setInterval(check, 1000);
    return () => window.clearInterval(iv);
  }, [state]);
  // Reload / close tab while connected: the browser's own "Leave site?" check (it can't be a
  // portal modal). Not while joining or after an error.
  useEffect(() => {
    if (state !== "in") return;
    const onUnload = (e: BeforeUnloadEvent) => { e.preventDefault(); e.returnValue = ""; };
    window.addEventListener("beforeunload", onUnload);
    return () => window.removeEventListener("beforeunload", onUnload);
  }, [state]);
  // Full view: the page behind must not scroll (it showed as a strip at the bottom).
  useEffect(() => {
    if (!big) return;
    const prev = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    return () => { document.body.style.overflow = prev; };
  }, [big]);
  // Leaving the browser's full screen (Esc) also leaves maximize.
  useEffect(() => {
    const off = () => { if (!document.fullscreenElement) setBig(false); };
    document.addEventListener("fullscreenchange", off);
    return () => document.removeEventListener("fullscreenchange", off);
  }, []);
  const fullScreen = () => {
    setBig(true);
    document.documentElement.requestFullscreen?.().catch(() => { /* not allowed: maximize only */ });
  };
  const shrink = () => {
    if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
    setBig(false);
  };

  useEffect(() => {
    let gone = false;
    if (!useBrowser) {
      api<Join>(`/meetings/${meetingId}/zoom-join`)
        .then((j) => { if (!gone) { setTitle(j.title); setZoomLink(j.join_url || ""); setState("choose"); } })
        .catch((e) => { if (!gone) { setErr(message(e)); setState("error"); } });
      return () => { gone = true; };
    }
    if (!isTouchDevice()) document.documentElement.requestFullscreen?.().catch(() => { /* maximized in the window */ });
    (async () => {
      try {
        const [zm, j] = await Promise.all([loadSdk(), api<Join>(`/meetings/${meetingId}/zoom-join`)]);
        if (gone || !root.current) return;
        setTitle(j.title);
        setZoomLink(j.join_url || "");
        const c = zm.createClient();
        client.current = c;
        await c.init({
          zoomAppRoot: root.current, language: "en-US", patchJsMedia: true, leaveOnPageUnload: true,
          customize: {
            // Don't set video.popper.disableDraggable: the SDK then positions the video absolutely and it
            // jumps out of the panel (seen 2026-12-12).
            // Start at the size of the view it opens in (full view): Zoom keeps its first size.
            // Speaker view (big video). Left to itself the SDK picks the small "ribbon" strip once
            // the page is cross-origin isolated (seen 2026-12-14).
            video: { isResizable: true, defaultViewType: "speaker", viewSizes: { default: size(true) } },
            ...Object.fromEntries(["chat", "participants", "setting", "activeApps", "invite", "callMe", "meeting"].map((k) => [
              k, { popper: { anchorElement: anchor.current, placement: "left-start", disableDraggable: true } }])),
          },
        });
        c.on("connection-change", (p) => { if (p.state === "Closed") onClose(); });
        c.on("auto-play-audio-failed", () => setSoundBlocked(true));
        const go = (x: Join) => c.join({
          signature: x.signature, meetingNumber: x.meeting_number, password: x.password,
          userName: x.user_name, userEmail: x.user_email, ...(x.zak ? { zak: x.zak } : {}),
        });
        try {
          await go(j);
        } catch (e) {
          // Our Zoom account hosts every meeting and can host only one at a time. If another
          // is still going, join this one as a participant instead of failing.
          if (!j.zak || !/other meetings in progress/i.test(message(e))) throw e;
          const g = await api<Join>(`/meetings/${meetingId}/zoom-join?guest=1`);
          if (gone) return;
          setNote("Another meeting is still running on our Zoom account, so you joined as a participant, not host.");
          await go(g);
        }
        if (!gone) setState("in");
      } catch (e) {
        if (!gone) { setErr(message(e)); setState("error"); }
      }
    })();
    return () => {
      gone = true;
      const c = client.current;
      client.current = null;
      if (c) c.leaveMeeting().catch(() => {}).finally(() => { try { window.ZoomMtgEmbedded?.destroyClient(); } catch { /* already gone */ } });
    };
  }, [meetingId, onClose, useBrowser]);

  const btn = "rounded-lg bg-white/10 px-3 py-1.5 text-xs font-semibold text-white hover:bg-white/20";
  const leaveBtn = "rounded-lg bg-red-600 px-3 py-1.5 text-xs font-bold text-white hover:bg-red-700";

  const header = (
    <div className="flex flex-wrap items-center justify-between gap-x-6 gap-y-2">
      <div className="flex min-w-0 items-center gap-2">
        {state === "in" && (
          <span className="relative flex h-2.5 w-2.5 shrink-0">
            <span className="absolute inline-flex h-full w-full animate-ping rounded-full bg-red-400 opacity-75" />
            <span className="relative inline-flex h-2.5 w-2.5 rounded-full bg-red-500" />
          </span>
        )}
        <div className="min-w-0">
          <h2 className="truncate text-sm font-bold text-white">{title || "Zoom meeting"}</h2>
          <p className="hidden text-[11px] text-white/60 sm:block">
            {state === "joining" ? "Joining… allow your camera and microphone if the browser asks."
              : state === "in" ? (big ? "Esc or Exit: keep the meeting small while you use the portal."
                : "Keeps going while you move around the portal.")
              : ""}
          </p>
        </div>
      </div>
      <div className="flex flex-wrap items-center gap-1.5">
        {state === "in" && (big ? (
          <button className={btn} onClick={shrink} title="Small window in the corner (Esc)">⤡ Exit full view</button>
        ) : (
          <>
            <button className={btn} onClick={() => setBig(true)} title="The video fills this browser window">⤢ Maximize</button>
            <button className={btn} onClick={fullScreen} title="The video fills your whole screen">⛶</button>
          </>
        ))}
        {zoomLink && (
          <button className={btn} title="Leaves here and opens this meeting in the Zoom desktop app (smoother for big meetings)"
                  onClick={() => { window.open(zoomLink, "_blank", "noopener"); shrink(); onClose(); }}>Open in Zoom app</button>
        )}
        <button className={leaveBtn} onClick={() => { shrink(); onClose(); }}>{state === "in" ? "Leave" : "Close"}</button>
      </div>
    </div>
  );

  if (state === "choose") {
    return (
      <div className="fixed inset-0 z-[9390] flex items-end justify-center bg-neutral-950/80 p-3 backdrop-blur-sm sm:items-center"
           role="dialog" aria-modal="true" aria-label="Join the meeting">
        <div className="w-full max-w-sm overflow-hidden rounded-3xl bg-white text-center shadow-2xl">
          <div className="bg-gradient-to-br from-accent to-accent2 px-6 pb-6 pt-7 text-white">
            <div className="mx-auto mb-3 flex h-14 w-14 items-center justify-center rounded-2xl bg-white/15 text-3xl">📹</div>
            <p className="text-[11px] font-bold uppercase tracking-wider text-white/80">Join meeting</p>
            <h2 className="mt-1 text-xl font-extrabold [overflow-wrap:anywhere]">{title || "Zoom meeting"}</h2>
          </div>
          <div className="space-y-3 p-5">
            {zoomLink ? (
              <a href={zoomLink} onClick={() => window.setTimeout(onClose, 300)}
                 className="block rounded-2xl bg-accent px-5 py-4 text-base font-extrabold text-white shadow-md active:scale-[0.98]">
                Open in Zoom app
              </a>
            ) : (
              <p className="text-sm text-ink-muted">This meeting has no Zoom app link.</p>
            )}
            <p className="text-xs leading-relaxed text-ink-muted">
              Best on phones and tablets: clear sound, and every button works. The free Zoom app opens
              right into this meeting. Not installed yet? Get it from the App Store or Google Play, then tap again.
            </p>
            <button type="button" className="w-full rounded-xl border border-hairline px-4 py-2.5 text-sm font-semibold text-ink-soft"
                    onClick={() => { setState("joining"); setUseBrowser(true); }}>
              Use the browser instead (limited)
            </button>
            <button type="button" className="w-full py-1 text-sm font-semibold text-ink-muted" onClick={onClose}>Cancel</button>
          </div>
        </div>
      </div>
    );
  }

  return (
    <section ref={box} aria-label="Zoom meeting"
             className={big ? "fixed left-0 top-0 z-[9390] !m-0 flex h-[100dvh] w-screen flex-col bg-neutral-950 p-2 pt-36 text-white sm:p-4 sm:pt-20"
                            // Small window in the corner, on every portal screen (it lives in PortalShell).
                            : "fixed inset-x-2 bottom-2 z-[9380] !m-0 flex flex-col gap-2 rounded-2xl bg-neutral-950 p-3 text-white shadow-2xl ring-1 ring-white/10 sm:inset-x-auto sm:bottom-4 sm:right-4 sm:w-[min(520px,calc(100vw-2rem))]"}>
      {big ? createPortal(
        // Full view: the title bar lives in its own top layer so Zoom's panels (above the video)
        // never cover Exit / Leave.
        <div className="fixed inset-x-2 top-2 z-[9396] rounded-xl sm:inset-x-auto sm:left-4 sm:top-3 sm:max-w-[calc(100vw-2rem)] bg-neutral-900/95 px-3 py-2 text-white shadow-lg ring-1 ring-white/10">
          {header}
        </div>, document.body) : header}
      {note && state === "in" && (
        <div className="rounded-lg border border-amber-400/40 bg-amber-400/10 px-3 py-1.5 text-[11px] font-semibold text-amber-300">{note}</div>
      )}
      {state === "in" && soundBlocked && (
        <button type="button" onClick={() => setSoundBlocked(false)}
                className="rounded-lg bg-amber-400 px-3 py-2 text-left text-xs font-bold text-neutral-950 hover:bg-amber-300">
          🔈 Your browser paused the meeting sound. Click here to turn it on.
        </button>
      )}
      {state === "in" && !audioOn && (
        <div className="rounded-lg border border-sky-400/40 bg-sky-400/10 px-3 py-2 text-xs text-sky-100">
          <b>🎧 You're not connected to audio yet.</b> Click the headphone button <b>"Join Audio"</b> at the
          bottom left of the video, then <b>Join with Computer Audio</b>. Until then nobody hears you and you hear nobody.
        </div>
      )}
      {state === "error" && (
        <div role="alert" className="rounded-lg border border-red-400/40 bg-red-500/10 px-3 py-2 text-xs font-semibold text-red-300">{err}</div>
      )}
      <div className={`relative ${big ? "flex min-h-0 flex-1" : ""}`} style={fitZoom < 1 ? { zoom: fitZoom } : undefined}>
        <div ref={root} className={`w-full justify-center ${big ? "min-h-0 flex-1" : "min-h-[160px]"}`} />
        <div ref={anchor} aria-hidden className="pointer-events-none absolute right-6 top-14 h-px w-px" />
      </div>
      {state === "in" && big && (
        <div className="mt-3 hidden flex-wrap justify-center gap-x-4 gap-y-1 text-[11px] text-white/55 md:flex">
          {GUIDE.map(([icon, text]) => (
            <span key={text} className="whitespace-nowrap"><span className="text-white/80">{icon}</span> {text}</span>
          ))}
        </div>
      )}
    </section>
  );
}

/* What the Zoom toolbar buttons do, left to right, in plain words. */
const GUIDE: [string, string][] = [
  ["—", "Top bar of the video: small video (the other icons bring it back)"],
  ["🎤", "Mute / unmute (the arrow picks your mic)"],
  ["📷", "Camera on / off"],
  ["👥", "Who's in the meeting"],
  ["💬", "Chat"],
  ["⬆️", "Share your screen (green button)"],
  ["CC", "Captions"],
  ["⊞", "Breakout rooms (host)"],
  ["⚙️", "Settings: mic, speaker, camera"],
  ["⋯", "More"],
  ["✖", "Red button: leave"],
];
