/* Agents (Stan, 2026-12-06): every user but me — what they are doing right now, where they
 * are in the portal, their numbers for a period, and a click for their day (calls with
 * recordings, breaks). super_admin + dev. Listen: hear an agent at any time through their
 * open phone line — between calls (their own room) and during them (the server follows
 * them, app/voice_dialer/monitor.py). Agents are not told (owner's decision). */
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import FilterLoading from "../components/FilterLoading";
import { api, authedFetch } from "../lib/api";
import { getAccessToken } from "../lib/auth";
import { getSocket } from "../lib/socket";
import { endMonitor, nudgeMonitor, startAgentMonitor } from "../lib/voice";
import { useMonitor } from "../components/ListenIn";
import RecordingPlayer, { useRecordingSrc } from "../components/RecordingPlayer";
import AudioPlayer from "../components/AudioPlayer";
import { Drawer } from "../components/Drawer";
import { CarrierMixDrawer } from "../components/CarrierMixDrawer";

type Period = "today" | "yesterday" | "week" | "month" | "custom";
type PeriodSel = { period: Period; from: string; to: string };
type Live = {
  state: "offline" | "waiting" | "break" | "on_call" | "dialing" | "finishing" | "working" | "listening";
  label: string; since: string | null; line_open: boolean; dialer: boolean; dialer_mode: string | null;
  reason?: string | null; client?: string | null; listening_to?: string;
  call?: { kind: string; kind_label: string; client: string | null; phone: string; attempt_id?: string };
};
type Presence = { page: string | null; title: string | null; visible: boolean; seen_at: string; on_portal: boolean };
type Stats = {
  /** talked = real conversations (30 s+, not voicemail); voicemails / short_calls = the rest that reached them. */
  calls: number; talked: number; voicemails?: number; short_calls?: number; talk_seconds: number; dialer_calls: number; manual_calls: number;
  deals: number; marked_sale: number; appointments: number; break_seconds: number; breaks: number;
  finishing_seconds: number; leads_worked: number;
};
type Work = { allowed: "both" | "sms" | "dialer"; label: string; until: string | null; set_by: string | null; set_at: string | null };
type Row = {
  user_id: string; name: string; email: string; role: string; role_label: string; legacy: boolean;
  live: Live | null; presence: Presence | null; stats: Stats;
  /** Log out pressed while they were on a call: runs once the call is over and its result saved. */
  logout_pending_at?: string | null;
  work?: Work;
  /** May transfer calls (to an agent or a number) — call controls, 2026-12-18. */
  can_transfer?: boolean;
};
type List = { agents: Row[]; listen_available: boolean; simulated: boolean };
type Call = {
  id: string; source: "dialer" | "manual"; kind: string; kind_label: string; at: string | null;
  client: string | null; phone: string; status: string; result: string | null; talk_seconds: number | null;
  recording: string | null; live: boolean;
};
type Brk = { reason: string; started_at: string; ended_at: string | null; seconds: number; capped?: boolean };
type Detail = { agent: Row; calls: Call[]; breaks: Brk[]; listen_available: boolean };

const btnCls = "rounded-lg bg-accent px-3 py-1.5 text-xs font-bold text-white hover:bg-accent-hover disabled:opacity-50";
const btnGhost = "rounded-lg border border-hairline bg-white px-3 py-1.5 text-xs font-semibold text-ink hover:bg-black/5 disabled:opacity-50";
const PERIODS: [Period, string][] = [
  ["today", "Today"], ["yesterday", "Yesterday"], ["week", "This week"], ["month", "This month"], ["custom", "Custom"],
];
const TONE: Record<Live["state"], string> = {
  on_call: "bg-success/12 text-success",
  dialing: "bg-pending/12 text-pending",
  finishing: "bg-pending/12 text-pending",
  working: "bg-accent/10 text-accent",
  waiting: "bg-accent/10 text-accent",
  listening: "bg-accent/10 text-accent",
  break: "bg-danger/10 text-danger",
  offline: "bg-black/5 text-ink-faint",
};
// SPA routes (#/x) and static pages, by name.
const SPA_PAGES: Record<string, string> = {
  queue: "Lead Manager", manager: "SMS Manager", dialer: "Auto Dialer", cold: "Power Dialer",
  healthsherpa: "HealthSherpa Auth", meetings: "Meetings", training: "Training", agents: "Agents",
  "sales-dashboard": "Sales Dashboard", expenses: "Expenses", contacts: "Contacts", monitoring: "SMS Monitoring",
};

