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
  user_email: string; zak: string; title: string; host: boolean;
};
type Client = {
  init(o: Record<string, unknown>): Promise<unknown>;
  join(o: Record<string, unknown>): Promise<unknown>;
  leaveMeeting(): Promise<unknown>;
  updateVideoOptions(o: Record<string, unknown>): unknown;
  on(ev: string, cb: (p: { state?: string; reason?: string }) => void): void;
};
type Embedded = { createClient(): Client; destroyClient(): void };
declare global { interface Window { ZoomMtgEmbedded?: Embedded } }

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

export default function ZoomRoom({ meetingId, onClose }: { meetingId: string; onClose: () => void }) {
  const root = useRef<HTMLDivElement>(null);
  // Zoom's side panels (chat, people, settings…) open from here: the video's right edge,
  // so they sit over the video instead of hanging off to the left over the sidebar.
  const anchor = useRef<HTMLDivElement>(null);
  const client = useRef<Client | null>(null);
  const [state, setState] = useState<"joining" | "in" | "error">("joining");
  const [err, setErr] = useState("");
  const [title, setTitle] = useState("");
  const [note, setNote] = useState("");
  // Full screen is asked for the WHOLE page (not this panel): in browser full screen only the
  // full-screen element shows, and our title bar + Zoom's pop-outs live on <body> outside it.
  // Joining opens the meeting full screen (owner, 2026-12-12). The browser allows full screen
  // only right after a click: Join is that click; if refused, the video fills the window instead.
  const [big, setBig] = useState(true);
  const box = useRef<HTMLElement>(null);

  /** 16:9 video that fits the panel, or the whole window when maximized. */
  const size = (max: boolean) => {
    const w = max ? window.innerWidth - 48 : Math.min(1100, (box.current?.clientWidth || 960) - 32);
    // Normal view: leave room for the header + toolbar so Zoom's buttons stay on screen.
    const hMax = max ? window.innerHeight - 190 : Math.max(240, Math.min(620, window.innerHeight - 330));
    let width = Math.max(320, w), height = Math.round(width * 9 / 16);
    if (height > hMax) { height = hMax; width = Math.round(hMax * 16 / 9); }
    return { width, height };
  };
  useEffect(() => {
    if (state !== "in") return;
    const fit = () => { try { client.current?.updateVideoOptions({ viewSizes: { default: size(big) } }); } catch { /* older SDK */ } };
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
    document.documentElement.requestFullscreen?.().catch(() => { /* not allowed here: maximized in the window */ });
    (async () => {
      try {
        const [zm, j] = await Promise.all([loadSdk(), api<Join>(`/meetings/${meetingId}/zoom-join`)]);
        if (gone || !root.current) return;
        setTitle(j.title);
        const c = zm.createClient();
        client.current = c;
        await c.init({
          zoomAppRoot: root.current, language: "en-US", patchJsMedia: true, leaveOnPageUnload: true,
          customize: {
            // Don't set video.popper.disableDraggable: the SDK then positions the video absolutely and it
            // jumps out of the panel (seen 2026-12-12).
            video: { isResizable: true, viewSizes: { default: size(false) } },
            ...Object.fromEntries(["chat", "participants", "setting", "activeApps", "invite", "callMe", "meeting"].map((k) => [
              k, { popper: { anchorElement: anchor.current, placement: "left-start", disableDraggable: true } }])),
          },
        });
        c.on("connection-change", (p) => { if (p.state === "Closed") onClose(); });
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
  }, [meetingId, onClose]);

  const btn = big
    ? "rounded-lg bg-white/10 px-3 py-1.5 text-xs font-semibold text-white hover:bg-white/20"
    : "rounded-lg border border-hairline px-3 py-1.5 text-xs font-semibold text-ink-muted hover:bg-black/5 hover:text-ink";

  return (
    <section ref={box}
             className={big ? "fixed left-0 top-0 z-[9390] !m-0 flex h-[100dvh] w-screen flex-col bg-neutral-950 p-4 pt-20 text-white"
                            : "glass rounded-2xl p-4"}>
      {big ? createPortal(
        // Full view: the title bar lives in its own top layer so Zoom's panels (above the video)
        // never cover Exit / Leave.
        <div className="fixed left-4 top-3 z-[9396] max-w-[calc(100vw-2rem)] rounded-xl bg-neutral-900/95 px-3 pt-2 text-white shadow-lg ring-1 ring-white/10 [&>div]:mb-2 [&>div]:gap-x-6">
      <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          {state === "in" && (
            <span className="relative flex h-2.5 w-2.5">
              <span className="absolute inline-flex h-full w-full animate-ping rounded-full bg-red-400 opacity-75" />
              <span className="relative inline-flex h-2.5 w-2.5 rounded-full bg-red-500" />
            </span>
          )}
          <div>
            <h2 className={`text-base font-bold ${big ? "text-white" : "text-ink"}`}>{title || "Zoom meeting"}</h2>
            <p className={`text-xs ${big ? "text-white/60" : "text-ink-muted"}`}>
              {state === "joining" ? "Joining… allow your camera and microphone if the browser asks."
                : state === "in" ? (big ? "Press Esc or Exit to go back to the page."
                  : "You're in. Stay on this page: leaving it leaves the meeting.")
                : ""}
            </p>
          </div>
        </div>
        <div className="flex flex-wrap items-center gap-1.5">
          {state === "in" && (big ? (
            <button className={btn} onClick={shrink} title="Back to the normal size (Esc)">⤡ Exit full view</button>
          ) : (
            <>
              <button className={btn} onClick={() => setBig(true)} title="The video fills this browser window">⤢ Maximize</button>
              <button className={btn} onClick={fullScreen} title="The video fills your whole screen">⛶ Full screen</button>
            </>
          ))}
          <button className={big ? "rounded-lg bg-red-600 px-3 py-1.5 text-xs font-bold text-white hover:bg-red-700"
                                 : "rounded-lg bg-red-600/90 px-3 py-1.5 text-xs font-bold text-white hover:bg-red-700"}
                  onClick={() => { shrink(); onClose(); }}>{state === "in" ? "Leave meeting" : "Close"}</button>
        </div>
      </div>
        </div>, document.body) : (
      <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          {state === "in" && (
            <span className="relative flex h-2.5 w-2.5">
              <span className="absolute inline-flex h-full w-full animate-ping rounded-full bg-red-400 opacity-75" />
              <span className="relative inline-flex h-2.5 w-2.5 rounded-full bg-red-500" />
            </span>
          )}
          <div>
            <h2 className={`text-base font-bold ${big ? "text-white" : "text-ink"}`}>{title || "Zoom meeting"}</h2>
            <p className={`text-xs ${big ? "text-white/60" : "text-ink-muted"}`}>
              {state === "joining" ? "Joining… allow your camera and microphone if the browser asks."
                : state === "in" ? (big ? "Press Esc or Exit to go back to the page."
                  : "You're in. Stay on this page: leaving it leaves the meeting.")
                : ""}
            </p>
          </div>
        </div>
        <div className="flex flex-wrap items-center gap-1.5">
          {state === "in" && (big ? (
            <button className={btn} onClick={shrink} title="Back to the normal size (Esc)">⤡ Exit full view</button>
          ) : (
            <>
              <button className={btn} onClick={() => setBig(true)} title="The video fills this browser window">⤢ Maximize</button>
              <button className={btn} onClick={fullScreen} title="The video fills your whole screen">⛶ Full screen</button>
            </>
          ))}
          <button className={big ? "rounded-lg bg-red-600 px-3 py-1.5 text-xs font-bold text-white hover:bg-red-700"
                                 : "rounded-lg bg-red-600/90 px-3 py-1.5 text-xs font-bold text-white hover:bg-red-700"}
                  onClick={() => { shrink(); onClose(); }}>{state === "in" ? "Leave meeting" : "Close"}</button>
        </div>
      </div>
      )}
      {note && state === "in" && (
        <div className="mb-2 rounded-lg border border-amber-400/40 bg-amber-400/10 px-3 py-1.5 text-xs font-semibold text-amber-600">{note}</div>
      )}
      {state === "error" && (
        <div role="alert" className="rounded-lg border border-danger/30 bg-danger/10 px-3 py-2 text-xs font-semibold text-danger">{err}</div>
      )}
      <div className={`relative ${big ? "flex min-h-0 flex-1" : ""}`}>
        <div ref={root} className={`w-full justify-center ${big ? "min-h-0 flex-1" : "min-h-[200px]"}`} />
        <div ref={anchor} aria-hidden className="pointer-events-none absolute right-6 top-14 h-px w-px" />
      </div>
      {state === "in" && (
        <div className={`mt-3 flex flex-wrap justify-center gap-x-4 gap-y-1 text-[11px] ${big ? "text-white/55" : "text-ink-faint"}`}>
          {GUIDE.map(([icon, text]) => (
            <span key={text} className="whitespace-nowrap"><span className={big ? "text-white/80" : "text-ink-muted"}>{icon}</span> {text}</span>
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
