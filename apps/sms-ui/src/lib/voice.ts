import { api } from "./api";
import { playRemote, watchRemote } from "./remoteSound";

/* The agent's auto-dialer headset line (the calling carrier's browser SDK:
   SignalWire since 2026-12-10, Telnyx WebRTC before — the server says which).

   While an agent is Available, the browser holds ONE open call that sits in
   the agent's private room. When the dialer reaches a live person it
   transfers that customer into the room — an instant bridge, no ring — which
   is how the agent can be talking within 2 seconds of the customer's "hello".

   A browser can't start a scripted call, so it ASKS the server to ring it
   (POST /voice/dialer/line, POST /voice/manual/calls) and answers that call by
   itself. Calls nobody here asked for are refused.

   The SDK is imported lazily so pages that never open a line don't pay for it.
   In the simulator (no keys, dev only) no SDK is loaded at all; the backend
   just marks the line open. */

/** "elsewhere" = another tab / device of this agent holds the line (2026-12-16:
 *  two tabs hung each other's line up every 4 s and calls had no audio). */
export type LineState = "off" | "connecting" | "ready" | "mic_blocked" | "error" | "elsewhere";

/** This page's id: the server gives the line to ONE tab. New on every page load. */
const TAB_ID: string =
  typeof crypto !== "undefined" && "randomUUID" in crypto
    ? crypto.randomUUID()
    : `t${Date.now().toString(36)}${Math.random().toString(36).slice(2, 10)}`;
/** The server's 409 detail when another tab holds the line. */
export const LINE_ELSEWHERE = "line_elsewhere";

function lineBody(on: boolean, take = false): string {
  return JSON.stringify(take ? { on, tab: TAB_ID, take: true } : { on, tab: TAB_ID });
}

/** The browser phone. Call ids are the SDK's own. */
type Phone = {
  /** Open the headset line (`take` = take it over from another tab). */
  line(take?: boolean): Promise<string>;
  /** Place a manual call: `create` logs it on the server (which also
   *  rings us); resolves once our leg is up. */
  manual(create: () => Promise<{ id: string }>): Promise<string>;
  /** Listen in on a call: `start` asks the server, which rings us. */
  monitor(start: () => Promise<unknown>): Promise<string>;
  hangup(id: string): Promise<void>;
  mute(id: string, muted: boolean): Promise<void>;
  dtmf(id: string, digits: string): Promise<void>;
  /** Sign this browser out of the carrier (a tab that doesn't hold the line). */
  close(): void;
};

type TelnyxCall = {
  id: string;
  state: string;
  direction: string;
  answer(): Promise<void>;
  hangup(): Promise<void>;
  muteAudio(): void;
  unmuteAudio(): void;
  dtmf(digits: string): void;
};

const RING_WAIT_MS = 20000;

