import { useState, type SyntheticEvent } from "react";
import { getAccessToken } from "../lib/auth";

/** The audio address is fixed when the player opens (Stan, 2026-12-05). It carries the
    login token, and the token renews itself: rebuilt on every render, every player
    opened earlier got a new address, reloaded and (autoPlay) all played at once.
    A load error (token expired while it sat paused) retries once with a fresh token. */
export function useRecordingSrc(url: () => string) {
  const [src, setSrc] = useState<string | null>(null);
  const [retried, setRetried] = useState(false);
  const [failed, setFailed] = useState(false);
  return {
    src, failed,
    open: () => setSrc(url()),
    onError: () => { if (!retried) { setRetried(true); setSrc(url()); } else setFailed(true); },
  };
}

/** One recording at a time: starting one pauses every other player on the page. */
export function pauseOthers(e: SyntheticEvent<HTMLAudioElement>) {
  document.querySelectorAll("audio").forEach((a) => { if (a !== e.currentTarget) a.pause(); });
}

/** Play a call recording inline, or download it. <audio> can't send headers, so
    the token rides in the URL (same as training videos). Backend:
    GET /voice/dialer/recordings/{attempt_id} (?download=1 = save as a file). */
export default function RecordingPlayer({ attemptId, status, download = false }: {
  attemptId: string; status: string | null; download?: boolean;
}) {
  const url = () => `/api/v1/voice/dialer/recordings/${attemptId}?token=${encodeURIComponent(getAccessToken() || "")}`;
  const player = useRecordingSrc(url);
  if (status === "pending") return <span className="text-xs text-ink-faint">Saving…</span>;
  if (status === "failed") return <span className="text-xs text-danger">Not saved</span>;
  if (status !== "stored") return <span className="text-xs text-ink-faint">—</span>;
  const save = download && (
    <a href={`${url()}&download=1`} title="Download recording"
      className="inline-flex h-7 w-7 flex-shrink-0 items-center justify-center rounded-full border border-hairline bg-white text-ink-soft hover:border-accent hover:text-accent">
      <svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" strokeWidth={2.2} strokeLinecap="round" strokeLinejoin="round" aria-hidden>
        <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4M7 10l5 5 5-5M12 15V3" />
      </svg>
    </a>
  );
  if (!player.src) {
    return (
      <span className="inline-flex items-center gap-1.5">
        <button onClick={player.open} title="Play recording"
          className="inline-flex items-center gap-1.5 rounded-full border border-hairline bg-white py-1 pl-1 pr-3 text-xs font-semibold text-ink hover:border-accent hover:text-accent">
          <span className="flex h-6 w-6 items-center justify-center rounded-full bg-accent text-white">
            <svg viewBox="0 0 24 24" width="11" height="11" fill="currentColor"><path d="M7 4.5v15l12-7.5z" /></svg>
          </span>
          Recording
        </button>
        {save}
      </span>
    );
  }
  if (player.failed) {
    return (
      <span className="inline-flex items-center gap-1.5">
        <a href={url()} target="_blank" rel="noopener" className="text-xs font-semibold text-accent underline">Open recording</a>
        {save}
      </span>
    );
  }
  return (
    <span className="inline-flex items-center gap-1.5">
      <audio controls autoPlay src={player.src} onError={player.onError} onPlay={pauseOthers} className="h-8 w-56 max-w-full" />
      {save}
    </span>
  );
}