/** Eastern calendar day, YYYY-MM-DD (the server counts days in Eastern time). */
function isoDay(d = new Date()): string {
  return d.toLocaleDateString("en-CA", { timeZone: "America/New_York" });
}
function dur(sec: number | null | undefined): string {
  if (sec == null) return "—";
  const s = Math.max(0, Math.round(sec));
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), r = s % 60;
  if (h) return `${h}h ${String(m).padStart(2, "0")}m`;
  if (m) return `${m}m ${String(r).padStart(2, "0")}s`;
  return `${r}s`;
}
function ago(iso: string | null | undefined, now: number): string {
  if (!iso) return "";
  const s = Math.max(0, Math.round((now - new Date(iso).getTime()) / 1000));
  if (s < 60) return `${s} s ago`;
  if (s < 3600) return `${Math.floor(s / 60)} min ago`;
  if (s < 86400) return `${Math.floor(s / 3600)} h ago`;
  return new Date(iso).toLocaleDateString([], { month: "short", day: "numeric" });
}
function since(iso: string | null | undefined, now: number): string {
  return iso ? dur((now - new Date(iso).getTime()) / 1000) : "";
}
function time(iso: string | null): string {
  if (!iso) return "";
  const d = new Date(iso);
  const today = d.toDateString() === new Date().toDateString();
  return (today ? "" : d.toLocaleDateString([], { month: "short", day: "numeric" }) + ", ") +
    d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
}
function pageName(p: Presence): string {
  const page = p.page || "";
  const hash = page.split("#/")[1];
  if (hash !== undefined) return SPA_PAGES[hash.split(/[/?]/)[0]] || "SMS workspace";
  const title = (p.title || "").split(/\s[—|–-]\s/)[0].trim();
  if (title) return title;
  const file = page.split("/").pop()?.replace(/\.html.*$/, "") || "";
  return file ? file.replace(/-/g, " ").replace(/^\w/, (c) => c.toUpperCase()) : "Portal";
}
function reason(e: unknown): string {
  const text = e instanceof Error ? e.message : "";
  try {
    const d = JSON.parse(text.slice(text.indexOf("{"))).detail;
    if (typeof d === "string") return d;
  } catch { /* not JSON */ }
  return "Something went wrong. Try again.";
}
const RESULT: Record<string, string> = {
  SALE: "Sale", APPOINTMENT_SET: "Appointment", NOT_INTERESTED: "Not interested", VOICEMAIL: "Voicemail",
  CALLBACK: "Call back", WRONG_NUMBER: "Wrong number", UNQUALIFIED: "Unqualified",
};
const resultLabel = (r: string | null) => (r ? RESULT[r] || r.replace(/_/g, " ").toLowerCase().replace(/^\w/, (c) => c.toUpperCase()) : "");

function PeriodBar({ value, onChange }: { value: PeriodSel; onChange: (p: PeriodSel) => void }) {
  return (
    <div className="flex flex-wrap items-center gap-1.5">
      {PERIODS.map(([k, label]) => (
        <button key={k} onClick={() => onChange({ ...value, period: k })}
          className={`rounded-lg px-2.5 py-1 text-xs font-semibold ${value.period === k ? "bg-accent text-white" : "border border-hairline bg-white text-ink hover:bg-black/5"}`}>
          {label}
        </button>
      ))}
      {value.period === "custom" && (
        <span className="flex items-center gap-1 text-xs text-ink-muted">
          <input type="date" value={value.from} max={value.to} onChange={(e) => onChange({ ...value, from: e.target.value })}
            className="rounded-lg border border-hairline bg-white px-2 py-1 text-xs text-ink" />
          to
          <input type="date" value={value.to} min={value.from} onChange={(e) => onChange({ ...value, to: e.target.value })}
            className="rounded-lg border border-hairline bg-white px-2 py-1 text-xs text-ink" />
        </span>
      )}
    </div>
  );
}

function StatusCell({ live, now }: { live: Live | null; now: number }) {
  if (!live) return <span className="text-xs text-ink-faint">—</span>;
  const c = live.call;
  return (
    <div className="min-w-0">
      <span className={`inline-block whitespace-nowrap rounded-full px-2 py-0.5 text-[0.7rem] font-bold ${TONE[live.state]}`}>
        {live.label}{live.since ? ` · ${since(live.since, now)}` : ""}
      </span>
      <div className="mt-1 max-w-[15rem] truncate text-xs text-ink-muted">
        {c ? <>{c.kind_label} · {c.client || c.phone}</>
          : live.state === "break" ? (live.reason || "No break reason")
          : live.state === "finishing" ? <>Choosing the result{live.client ? ` for ${live.client}` : ""}</>
          : live.state === "working" ? (live.client || "")
          : live.state === "listening" ? `to ${live.listening_to}`
          : live.state === "waiting" && live.dialer ? (live.line_open ? "Phone line open" : "Phone line not open")
          : ""}
      </div>
    </div>
  );
}

function PresenceCell({ p, now }: { p: Presence | null; now: number }) {
  if (!p) return <span className="text-xs text-ink-faint">Never seen</span>;
  if (!p.on_portal) {
    return (
      <div className="text-xs text-ink-faint">
        <div>Not on the portal</div>
        <div>{ago(p.seen_at, now)}</div>
      </div>
    );
  }
  return (
    <div className="text-xs">
      <div className="flex items-center gap-1.5 font-semibold text-ink">
        <span className={`h-1.5 w-1.5 rounded-full ${p.visible ? "bg-success" : "bg-ink-faint"}`} />
        {pageName(p)}
      </div>
      <div className="text-ink-muted">{ago(p.seen_at, now)}{p.visible ? "" : " · in background"}</div>
    </div>
  );
}