async function telnyxPhone(token: string): Promise<Phone> {
  const { TelnyxRTC } = await import("@telnyx/webrtc");
  const c = new TelnyxRTC({ login_token: token });
  let audio = document.getElementById("telnyx-remote-audio") as HTMLAudioElement | null;
  if (!audio) {
    audio = Object.assign(document.createElement("audio"), { id: "telnyx-remote-audio", autoplay: true });
    audio.style.display = "none";
    document.body.appendChild(audio);
  }
  c.remoteElement = audio;
  watchRemote(audio);
  const calls = new Map<string, TelnyxCall>();
  let waiting: ((id: string) => void)[] = [];

  c.on("telnyx.notification", ((n: { type?: string; call?: TelnyxCall }) => {
    const call = n.call;
    if (n.type !== "callUpdate" || !call) return;
    if (call.state === "active") playRemote();
    if (call.state === "ringing" && call.direction === "inbound" && !calls.has(call.id)) {
      const take = waiting.shift();
      if (!take) {
        call.hangup().catch(() => undefined); // nobody here asked for this call
        return;
      }
      calls.set(call.id, call);
      call.answer().then(() => take(call.id)).catch(() => undefined);
    } else if ((call.state === "hangup" || call.state === "destroy") && calls.delete(call.id)) {
      callEnded(call.id);
    }
  }) as never);
  let closed = false;
  c.on("telnyx.socket.close", (() => {
    if (!closed) sessionLost();
  }) as never);

  await new Promise<void>((resolve, reject) => {
    const t = window.setTimeout(() => reject(new Error("Telnyx did not connect")), 15000);
    c.on("telnyx.ready", (() => {
      window.clearTimeout(t);
      resolve();
    }) as never);
    c.on("telnyx.error", (() => {
      window.clearTimeout(t);
      reject(new Error("Telnyx login failed"));
    }) as never);
    c.connect();
  });

  /** Wait for the server to ring this browser (register BEFORE asking). */
  function expectRing(): { ringing: Promise<string>; cancel: () => void } {
    let take!: (id: string) => void;
    let timer = 0;
    const ringing = new Promise<string>((resolve, reject) => {
      take = (id) => {
        window.clearTimeout(timer);
        resolve(id);
      };
      timer = window.setTimeout(() => {
        waiting = waiting.filter((w) => w !== take);
        reject(new Error("The call did not reach this browser"));
      }, RING_WAIT_MS);
    });
    waiting.push(take);
    return {
      ringing,
      cancel: () => {
        window.clearTimeout(timer);
        waiting = waiting.filter((w) => w !== take);
      },
    };
  }

  async function rungBy(ask: () => Promise<unknown>): Promise<string> {
    const r = expectRing();
    try {
      await ask();
    } catch (e) {
      r.cancel();
      throw e;
    }
    return r.ringing;
  }

  return {
    line: (take) => rungBy(() => api("/voice/dialer/line", { method: "POST", body: lineBody(true, take) })),
    manual: (create) => rungBy(create),
    monitor: (start) => rungBy(start),
    async hangup(id) {
      await calls.get(id)?.hangup();
    },
    async mute(id, muted) {
      const call = calls.get(id);
      if (muted) call?.muteAudio();
      else call?.unmuteAudio();
    },
    close() {
      closed = true;
      try {
        c.disconnect();
      } catch {
        /* already gone */
      }
    },
    async dtmf(id, digits) {
      calls.get(id)?.dtmf(digits);
    },
  };
}

/* SignalWire (@signalwire/js v4): the browser is a "subscriber"; the server
   rings it through SignalWire's Calling API and it answers by itself. */
type SwCall = {
  id: string;
  status: string;
  direction: string;
  status$: { subscribe(cb: (s: string) => void): { unsubscribe(): void } };
  remoteStream$: { subscribe(cb: (s: MediaStream | null) => void): { unsubscribe(): void } };
  localStream: MediaStream | null;
  answer(o?: { audio?: boolean; video?: boolean }): void;
  reject(): void;
  hangup(): Promise<void>;
  sendDigits(d: string): Promise<void>;
};

let swClient: { disconnect(): Promise<void> } | null = null;

