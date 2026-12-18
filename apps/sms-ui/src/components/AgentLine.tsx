import { useCallback, useEffect, useRef, useState } from "react";
import { api, errorDetail } from "../lib/api";
import { isAdmin } from "../lib/auth";
import { formatPhone } from "../lib/phone";
import { getSocket } from "../lib/socket";
import { leadHungUpSound, leadOfferedSound } from "../lib/sound";
import { closeLine, onLineState, openLine, setMuted, type LineState } from "../lib/voice";
import { onSoundBlocked, playRemote } from "../lib/remoteSound";
import { DetailGrid, LeadTypeBar, leadType, type DetailField } from "./LeadDetails";
import CopyPhone from "./CopyPhone";
import TransferPanel from "./TransferPanel";

/* YES-reply auto dialer — the agent's side. Mounted once in PortalShell.

   • Keeps the agent's headset line open only while they have "Ready for calls"
     on (Lead Manager) and are Available, or on an auto-dialed call. Working a
     regular pool lead, on break or after Leave, the line is closed — an open
     line is billed by Telnyx per minute.
   • Pops the lead card the moment a live customer is bridged onto that line
     ("voice:connected") and opens Lead Manager behind it. No Accept/Pass —
     the agent is already talking; OK or a click anywhere closes it (owner,
     2026-11-19: agents were confused by a button that looked like "accept").
   • The client hanging up (call ended, agent didn't press Hang up) plays a
     sound and shows a red "Lead disconnected" banner until clicked.
   • A small dock shows the line state, a call timer, Mute, Hold, Transfer (when an
     admin allowed it — Agents page) and Hang up (call controls, Stan 2026-12-18).

   Driven by GET /voice/dialer/state (polled + nudged by socket events), so a
   missed socket event can only delay the card by one poll. */

type CallInfo = {
  id: string;
  status: string; // CONNECTED | COMPLETED
  connected_at: string | null;
  direction: string;
  on_hold?: boolean;
  on_hold_at?: string | null;
  /** Blind-transferred out to this number (the call is over for us). */
  transferred_to?: string | null;
  /** The voicemail detector's guess (human | machine | unknown) — only a hint;
      the Power Dialer never hangs up on it (Stan, 2026-12-18). */
  amd?: string | null;
};
type Card = {
  id: string;
  customer_name: string | null;
  phone_number: string;
  address: string | null;
  state: string | null;
  dob: string | null;
  yes_reply: string | null;
  list_name: string | null;
  source?: string;
  callback?: boolean;
  notes: string | null;
  details?: DetailField[];
  call: CallInfo;
  /** Set on the card a transferred call pops for the agent who now has it. */
  transferred_by?: string;
  /** Seconds until the card may show — dialed calls wait 3 s so voicemails
      (dropped by detection) never pop (Stan, 2026-11-30). */
  card_in?: number;
};
type DialerState = {
  enabled: boolean;
  available: boolean;
  simulate: boolean;
  agent: { status: string; ready: boolean; line: boolean; can_transfer?: boolean };
  call: Card | null;
  /** On a call they dialed by hand (Dial drawer): busy, line stays closed. */
  manual?: boolean;
};

// The socket delivers the pop instantly; this poll is the fallback for when it
// is down. With a line open it runs fast enough to keep the spec's 1-2 s target.
const POLL_MS = 3000;
const POLL_LINE_MS = 1500;
const SHOWN_KEY = "voice_popped_call";

function initials(name: string | null): string {
  if (!name) return "•";
  const p = name.trim().split(/\s+/);
  return ((p[0]?.[0] || "") + (p.length > 1 ? p[p.length - 1][0] || "" : "")).toUpperCase() || "•";
}

function clock(iso: string | null): string {
  if (!iso) return "0:00";
  const s = Math.max(0, Math.floor((Date.now() - new Date(iso).getTime()) / 1000));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}

const LINE_LABEL: Record<LineState, string> = {
  off: "Line off",
  connecting: "Connecting headset line…",
  ready: "Headset line ready — waiting for calls",
  mic_blocked: "Microphone blocked — allow it in the browser to take calls",
  error: "Line problem — retrying",
  elsewhere: "Your phone line is open in another tab or device",
};