/** Listen / Leave for one agent. Listen needs the agent's phone line open. */
function ListenButton({ row, available }: { row: Row; available: boolean }) {
  const st = useMonitor();
  const key = `agent:${row.user_id}`;
  const mine = st.monitor && st.monitor.agent_user_id === row.user_id ? st.monitor : null;
  const live = row.live;
  const canHear = !!live && (live.line_open || (live.state === "on_call" && live.call?.kind !== "manual"));
  if (mine) {
    return <button className={`${btnGhost} text-danger`} onClick={() => endMonitor()}>Stop listening</button>;
  }
  const why = !available ? "Calling is not set up"
    : live?.call?.kind === "manual" ? "Calls dialed by hand can't be listened to"
    : !canHear ? "No phone line open — nothing to listen to" : "";
  return (
    <span className="inline-flex flex-col items-end">
      <button className={`${btnGhost} whitespace-nowrap`} disabled={!!why || !!st.starting} title={why || "Hear this agent now, between calls and during them. Nobody hears you."}
        onClick={() => startAgentMonitor(row.user_id)}>
        {st.starting === key ? "Connecting…" : "🎧 Listen"}
      </button>
      {st.error && st.target === key && <span className="mt-0.5 max-w-[12rem] text-right text-[0.7rem] text-danger">{st.error}</span>}
    </span>
  );
}