async function signalwirePhone(token: string): Promise<Phone> {
  const { SignalWire, StaticCredentialProvider } = await import("@signalwire/js");
  // One session only: no cached credential, no auto-register, no re-attaching old
  // calls — a half-failed session left alive signs in later by itself and steals
  // the line's media (seen 2026-12-10: answered, stuck on "connecting").
  swClient?.disconnect().catch(() => undefined);
  const c = new SignalWire(new StaticCredentialProvider({ token }), {
    persistSession: false,
    skipRegister: true,
    reconnectAttachedCalls: false,
  });
  swClient = c;
  let audio = document.getElementById("sw-remote-audio") as HTMLAudioElement | null;
  if (!audio) {
    audio = Object.assign(document.createElement("audio"), { id: "sw-remote-audio", autoplay: true });
    audio.style.display = "none";
    document.body.appendChild(audio);
  }
  const el = audio;
  watchRemote(el);
  const calls = new Map<string, SwCall>();
  const seen = new Set<string>();
  let waiting: ((id: string) => void)[] = [];

  try {
    await Promise.race([
      c.register(),
      new Promise((_r, reject) => window.setTimeout(() => reject(new Error("SignalWire did not connect")), 15000)),
    ]);
  } catch (e) {
    if (swClient === c) swClient = null;
    c.disconnect().catch(() => undefined);
    throw e;
  }

  // The connection can blink while the SDK recovers; only a long outage drops the phone.
  let lostTimer = 0;
  let closed = false;
  (c as unknown as { isConnected$: SwCall["status$"] }).isConnected$.subscribe(((up: unknown) => {
    window.clearTimeout(lostTimer);
    if (closed) return;
    if (up === false) lostTimer = window.setTimeout(() => sessionLost(), 10000);
  }) as never);

  c.session.incomingCalls$.subscribe(((list: SwCall[]) => {
    for (const call of list) {
      if (seen.has(call.id) || call.status !== "ringing") continue;
      seen.add(call.id);
      const take = waiting.shift();
      if (!take) {
        try {
          call.reject(); // nobody here asked for this call
        } catch {
          /* already gone */
        }
        continue;
      }
      calls.set(call.id, call);
      const subs = [
        call.remoteStream$.subscribe((ms) => {
          if (ms && el.srcObject !== ms) {
            el.srcObject = ms;
            playRemote();
          }
        }),
      ];
      let taken = false;
      subs.push(
        call.status$.subscribe((st) => {
          if (st === "connected" && !taken) {
            taken = true;
            playRemote();
            take(call.id);
          } else if (st === "disconnected" || st === "destroyed" || st === "failed") {
            subs.forEach((x) => x.unsubscribe());
            if (calls.delete(call.id)) callEnded(call.id);
          }
        }),
      );
      try {
        call.answer({ audio: true, video: false });
      } catch {
        calls.delete(call.id);
      }
    }
  }) as never);

  function expectRing(): { ringing: Promise<string>; cancel: () => void } {
    let take!: (id: string) => void;
    let timer = 0;
    const ringing = new Promise<string>((resolve, reject) => {
      take = (id) => {
        window.clearTimeout(timer);
        resolve(id);
      };
      timer = window.setTimeout(() => {
        waiting = waiting.filter((w) => w !== take);
        reject(new Error("The call did not reach this browser"));
      }, RING_WAIT_MS);
    });
    waiting.push(take);
    return {
      ringing,
      cancel: () => {
        window.clearTimeout(timer);
        waiting = waiting.filter((w) => w !== take);
      },
    };
  }

  async function rungBy(ask: () => Promise<unknown>): Promise<string> {
    const r = expectRing();
    try {
      await ask();
    } catch (e) {
      r.cancel();
      throw e;
    }
    return r.ringing;
  }

  return {
    line: (take) => rungBy(() => api("/voice/dialer/line", { method: "POST", body: lineBody(true, take) })),
    manual: (create) => rungBy(create),
    monitor: (start) => rungBy(start),
    async hangup(id) {
      await calls.get(id)?.hangup();
    },
    async mute(id, muted) {
      calls.get(id)?.localStream?.getAudioTracks().forEach((t) => (t.enabled = !muted));
    },
    close() {
      closed = true;
      window.clearTimeout(lostTimer);
      if (swClient === c) swClient = null;
      c.disconnect().catch(() => undefined);
    },
    async dtmf(id, digits) {
      await calls.get(id)?.sendDigits(digits);
    },
  };
}

let phone: Phone | null = null;
let phoneLoading: Promise<Phone> | null = null; // one SDK session serves the headset line AND manual calls
let callId: string | null = null;
let simulated = false;
let opening: Promise<void> | null = null;
let listeners: ((s: LineState, detail?: string) => void)[] = [];
let state: LineState = "off";