/** Another tab holds the line: look again this often (never takes it by itself). */
const ELSEWHERE_RETRY_MS = 10000;

export default function AgentLine() {
  const admin = isAdmin();
  const [ds, setDs] = useState<DialerState | null>(null);
  const [line, setLine] = useState<LineState>("off");
  const [pop, setPop] = useState<Card | null>(null);
  // Connect-on-answer: a call can turn out to be voicemail after the card
  // popped. The server then frees the agent; this closes the card and says why.
  const [dropped, setDropped] = useState<string | null>(null);
  const [muted, setMutedState] = useState(false);
  const [busy, setBusy] = useState(false);
  const [transferOpen, setTransferOpen] = useState(false);
  const [controlErr, setControlErr] = useState<string | null>(null);
  // This tab passed the call on: the call leaving us is not a hang-up / voicemail.
  const transferred = useRef<Set<string>>(new Set());
  const [, tick] = useState(0);
  const retryAt = useRef(0);
  // "Lead disconnected": calls seen live in this tab, calls already alerted,
  // and the call the agent hung up themselves (no alert for that one).
  const [gone, setGone] = useState<{ id: string; name: string } | null>(null);
  const seenLive = useRef<Set<string>>(new Set());
  const alerted = useRef<Set<string>>(new Set());
  const agentHungUp = useRef<string | null>(null);
  const dsRef = useRef<DialerState | null>(null);
  dsRef.current = ds;
  // A dialed call waiting out its first seconds (card not shown yet).
  const [waitingId, setWaitingId] = useState<string | null>(null);
  const waitTimer = useRef<{ id: string; t: ReturnType<typeof setTimeout> } | null>(null);
  function cancelWait() {
    if (waitTimer.current) clearTimeout(waitTimer.current.t);
    waitTimer.current = null;
    setWaitingId(null);
  }
  useEffect(() => () => { if (waitTimer.current) clearTimeout(waitTimer.current.t); }, []);

  function leadHungUp(id: string | undefined) {
    if (!id || !seenLive.current.has(id) || alerted.current.has(id)) return;
    const cur = dsRef.current?.call;
    if (transferred.current.has(id) || (cur?.call?.id === id && cur.call.transferred_to)) return;
    alerted.current.add(id);
    if (agentHungUp.current === id) return;
    const c = dsRef.current?.call;
    const name = c && c.call?.id === id ? c.customer_name || formatPhone(c.phone_number) : "";
    setPop(null);
    setGone({ id, name });
    leadHungUpSound();
  }

  const refresh = useCallback(async () => {
    if (admin) return;
    try {
      setDs(await api<DialerState>("/voice/dialer/state"));
    } catch {
      /* transient */
    }
  }, [admin]);

  useEffect(() => onLineState((s) => setLine(s)), []);
  const [soundBlocked, setSoundBlocked] = useState(false);
  useEffect(() => onSoundBlocked(setSoundBlocked), []);

  const fastPoll = line === "ready";
  useEffect(() => {
    if (admin) return;
    refresh();
    const id = setInterval(refresh, fastPoll ? POLL_LINE_MS : POLL_MS);
    const s = getSocket();
    const nudge = () => refresh();
    const onConnected = (card: Card) => {
      showPop(card);
      refresh();
    };
    const evts = ["voice:line", "voice:manual", "voice:ended", "sms:lead_accepted", "sms:lead_dispositioned", "sms:queue_updated"];
    const onEnded = (d: { reason?: string; attempt_id?: string; to?: string }) => {
      if (d?.reason === "transferred" || d?.reason === "transferred_out") {
        if (d.attempt_id) transferred.current.add(d.attempt_id);
        setPop(null);
        setTransferOpen(false);
        setDropped(
          d.reason === "transferred"
            ? `Call transferred to ${d.to || "another agent"}. You're free for the next call.`
            : `Call transferred to ${d.to ? formatPhone(d.to) : "the number"}. Mark the result for this lead.`,
        );
        refresh();
        return;
      }
      if (d?.reason === "voicemail") {
        if (waitTimer.current && (!d.attempt_id || waitTimer.current.id === d.attempt_id)) {
          cancelWait();   // voicemail before the card showed: the agent never knew — next call
          return;
        }
        setPop(null);
        setDropped("It was voicemail — the call was dropped. You're back on the line.");
      } else if (waitTimer.current && waitTimer.current.id === d?.attempt_id) {
        const id = waitTimer.current.id;
        cancelWait();
        hungUpEarly(id);
      } else {
        leadHungUp(d?.attempt_id);
      }
    };
    s.on("voice:ended", onEnded);
    s.on("voice:connected", onConnected);
    evts.forEach((e) => s.on(e, nudge));
    // Lead Manager's "Ready for calls" switch — same tab, no socket needed.
    window.addEventListener("voice:ready", nudge);
    return () => {
      clearInterval(id);
      window.removeEventListener("voice:ready", nudge);
      s.off("voice:connected", onConnected);
      s.off("voice:ended", onEnded);
      evts.forEach((e) => s.off(e, nudge));
    };
  }, [refresh, admin, fastPoll]);

  // 1s ticker for the call timer.
  useEffect(() => {
    const id = setInterval(() => tick((t) => t + 1), 1000);
    return () => clearInterval(id);
  }, []);

  function showPop(card: Card) {
    const key = card.call?.id;
    if (!key) return;
    let seen: string | null = null;
    try {
      seen = sessionStorage.getItem(SHOWN_KEY);
    } catch {
      /* storage blocked */
    }
    if (seen === key) return;
    if ((card.card_in ?? 0) > 0) {
      // Wait out the first seconds, then pop only if it's still a live call.
      if (waitTimer.current?.id === key) return;
      if (waitTimer.current) clearTimeout(waitTimer.current.t);
      setWaitingId(key);
      waitTimer.current = {
        id: key,
        t: setTimeout(async () => {
          waitTimer.current = null;
          try {
            const fresh = await api<DialerState>("/voice/dialer/state");
            setDs(fresh);
            const c = fresh.call;
            if (c && c.call?.id === key && c.call.status === "CONNECTED") showPop({ ...c, card_in: 0 });
            else if (c && c.call?.id === key) hungUpEarly(key);
          } catch {
            /* the poll pops it */
          } finally {
            setWaitingId((w) => (w === key ? null : w));
          }
        }, (card.card_in ?? 0) * 1000 + 150),
      };
      return;
    }
    try {
      sessionStorage.setItem(SHOWN_KEY, key);
    } catch {
      /* storage blocked */
    }
    leadOfferedSound();
    setPop(card);
    window.dispatchEvent(new Event("voice:card"));   // Lead Manager shows the lead now
    // Lead Manager opens behind the popup — closing it lands on the lead.
    if (!location.hash.startsWith("#/queue")) location.hash = "#/queue";
  }

  // A person who hung up inside the first seconds: still the agent's lead to
  // mark, so Lead Manager + the "Lead disconnected" banner show it.
  function hungUpEarly(id: string) {
    seenLive.current.add(id);
    leadHungUp(id);
    window.dispatchEvent(new Event("voice:card"));
    if (!location.hash.startsWith("#/queue")) location.hash = "#/queue";
  }

  function closePop() {
    setPop(null);
    if (!location.hash.startsWith("#/queue")) location.hash = "#/queue";
  }

  // Poll fallback for the drop: the popped call is no longer this agent's.
  useEffect(() => {
    if (waitTimer.current && (!ds?.call || ds.call.call?.id !== waitTimer.current.id)) cancelWait();  // gone quietly
    if (!pop || !ds) return;
    if (!ds.call || ds.call.call?.id !== pop.call?.id) {
      setPop(null);
      if (!transferred.current.has(pop.call?.id)) setDropped("The call ended before you picked it up (voicemail).");
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [ds?.call?.call?.id]);
  useEffect(() => {
    if (!dropped) return;
    const t = setTimeout(() => setDropped(null), 6000);
    return () => clearTimeout(t);
  }, [dropped]);

  // Poll fallback for the pop (socket down / missed event), and for the
  // hang-up: a call seen live here that is now COMPLETED while the agent still
  // holds the lead = it ended (voicemail drops remove the call instead).
  useEffect(() => {
    const c = ds?.call;
    if (c && c.call?.status === "CONNECTED") {
      seenLive.current.add(c.call.id);
      showPop(c);
    } else if (c && c.call?.status === "COMPLETED" && waitTimer.current?.id === c.call.id) {
      cancelWait();
      hungUpEarly(c.call.id);
    } else if (c && c.call?.status === "COMPLETED") {
      leadHungUp(c.call.id);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [ds?.call?.call?.id, ds?.call?.call?.status]);

  // The banner goes once the lead is finished (result marked) or a new call starts.
  useEffect(() => {
    if (!gone || !ds) return;
    if (!ds.call || ds.call.call?.id !== gone.id) setGone(null);
  }, [ds, gone]);

  // Keep the line open exactly while the agent can take a call: Ready for
  // calls, not on a manual (Dial drawer) call, and free (or already on an
  // auto-dialed call). A regular pool lead
  // also puts them ON_CALL, but with no dialer call — line closed then.
  const wantLine =
    !!ds && ds.enabled && ds.available && ds.agent.ready && !ds.manual &&
    (ds.agent.status === "AVAILABLE" || (ds.agent.status === "ON_CALL" && !!ds.call));
  useEffect(() => {
    if (admin || !ds) return;
    if (wantLine) {
      if ((line === "off" || line === "error") && Date.now() >= retryAt.current) {
        retryAt.current = Date.now() + 5000; // back off between reconnects
        openLine(ds.simulate);
      } else if (line === "elsewhere" && Date.now() >= retryAt.current) {
        // Another tab / device holds the line: ask again now and then (it may have
        // been closed) — never take it over without "Use this tab".
        retryAt.current = Date.now() + ELSEWHERE_RETRY_MS;
        openLine(ds.simulate);
      }
    } else if (line !== "off") {
      closeLine();
    }
  }, [wantLine, line, ds, admin]);

  const live = ds?.call && ds.call.call?.status === "CONNECTED" && ds.call.call.id !== waitingId ? ds.call : null;

  // The headset line is ONE browser call that stays open across many clients,
  // so a Mute pressed on one client would silently carry on to the next (seen
  // live: clients said "hello?" into silence and hung up). Every new client —
  // and the gap after one — starts unmuted.
  const liveId = live?.call?.id || null;
  useEffect(() => {
    setMuted(false).catch(() => undefined);
    setMutedState(false);
    setTransferOpen(false);
    setControlErr(null);
  }, [liveId]);
  // A reopened line is a new browser call, which always starts unmuted.
  useEffect(() => {
    if (line !== "ready") setMutedState(false);
  }, [line]);

  // Leaving the SMS app tears down the browser's line and drops the customer.
  // While a customer is on the line: warn on unload, and open any link that
  // would leave the app (e.g. Log Sale) in a new tab instead.
  useEffect(() => {
    if (!live) return;
    const onUnload = (e: BeforeUnloadEvent) => {
      e.preventDefault();
      e.returnValue = "";
    };
    const onClick = (e: MouseEvent) => {
      const a = (e.target as HTMLElement | null)?.closest?.("a");
      const href = a?.getAttribute("href") || "";
      if (!a || !href || href.startsWith("#") || a.target === "_blank") return;
      e.preventDefault();
      window.open(a.href, "_blank", "noopener");
    };
    window.addEventListener("beforeunload", onUnload);
    document.addEventListener("click", onClick, true);
    return () => {
      window.removeEventListener("beforeunload", onUnload);
      document.removeEventListener("click", onClick, true);
    };
  }, [live]);

  async function hangup() {
    agentHungUp.current = live?.call?.id || null;
    setBusy(true);
    try {
      await api("/voice/dialer/hangup", { method: "POST" });
      // Lead Manager: a result tapped during the call (kept, "Hang up first") goes now.
      window.dispatchEvent(new CustomEvent("voice:hungup", { detail: live?.id || null }));
      await refresh();
    } finally {
      setBusy(false);
    }
  }

  // One tap for a voicemail the detector let through (Stan, 2026-12-06): marking the
  // result ends the call, puts the person back in their dialing plan and frees the
  // agent for the next call — no result screen.
  async function markVoicemail() {
    if (!live) return;
    agentHungUp.current = live.call.id;
    setBusy(true);
    try {
      await api(`/sms/queue/disposition/${live.id}`, {
        method: "POST",
        body: JSON.stringify({ disposition: "VOICEMAIL" }),
      });
      await refresh();
    } catch {
      agentHungUp.current = null;
      setDropped("Voicemail was not saved. Please try again.");
    } finally {
      setBusy(false);
    }
  }

  async function toggleHold() {
    if (!live) return;
    setBusy(true);
    setControlErr(null);
    try {
      await api("/voice/dialer/hold", { method: "POST", body: JSON.stringify({ on: !live.call.on_hold }) });
      await refresh();
    } catch (e) {
      setControlErr(errorDetail(e, "Hold didn't work — try again"));
    } finally {
      setBusy(false);
    }
  }

  async function toggleMute() {
    const next = !muted;
    await setMuted(next);
    setMutedState(next);
  }

  if (admin || !ds || !ds.enabled || !ds.available) return null;
  if (!wantLine && !live && !gone) return null;

  const dot =
    live ? "bg-success" : line === "ready" ? "bg-success" : line === "connecting" || line === "elsewhere" ? "bg-pending" : "bg-danger";

  return (
    <>
      {/* Line dock — bottom-right, every SMS route */}
      <div className="fixed bottom-4 right-4 z-[9400] flex max-w-[calc(100vw-2rem)] items-center gap-2.5 rounded-xl border border-hairline bg-white px-3.5 py-2.5 text-sm text-ink shadow-xl">
        <span className={`h-2.5 w-2.5 flex-shrink-0 rounded-full ${dot} ${live || line === "connecting" ? "animate-pulse" : ""}`} />
        {live ? (
          <>
            <span className="min-w-0 truncate font-semibold">
              On call · {live.customer_name || formatPhone(live.phone_number)}
            </span>
            <span className="tabular-nums text-ink-muted">{clock(live.call.connected_at)}</span>
            {!ds.simulate && (
              <button
                onClick={toggleMute}
                title={muted ? "The client can't hear you — click to unmute" : "Mute your microphone"}
                className={
                  muted
                    ? "animate-pulse rounded-lg bg-danger px-2.5 py-1 text-xs font-semibold text-white"
                    : "rounded-lg border border-hairline px-2.5 py-1 text-xs font-semibold text-ink-muted hover:bg-black/5"
                }
              >
                {muted ? "🔇 Muted — client can't hear you" : "Mute"}
              </button>
            )}
            <button
              data-testid="call-hold"
              onClick={toggleHold}
              disabled={busy}
              title={live.call.on_hold ? "The client hears music — click to bring them back" : "Put the client on hold (they hear music)"}
              className={
                live.call.on_hold
                  ? "animate-pulse rounded-lg bg-pending px-2.5 py-1 text-xs font-semibold text-white disabled:opacity-50"
                  : "rounded-lg border border-hairline px-2.5 py-1 text-xs font-semibold text-ink-muted hover:bg-black/5 disabled:opacity-50"
              }
            >
              {live.call.on_hold ? `⏸ On hold ${clock(live.call.on_hold_at || null)} — Resume` : "Hold"}
            </button>
            {ds.agent.can_transfer && (
              <button
                data-testid="call-transfer"
                onClick={() => setTransferOpen((o) => !o)}
                disabled={busy}
                title="Pass this call to another agent or to a phone number"
                className="rounded-lg border border-hairline px-2.5 py-1 text-xs font-semibold text-ink hover:bg-black/5 disabled:opacity-50"
              >
                Transfer
              </button>
            )}
            {live.call.direction !== "inbound" && live.call.amd === "machine" && (
              <span
                data-testid="call-amd-hint"
                title="The voicemail detector thinks this is a machine. It can be wrong: listen first."
                className="rounded-md bg-pending/15 px-2 py-0.5 text-xs font-semibold text-pending"
              >
                Likely voicemail
              </span>
            )}
            {live.call.direction !== "inbound" && live.call.amd === "unknown" && (
              <span
                data-testid="call-amd-hint"
                title="The line is quiet. Many people wait for the caller to speak first."
                className="rounded-md bg-black/5 px-2 py-0.5 text-xs font-semibold text-ink-muted"
              >
                Quiet line · say hello
              </span>
            )}
            {live.call.direction !== "inbound" && (
              <button
                data-testid="call-voicemail"
                onClick={markVoicemail}
                disabled={busy}
                title="It's a voicemail: end the call, mark it Voicemail and take the next call"
                className={
                  live.call.amd === "machine"
                    ? "rounded-lg bg-pending px-2.5 py-1 text-xs font-semibold text-white hover:opacity-90 disabled:opacity-50"
                    : "rounded-lg border border-hairline px-2.5 py-1 text-xs font-semibold text-ink hover:bg-black/5 disabled:opacity-50"
                }
              >
                Voicemail
              </button>
            )}
            <button
              onClick={hangup}
              disabled={busy}
              className="rounded-lg bg-danger px-2.5 py-1 text-xs font-semibold text-white disabled:opacity-50"
            >
              Hang up
            </button>
          </>
        ) : (
          <span className={dropped ? "font-semibold text-pending" : line === "mic_blocked" || line === "error" ? "text-danger" : "text-ink-muted"}>
            {dropped || LINE_LABEL[line]}
            {ds.simulate && line === "ready" ? " (simulator)" : ""}
          </span>
        )}
        {!live && line === "elsewhere" && (
          <button
            data-testid="line-use-this-tab"
            onClick={() => openLine(ds.simulate, true)}
            title="Move your phone line to this tab — the other tab stops taking calls"
            className="rounded-lg bg-accent px-2.5 py-1 text-xs font-semibold text-white hover:bg-accent-hover"
          >
            Use this tab
          </button>
        )}
      </div>

      {live && transferOpen && ds.agent.can_transfer && (
        <TransferPanel
          clientName={live.customer_name || formatPhone(live.phone_number)}
          onClose={() => setTransferOpen(false)}
          onDone={(attemptId, msg) => {
            transferred.current.add(attemptId);
            setTransferOpen(false);
            setPop(null);
            setDropped(msg);
            refresh();
          }}
          attemptId={live.call.id}
        />
      )}
      {controlErr && live && (
        <button
          onClick={() => setControlErr(null)}
          className="fixed bottom-20 right-4 z-[9400] max-w-sm rounded-lg bg-danger px-3 py-2 text-left text-xs font-semibold text-white shadow-lg"
        >
          {controlErr}
        </button>
      )}

      {soundBlocked && (
        <button
          onClick={playRemote}
          className="fixed left-1/2 top-4 z-[9600] -translate-x-1/2 rounded-lg bg-danger px-4 py-2.5 text-sm font-semibold text-white shadow-lg"
        >
          Click here to turn on call sound — you can't hear callers yet
        </button>
      )}

      {/* The client hung up — loud, stays until clicked or the lead is finished. */}
      {gone && (
        <button
          data-testid="lead-disconnected"
          onClick={() => {
            setGone(null);
            if (!location.hash.startsWith("#/queue")) location.hash = "#/queue";
          }}
          className="fixed left-1/2 top-4 z-[9700] flex -translate-x-1/2 items-center gap-3 rounded-xl bg-danger px-5 py-3 text-left text-white shadow-2xl"
          style={{ width: "min(520px, calc(100vw - 2rem))" }}
        >
          <span className="text-2xl" aria-hidden>📵</span>
          <span className="min-w-0 flex-1">
            <span className="block text-base font-bold">Lead disconnected</span>
            <span className="block text-sm opacity-90">
              {gone.name ? `${gone.name} hung up.` : "The client hung up."} Mark the result for this call.
            </span>
          </span>
          <span className="rounded-lg bg-white/20 px-3 py-1.5 text-sm font-semibold">OK</span>
        </button>
      )}

      {/* The screen pop — the agent is already talking to this person.
          OK or a click anywhere closes it; Hang up stays in the dock. */}
      {pop && (
        <div
          data-testid="call-pop"
          onClick={closePop}
          className="fixed inset-0 z-[9500] flex cursor-pointer items-center justify-center p-5"
          style={{ background: "rgba(10,14,22,.55)" }}
        >
          <div
            className="overflow-hidden"
            style={{ width: "min(460px, 94vw)", background: "#fff", color: "#1A1F2A", borderRadius: 16, boxShadow: "0 24px 60px rgba(0,0,0,.35)", maxHeight: "92vh", overflowY: "auto", border: `4px solid ${leadType(pop.source).color}` }}
          >
            <LeadTypeBar source={pop.source} callback={pop.callback} />
            <div className="flex items-center gap-2.5" style={{ background: "#F4F6F8", padding: "12px 20px" }}>
              <span className="h-2.5 w-2.5 animate-pulse rounded-full bg-success" />
              <h3 className="m-0 font-bold" style={{ fontSize: 15 }}>
                {pop.transferred_by
                  ? `Transferred by ${pop.transferred_by} · you're connected`
                  : pop.call?.direction === "inbound" ? "Incoming call · you're connected" : "Live call · you're connected"}
              </h3>
              {pop.list_name && (
                <span
                  className="ml-auto max-w-[45%] truncate rounded-full bg-accent/12 px-2 py-0.5 text-[11px] font-semibold text-accent"
                  title={pop.list_name}
                >
                  📋 {pop.list_name}
                </span>
              )}
            </div>
            <div className="flex items-center gap-3" style={{ padding: "18px 20px 6px" }}>
              <div
                className="flex flex-shrink-0 items-center justify-center font-bold"
                style={{ width: 48, height: 48, borderRadius: "50%", background: "var(--a92)", color: "var(--accent)", fontSize: 16 }}
              >
                {initials(pop.customer_name)}
              </div>
              <div className="min-w-0">
                <div style={{ fontSize: 20, fontWeight: 700, lineHeight: 1.15 }}>{pop.customer_name || "Unknown caller"}</div>
                <div className="flex flex-wrap items-center gap-2" style={{ fontSize: 15, fontWeight: 600, color: "#5A6473", marginTop: 2 }}>
                  <span>{formatPhone(pop.phone_number)}</span>
                  <CopyPhone phone={pop.phone_number} size="sm" />
                </div>
                {(pop.state || pop.address) && (
                  <div style={{ fontSize: 13, color: "#5A6473", marginTop: 2 }}>
                    <span aria-hidden>📍 </span>
                    {pop.address || pop.state}
                  </div>
                )}
              </div>
            </div>
            <div className="grid grid-cols-2 gap-2" style={{ padding: "10px 20px 0" }}>
              <div className="rounded-lg border px-2.5 py-1.5" style={{ borderColor: "#EEF0F2" }}>
                <div className="text-[10px] font-semibold uppercase tracking-wide" style={{ color: "#8A93A0" }}>DOB</div>
                <div className="text-sm font-medium">{pop.dob || "—"}</div>
              </div>
              <div className="rounded-lg border px-2.5 py-1.5" style={{ borderColor: "#EEF0F2" }}>
                <div className="text-[10px] font-semibold uppercase tracking-wide" style={{ color: "#8A93A0" }}>State</div>
                <div className="text-sm font-medium">{pop.state || "—"}</div>
              </div>
            </div>
            {pop.yes_reply && (
              <div style={{ padding: "10px 20px 0" }}>
                <div className="text-[10px] font-semibold uppercase tracking-wide" style={{ color: "#8A93A0" }}>Their reply</div>
                <div className="mt-1 inline-block rounded-2xl rounded-bl-sm px-3 py-1.5 text-sm" style={{ background: "#F1F3F5" }}>
                  {pop.yes_reply}
                </div>
              </div>
            )}
            {pop.notes && (
              <div style={{ padding: "10px 20px 0", fontSize: 13, color: "#5A6473" }}>
                <b>Notes:</b> {pop.notes}
              </div>
            )}
            {pop.details && pop.details.length > 0 && (
              <div style={{ padding: "10px 20px 0" }}>
                <DetailGrid fields={pop.details} limit={6} dense />
              </div>
            )}
            <div style={{ padding: "16px 20px 18px" }}>
              <button
                data-testid="call-pop-ok"
                onClick={closePop}
                className="w-full"
                style={{ background: "#16a34a", color: "#fff", border: 0, borderRadius: 10, padding: 13, fontSize: 15, fontWeight: 700, cursor: "pointer" }}
              >
                OK
              </button>
              <div className="mt-2 text-center text-[11px]" style={{ color: "#8A93A0" }}>
                Click anywhere to close · Hang up is at the bottom right
              </div>
            </div>
          </div>
        </div>
      )}
    </>
  );
}
