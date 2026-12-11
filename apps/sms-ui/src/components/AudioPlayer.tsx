import { useEffect, useRef, useState, type KeyboardEvent } from "react";

/** Call-recording player (Stan, 2026-12-11): play / pause, back 10 s, forward 10 s,
    a seek bar with times, speed (1x - 2x) and download. Keys while it has focus:
    space = play/pause, ← / → = 10 s back / forward. Seeking needs the server's
    Range support (core/audio.py). Starting one pauses every other player. */
const SPEEDS = [1, 1.25, 1.5, 2];
const JUMP = 10;

function fmt(s: number) {
  if (!isFinite(s) || s < 0) return "0:00";
  const m = Math.floor(s / 60), sec = Math.floor(s % 60);
  return `${m}:${String(sec).padStart(2, "0")}`;
}

export default function AudioPlayer({ src, downloadUrl, autoPlay = true, onError, wide = false }: {
  src: string; downloadUrl?: string; autoPlay?: boolean; onError?: () => void; wide?: boolean;
}) {
  const ref = useRef<HTMLAudioElement>(null);
  const [playing, setPlaying] = useState(false);
  const [time, setTime] = useState(0);
  const [dur, setDur] = useState(0);
  const [speed, setSpeed] = useState(1);
  const [dragging, setDragging] = useState<number | null>(null);

  useEffect(() => { if (ref.current) ref.current.playbackRate = speed; }, [speed, src]);

  const a = () => ref.current;
  const toggle = () => { const el = a(); if (!el) return; if (el.paused) el.play().catch(() => {}); else el.pause(); };
  const jump = (by: number) => {
    const el = a(); if (!el) return;
    const end = isFinite(el.duration) ? el.duration : Infinity;
    el.currentTime = Math.max(0, Math.min(end, el.currentTime + by));
    setTime(el.currentTime);
  };
  const nextSpeed = () => setSpeed((s) => SPEEDS[(SPEEDS.indexOf(s) + 1) % SPEEDS.length]);
  const onKey = (e: KeyboardEvent) => {
    const tag = (e.target as HTMLElement).tagName;
    if ((tag === "BUTTON" || tag === "A") && e.key === " ") return;   // a focused button acts on space itself
    if (tag === "INPUT" && e.key !== " ") return;                     // the slider handles its own arrows
    if (e.key === " ") { e.preventDefault(); toggle(); }
    else if (e.key === "ArrowLeft") { e.preventDefault(); jump(-JUMP); }
    else if (e.key === "ArrowRight") { e.preventDefault(); jump(JUMP); }
  };
  const readDur = () => { const d = a()?.duration; if (d && isFinite(d)) setDur(d); };
  const shown = dragging ?? time;
  const btn = "grid h-7 w-7 flex-shrink-0 place-items-center rounded-full text-ink-soft hover:bg-black/5 hover:text-accent";

  return (
    <div
      tabIndex={0}
      onKeyDown={onKey}
      className={`inline-flex flex-col gap-1 rounded-xl border border-hairline bg-white px-1.5 py-1 outline-none focus-visible:ring-2 focus-visible:ring-accent/40 ${wide ? "w-full" : "w-full min-w-[10rem] max-w-[18rem]"}`}
    >
      <audio
        ref={ref}
        src={src}
        autoPlay={autoPlay}
        preload="metadata"
        onPlay={(e) => {
          setPlaying(true);
          document.querySelectorAll("audio").forEach((x) => { if (x !== e.currentTarget) x.pause(); });
        }}
        onPause={() => setPlaying(false)}
        onEnded={() => setPlaying(false)}
        onTimeUpdate={(e) => setTime(e.currentTarget.currentTime)}
        onLoadedMetadata={readDur}
        onDurationChange={readDur}
        onError={onError}
        className="hidden"
      />
      {/* Two rows so it fits a narrow table column: buttons, then the seek bar. */}
      <div className="flex items-center gap-1">
        <button type="button" onClick={toggle} title={playing ? "Pause (space)" : "Play (space)"}
          className="grid h-7 w-7 flex-shrink-0 place-items-center rounded-full bg-accent text-white hover:brightness-110">
          {playing
            ? <svg viewBox="0 0 24 24" width="11" height="11" fill="currentColor"><path d="M6 4h4v16H6zM14 4h4v16h-4z" /></svg>
            : <svg viewBox="0 0 24 24" width="11" height="11" fill="currentColor"><path d="M7 4.5v15l12-7.5z" /></svg>}
        </button>
        <button type="button" onClick={() => jump(-JUMP)} title="Back 10 seconds (←)" className={btn}>
          <SkipIcon back />
        </button>
        <button type="button" onClick={() => jump(JUMP)} title="Forward 10 seconds (→)" className={btn}>
          <SkipIcon />
        </button>
        <button type="button" onClick={nextSpeed} title="Playback speed"
          className="ml-auto h-6 flex-shrink-0 rounded-full border border-hairline px-1.5 text-[0.68rem] font-bold tabular-nums text-ink-soft hover:border-accent hover:text-accent">
          {speed}x
        </button>
        {downloadUrl && (
          <a href={downloadUrl} title="Download recording" className={btn}>
            <svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" strokeWidth={2.2} strokeLinecap="round" strokeLinejoin="round" aria-hidden>
              <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4M7 10l5 5 5-5M12 15V3" />
            </svg>
          </a>
        )}
      </div>
      <div className="flex items-center gap-1.5 px-0.5">
        <span className="flex-shrink-0 font-mono text-[0.66rem] tabular-nums text-ink-muted">{fmt(shown)}</span>
        <input
          type="range"
          min={0}
          max={dur || 0}
          step={0.1}
          value={Math.min(shown, dur || 0)}
          disabled={!dur}
          aria-label="Position"
          onChange={(e) => setDragging(Number(e.target.value))}
          onPointerUp={(e) => { const el = a(); const v = Number((e.target as HTMLInputElement).value); if (el) { el.currentTime = v; setTime(v); } setDragging(null); }}
          onKeyUp={(e) => { const el = a(); const v = Number((e.target as HTMLInputElement).value); if (el) { el.currentTime = v; setTime(v); } setDragging(null); }}
          className="h-1 min-w-0 flex-1 cursor-pointer accent-accent"
        />
        <span className="flex-shrink-0 font-mono text-[0.66rem] tabular-nums text-ink-muted">{fmt(dur)}</span>
      </div>
    </div>
  );
}

function SkipIcon({ back = false }: { back?: boolean }) {
  return (
    <svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" strokeWidth={2} strokeLinecap="round" strokeLinejoin="round"
      style={back ? undefined : { transform: "scaleX(-1)" }} aria-hidden>
      <path d="M3 12a9 9 0 1 0 3-6.7L3 8" /><path d="M3 3v5h5" />
      <text x="12" y="15.5" textAnchor="middle" fontSize="7.5" fontWeight="700" fill="currentColor" stroke="none"
        style={back ? undefined : { transform: "scaleX(-1)", transformOrigin: "12px 12px" }}>10</text>
    </svg>
  );
}