function set(next: LineState, detail?: string) {
  state = next;
  listeners.forEach((l) => l(next, detail));
}

export function onLineState(cb: (s: LineState, detail?: string) => void): () => void {
  listeners.push(cb);
  cb(state);
  return () => {
    listeners = listeners.filter((l) => l !== cb);
  };
}

export function lineState(): LineState {
  return state;
}

function callEnded(id: string) {
  if (id === callId) {
    callId = null;
    set("off", "line dropped");
  } else if (id === manualSdkId) {
    manualSdkId = null;
    manualDropped();
  } else if (id === monitorSdkId) {
    monitorSdkId = null;
    monitorDropped();
  }
}

function sessionLost() {
  phone = null;
  callId = null;
  set("error", "session lost");
  if (manualSdkId) {
    manualSdkId = null;
    manualDropped();
  }
  if (monitorSdkId) {
    monitorSdkId = null;
    monitorDropped();
  }
}

/** The signed-in browser phone (created on first use). */
function sdk(): Promise<Phone> {
  if (phone) return Promise.resolve(phone);
  if (!phoneLoading) {
    phoneLoading = (async () => {
      const { token, provider } = await api<{ token: string; provider?: string }>("/voice/dialer/token", {
        method: "POST",
      });
      phone = provider === "telnyx" ? await telnyxPhone(token) : await signalwirePhone(token);
      return phone;
    })().finally(() => {
      phoneLoading = null;
    });
  }
  return phoneLoading;
}

async function micAllowed(): Promise<boolean> {
  try {
    const s = await navigator.mediaDevices.getUserMedia({ audio: true });
    s.getTracks().forEach((t) => t.stop());
    return true;
  } catch {
    return false;
  }
}

/** A tab that doesn't hold the line signs its browser phone out, so the
 *  carrier can't hand it the other tab's ring (kept while it has a call of its own). */
function releasePhone() {
  if (!phone || manualSdkId || monitorSdkId) return;
  const p = phone;
  phone = null;
  p.close();
}

/** Open the line (idempotent). `simulate` = dev simulator, no real audio.
 *  `take` = "Use this tab": take the line over from the agent's other tab. */
export function openLine(simulate: boolean, take = false): Promise<void> {
  if (state === "ready" || opening) return opening || Promise.resolve();
  opening = (async () => {
    set("connecting");
    try {
      if (simulate) {
        simulated = true;
        await api("/voice/dialer/line", { method: "POST", body: lineBody(true, take) });
        set("ready");
        return;
      }
      simulated = false;
      if (!(await micAllowed())) {
        set("mic_blocked");
        return;
      }
      const p = await sdk();
      callId = await p.line(take);
      set("ready");
    } catch (e) {
      callId = null;
      const msg = e instanceof Error ? e.message : String(e);
      if (msg === LINE_ELSEWHERE) {
        releasePhone();
        set("elsewhere");
      } else {
        set("error", msg);
      }
    } finally {
      opening = null;
    }
  })();
  return opening;
}

/** Close the line (agent left / on break / dialer off). */
export async function closeLine(): Promise<void> {
  const id = callId;
  callId = null;
  try {
    if (phone && id) await phone.hangup(id);
  } catch {
    /* already gone */
  }
  try {
    await api("/voice/dialer/line", { method: "POST", body: lineBody(false) });
  } catch {
    /* best effort — the backend also notices the leg ending */
  }
  set("off");
  simulated = false;
}

export async function setMuted(muted: boolean): Promise<void> {
  if (!phone || !callId) return;
  await phone.mute(callId, muted);
}

export function isSimulated(): boolean {
  return simulated;
}

/* ===== Manual dialing (Dial drawer) =====

   Anyone can call any number. The server logs the call first (POST
   /voice/manual/calls — that also marks the caller busy, so no pool offer or
   dialer bridge reaches them, closes their headset line, and rings this
   browser, which answers by itself); Telnyx then records it and rings the
   number. The call's status is read back from the server
   (polled + socket "voice:manual"), so the drawer and the mini dock show the
   same thing wherever they are mounted. */