function ListenBar() {
  const st = useMonitor();
  const m = st.monitor;
  if (!m || !m.agent_user_id) return null;
  const who = m.agent_name || "the agent";
  return (
    <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-accent/30 bg-accent/8 px-3 py-2 text-sm">
      <span className="text-ink">
        🎧 {m.status !== "LIVE" ? <>Connecting you to <b>{who}</b>…</>
          : m.where === "call" ? <>Listening to <b>{who}</b> on a call{m.customer_phone ? ` with ${m.customer_phone}` : ""}</>
          : <>Listening to <b>{who}</b> between calls — you'll follow them into their next call</>}
        <span className="ml-1 text-xs text-ink-muted">Nobody hears you.</span>
        {m.simulated && <span className="ml-1 text-xs text-pending">(simulated, no audio)</span>}
      </span>
      <button className={`${btnGhost} text-danger`} onClick={() => endMonitor()}>Stop listening</button>
    </div>
  );
}

// ---- Hiring documents (Stan, 2026-12-07): files per person, uploaded + downloadable ----

type DocRow = { id: string; filename: string; content_type: string | null; size: number; uploaded_by: string | null; uploaded_at: string | null };
type OnbRow = { field: string; label: string; filename: string; uploaded_at: string | null };
type Docs = { documents: DocRow[]; onboarding: OnbRow[]; max_mb: number };

function fileSize(n: number): string {
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${Math.round(n / 1024)} KB`;
  return `${(n / 1024 / 1024).toFixed(1)} MB`;
}

/** Signed link for a file (the token rides in the URL, like recordings). */
function fileUrl(path: string, download: boolean): string {
  return `/api/v1${path}?token=${encodeURIComponent(getAccessToken() || "")}${download ? "&download=1" : ""}`;
}

function DocumentsDrawer({ who, onClose }: { who: { id: string; name: string } | null; onClose: () => void }) {
  const [d, setD] = useState<Docs | null>(null);
  const [err, setErr] = useState("");
  const [busy, setBusy] = useState(false);
  const [drag, setDrag] = useState(false);
  const [confirm, setConfirm] = useState<string | null>(null);
  const load = useCallback(() => {
    if (!who) return;
    api<Docs>(`/agents-admin/agents/${who.id}/documents`).then((r) => { setD(r); setErr(""); }).catch((e) => setErr(reason(e)));
  }, [who]);
  useEffect(() => { setD(null); setErr(""); setConfirm(null); load(); }, [load]);

  async function upload(files: FileList | File[] | null) {
    if (!who || !files || !files.length) return;
    setBusy(true);
    setErr("");
    try {
      const fd = new FormData();
      Array.from(files).forEach((f) => fd.append("files", f));
      const res = await authedFetch(`/agents-admin/agents/${who.id}/documents`, { method: "POST", body: fd });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(JSON.stringify(body));
      setD(body as Docs);
    } catch (e) {
      setErr(reason(e));
    } finally {
      setBusy(false);
    }
  }

  async function remove(id: string) {
    setBusy(true);
    try {
      await api(`/agents-admin/documents/${id}`, { method: "DELETE" });
      setConfirm(null);
      load();
    } catch (e) {
      setErr(reason(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <Drawer open={!!who} icon="📁" onClose={onClose} title={who ? `${who.name} — documents` : "Documents"}
      sub="Everything about hiring them: contracts, licenses, IDs… Download any time."
      footer={<button className={btnGhost} onClick={onClose}>Close</button>}>
      {err && <div role="alert" className="mb-3 rounded-lg border border-danger/30 bg-danger/10 px-3 py-2 text-xs font-semibold text-danger">{err}</div>}
      <label
        onDragOver={(e) => { e.preventDefault(); setDrag(true); }}
        onDragLeave={() => setDrag(false)}
        onDrop={(e) => { e.preventDefault(); setDrag(false); upload(e.dataTransfer.files); }}
        className={`mb-4 flex cursor-pointer flex-col items-center justify-center rounded-xl border-2 border-dashed px-4 py-5 text-center text-sm ${drag ? "border-accent bg-accent/5" : "border-hairline hover:border-accent/60"}`}>
        <input type="file" multiple className="hidden" disabled={busy}
          onChange={(e) => { upload(e.target.files); e.target.value = ""; }} />
        <span className="font-semibold text-ink">{busy ? "Uploading…" : "＋ Add documents"}</span>
        <span className="mt-0.5 text-xs text-ink-muted">Click or drop files here · any type · up to {d?.max_mb ?? 25} MB each</span>
      </label>

      <h3 className="mb-1.5 text-xs font-bold uppercase tracking-wide text-ink-faint">Uploaded</h3>
      {!d ? <p className="py-4 text-center text-sm text-ink-muted">Loading…</p>
        : !d.documents.length ? <p className="mb-4 text-xs text-ink-muted">No documents yet.</p> : (
        <ul className="mb-4 divide-y divide-hairline-soft">
          {d.documents.map((x) => (
            <li key={x.id} className="flex items-center justify-between gap-2 py-2 text-sm">
              <div className="min-w-0">
                <a href={fileUrl(`/agents-admin/documents/${x.id}/file`, false)} target="_blank" rel="noopener"
                  className="block truncate font-semibold text-ink hover:text-accent" title="Open">{x.filename}</a>
                <div className="text-xs text-ink-muted">
                  {fileSize(x.size)} · {x.uploaded_at ? new Date(x.uploaded_at).toLocaleDateString() : ""}{x.uploaded_by ? ` · by ${x.uploaded_by}` : ""}
                </div>
              </div>
              <div className="flex shrink-0 items-center gap-1.5">
                {confirm === x.id ? (
                  <>
                    <span className="text-xs text-ink-muted">Remove?</span>
                    <button className={`${btnGhost} text-danger`} disabled={busy} onClick={() => remove(x.id)}>Remove</button>
                    <button className={btnGhost} onClick={() => setConfirm(null)}>Keep</button>
                  </>
                ) : (
                  <>
                    <a className={btnGhost} href={fileUrl(`/agents-admin/documents/${x.id}/file`, true)}>⬇ Download</a>
                    <button className={btnGhost} onClick={() => setConfirm(x.id)} title="Remove from this list">✕</button>
                  </>
                )}
              </div>
            </li>
          ))}
        </ul>
      )}

      {!!d?.onboarding.length && (
        <>
          <h3 className="mb-1.5 text-xs font-bold uppercase tracking-wide text-ink-faint">From their onboarding application</h3>
          <ul className="divide-y divide-hairline-soft">
            {d.onboarding.map((o) => (
              <li key={o.field} className="flex items-center justify-between gap-2 py-2 text-sm">
                <div className="min-w-0">
                  <div className="font-semibold text-ink">{o.label}</div>
                  <div className="truncate text-xs text-ink-muted">{o.filename}</div>
                </div>
                <div className="flex shrink-0 gap-1.5">
                  <a className={btnGhost} target="_blank" rel="noopener" href={fileUrl(`/agents-admin/agents/${who?.id}/onboarding/${o.field}/file`, false)}>Open</a>
                  <a className={btnGhost} href={fileUrl(`/agents-admin/agents/${who?.id}/onboarding/${o.field}/file`, true)}>⬇ Download</a>
                </div>
              </li>
            ))}
          </ul>
        </>
      )}
    </Drawer>
  );
}

function ManualRecording({ id, status }: { id: string; status: string | null }) {
  const player = useRecordingSrc(() => `/api/v1/voice/manual/calls/${id}/recording?token=${encodeURIComponent(getAccessToken() || "")}`);
  if (status === "pending") return <span className="text-xs text-ink-faint">Saving…</span>;
  if (status === "failed") return <span className="text-xs text-danger">Not saved</span>;
  if (status !== "stored") return <span className="text-xs text-ink-faint">—</span>;
  return player.src
    ? <AudioPlayer src={player.src} onError={player.onError} downloadUrl={`${player.src}&download=1`} />
    : <button className={btnGhost} onClick={player.open}>▶ Recording</button>;
}

function Tile({ label, value, sub }: { label: string; value: string | number; sub?: string }) {
  return (
    <div className="rounded-xl bg-black/5 px-3 py-2">
      <div className="text-[0.65rem] font-bold uppercase tracking-wide text-ink-faint">{label}</div>
      <div className="text-lg font-extrabold text-ink">{value}</div>
      {sub && <div className="text-[0.7rem] text-ink-muted">{sub}</div>}
    </div>
  );
}

function AgentDrawer({ userId, qs, periodLabel, onClose, now }: {
  userId: string | null; qs: string; periodLabel: string; onClose: () => void; now: number;
}) {
  const [d, setD] = useState<Detail | null>(null);
  const [err, setErr] = useState("");
  const load = useCallback(() => {
    if (!userId) return;
    api<Detail>(`/agents-admin/agents/${userId}?${qs}`)
      .then((r) => { setD(r); setErr(""); })
      .catch((e) => setErr(reason(e)));
  }, [userId, qs]);
  useEffect(() => {
    setD(null);
    load();
    const iv = window.setInterval(load, 10000);
    return () => window.clearInterval(iv);
  }, [load]);
  const a = d?.agent;
  const s = a?.stats;
  return (
    <Drawer open={!!userId} icon="🎧" onClose={onClose}
      title={a ? a.name : "Agent"}
      sub={a ? <>{a.role_label}{a.legacy ? " (legacy)" : ""} · {periodLabel}</> : periodLabel}
      footer={<button className={btnGhost} onClick={onClose}>Close</button>}>
      {err && <div role="alert" className="rounded-lg border border-danger/30 bg-danger/10 px-3 py-2 text-xs font-semibold text-danger">{err}</div>}
      {!a || !s ? <p className="py-8 text-center text-sm text-ink-muted">{err ? "" : "Loading…"}</p> : (
        <>
          <div className="flex items-start justify-between gap-2">
            <div className="space-y-1">
              <StatusCell live={a.live} now={now} />
              <PresenceCell p={a.presence} now={now} />
            </div>
            <ListenButton row={a} available={d.listen_available} />
          </div>
          <div className="grid grid-cols-3 gap-2">
            <Tile label="Calls" value={s.calls} sub={`${s.dialer_calls} dialer · ${s.manual_calls} by hand`} />
            <Tile label="Conversations" value={s.talked} sub={`${dur(s.talk_seconds)} · ${s.voicemails ?? 0} voicemails · ${s.short_calls ?? 0} short`} />
            <Tile label="Sales" value={s.deals} sub={`${s.marked_sale} marked Sale`} />
            <Tile label="Appointments" value={s.appointments} />
            <Tile label="Breaks" value={dur(s.break_seconds)} sub={`${s.breaks} break${s.breaks === 1 ? "" : "s"}`} />
            <Tile label="Finishing leads" value={dur(s.finishing_seconds)} sub={`${s.leads_worked} leads taken`} />
          </div>

          <section>
            <h3 className="mb-1 text-sm font-bold text-ink">Calls</h3>
            {!d.calls.length ? <p className="text-xs text-ink-muted">No calls in this period.</p> : (
              <ul className="divide-y divide-hairline-soft">
                {d.calls.map((c) => (
                  <li key={c.source + c.id} className="py-2">
                    <div className="flex items-baseline justify-between gap-2">
                      <span className="truncate text-sm font-semibold text-ink">{c.client || c.phone}</span>
                      <span className="flex-shrink-0 text-xs text-ink-muted">{time(c.at)}</span>
                    </div>
                    <div className="flex flex-wrap items-center gap-x-2 text-xs text-ink-muted">
                      <span>{c.kind_label}</span>
                      {c.client && <span>{c.phone}</span>}
                      {c.live ? <span className="font-semibold text-success">Live now</span>
                        : c.talk_seconds != null ? <span>Talked {dur(c.talk_seconds)}</span>
                        : <span>{c.status.replace(/_/g, " ").toLowerCase()}</span>}
                      {c.result && <span className="font-semibold text-ink">{resultLabel(c.result)}</span>}
                    </div>
                    {!c.live && (c.recording || c.talk_seconds) ? (
                      <div className="mt-1">
                        {c.source === "dialer"
                          ? <RecordingPlayer attemptId={c.id} status={c.recording} />
                          : <ManualRecording id={c.id} status={c.recording} />}
                      </div>
                    ) : null}
                  </li>
                ))}
              </ul>
            )}
          </section>

          <section>
            <h3 className="mb-1 text-sm font-bold text-ink">Breaks</h3>
            {!d.breaks.length ? <p className="text-xs text-ink-muted">No breaks in this period.</p> : (
              <ul className="divide-y divide-hairline-soft">
                {d.breaks.map((b) => (
                  <li key={b.started_at} className="flex items-baseline justify-between gap-2 py-1.5 text-xs">
                    <span className="font-semibold text-ink">{b.reason}</span>
                    <span className="text-ink-muted">
                      {time(b.started_at)} – {b.ended_at ? time(b.ended_at) : "now"} · <b className="text-ink">{dur(b.ended_at || b.capped ? b.seconds : (now - new Date(b.started_at).getTime()) / 1000)}</b>
                      {b.capped && (
                        <span className="ml-1 text-pending" title="Longer than 2 hours — counted as 2 h">
                          ({b.ended_at ? "ended late" : "left open"}, counted 2h max)
                        </span>
                      )}
                    </span>
                  </li>
                ))}
              </ul>
            )}
          </section>
        </>
      )}
    </Drawer>
  );
}

// ---- Log out + Leads / Dialer (Stan, 2026-12-10; app/voice_dialer/signout.py) ----

const BUSY: Live["state"][] = ["on_call", "dialing", "finishing", "working"];
const NO_QUEUE_ROLES = ["super_admin", "tenant_admin", "admin", "dev"];   // never work leads or calls

/** Log out → out of the whole portal. On a call it waits for the call to end and its result. */
function LogoutDialog({ row, onClose, onDone }: { row: Row | null; onClose: () => void; onDone: (msg: string) => void }) {
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");
  useEffect(() => { setNote(""); setErr(""); }, [row?.user_id]);
  if (!row) return null;
  const waits = BUSY.includes(row.live?.state || "offline");
  async function go(force = false) {
    if (!row) return;
    setBusy(true);
    setErr("");
    try {
      const r = await api<{ message: string }>(`/agents-admin/agents/${row.user_id}/logout`, {
        method: "POST", body: JSON.stringify({ message: note.trim(), force }),
      });
      onDone(r.message);
    } catch (e) {
      setErr(reason(e));
    } finally {
      setBusy(false);
    }
  }
  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/30 p-4" onClick={onClose}>
      <div className="w-full max-w-md rounded-2xl bg-white p-5 shadow-xl" onClick={(e) => e.stopPropagation()}>
        <h3 className="text-base font-bold text-ink">Log out {row.name}?</h3>
        <p className="mt-1 text-sm text-ink-muted">
          {waits
            ? "They're busy right now. \"Log out after this call\" waits until the call is over and its result is saved. \"Force log out now\" hangs up their call and signs them out at once (any lead they hold goes back to the pool, no result saved)."
            : "They're signed out of the whole portal now and must sign in again."}
        </p>
        <textarea value={note} onChange={(e) => setNote(e.target.value.slice(0, 300))} rows={2}
          placeholder="Message to them (optional)"
          className="mt-3 w-full rounded-lg border border-hairline px-2.5 py-1.5 text-sm text-ink" />
        <div className="text-right text-[11px] text-ink-faint">{note.length}/300</div>
        {err && <div role="alert" className="mt-2 rounded-lg border border-danger/30 bg-danger/10 px-3 py-2 text-xs font-semibold text-danger">{err}</div>}
        <div className="mt-3 flex justify-end gap-2">
          <button className={btnGhost} onClick={onClose}>Cancel</button>
          {waits && (
            <button className="rounded-lg border border-danger bg-white px-3 py-1.5 text-xs font-bold text-danger hover:bg-danger/10 disabled:opacity-50"
              disabled={busy} onClick={() => go(true)} title="Hangs up their call and signs them out now">
              Force log out now
            </button>
          )}
          <button className="rounded-lg bg-danger px-3 py-1.5 text-xs font-bold text-white hover:opacity-90 disabled:opacity-50"
            disabled={busy} onClick={() => go(false)}>
            {busy ? "Logging out…" : waits ? "Log out after this call" : "Log out"}
          </button>
        </div>
      </div>
    </div>
  );
}

const WORK_CHOICES: [string, string][] = [
  ["both", "Leads + Dialer"],
  ["sms:today", "Leads only · today"],
  ["sms", "Leads only · until changed"],
  ["dialer:today", "Dialer only · today"],
  ["dialer", "Dialer only · until changed"],
];

/** Which systems this agent may use: an admin turns Leads or Dialer off (or keeps both). */
function WorkCell({ row, onChanged, onError }: { row: Row; onChanged: () => void; onError: (m: string) => void }) {
  const [busy, setBusy] = useState(false);
  if (NO_QUEUE_ROLES.includes((row.role || "").toLowerCase())) return <span className="text-xs text-ink-faint">—</span>;
  const w = row.work;
  const value = !w || w.allowed === "both" ? "both" : w.until ? `${w.allowed}:today` : w.allowed;
  async function pick(v: string) {
    const [allowed, today] = v.split(":");
    setBusy(true);
    try {
      await api(`/agents-admin/agents/${row.user_id}/work`, {
        method: "POST", body: JSON.stringify({ allowed, today_only: today === "today" }),
      });
      onChanged();
    } catch (e) {
      onError(reason(e));
    } finally {
      setBusy(false);
    }
  }
  return (
    <div>
      <select value={value} disabled={busy} onChange={(e) => pick(e.target.value)}
        title={w?.set_by ? `Set by ${w.set_by}${w.set_at ? ` · ${time(w.set_at)}` : ""}` : "Which systems they can use in Lead Manager"}
        className={`w-48 rounded-lg border px-2 py-1.5 text-xs font-semibold ${value === "both" ? "border-hairline bg-white text-ink" : "border-pending/40 bg-pending/10 text-pending"}`}>
        {WORK_CHOICES.map(([k, label]) => <option key={k} value={k}>{label}</option>)}
      </select>
    </div>
  );
}

/** Call transfer on/off for this agent (off by default). */
function TransferCell({ row, onChanged, onError }: { row: Row; onChanged: () => void; onError: (m: string) => void }) {
  const [busy, setBusy] = useState(false);
  if (NO_QUEUE_ROLES.includes((row.role || "").toLowerCase())) return null;
  const on = !!row.can_transfer;
  async function flip() {
    setBusy(true);
    try {
      await api(`/agents-admin/agents/${row.user_id}/transfer`, { method: "POST", body: JSON.stringify({ on: !on }) });
      onChanged();
    } catch (e) {
      onError(reason(e));
    } finally {
      setBusy(false);
    }
  }
  return (
    <label className="mt-1.5 flex cursor-pointer items-center gap-1.5 whitespace-nowrap text-xs font-semibold text-ink-muted"
      title="Shows a Transfer button on their calls: to another agent or to any phone number">
      <input type="checkbox" checked={on} disabled={busy} onChange={flip} className="h-3.5 w-3.5 accent-[var(--accent)]" />
      Can transfer calls
    </label>
  );
}

// Table cells: one line each, sized to their content; the table scrolls sideways.
const TH = "border-b border-hairline bg-[#f7f8fb] px-3 py-2.5 align-bottom";
const TD = "border-b border-hairline-soft px-3 py-3 align-middle group-hover:bg-[#f7f8fb]";
const NUM = `${TD} whitespace-nowrap text-right tabular-nums`;

const ORDER: Live["state"][] = ["on_call", "dialing", "finishing", "working", "listening", "waiting", "break", "offline"];

export default function Agents() {
  const [period, setPeriod] = useState<PeriodSel>({ period: "today", from: isoDay(), to: isoDay() });
  const [list, setList] = useState<List | null>(null);
  const [err, setErr] = useState("");
  const [q, setQ] = useState("");
  const [open, setOpen] = useState<string | null>(null);
  const [docsFor, setDocsFor] = useState<{ id: string; name: string } | null>(null);
  const [cmFor, setCmFor] = useState<{ id: string; name: string } | null>(null);
  const [logoutFor, setLogoutFor] = useState<Row | null>(null);
  const [note, setNote] = useState("");
  const [now, setNow] = useState(Date.now());
  const qs = period.period === "custom" ? `period=custom&from=${period.from}&to=${period.to}` : `period=${period.period}`;
  const periodLabel = period.period === "custom"
    ? (period.from === period.to ? period.from : `${period.from} – ${period.to}`)
    : PERIODS.find(([k]) => k === period.period)?.[1] || "Today";

  // Which period the numbers on screen are for: a new period shows the loader
  // until its own answer arrives (a late answer for an older period is ignored).
  const [loadedQs, setLoadedQs] = useState<string | null>(null);
  const wantQs = useRef(qs);
  wantQs.current = qs;
  const load = useCallback(() => {
    api<List>(`/agents-admin/agents?${qs}`)
      .then((r) => { if (wantQs.current !== qs) return; setList(r); setLoadedQs(qs); setErr(""); })
      .catch(() => { if (wantQs.current === qs) setErr("Couldn't load agents. Trying again soon."); });
  }, [qs]);
  useEffect(() => {
    load();
    const iv = window.setInterval(load, 5000);
    const s = getSocket();
    const nudge = () => load();
    const evts = ["voice:dialer_updated", "sms:queue_updated"];
    evts.forEach((e) => s.on(e, nudge));
    s.on("voice:monitor", nudgeMonitor);
    return () => {
      window.clearInterval(iv);
      evts.forEach((e) => s.off(e, nudge));
      s.off("voice:monitor", nudgeMonitor);
    };
  }, [load]);
  useEffect(() => {
    const t = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(t);
  }, []);
  // Listening has its controls on this page only — leaving the page leaves the agent.
  useEffect(() => () => { endMonitor(); }, []);

  async function cancelLogout(r: Row) {
    try {
      await api(`/agents-admin/agents/${r.user_id}/logout/cancel`, { method: "POST" });
      setNote(`${r.name} won't be logged out.`);
      load();
    } catch (e) {
      setErr(reason(e));
    }
  }

  const rows = useMemo(() => {
    const term = q.trim().toLowerCase();
    return (list?.agents || [])
      .filter((r) => !term || r.name.toLowerCase().includes(term) || r.email.toLowerCase().includes(term))
      .sort((a, b) => ORDER.indexOf(a.live?.state || "offline") - ORDER.indexOf(b.live?.state || "offline"));
  }, [list, q]);
  const counts = useMemo(() => {
    const c: Partial<Record<Live["state"], number>> = {};
    (list?.agents || []).forEach((r) => { const k = r.live?.state || "offline"; c[k] = (c[k] || 0) + 1; });
    return c;
  }, [list]);

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <h1 className="text-xl font-extrabold text-ink">Agents</h1>
          <p className="text-xs text-ink-muted">
            What everyone is doing right now, and their numbers for {periodLabel.toLowerCase()} (Eastern days). Click a person for their calls and breaks.
          </p>
        </div>
        <PeriodBar value={period} onChange={setPeriod} />
      </div>

      <ListenBar />
      {err && <div role="alert" className="rounded-lg border border-danger/30 bg-danger/10 px-3 py-2 text-xs font-semibold text-danger">{err}</div>}
      {note && (
        <div className="flex items-center justify-between rounded-lg border border-success/30 bg-success/10 px-3 py-2 text-xs font-semibold text-success">
          {note}<button className="text-ink-faint hover:text-ink" onClick={() => setNote("")}>✕</button>
        </div>
      )}

      <FilterLoading show={!!list && loadedQs !== qs}>
      <section className="glass rounded-2xl p-4">
        <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap gap-1.5 text-xs">
            {ORDER.filter((k) => counts[k]).map((k) => (
              <span key={k} className={`rounded-full px-2 py-0.5 font-semibold ${TONE[k]}`}>
                {counts[k]} {{ on_call: "on a call", dialing: "dialing", finishing: "finishing a lead", working: "on a pool lead",
                  listening: "listening in", waiting: "waiting", break: "on break", offline: "offline" }[k]}
              </span>
            ))}
          </div>
          <input value={q} onChange={(e) => setQ(e.target.value)} placeholder="Search name or email"
            className="w-56 rounded-lg border border-hairline bg-white px-2.5 py-1.5 text-xs text-ink" />
        </div>
        {!list ? <p className="py-8 text-center text-sm text-ink-muted">{err ? "" : "Loading…"}</p>
          : !rows.length ? <p className="py-8 text-center text-sm text-ink-muted">Nobody to show.</p> : (
          <>
          <div className="overflow-x-auto rounded-xl border border-hairline bg-white">
            <table className="w-max min-w-full border-separate border-spacing-0 text-left text-sm">
              <thead>
                <tr className="whitespace-nowrap text-[0.68rem] font-bold uppercase tracking-wide text-ink-faint">
                  <th className={`${TH} sticky left-0 z-20 min-w-[13rem] bg-[#f7f8fb]`}>Person</th>
                  <th className={`${TH} min-w-[13rem]`}>Right now</th>
                  <th className={TH} title="Turn Leads or Dialer off for them, just for today or until you change it">Can use</th>
                  <th className={`${TH} min-w-[10rem]`}>Portal page</th>
                  <th className={`${TH} text-right`}>Calls</th>
                  <th className={`${TH} text-right`} title="Real conversations: 30 seconds or longer, not a voicemail">Talked</th>
                  <th className={`${TH} text-right`} title="Voicemails that reached the agent (hung up by the detector or marked Voicemail)">Voicemails</th>
                  <th className={`${TH} text-right`} title="Under 30 seconds: hung up on the hello, wrong person…">Short</th>
                  <th className={`${TH} text-right`}>Talk time</th>
                  <th className={`${TH} text-right`}>Sales</th>
                  <th className={`${TH} text-right`}>Appts</th>
                  <th className={`${TH} text-right`}>Breaks</th>
                  <th className={`${TH} text-right`}>Leads</th>
                  <th className={`${TH} sticky right-0 z-20 bg-[#f7f8fb] text-right shadow-[-8px_0_12px_-10px_rgba(0,0,0,0.25)]`}>Actions</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((r) => (
                  <tr key={r.user_id} className="group cursor-pointer" onClick={() => setOpen(r.user_id)}>
                    <td className={`${TD} sticky left-0 z-10 bg-white group-hover:bg-[#f7f8fb]`}>
                      <div className="whitespace-nowrap font-semibold text-ink">{r.name}</div>
                      <div className="whitespace-nowrap text-xs text-ink-muted">{r.role_label}{r.legacy ? " (legacy)" : ""}</div>
                    </td>
                    <td className={TD}>
                      <StatusCell live={r.live} now={now} />
                      {r.logout_pending_at && (
                        <div className="mt-1 whitespace-nowrap text-[0.7rem] font-semibold text-danger">⏳ Logging out after this call</div>
                      )}
                    </td>
                    <td className={TD} onClick={(e) => e.stopPropagation()}>
                      <WorkCell row={r} onChanged={load} onError={setErr} />
                      <TransferCell row={r} onChanged={load} onError={setErr} />
                    </td>
                    <td className={`${TD} whitespace-nowrap`}><PresenceCell p={r.presence} now={now} /></td>
                    <td className={NUM}>{r.stats.calls}</td>
                    <td className={`${NUM} font-semibold`}>{r.stats.talked}</td>
                    <td className={`${NUM} text-ink-muted`}>{r.stats.voicemails ?? 0}</td>
                    <td className={`${NUM} text-ink-muted`}>{r.stats.short_calls ?? 0}</td>
                    <td className={NUM}>{dur(r.stats.talk_seconds)}</td>
                    <td className={NUM} title={`${r.stats.deals} logged · ${r.stats.marked_sale} calls marked Sale`}>
                      {r.stats.deals}{r.stats.marked_sale !== r.stats.deals ? <span className="text-xs text-ink-muted"> / {r.stats.marked_sale}</span> : null}
                    </td>
                    <td className={NUM}>{r.stats.appointments}</td>
                    <td className={NUM}>{r.stats.break_seconds ? dur(r.stats.break_seconds) : "—"}</td>
                    <td className={NUM}>{r.stats.leads_worked}</td>
                    <td className={`${TD} sticky right-0 z-10 bg-white shadow-[-8px_0_12px_-10px_rgba(0,0,0,0.25)] group-hover:bg-[#f7f8fb]`}
                      onClick={(e) => e.stopPropagation()}>
                      <div className="flex items-center justify-end gap-1.5 whitespace-nowrap">
                        <ListenButton row={r} available={list.listen_available} />
                        <button className={`${btnGhost} whitespace-nowrap`} title="Hiring documents: add and download"
                          onClick={() => setDocsFor({ id: r.user_id, name: r.name })}>📁 Docs</button>
                        <button className={`${btnGhost} whitespace-nowrap`} title="Carrier mix: which carriers they sell where — decides the AOR check at Log Sale"
                          onClick={() => setCmFor({ id: r.user_id, name: r.name })}>CM</button>
                        {r.logout_pending_at ? (
                          <>
                            <button className={`${btnGhost} whitespace-nowrap`} title="They'll be logged out when their call is over: keep them signed in"
                              onClick={() => cancelLogout(r)}>Cancel log out</button>
                            <button className="whitespace-nowrap rounded-lg border border-danger/30 bg-danger/5 px-3 py-1.5 text-xs font-semibold text-danger hover:bg-danger/10"
                              title="Don't wait: hang up their call and sign them out now"
                              onClick={() => setLogoutFor(r)}>Force log out</button>
                          </>
                        ) : (
                          <button className="whitespace-nowrap rounded-lg border border-danger/30 bg-danger/5 px-3 py-1.5 text-xs font-semibold text-danger hover:bg-danger/10"
                            title="Sign them out of the portal (on a call: once it's over)"
                            onClick={() => setLogoutFor(r)}>Log out</button>
                        )}
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <div>
            <p className="mt-2 text-[0.7rem] text-ink-faint">
              Calls = calls that reached the agent. Talked = real conversations (30 s or longer, not a voicemail); Voicemails and Short (under 30 s) are the rest. Talk time leaves voicemails out.
              Sales = sales logged (households) / calls marked Sale. Listening needs the agent's phone line open (Dialer mode in Lead Manager); you follow them from call to call.
            </p>
          </div>
          </>
        )}
      </section>
      </FilterLoading>

      <AgentDrawer userId={open} qs={qs} periodLabel={periodLabel} onClose={() => setOpen(null)} now={now} />
      <DocumentsDrawer who={docsFor} onClose={() => setDocsFor(null)} />
      <CarrierMixDrawer who={cmFor} onClose={() => setCmFor(null)} />
      <LogoutDialog row={logoutFor} onClose={() => setLogoutFor(null)}
        onDone={(m) => { setLogoutFor(null); setNote(m); load(); }} />
    </div>
  );
}