export type ManualCall = {
  id: string;
  phone_number: string;
  from_number: string | null;
  status: string; // DIALING | RINGING | ANSWERED | COMPLETED | NO_ANSWER | BUSY | FAILED | CANCELLED
  created_at: string | null;
  answered_at: string | null;
  ended_at: string | null;
  duration_seconds: number | null;
};
export type ManualState = { call: ManualCall | null; starting: boolean; error: string | null; simulated: boolean };

export const MANUAL_LIVE = ["DIALING", "RINGING", "ANSWERED"];
const SIM_ANSWER_MS = 2000;
const MANUAL_POLL_MS = 1500;

let manualSdkId: string | null = null;
let mState: ManualState = { call: null, starting: false, error: null, simulated: false };
let mListeners: ((s: ManualState) => void)[] = [];
let pollTimer: number | null = null;

function setManual(patch: Partial<ManualState>) {
  mState = { ...mState, ...patch };
  mListeners.forEach((l) => l(mState));
}

export function onManual(cb: (s: ManualState) => void): () => void {
  mListeners.push(cb);
  cb(mState);
  return () => {
    mListeners = mListeners.filter((l) => l !== cb);
  };
}

export function manualLive(): boolean {
  return mState.starting || (!!mState.call && MANUAL_LIVE.includes(mState.call.status));
}

async function pollManual() {
  const id = mState.call?.id;
  if (!id) return;
  try {
    const call = await api<ManualCall>(`/voice/manual/calls/${id}`);
    if (mState.call?.id !== id) return;
    setManual({ call });
    if (!MANUAL_LIVE.includes(call.status)) stopPoll(true);
  } catch {
    /* transient — next tick */
  }
}

function startPoll() {
  stopPoll(false);
  pollTimer = window.setInterval(pollManual, MANUAL_POLL_MS);
}

function stopPoll(ended: boolean) {
  if (pollTimer !== null) window.clearInterval(pollTimer);
  pollTimer = null;
  if (ended && manualSdkId && phone) {
    // The phone side is over (busy / no answer / they hung up): drop our leg too.
    const id = manualSdkId;
    manualSdkId = null;
    phone.hangup(id).catch(() => undefined);
  }
}

/** Socket nudge ("voice:manual"): re-read now instead of on the next tick. */
export function nudgeManual() {
  if (mState.call && MANUAL_LIVE.includes(mState.call.status)) pollManual();
}

function manualDropped() {
  // The browser's call ended on its own (network, carrier) — end it server-side.
  const id = mState.call?.id;
  if (!id || !mState.call || !MANUAL_LIVE.includes(mState.call.status)) return;
  api<ManualCall>(`/voice/manual/calls/${id}/end`, { method: "POST" })
    .then((call) => setManual({ call }))
    .catch(() => pollManual())
    .finally(() => stopPoll(false));
}

/** api() errors read "409 Conflict: {\"detail\": …}" — show just the detail. */
function errorText(e: unknown): string {
  const msg = e instanceof Error ? e.message : String(e);
  const m = msg.match(/\{.*\}$/s);
  if (m) {
    try {
      const d = JSON.parse(m[0])?.detail;
      if (typeof d === "string" && d) return d;
    } catch {
      /* not JSON */
    }
  }
  return msg;
}

export async function startManualCall(to: string, from: string | null): Promise<void> {
  if (manualLive()) return;
  setManual({ starting: true, error: null, call: null });
  let call: ManualCall | null = null;
  try {
    const simulate = (await api<{ simulate: boolean }>("/voice/manual/config")).simulate;
    if (!simulate && !(await micAllowed())) {
      setManual({ starting: false, error: "Microphone blocked — allow it in the browser to call" });
      return;
    }
    const create = async () => {
      call = await api<ManualCall>("/voice/manual/calls", {
        method: "POST",
        body: JSON.stringify({ to, from_number: from }),
      });
      setManual({ call, simulated: simulate });
      startPoll();
      return call;
    };
    if (simulate) {
      // Simulator: the person picks up after a moment.
      const id = (await create()).id;
      window.setTimeout(() => {
        if (mState.call?.id === id && MANUAL_LIVE.includes(mState.call.status)) {
          api<ManualCall>(`/voice/manual/calls/${id}/sim-answer`, { method: "POST" })
            .then((c) => mState.call?.id === id && setManual({ call: c }))
            .catch(() => undefined);
        }
      }, SIM_ANSWER_MS);
    } else {
      const p = await sdk();
      manualSdkId = await p.manual(create);
    }
    setManual({ starting: false });
  } catch (e) {
    setManual({ starting: false, error: errorText(e) });
    if (call) await endManualCall();
  }
}

export async function endManualCall(): Promise<void> {
  const id = mState.call?.id;
  const sdkId = manualSdkId;
  manualSdkId = null;
  if (phone && sdkId) await phone.hangup(sdkId).catch(() => undefined);
  if (!id) return;
  try {
    setManual({ call: await api<ManualCall>(`/voice/manual/calls/${id}/end`, { method: "POST" }) });
  } catch {
    await pollManual();
  }
  stopPoll(false);
}

/** Clear a finished call off the drawer (ready for the next number). */
export function resetManual() {
  if (manualLive()) return;
  setManual({ call: null, error: null });
}

export async function muteManual(muted: boolean): Promise<void> {
  if (!phone || !manualSdkId) return;
  await phone.mute(manualSdkId, muted);
}

/** Keypad during a live call (menus: "press 1 for…"). */
export async function sendManualDigits(digits: string): Promise<void> {
  if (!phone || !manualSdkId) return;
  await phone.dtmf(manualSdkId, digits).catch(() => undefined);
}

/* ===== Listen in / whisper (managers, Auto Dialer → Live calls) =====

   The server rings this browser into the call's room MUTED (POST
   /voice/dialer/monitor); it answers by itself, like a manual call. Whisper
   is switched server-side (only the agent hears you). As a second lock the
   browser also mutes its own microphone whenever the mode is "listen", so
   nothing is sent even if the carrier side went wrong. The session ends when
   the call does (the server hangs us up) or on Leave. */

export type MonitorMode = "listen" | "whisper";
export type Monitor = {
  id: string;
  user_id: string;
  attempt_id: string | null;      // null = an agent session between the agent's calls
  agent_user_id?: string | null;  // set = follows this agent (Agents page)
  where?: "call" | "line";        // agent sessions: hearing a call, or the agent's own line
  mode: MonitorMode;
  status: string; // RINGING | LIVE | ENDED
  agent_name: string | null;
  customer_phone: string | null;
  call_status: string | null;
  simulated: boolean;
};
/** target = the call last acted on (where an error is shown). */
export type MonitorState = { monitor: Monitor | null; starting: string | null; target: string | null; switching: boolean; error: string | null };

const MONITOR_POLL_MS = 2000;
let monitorSdkId: string | null = null;
let vState: MonitorState = { monitor: null, starting: null, target: null, switching: false, error: null };
let vListeners: ((s: MonitorState) => void)[] = [];
let vTimer: number | null = null;

function setMon(patch: Partial<MonitorState>) {
  vState = { ...vState, ...patch };
  vListeners.forEach((l) => l(vState));
}

/** Listening in (or connecting) right now — a page reload would cut it. */
export function monitorActive(): boolean {
  return !!vState.monitor || !!vState.starting;
}

export function onMonitor(cb: (s: MonitorState) => void): () => void {
  vListeners.push(cb);
  cb(vState);
  return () => {
    vListeners = vListeners.filter((l) => l !== cb);
  };
}

function monitorGone() {
  if (vTimer !== null) window.clearInterval(vTimer);
  vTimer = null;
  const id = monitorSdkId;
  monitorSdkId = null;
  if (phone && id) phone.hangup(id).catch(() => undefined);
  setMon({ monitor: null, switching: false });
}

async function pollMonitor() {
  try {
    const { monitor } = await api<{ monitor: Monitor | null }>("/voice/dialer/monitor");
    if (!monitor) monitorGone();
    else setMon({ monitor });
  } catch {
    /* transient — next tick */
  }
}

function startMonitorPoll() {
  if (vTimer !== null) window.clearInterval(vTimer);
  vTimer = window.setInterval(pollMonitor, MONITOR_POLL_MS);
}

function monitorDropped() {
  // Our leg ended on its own (network, tab) — close the session server-side.
  const id = vState.monitor?.id;
  if (id) api(`/voice/dialer/monitor/${id}/end`, { method: "POST" }).catch(() => undefined);
  monitorGone();
}

/** Socket nudge ("voice:monitor"). */
export function nudgeMonitor() {
  if (vState.monitor) pollMonitor();
}

export function startMonitor(attemptId: string): Promise<void> {
  return startSession(attemptId, "/voice/dialer/monitor", { attempt_id: attemptId });
}

/** Agents page: listen to one agent from now on — their own room between calls,
 *  each call's room during one (the server moves this same leg; monitor.py).
 *  The target key is `agent:<user id>`. */
export function startAgentMonitor(userId: string): Promise<void> {
  return startSession(`agent:${userId}`, `/agents-admin/agents/${userId}/listen`, null);
}

async function startSession(key: string, path: string, body: Record<string, string> | null): Promise<void> {
  if (vState.starting) return;
  if (vState.monitor) await endMonitor();
  setMon({ starting: key, target: key, error: null });
  try {
    const simulate = (await api<{ simulate: boolean }>("/voice/manual/config")).simulate;
    let monitor: Monitor | null = null;
    const ask = async () => {
      monitor = await api<Monitor>(path, {
        method: "POST",
        ...(body ? { body: JSON.stringify(body) } : {}),
      });
      setMon({ monitor });
      return monitor;
    };
    if (simulate) {
      await ask();
    } else {
      if (!(await micAllowed())) {
        setMon({ starting: null, error: "Microphone blocked — allow it in the browser to listen in" });
        return;
      }
      const p = await sdk();
      monitorSdkId = await p.monitor(ask);
      await p.mute(monitorSdkId, true); // listen = our mic sends nothing
    }
    startMonitorPoll();
    await pollMonitor();
    setMon({ starting: null });
  } catch (e) {
    setMon({ starting: null, error: errorText(e) });
    if (vState.monitor) await endMonitor();
  }
}

export async function setMonitorMode(mode: MonitorMode): Promise<void> {
  const m = vState.monitor;
  if (!m || vState.switching || m.mode === mode) return;
  setMon({ switching: true, error: null });
  try {
    if (mode === "listen" && phone && monitorSdkId) await phone.mute(monitorSdkId, true);
    const next = await api<Monitor>(`/voice/dialer/monitor/${m.id}/mode`, {
      method: "POST",
      body: JSON.stringify({ mode }),
    });
    // Unmute only after the server confirmed only the agent can hear us.
    if (next.mode === "whisper" && phone && monitorSdkId) await phone.mute(monitorSdkId, false);
    setMon({ monitor: next, switching: false });
  } catch (e) {
    if (phone && monitorSdkId) await phone.mute(monitorSdkId, true).catch(() => undefined);
    setMon({ switching: false, error: errorText(e) });
    await pollMonitor();
  }
}

export async function endMonitor(): Promise<void> {
  const id = vState.monitor?.id;
  monitorGone();
  if (id) await api(`/voice/dialer/monitor/${id}/end`, { method: "POST" }).catch(() => undefined);
}
