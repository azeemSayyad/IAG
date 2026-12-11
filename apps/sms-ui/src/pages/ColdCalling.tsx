import { useCallback, useEffect, useRef, useState } from "react";
import { api, authedFetch } from "../lib/api";
import { formatPhone } from "../lib/phone";
import { getSocket } from "../lib/socket";
import AgentCampaigns from "../components/AgentCampaigns";
import RecordingPlayer from "../components/RecordingPlayer";

/* Power Dialer (super_admin; was "Cold Calling", renamed by Stan 2026-11-26) — upload lists we never texted; the portal calls
   them by the manager's "Dialer Logic" rules (backend app/cold_dialer).
   Agents take these calls in Lead Manager on the Dialer; the Agents panel (admins) sets
   who takes Power Dialer calls.
   Data: GET /cold/overview, polled every 3 s + nudged by cold:/voice: events. */

type Settings = {
  enabled: boolean; lines_per_agent: number; max_lines: number; auto_adjust: boolean; ring_seconds: number;
  dials_per_day: number; number_daily_cap: number; warmup: boolean;
  predial_after_min: number; long_call_min: number; problem_predial_min: number; long_call_alert_min: number;
};
type ListRow = {
  id: string; name: string; status: "RUNNING" | "PAUSED"; created_at: string | null;
  total_rows: number; imported: number;
  skipped: { duplicates: number; dnc: number; invalid: number; medicare: number; sold?: number; talked?: number };
  /** Rows that carried an earlier list's plan over (one history per phone number). */
  continued?: number;
  /** People still waiting for their first call — "Dial again" waits until 0. */
  never_dialed?: number;
  dnc_checked_on: string | null; dnc_ok: boolean; dnc_expires_on: string | null;
  leads: Record<"READY" | "DIALING" | "CALLBACK" | "REACHED" | "RECYCLED" | "DNC" | "REMOVED" | "SOLD", number>;
  answered_30d: number; abandoned_30d: number; abandon_pct_30d: number;
  /** Still to dial, split: due now vs waiting for a later time (today's try done / a later hour); next_due_at = first of those. */
  due_now?: number; later?: number; next_due_at?: string | null;
  /** Who takes this list's calls (null = every Power Dialer agent), and how many are on the Dialer now. */
  agents: { user_id: string; name: string }[] | null; agents_online: number; medicare_ok: boolean;
};
type AgentOpt = { user_id: string; name: string; mode: "yes" | "cold" | "both"; on_dialer: boolean };
type Overview = {
  settings: Settings;
  available: boolean;
  simulate: boolean;
  rules: { hour_start: number; hour_end: number; dials_per_set: number; queue_limit: number; max_lines: number;
    hold_limit_seconds: number; abandon_limit_pct: number; dnc_scrub_days: number; strict_24h_states: string[];
    warmup_start: number; warmup_days: number };
  live: {
    agents_taking_calls: number; waiting: number; inbound_waiting: number; ringing: number; ratio: number;
    lines_target: number; worst_abandon_pct: number; numbers_full: boolean; why_idle?: string | null;
    agents: LiveAgent[];
    capacity: { free: number; predial: number; on_call: number; wrapup: number };
    long_calls: { user_id: string; name: string; minutes: number }[];
    calls: { id: string; phone_number: string; status: string; seconds: number }[];
    queue: { id: string; phone_number: string; kind: "texting" | "callback" | "dialer"; seconds: number }[];
  };
  today: { dials: number; answered: number; connected: number; voicemail: number; no_answer: number;
    abandoned: number; cut_by_queue: number; failed: number };
  lists: ListRow[];
  /** Removed in the last 30 days, for Undo remove. */
  removed_lists?: { id: string; name: string; imported: number; removed_at: string | null; created_at: string | null }[];
  numbers: NumberRow[];
  numbers_by_carrier?: { active: string; carriers: Record<string, { label: string; rows: NumberRow[] }> };
};
type LiveAgent = {
  user_id: string; name: string; mode: "cold" | "both"; line: boolean; since: string | null;
  state: "on_call" | "waiting" | "busy" | "no_line" | "pool_only" | "break";
  call: { customer_name: string | null; phone_number: string; connected_at: string | null } | null;
};
// What each online Power Dialer agent is doing right now.
const AGENT_STATE: Record<LiveAgent["state"], { label: string; dot: string; text: string }> = {
  on_call: { label: "On a call", dot: "bg-success animate-pulse", text: "text-success" },
  waiting: { label: "Ready · waiting for a call", dot: "bg-accent", text: "text-accent" },
  busy: { label: "Finishing a lead", dot: "bg-pending", text: "text-pending" },
  no_line: { label: "Headset line not open", dot: "bg-danger", text: "text-danger" },
  pool_only: { label: "On Leads · not taking calls", dot: "bg-black/25", text: "text-ink-muted" },
  break: { label: "On break", dot: "bg-pending", text: "text-pending" },
};
type NumberRow = {
  number: string; state: string | null; calls_today: number; cap_today: number; warming_up: boolean;
  days_active: number; rested_until: string | null; usable: boolean;
  answer_rate_2d: number | null; answer_rate_before: number | null; calls_2d: number; possibly_flagged: boolean;
};
type Lead = {
  id: string; list_name: string | null; name: string | null; phone_number: string; state: string | null;
  status: string; set_dials: number; days_tried: number; hours_tried: number[]; total_dials: number;
  last_result: string | null; last_dial_at: string | null; next_dial_at: string | null;
  callback_choice: string | null; callback_consent_at: string | null;
  calls: { attempt_id: string; at: string | null; recording: "stored" | "pending" | "failed" | null;
    agent_name: string | null; duration_seconds: number | null; direction: string }[];
};
// Rule 13: who gets the next free agent, in this order.
const QUEUE_KIND: Record<string, string> = { texting: "1 · Texting caller", callback: "2 · Called us back", dialer: "3 · Dialer answer" };
const CHOICE: Record<string, string> = {
  HOUR: "Within the hour", TODAY: "Later today", TOMORROW_AM: "Tomorrow morning", TOMORROW_PM: "Tomorrow afternoon",
};

const LEAD_TABS: [string, string][] = [
  ["READY", "Waiting to dial"], ["CALLBACK", "Call back first"], ["REACHED", "Talked to agent"],
  ["RECYCLED", "Recycle queue"], ["DNC", "Opted out"],
];
const RESULT: Record<string, string> = {
  MACHINE: "Voicemail", NO_ANSWER: "No answer", BUSY: "Rejected / busy", FAILED: "Failed", REACHED: "Talked to agent",
  CALLBACK: "Call-back dial", OPTED_OUT: "Pressed 9",
};
const CALL_STATUS: Record<string, string> = { DIALING: "Dialing", RINGING: "Ringing", ANSWERED: "Answered" };

const hourLabel = (h: number) => (h === 12 ? "12 pm" : h < 12 ? `${h} am` : `${h - 12} pm`);
const mmss = (s: number) => `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
const when = (iso: string | null) => {
  if (!iso) return "—";
  const d = new Date(iso);
  const sameDay = d.toDateString() === new Date().toDateString();
  return (sameDay ? "" : d.toLocaleDateString([], { month: "short", day: "numeric" }) + " ")
    + d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
};
/** "2:00 PM" today, "tomorrow 9:00 AM", else "Dec 7 9:00 AM". */
const nextWhen = (iso: string | null | undefined) => {
  if (!iso) return "";
  const d = new Date(iso);
  const t = d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  const tomorrow = new Date();
  tomorrow.setDate(tomorrow.getDate() + 1);
  if (d.toDateString() === new Date().toDateString()) return t;
  if (d.toDateString() === tomorrow.toDateString()) return `tomorrow ${t}`;
  return `${d.toLocaleDateString([], { month: "short", day: "numeric" })} ${t}`;
};
const errText = (e: unknown, fallback: string) => {
  const m = e instanceof Error ? e.message : "";
  return /"detail":"([^"]+)"/.exec(m)?.[1] || fallback;
};


const btn = "rounded-lg border border-hairline bg-white/70 px-2.5 py-1 text-xs font-semibold text-ink-soft hover:bg-white disabled:opacity-40";
const field = "w-20 rounded-lg border border-hairline bg-white px-2 py-1 text-right text-sm tabular-nums text-ink outline-none focus:border-accent";

// ---- building blocks -------------------------------------------------------------------------

function Icon({ d, className = "h-4 w-4" }: { d: string; className?: string }) {
  return (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={2} strokeLinecap="round" strokeLinejoin="round" className={className} aria-hidden>
      <path d={d} />
    </svg>
  );
}
const I = {
  users: "M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2M9 11a4 4 0 1 0 0-8 4 4 0 0 0 0 8M23 21v-2a4 4 0 0 0-3-3.87M16 3.13a4 4 0 0 1 0 7.75",
  phone: "M22 16.92v3a2 2 0 0 1-2.18 2 19.8 19.8 0 0 1-8.63-3.07 19.5 19.5 0 0 1-6-6A19.8 19.8 0 0 1 2.12 4.18 2 2 0 0 1 4.1 2h3a2 2 0 0 1 2 1.72c.13.96.36 1.9.7 2.81a2 2 0 0 1-.45 2.11L8.1 9.9a16 16 0 0 0 6 6l1.27-1.27a2 2 0 0 1 2.11-.45c.91.34 1.85.57 2.81.7A2 2 0 0 1 22 16.92Z",
  clock: "M12 22a10 10 0 1 0 0-20 10 10 0 0 0 0 20ZM12 6v6l4 2",
  gauge: "M12 14l4-4M3.34 19a10 10 0 1 1 17.32 0",
  upload: "M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4M17 8l-5-5-5 5M12 3v12",
  list: "M8 6h13M8 12h13M8 18h13M3 6h.01M3 12h.01M3 18h.01",
  sliders: "M4 21v-7M4 10V3M12 21v-9M12 8V3M20 21v-5M20 12V3M1 14h6M9 8h6M17 16h6",
  info: "M12 22a10 10 0 1 0 0-20 10 10 0 0 0 0 20ZM12 16v-4M12 8h.01",
  live: "M2 12h4l3-9 6 18 3-9h4",
  shield: "M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10Z",
};

function Panel({ title, icon, tone = "dsec-accent", right, children, className = "" }: {
  title: string; icon: string; tone?: string; right?: React.ReactNode; children: React.ReactNode; className?: string;
}) {
  return (
    <section className={`dsec ${tone} relative rounded-2xl px-4 pb-4 pt-3.5 ${className}`}>
      <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <span className="dsec-badge grid h-7 w-7 place-items-center rounded-lg text-white"><Icon d={icon} className="h-3.5 w-3.5" /></span>
          <h2 className="text-sm font-bold text-ink">{title}</h2>
        </div>
        {right && <div className="flex flex-wrap items-center gap-1.5">{right}</div>}
      </div>
      {children}
    </section>
  );
}

/** A live number tile: icon, big value, label, an optional bar underneath. */
function Kpi({ label, value, of, sub, icon, tone, bar }: {
  label: string; value: number | string; of?: number | string; sub: string; icon: string;
  tone: "accent" | "success" | "pending" | "danger"; bar?: number;
}) {
  const color = { accent: "text-accent", success: "text-success", pending: "text-pending", danger: "text-danger" }[tone];
  const bg = { accent: "bg-accent", success: "bg-success", pending: "bg-pending", danger: "bg-danger" }[tone];
  const soft = { accent: "bg-accent/12", success: "bg-success/12", pending: "bg-pending/12", danger: "bg-danger/12" }[tone];
  return (
    <div className="glass rounded-2xl px-4 py-3">
      <div className="flex items-center justify-between">
        <span className="text-xs font-semibold text-ink-muted">{label}</span>
        <span className={`grid h-7 w-7 place-items-center rounded-lg ${soft} ${color}`}><Icon d={icon} className="h-3.5 w-3.5" /></span>
      </div>
      <div className="mt-1 flex items-baseline gap-1">
        <span className={`text-2xl font-bold tabular-nums ${tone === "danger" ? color : "text-ink"}`}>{value}</span>
        {of !== undefined && <span className="text-sm font-semibold text-ink-faint">/ {of}</span>}
      </div>
      {bar !== undefined && (
        <div className="mt-1.5 h-1 overflow-hidden rounded-full bg-black/5">
          <div className={`h-full rounded-full ${bg} transition-all`} style={{ width: `${Math.min(100, Math.max(0, bar))}%` }} />
        </div>
      )}
      <div className="mt-1 truncate text-[11px] text-ink-faint" title={sub}>{sub}</div>
    </div>
  );
}

function Pill({ tone, children }: { tone: "danger" | "pending" | "info"; children: React.ReactNode }) {
  const cls = { danger: "bg-danger/10 text-danger", pending: "bg-pending/12 text-pending", info: "bg-accent/10 text-accent" }[tone];
  return <span className={`whitespace-nowrap rounded-full px-2.5 py-0.5 text-[11px] font-semibold ${cls}`}>{children}</span>;
}

function Empty({ children }: { children: React.ReactNode }) {
  return <p className="rounded-xl border border-dashed border-hairline px-3 py-4 text-center text-xs text-ink-faint">{children}</p>;
}

// ---- lists --------------------------------------------------------------------------------

function ListsPanel({ lists, removed = [], reload, limitPct }: {
  lists: ListRow[]; removed?: NonNullable<Overview["removed_lists"]>; reload: () => void; limitPct: number;
}) {
  const [busy, setBusy] = useState(false);
  const [confirm, setConfirm] = useState<string | null>(null);
  const [confirmAgain, setConfirmAgain] = useState<string | null>(null);
  const [showRemoved, setShowRemoved] = useState(false);
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null);
  const [drag, setDrag] = useState(false);
  // A chosen file waits here until its agents are picked (Stan, 2026-11-30).
  const [pending, setPending] = useState<File | null>(null);
  const [pickAgents, setPickAgents] = useState<string[] | null>(null);
  const [medicareOk, setMedicareOk] = useState(false);
  const [agents, setAgents] = useState<AgentOpt[]>([]);
  useEffect(() => {
    api<AgentOpt[]>("/voice/dialer/assignments").then(setAgents).catch(() => undefined);
  }, [lists.length]);

  function choose(file: File) {
    setMsg(null);
    setPending(file);
    setPickAgents(null);
    setMedicareOk(false);
  }

  async function setListAgents(id: string, ids: string[] | null) {
    setBusy(true);
    try {
      await api(`/cold/lists/${id}/agents`, { method: "POST", body: JSON.stringify({ agent_ids: ids || [] }) });
      reload();
      return true;
    } catch (e) {
      setMsg({ ok: false, text: errText(e, "Couldn't change the list's agents.") });
      return false;
    } finally {
      setBusy(false);
    }
  }

  async function upload(file: File) {
    setBusy(true);
    setMsg(null);
    try {
      const fd = new FormData();
      fd.append("file", file);
      fd.append("name", file.name);
      fd.append("agent_ids", (pickAgents || []).join(","));
      if (medicareOk) fd.append("medicare_ok", "1");
      const res = await authedFetch("/cold/lists/upload", { method: "POST", body: fd });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(body?.detail || "Upload failed");
      const r = body as ListRow;
      setPending(null);
      const sk = r.skipped.duplicates + r.skipped.dnc + r.skipped.invalid + r.skipped.medicare + (r.skipped.sold || 0) + (r.skipped.talked || 0);
      const cont = r.continued || 0;
      setMsg({ ok: true, text: `${r.name}: ${r.imported.toLocaleString()} added (${(r.imported - cont).toLocaleString()} new · ${cont.toLocaleString()} continued from earlier lists)${sk ? ` · ${sk} skipped (${r.skipped.duplicates} duplicate, ${r.skipped.dnc} Do-Not-Call, ${r.skipped.sold || 0} already sold, ${r.skipped.talked || 0} talked to an agent in the last 30 days, ${r.skipped.medicare} Medicare, ${r.skipped.invalid} no phone)` : ""}${r.dnc_ok ? "" : " · press Mark DNC checked on it to start dialing"}` });
      reload();
    } catch (e) {
      setMsg({ ok: false, text: e instanceof Error ? e.message : "Upload failed" });
    } finally {
      setBusy(false);
    }
  }

  async function markDnc(id: string, date: string) {
    setBusy(true);
    try {
      await api(`/cold/lists/${id}/dnc-check`, { method: "POST", body: JSON.stringify({ date }) });
      reload();
    } catch (e) {
      setMsg({ ok: false, text: errText(e, "Couldn't save the DNC check.") });
    } finally {
      setBusy(false);
    }
  }

  async function act(id: string, action: "pause" | "resume" | "remove" | "restore" | "dial-again") {
    setBusy(true);
    try {
      if (action === "remove") await api(`/cold/lists/${id}`, { method: "DELETE" });
      else {
        const r = await api<ListRow & { restored?: number; kept_removed?: number; restarted?: number }>(`/cold/lists/${id}/${action}`, { method: "POST" });
        if (action === "restore") {
          setMsg({ ok: true, text: `${r.name} is back (paused): ${(r.restored || 0).toLocaleString()} people where they left off`
            + `${r.kept_removed ? ` · ${r.kept_removed} stay out (uploaded again since)` : ""}. Press Resume to dial.` });
        }
        if (action === "dial-again") {
          setMsg({ ok: true, text: `${r.name}: dialing the whole list over — ${(r.restarted || 0).toLocaleString()} people. Still 2 tries a day each, never back to back.` });
        }
      }
      setConfirm(null);
      setConfirmAgain(null);
      reload();
    } catch (e) {
      setMsg({ ok: false, text: errText(e, "That didn't work.") });
    } finally {
      setBusy(false);
    }
  }

  const picker = (
    <input type="file" accept=".csv" className="hidden" disabled={busy}
      onChange={(e) => { const f = e.target.files?.[0]; e.target.value = ""; if (f) choose(f); }} />
  );

  return (
    <Panel title="Lists" icon={I.list} right={lists.length > 0 && (
      <label className={`btn-glow inline-flex cursor-pointer items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-bold text-white ${busy ? "pointer-events-none opacity-50" : ""}`}>
        <Icon d={I.upload} className="h-3.5 w-3.5" /> {busy ? "Uploading…" : "Upload CSV"}{picker}
      </label>
    )}>
      {msg && <p className={`mb-2 rounded-lg px-3 py-1.5 text-xs ${msg.ok ? "bg-success/10 text-success" : "bg-danger/10 text-danger"}`}>{msg.text}</p>}
      {pending && (
        <div className="mb-3 rounded-xl border border-accent/25 bg-accent/5 px-3 py-2.5">
          <div className="mb-2 flex items-center gap-2">
            <Icon d={I.upload} className="h-3.5 w-3.5 text-accent" />
            <span className="truncate text-sm font-semibold text-ink" title={pending.name}>{pending.name}</span>
            <span className="text-[11px] text-ink-faint">— who takes these calls?</span>
          </div>
          <AgentPicker agents={agents} value={pickAgents} onChange={setPickAgents} />
          <label className="mt-2 flex items-start gap-2 text-[11px] text-ink-muted">
            <input type="checkbox" checked={medicareOk} onChange={(e) => setMedicareOk(e.target.checked)} className="mt-0.5" />
            <span><b className="text-ink">Keep Medicare rows</b> — only if these people gave permission to be contacted.
              Without it, Medicare rows are skipped (CMS bans cold calling Medicare).</span>
          </label>
          <div className="mt-2.5 flex justify-end gap-1.5">
            <button onClick={() => setPending(null)} disabled={busy} className={btn}>Cancel</button>
            <button onClick={() => upload(pending)} disabled={busy || (pickAgents !== null && pickAgents.length === 0)}
              className="btn-glow rounded-lg px-3 py-1.5 text-xs font-bold text-white disabled:opacity-40">
              {busy ? "Uploading…" : "Upload"}
            </button>
          </div>
        </div>
      )}
      {lists.length === 0 ? (
        <label
          onDragOver={(e) => { e.preventDefault(); setDrag(true); }} onDragLeave={() => setDrag(false)}
          onDrop={(e) => { e.preventDefault(); setDrag(false); const f = e.dataTransfer.files?.[0]; if (f) choose(f); }}
          className={`ddrop flex cursor-pointer items-center gap-3 rounded-xl px-4 py-4 ${drag ? "border-accent" : ""}`}>
          <span className="ddrop-icon grid h-9 w-9 place-items-center rounded-xl text-white"><Icon d={I.upload} /></span>
          <span>
            <span className="block text-sm font-semibold text-ink">{busy ? "Uploading…" : "Drop a CSV here or click to upload"}</span>
            <span className="block text-xs text-ink-muted">Phone column required · name and State recommended · nobody is texted · you choose its agents next · up to 20,000 rows</span>
          </span>
          {picker}
        </label>
      ) : (
        <ul className="space-y-3">
          {lists.map((l) => {
            const toDial = l.leads.READY + l.leads.DIALING + l.leads.CALLBACK;
            const total = Math.max(1, l.imported);
            const pct = (n: number) => `${(n / total) * 100}%`;
            const over = l.abandon_pct_30d >= limitPct;
            const running = l.status === "RUNNING";
            const done = l.leads.REACHED + l.leads.RECYCLED + l.leads.DNC;
            // Nobody due right now (each person: one try a day, a new hour each day) — not "Dialing".
            const later = l.later || 0;
            const dueNow = l.due_now ?? (toDial - l.leads.DIALING);
            const resting = toDial > 0 && later > 0 && dueNow <= 0 && l.leads.DIALING === 0;
            const nextToday = !!l.next_due_at && new Date(l.next_due_at).toDateString() === new Date().toDateString();
            // ONE status that says what the list is really doing.
            const state = !running ? { t: "Paused", c: "bg-black/5 text-ink-muted", dot: "bg-black/25" }
              : !l.dnc_ok ? { t: "Needs DNC check", c: "bg-pending/12 text-pending", dot: "bg-pending" }
              : toDial === 0 ? { t: "Finished", c: "bg-black/5 text-ink-muted", dot: "bg-black/25" }
              : resting ? { t: nextToday ? `Next dial ${nextWhen(l.next_due_at)}` : `Done for today · next dial ${nextWhen(l.next_due_at)}`,
                            c: "bg-black/5 text-ink-muted", dot: "bg-black/25" }
              : l.agents_online === 0 ? { t: "Waiting for agents", c: "bg-pending/12 text-pending", dot: "bg-pending" }
              : { t: "Dialing", c: "bg-success/12 text-success", dot: "animate-pulse bg-success" };
            return (
              <li key={l.id} className="rounded-xl border border-hairline-soft bg-white/60 px-3.5 py-3">
                <div className="flex flex-wrap items-center gap-x-2.5 gap-y-1">
                  <span className={`h-2 w-2 flex-shrink-0 rounded-full ${state.dot}`} />
                  <span className="min-w-0 truncate text-sm font-semibold text-ink" title={l.name}>{l.name}</span>
                  <span className={`rounded-full px-2 py-0.5 text-[10px] font-bold ${state.c}`}>{state.t}</span>
                  <div className="ml-auto flex items-center gap-1.5">
                    {confirm === l.id ? (
                      <>
                        <span className="text-[11px] text-ink-muted">Stop dialing this list? (Undo remove works for 30 days)</span>
                        <button onClick={() => act(l.id, "remove")} disabled={busy} className="rounded-lg bg-danger px-2.5 py-1 text-xs font-semibold text-white">Remove</button>
                        <button onClick={() => setConfirm(null)} className={btn}>Keep</button>
                      </>
                    ) : confirmAgain === l.id ? (
                      <>
                        <span className="text-[11px] text-ink-muted">Start the whole list over? (still 2 tries a day each)</span>
                        <button onClick={() => act(l.id, "dial-again")} disabled={busy} className="rounded-lg bg-accent px-2.5 py-1 text-xs font-semibold text-white">Dial again</button>
                        <button onClick={() => setConfirmAgain(null)} className={btn}>Cancel</button>
                      </>
                    ) : (
                      <>
                        {l.imported > 0 && (
                          <button onClick={() => setConfirmAgain(l.id)} disabled={busy || (l.never_dialed ?? 1) > 0}
                            title={(l.never_dialed ?? 0) > 0
                              ? `Available once everyone has been called at least once — ${(l.never_dialed ?? 0).toLocaleString()} not called yet`
                              : "Start the whole list over from the first hour"}
                            className={`${btn} disabled:opacity-40`}>Dial again</button>
                        )}
                        <button onClick={() => act(l.id, running ? "pause" : "resume")} disabled={busy} className={btn}>{running ? "Pause" : "Resume"}</button>
                        <button onClick={() => setConfirm(l.id)} disabled={busy} className={`${btn} hover:text-danger`}>Remove</button>
                      </>
                    )}
                  </div>
                </div>
                <div className="mt-2 flex flex-wrap items-baseline gap-x-4 gap-y-0.5 text-xs text-ink-muted">
                  <span><b className="tabular-nums text-ink">{toDial.toLocaleString()}</b> of {l.imported.toLocaleString()} to dial
                    {later > 0 && (
                      <span className="text-ink-faint" title="Each person gets one try a day (3 dials), at a new hour of their day each time">
                        {" "}({Math.max(0, dueNow).toLocaleString()} due now · {later.toLocaleString()} waiting until {nextWhen(l.next_due_at)}{later > 1 ? " or later" : ""})
                      </span>
                    )}
                  </span>
                  <span><b className="tabular-nums text-success">{l.leads.REACHED.toLocaleString()}</b> reached</span>
                  {l.leads.RECYCLED > 0 && <span><b className="tabular-nums text-pending">{l.leads.RECYCLED.toLocaleString()}</b> recycled</span>}
                  {l.leads.DNC > 0 && <span><b className="tabular-nums text-ink">{l.leads.DNC.toLocaleString()}</b> opted out</span>}
                  {(l.leads.SOLD || 0) > 0 && <span title="A sale was logged for this number after upload: never dialed again"><b className="tabular-nums text-ink">{l.leads.SOLD.toLocaleString()}</b> already sold</span>}
                  <span className="ml-auto text-[11px]" title={`${l.abandoned_30d} abandoned of ${l.answered_30d} answered, last 30 days (limit ${limitPct}%)`}>
                    Abandoned <b className={`tabular-nums ${over ? "text-danger" : "text-ink"}`}>{l.abandon_pct_30d}%</b>
                    <span className="text-ink-faint"> / {limitPct}%</span>
                  </span>
                </div>
                {done > 0 && (
                  <div className="mt-1.5 flex h-1 overflow-hidden rounded-full bg-black/5">
                    <div className="bg-success" style={{ width: pct(l.leads.REACHED) }} />
                    <div className="bg-pending" style={{ width: pct(l.leads.RECYCLED) }} />
                    <div className="bg-danger/60" style={{ width: pct(l.leads.DNC) }} />
                  </div>
                )}
                <div className="mt-2.5 border-t border-hairline-soft pt-2">
                  <ListAgentsRow l={l} agents={agents} busy={busy} onSave={(ids) => setListAgents(l.id, ids)} />
                  <DncRow l={l} busy={busy} onMark={(d) => markDnc(l.id, d)} />
                  <div className="mt-1 text-[11px] text-ink-faint">
                    Uploaded {when(l.created_at)}
                    {l.skipped.medicare > 0 && <span title="Medicare leads can't be cold called without permission (CMS)"> · {l.skipped.medicare} Medicare skipped</span>}
                    {(l.skipped.sold || 0) > 0 && <span title="These numbers already bought: sold clients are never cold called"> · {l.skipped.sold} already sold skipped</span>}
                  </div>
                </div>
              </li>
            );
          })}
        </ul>
      )}
      {removed.length > 0 && (
        <div className="mt-3 border-t border-hairline-soft pt-2">
          <button onClick={() => setShowRemoved((v) => !v)} className="text-xs font-semibold text-ink-muted hover:text-ink">
            {showRemoved ? "▾" : "▸"} Removed lists ({removed.length}) — undo a remove
          </button>
          {showRemoved && (
            <ul className="mt-1.5 space-y-1">
              {removed.map((r) => (
                <li key={r.id} className="flex items-center justify-between gap-2 rounded-lg px-2 py-1.5 text-xs hover:bg-black/[0.03]">
                  <span className="min-w-0 truncate">
                    <b className="text-ink">{r.name}</b>
                    <span className="text-ink-faint"> · {r.imported.toLocaleString()} people · removed {when(r.removed_at)}</span>
                  </span>
                  <button onClick={() => act(r.id, "restore")} disabled={busy} className={btn}>Undo remove</button>
                </li>
              ))}
            </ul>
          )}
        </div>
      )}
    </Panel>
  );
}

/** Agents for a list: "All agents" or any set of agents (one agent can be on many lists). */
function AgentPicker({ agents, value, onChange }: {
  agents: AgentOpt[]; value: string[] | null; onChange: (v: string[] | null) => void;
}) {
  const all = value === null;
  const on = new Set(value || []);
  const toggle = (id: string) => {
    const next = new Set(on);
    if (next.has(id)) next.delete(id); else next.add(id);
    onChange(agents.filter((a) => next.has(a.user_id)).map((a) => a.user_id));
  };
  return (
    <div>
      <div className="dseg flex gap-0.5 rounded-lg p-0.5" role="radiogroup" aria-label="Agents for this list">
        <button type="button" role="radio" aria-checked={all} onClick={() => onChange(null)}
          className={`flex-1 rounded-md px-2 py-1 text-xs font-semibold ${all ? "dseg-on text-white" : "text-ink-muted hover:text-ink"}`}>
          All agents
        </button>
        <button type="button" role="radio" aria-checked={!all} onClick={() => !all || onChange([])}
          className={`flex-1 rounded-md px-2 py-1 text-xs font-semibold ${!all ? "dseg-on text-white" : "text-ink-muted hover:text-ink"}`}>
          Choose agents{!all && on.size ? ` (${on.size})` : ""}
        </button>
      </div>
      {!all && (
        agents.length === 0 ? (
          <p className="mt-1.5 text-[11px] text-ink-faint">No agents yet.</p>
        ) : (
          <ul className="mt-1.5 max-h-40 space-y-0.5 overflow-y-auto rounded-lg border border-hairline-soft bg-white/70 p-1">
            {agents.map((a) => (
              <li key={a.user_id}>
                <label className="flex cursor-pointer items-center gap-2 rounded-md px-2 py-1 text-xs hover:bg-black/5">
                  <input type="checkbox" checked={on.has(a.user_id)} onChange={() => toggle(a.user_id)} />
                  <span className={`h-1.5 w-1.5 rounded-full ${a.on_dialer ? "bg-success" : "bg-black/20"}`} />
                  <span className="truncate font-semibold text-ink">{a.name}</span>
                  {a.mode === "yes" && (
                    <span className="ml-auto text-[10px] text-pending" title="Set to Auto dialer only in Agents — change it to Power Dialer or Both for these calls">
                      Auto dialer only
                    </span>
                  )}
                </label>
              </li>
            ))}
          </ul>
        )
      )}
      {!all && on.size === 0 && <p className="mt-1 text-[11px] text-danger">Pick at least one agent.</p>}
    </div>
  );
}

function ListAgentsRow({ l, agents, busy, onSave }: {
  l: ListRow; agents: AgentOpt[]; busy: boolean; onSave: (ids: string[] | null) => Promise<boolean>;
}) {
  const [edit, setEdit] = useState<string[] | null | undefined>(undefined);   // undefined = not editing
  const names = l.agents ? l.agents.map((a) => a.name).join(", ") : "All agents";
  const waiting = l.agents_online === 0;
  if (edit === undefined) {
    return (
      <div className="flex items-center gap-2 text-xs text-ink-muted">
        <Icon d={I.users} className="h-3.5 w-3.5 flex-shrink-0 text-ink-faint" />
        <span className="min-w-0 truncate" title={names}><span className="text-ink">{names}</span></span>
        <span className={`flex-shrink-0 text-[11px] ${waiting ? "text-pending" : "text-ink-faint"}`}
          title={waiting ? "None of this list's agents is on the Dialer — the list waits" : "On the Dialer now"}>
          {l.agents_online} online
        </span>
        <button onClick={() => setEdit(l.agents ? l.agents.map((a) => a.user_id) : null)}
          className="ml-auto flex-shrink-0 text-[11px] font-semibold text-accent hover:underline">Change agents</button>
      </div>
    );
  }
  return (
    <div className="mt-2 rounded-lg border border-accent/25 bg-accent/5 px-2.5 py-2">
      <AgentPicker agents={agents} value={edit} onChange={setEdit} />
      <div className="mt-2 flex justify-end gap-1.5">
        <button onClick={() => setEdit(undefined)} disabled={busy} className={btn}>Cancel</button>
        <button onClick={async () => { if (await onSave(edit)) setEdit(undefined); }}
          disabled={busy || (edit !== null && edit.length === 0)}
          className="btn-glow rounded-lg px-2.5 py-1 text-[11px] font-bold text-white disabled:opacity-40">Save</button>
      </div>
    </div>
  );
}

/** National Do-Not-Call check: a list dials only within 31 days of it (FTC rule). */
function DncRow({ l, busy, onMark }: { l: ListRow; busy: boolean; onMark: (date: string) => void }) {
  const [day, setDay] = useState(isoDay());
  const [editing, setEditing] = useState(false);
  const daysLeft = l.dnc_expires_on ? Math.round((new Date(l.dnc_expires_on + "T12:00").getTime() - Date.now()) / 86400000) : 0;
  if (!editing) {
    const soon = l.dnc_ok && daysLeft <= 5;
    const text = l.dnc_ok
      ? `DNC checked ${shortDay(l.dnc_checked_on || "")} · ${soon ? `check again within ${Math.max(0, daysLeft)} day${daysLeft === 1 ? "" : "s"}` : `good until ${shortDay(l.dnc_expires_on || "")}`}`
      : l.dnc_checked_on ? "DNC check expired — not dialing" : "Not checked against the national Do-Not-Call list";
    return (
      <div className={`mt-1.5 flex items-center gap-2 text-xs ${l.dnc_ok && !soon ? "text-ink-muted" : "text-pending"}`}>
        <Icon d={I.shield} className="h-3.5 w-3.5 flex-shrink-0" />
        <span className="min-w-0 truncate">{text}</span>
        <button onClick={() => setEditing(true)}
          className={l.dnc_ok ? "ml-auto flex-shrink-0 text-[11px] font-semibold text-accent hover:underline"
            : "btn-glow ml-auto flex-shrink-0 rounded-lg px-2.5 py-1 text-[11px] font-bold text-white"}>
          {l.dnc_ok ? "Update" : "Mark DNC checked"}
        </button>
      </div>
    );
  }
  return (
    <div className="mt-1.5 flex flex-wrap items-center gap-2 text-xs">
      <Icon d={I.shield} className="h-3.5 w-3.5 text-ink-faint" />
      <span className="text-ink-muted">National DNC checked on</span>
      <input type="date" value={day} max={isoDay()} onChange={(e) => setDay(e.target.value)}
        className="rounded-md border border-hairline bg-white px-1.5 py-0.5 text-xs text-ink" />
      <span className="ml-auto flex items-center gap-1.5">
        <button onClick={() => setEditing(false)} className={btn}>Cancel</button>
        <button onClick={() => { onMark(day); setEditing(false); }} disabled={busy || !day}
          className="btn-glow rounded-lg px-2.5 py-1 text-[11px] font-bold text-white disabled:opacity-40">Save</button>
      </span>
    </div>
  );
}

// ---- our numbers ------------------------------------------------------------------------------

function NumbersPanel({ numbers: activeNumbers, byCarrier, reload }: {
  numbers: NumberRow[];
  byCarrier?: { active: string; carriers: Record<string, { label: string; rows: NumberRow[] }> };
  reload: () => void;
}) {
  // SignalWire / Telnyx switch: opens on the carrier that carries calls now; the
  // other one's numbers are shown to look at (they aren't dialed, so no Rest).
  const [pick, setPick] = useState<string | null>(null);
  const active = byCarrier?.active ?? "signalwire";
  const shown = pick ?? active;
  const numbers = byCarrier?.carriers[shown]?.rows ?? activeNumbers;
  const viewOnly = shown !== active;
  const [busy, setBusy] = useState<string | null>(null);
  const [err, setErr] = useState("");
  async function rest(number: string, days: number) {
    setBusy(number);
    try {
      await api("/cold/numbers/rest", { method: "POST", body: JSON.stringify({ number, days }) });
      setErr("");
      reload();
    } catch (e) {
      setErr(errText(e, "That didn't work."));
    } finally {
      setBusy(null);
    }
  }
  const flagged = numbers.filter((n) => n.possibly_flagged && !n.rested_until).length;
  return (
    <Panel title="Our numbers" icon={I.shield} tone="dsec-success"
      right={
        <div className="flex items-center gap-2">
          {flagged > 0 && <Pill tone="danger">{flagged} may be flagged as spam</Pill>}
          {byCarrier && (
            <span className="dseg flex gap-0.5 rounded-lg p-0.5">
              {Object.entries(byCarrier.carriers).map(([key, c]) => (
                <button key={key} onClick={() => setPick(key)} title={key === active ? "Carrying calls now" : "Not carrying calls"}
                  className={`rounded-md px-2.5 py-0.5 text-xs font-semibold ${shown === key ? "dseg-on text-white" : "text-ink-muted hover:text-ink"}`}>
                  {c.label} <span className="opacity-70">{c.rows.length}</span>
                </button>
              ))}
            </span>
          )}
        </div>
      }>
      {err && <p className="mb-2 rounded-lg bg-danger/10 px-3 py-1.5 text-xs text-danger">{err}</p>}
      {viewOnly && numbers.length > 0 && (
        <p className="mb-2 rounded-lg bg-black/5 px-3 py-1.5 text-xs text-ink-muted">
          {byCarrier?.carriers[shown]?.label} isn't carrying calls (Settings → Calling) — these numbers aren't dialed.
        </p>
      )}
      {numbers.length === 0 ? <Empty>No {byCarrier?.carriers[shown]?.label ?? ""} caller ID numbers.</Empty> : (
        <div className="max-h-[20rem] overflow-auto rounded-xl border border-hairline-soft bg-white/50">
          <table className="w-full min-w-[36rem] text-xs">
            <thead className="sticky top-0 bg-white/90 text-left text-[11px] uppercase tracking-wide text-ink-faint backdrop-blur">
              <tr>
                <th className="px-3 py-2 font-semibold">Number</th>
                <th className="px-3 py-2 font-semibold" title="Every dialer's calls from this number today vs its daily limit">Today</th>
                <th className="px-3 py-2 font-semibold" title="Share of calls a person picked up: last 2 days vs the 2 weeks before. A sudden drop = likely a spam label.">Answered</th>
                <th className="px-3 py-2 font-semibold">Status</th>
                <th className="px-3 py-2" />
              </tr>
            </thead>
            <tbody className="divide-y divide-hairline-soft">
              {numbers.map((n) => {
                const full = n.calls_today >= n.cap_today;
                const pct = Math.min(100, (n.calls_today / Math.max(1, n.cap_today)) * 100);
                return (
                  <tr key={n.number} className="hover:bg-white/70">
                    <td className="whitespace-nowrap px-3 py-2">
                      <span className="tabular-nums font-semibold text-ink">{formatPhone(n.number)}</span>
                      {n.state && <span className="ml-1.5 text-[11px] text-ink-faint">{n.state}</span>}
                    </td>
                    <td className="px-3 py-2">
                      <div className="flex items-center gap-2">
                        <div className="h-1.5 w-16 overflow-hidden rounded-full bg-black/5">
                          <div className={`h-full rounded-full ${full ? "bg-danger" : pct >= 80 ? "bg-pending" : "bg-success"}`} style={{ width: `${pct}%` }} />
                        </div>
                        <span className="tabular-nums text-ink-soft">{n.calls_today}<span className="text-ink-faint">/{n.cap_today}</span></span>
                      </div>
                    </td>
                    <td className="whitespace-nowrap px-3 py-2 tabular-nums">
                      {n.answer_rate_2d === null ? <span className="text-ink-faint">—</span> : (
                        <span className={n.possibly_flagged ? "font-semibold text-danger" : "text-ink-soft"}>{n.answer_rate_2d}%</span>
                      )}
                      {n.answer_rate_before !== null && <span className="text-[11px] text-ink-faint"> (was {n.answer_rate_before}%)</span>}
                    </td>
                    <td className="whitespace-nowrap px-3 py-2">
                      {n.rested_until ? <span className="text-ink-muted">Resting till {when(n.rested_until)}</span>
                        : n.possibly_flagged ? <span className="font-semibold text-danger" title="People stopped picking up — check it at freecallerregistry.com / SignalWire, and rest it">Maybe flagged</span>
                        : full ? <span className="text-pending">Limit reached</span>
                        : n.warming_up ? <span className="text-accent" title={`New number: its daily limit grows over 2 weeks (day ${n.days_active + 1})`}>Warming up</span>
                        : <span className="text-success">OK</span>}
                    </td>
                    <td className="whitespace-nowrap px-3 py-2 text-right">
                      {viewOnly ? null : n.rested_until
                        ? <button onClick={() => rest(n.number, 0)} disabled={busy === n.number} className={btn}>Use again</button>
                        : <button onClick={() => rest(n.number, 3)} disabled={busy === n.number} className={btn} title="Not used for cold calls for 3 days">Rest 3 days</button>}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </Panel>
  );
}

// ---- people -------------------------------------------------------------------------------

function PeoplePanel({ hourStart, hourEnd, counts, dials }: { hourStart: number; hourEnd: number; counts: Record<string, number>; dials: number }) {
  const [tab, setTab] = useState("READY");
  const [data, setData] = useState<{ total: number; items: Lead[] } | null>(null);
  const [busy, setBusy] = useState(false);

  const [more, setMore] = useState(false);
  const load = useCallback(async () => {
    try {
      setData(await api(`/cold/leads?status=${tab}&limit=100`));
    } catch {
      /* transient */
    }
  }, [tab]);
  useEffect(() => { setData(null); load(); }, [load]);
  // Next 100 (Stan, 2026-12-05: only the first 100 people — and their recordings — could be seen).
  async function loadMore() {
    if (!data || more) return;
    setMore(true);
    try {
      const r = await api<{ total: number; items: Lead[] }>(`/cold/leads?status=${tab}&limit=100&offset=${data.items.length}`);
      setData((d) => {
        if (!d) return r;
        const seen = new Set(d.items.map((l) => l.id));
        return { total: r.total, items: [...d.items, ...r.items.filter((l) => !seen.has(l.id))] };
      });
    } catch {
      /* transient */
    } finally {
      setMore(false);
    }
  }

  async function restart() {
    setBusy(true);
    try {
      await api("/cold/leads/restart", { method: "POST", body: JSON.stringify({}) });
      await load();
    } finally {
      setBusy(false);
    }
  }

  const n = hourEnd - hourStart;
  return (
    <Panel title="People" icon={I.users} tone="dsec-accent2"
      right={tab === "RECYCLED" && (data?.total || 0) > 0 && (
        <button onClick={restart} disabled={busy} className="btn-glow rounded-lg px-3 py-1.5 text-xs font-bold text-white">Dial all again</button>
      )}>
      <div className="dseg mb-3 flex flex-wrap gap-0.5 rounded-xl p-0.5">
        {LEAD_TABS.map(([k, l]) => (
          <button key={k} onClick={() => setTab(k)}
            className={`flex-1 whitespace-nowrap rounded-lg px-2.5 py-1 text-xs font-semibold transition ${tab === k ? "dseg-on text-white" : "text-ink-muted hover:text-ink"}`}>
            {l} <span className={`ml-0.5 tabular-nums ${tab === k ? "text-white/80" : "text-ink-faint"}`}>{(counts[k] || 0).toLocaleString()}</span>
          </button>
        ))}
      </div>
      {!data ? <Empty>Loading…</Empty> : data.items.length === 0 ? <Empty>Nobody here.</Empty> : (
        <div className="max-h-[26rem] overflow-auto rounded-xl border border-hairline-soft bg-white/50">
          <table className="w-full min-w-[52rem] text-xs">
            <thead className="sticky top-0 bg-white/90 text-left text-[11px] uppercase tracking-wide text-ink-faint backdrop-blur">
              <tr>
                <th className="px-3 py-2 font-semibold">Person</th>
                <th className="px-3 py-2 font-semibold">List</th>
                <th className="px-3 py-2 font-semibold" title={`One ${dials}-dial attempt a day, each day a new hour (${n} hours)`}>Hours tried</th>
                <th className="px-3 py-2 text-right font-semibold">Dials</th>
                <th className="px-3 py-2 font-semibold">Last</th>
                <th className="px-3 py-2 font-semibold">Next</th>
                <th className="px-3 py-2 font-semibold">Recording</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-hairline-soft">
              {data.items.map((l) => (
                <tr key={l.id} className="hover:bg-white/70">
                  <td className="px-3 py-2">
                    <div className="font-semibold text-ink">{l.name || <span className="font-normal italic text-ink-faint">No name</span>}</div>
                    <div className="tabular-nums text-[11px] text-ink-muted">{formatPhone(l.phone_number)}{l.state ? ` · ${l.state}` : ""}</div>
                  </td>
                  <td className="max-w-[11rem] truncate px-3 py-2 text-ink-muted" title={l.list_name || undefined}>{l.list_name}</td>
                  <td className="px-3 py-2">
                    <div className="flex items-center gap-2" title={l.hours_tried.map(hourLabel).join(", ") || "None yet"}>
                      <div className="flex gap-0.5">
                        {Array.from({ length: n }, (_, i) => hourStart + i).map((h) => (
                          <span key={h} className={`h-2.5 w-1.5 rounded-sm ${l.hours_tried.includes(h) ? "bg-accent" : "bg-black/10"}`} />
                        ))}
                      </div>
                      <span className="tabular-nums text-[11px] text-ink-faint">{l.hours_tried.length}/{n}</span>
                    </div>
                  </td>
                  <td className="px-3 py-2 text-right tabular-nums text-ink-soft">
                    {l.total_dials}{l.set_dials ? <span className="text-ink-faint"> · {l.set_dials}/{dials} today</span> : null}
                  </td>
                  <td className="whitespace-nowrap px-3 py-2 text-ink-soft">
                    {l.last_result ? <>{RESULT[l.last_result] || l.last_result}<div className="text-[11px] text-ink-faint">{when(l.last_dial_at)}</div></> : <span className="text-ink-faint">—</span>}
                  </td>
                  <td className="whitespace-nowrap px-3 py-2 text-ink-soft">
                    {l.status === "READY" || l.status === "CALLBACK" ? (l.next_dial_at ? when(l.next_dial_at) : "Now") : "—"}
                    {l.callback_choice && (
                      <div className="text-[11px] font-semibold text-success" title={`Picked on the keypad ${when(l.callback_consent_at)} — authorized`}>
                        ✓ {CHOICE[l.callback_choice] || l.callback_choice}
                      </div>
                    )}
                  </td>
                  <td className="px-3 py-2">
                    {(l.calls || []).length === 0 ? <span className="text-ink-faint">—</span> : (
                      <div className="space-y-1">
                        {l.calls.map((c) => (
                          <div key={c.attempt_id}>
                            <RecordingPlayer attemptId={c.attempt_id} status={c.recording} download />
                            <div className="mt-0.5 text-[10px] text-ink-faint">
                              {when(c.at)}{c.agent_name ? ` · ${c.agent_name}` : ""}
                              {c.duration_seconds ? ` · ${mmss(c.duration_seconds)}` : ""}
                              {c.direction === "inbound" ? " · they called us" : ""}
                            </div>
                          </div>
                        ))}
                      </div>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          {data.total > data.items.length && (
            <div className="flex items-center justify-center gap-2 py-1.5 text-[11px] text-ink-faint">
              Showing {data.items.length.toLocaleString()} of {data.total.toLocaleString()}
              <button onClick={loadMore} disabled={more}
                className="rounded-md border border-hairline bg-white px-2 py-0.5 font-semibold text-accent hover:border-accent disabled:opacity-50">
                {more ? "Loading…" : "Show more"}
              </button>
            </div>
          )}
        </div>
      )}
    </Panel>
  );
}

// ---- right column -------------------------------------------------------------------------

function LivePanel({ live, alertMin }: { live: Overview["live"]; alertMin: number }) {
  const empty = live.calls.length === 0 && live.queue.length === 0;
  const agents = live.agents || [];
  const ready = agents.filter((a) => a.state === "waiting" || a.state === "on_call").length;
  const secs = (iso: string | null) => (iso ? Math.max(0, Math.round((Date.now() - new Date(iso).getTime()) / 1000)) : 0);
  return (
    <Panel title="Live" icon={I.live} tone="dsec-success" right={!empty && <span className="h-2 w-2 animate-pulse rounded-full bg-success" />}>
      <div className="mb-3">
        <div className="mb-1 flex items-center justify-between text-[11px] font-semibold uppercase tracking-wide text-ink-faint">
          <span>Agents online</span>
          <span className="normal-case tracking-normal">{ready} ready of {agents.length}</span>
        </div>
        {agents.length === 0 ? (
          <Empty>No Power Dialer agent is online. Agents pick Dialer in Lead Manager.</Empty>
        ) : (
          <ul className="max-h-[12rem] space-y-1 overflow-y-auto">
            {agents.map((a) => {
              const st = AGENT_STATE[a.state] || AGENT_STATE.pool_only;
              return (
                <li key={a.user_id} className="flex items-center gap-2 rounded-lg bg-white/70 px-2.5 py-1.5 text-xs">
                  <span className={`h-2 w-2 flex-shrink-0 rounded-full ${st.dot}`} />
                  <span className="truncate font-semibold text-ink" title={a.name}>{a.name}</span>
                  {a.mode === "both" && <span className="rounded-full bg-black/5 px-1.5 text-[10px] font-semibold text-ink-muted" title="Also takes Auto dialer calls">+ Auto</span>}
                  <span className={`ml-auto truncate text-right ${st.text}`}>
                    {a.state === "on_call" && a.call
                      ? <span className={secs(a.call.connected_at) >= alertMin * 60 ? "font-semibold text-danger" : ""}>
                          {secs(a.call.connected_at) >= alertMin * 60 ? "⏱ " : ""}
                          {a.call.customer_name || formatPhone(a.call.phone_number)} · <span className="tabular-nums">{mmss(secs(a.call.connected_at))}</span>
                        </span>
                      : st.label}
                  </span>
                </li>
              );
            })}
          </ul>
        )}
      </div>
      {empty ? <Empty>Nothing ringing or waiting right now.</Empty> : (
        <div className="space-y-2">
          {live.queue.length > 0 && (
            <div>
              <div className="mb-1 text-[11px] font-semibold uppercase tracking-wide text-ink-faint">On hold · next agent takes the top one</div>
              <ul className="space-y-1">
                {live.queue.map((c, i) => (
                  <li key={c.id} className="flex items-center gap-2 rounded-lg bg-pending/10 px-2.5 py-1.5 text-xs">
                    <span className="grid h-5 w-5 place-items-center rounded-full bg-pending text-[10px] font-bold text-white">{i + 1}</span>
                    <span className="tabular-nums font-semibold text-ink">{formatPhone(c.phone_number)}</span>
                    <span className="text-ink-muted">{(QUEUE_KIND[c.kind] || c.kind).replace(/^\d · /, "")}</span>
                    <span className="ml-auto tabular-nums text-pending">{mmss(c.seconds)}</span>
                  </li>
                ))}
              </ul>
            </div>
          )}
          {live.calls.length > 0 && (
            <div>
              <div className="mb-1 text-[11px] font-semibold uppercase tracking-wide text-ink-faint">Dialing</div>
              <ul className="space-y-1">
                {live.calls.map((c) => (
                  <li key={c.id} className="flex items-center gap-2 rounded-lg bg-white/70 px-2.5 py-1.5 text-xs">
                    <Icon d={I.phone} className="h-3.5 w-3.5 text-accent" />
                    <span className="tabular-nums font-semibold text-ink">{formatPhone(c.phone_number)}</span>
                    <span className="text-ink-muted">{CALL_STATUS[c.status] || c.status}</span>
                    <span className="ml-auto tabular-nums text-ink-faint">{mmss(c.seconds)}</span>
                  </li>
                ))}
              </ul>
            </div>
          )}
        </div>
      )}
    </Panel>
  );
}

type Period = "today" | "yesterday" | "week" | "month" | "all" | "custom";
type PeriodSel = { period: Period; from: string; to: string };
const PERIODS: [Period, string][] = [
  ["today", "Today"], ["yesterday", "Yesterday"], ["week", "This week"],
  ["month", "This month"], ["all", "All time"], ["custom", "Custom"],
];
const isoDay = (d = new Date()) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
const shortDay = (v: string) => (v ? new Date(v + "T12:00").toLocaleDateString([], { month: "short", day: "numeric" }) : "");
const periodLabel = (p: PeriodSel) =>
  p.period === "custom" ? (p.from === p.to ? shortDay(p.from) : `${shortDay(p.from)} – ${shortDay(p.to)}`)
    : PERIODS.find(([k]) => k === p.period)?.[1] || "Today";

/** Compact period picker: a button that opens a small popup. */
function PeriodPicker({ value, onChange }: { value: PeriodSel; onChange: (p: PeriodSel) => void }) {
  const [open, setOpen] = useState(false);
  const [from, setFrom] = useState(value.from);
  const [to, setTo] = useState(value.to);
  const [custom, setCustom] = useState(value.period === "custom");
  const ref = useRef<HTMLDivElement | null>(null);
  useEffect(() => {
    if (!open) return;
    const close = (e: MouseEvent) => { if (ref.current && !ref.current.contains(e.target as Node)) setOpen(false); };
    const esc = (e: KeyboardEvent) => { if (e.key === "Escape") setOpen(false); };
    document.addEventListener("mousedown", close);
    document.addEventListener("keydown", esc);
    return () => { document.removeEventListener("mousedown", close); document.removeEventListener("keydown", esc); };
  }, [open]);
  const pick = (p: Period) => {
    if (p === "custom") { setCustom(true); return; }
    onChange({ period: p, from, to });
    setCustom(false);
    setOpen(false);
  };
  return (
    <div ref={ref} className="relative">
      <button onClick={() => setOpen((o) => !o)} aria-haspopup="listbox" aria-expanded={open}
        className="flex items-center gap-1 rounded-lg border border-hairline bg-white/70 px-2.5 py-1 text-xs font-semibold text-ink-soft hover:bg-white">
        <Icon d="M8 2v4M16 2v4M3 10h18M5 4h14a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2Z" className="h-3.5 w-3.5 text-ink-muted" />
        {periodLabel(value)}
        <svg viewBox="0 0 20 20" fill="currentColor" className={`h-3.5 w-3.5 text-ink-faint transition-transform ${open ? "rotate-180" : ""}`} aria-hidden>
          <path fillRule="evenodd" d="M5.23 7.21a.75.75 0 0 1 1.06.02L10 11.17l3.71-3.94a.75.75 0 1 1 1.08 1.04l-4.25 4.5a.75.75 0 0 1-1.08 0l-4.25-4.5a.75.75 0 0 1 .02-1.06Z" clipRule="evenodd" />
        </svg>
      </button>
      {open && (
        <div role="listbox" className="absolute right-0 z-30 mt-1.5 w-52 rounded-xl border border-hairline bg-white p-1 shadow-xl">
          {PERIODS.map(([k, l]) => {
            const on = k === "custom" ? custom : !custom && value.period === k;
            return (
              <button key={k} role="option" aria-selected={on} onClick={() => pick(k)}
                className={`flex w-full items-center justify-between rounded-lg px-2.5 py-1.5 text-left text-xs font-semibold ${on ? "dseg-on text-white" : "text-ink-soft hover:bg-black/5"}`}>
                {l}{on && <span aria-hidden>✓</span>}
              </button>
            );
          })}
          {custom && (
            <div className="mt-1 space-y-1.5 border-t border-hairline-soft p-1.5 pt-2">
              <label className="flex items-center justify-between gap-2 text-[11px] text-ink-muted">From
                <input type="date" value={from} max={to} onChange={(e) => setFrom(e.target.value)}
                  className="rounded-md border border-hairline px-1.5 py-0.5 text-xs text-ink" /></label>
              <label className="flex items-center justify-between gap-2 text-[11px] text-ink-muted">To
                <input type="date" value={to} min={from} max={isoDay()} onChange={(e) => setTo(e.target.value)}
                  className="rounded-md border border-hairline px-1.5 py-0.5 text-xs text-ink" /></label>
              <button onClick={() => { onChange({ period: "custom", from, to }); setOpen(false); }} disabled={!from || !to}
                className="btn-glow w-full rounded-lg py-1 text-xs font-bold text-white disabled:opacity-40">Apply</button>
            </div>
          )}
        </div>
      )}
    </div>
  );
}

function TodayPanel({ t, limit, period, onPeriod }: { t: Overview["today"]; limit: number; period: PeriodSel; onPeriod: (p: PeriodSel) => void }) {
  const pct = t.answered ? Math.round((t.abandoned / t.answered) * 1000) / 10 : 0;
  const base = Math.max(1, t.dials);
  const rows: [string, number, string][] = [
    ["Dials", t.dials, "bg-accent"],
    ["Answered by a person", t.answered, "bg-accent2"],
    ["Talked to an agent", t.connected, "bg-success"],
  ];
  return (
    <Panel title="Calls" icon={I.gauge} tone="dsec-accent" right={<PeriodPicker value={period} onChange={onPeriod} />}>
      <div className="space-y-2">
        {rows.map(([label, v, c]) => (
          <div key={label}>
            <div className="flex justify-between text-xs"><span className="text-ink-muted">{label}</span><b className="tabular-nums text-ink">{v}</b></div>
            <div className="mt-0.5 h-1.5 overflow-hidden rounded-full bg-black/5">
              <div className={`h-full rounded-full ${c}`} style={{ width: `${(v / base) * 100}%` }} />
            </div>
          </div>
        ))}
      </div>
      <div className="mt-3 grid grid-cols-3 gap-2 text-center">
        <div className="rounded-lg bg-white/60 py-1.5"><div className="text-sm font-bold tabular-nums text-ink">{t.voicemail}</div><div className="text-[10px] text-ink-muted">Voicemail</div></div>
        <div className="rounded-lg bg-white/60 py-1.5"><div className="text-sm font-bold tabular-nums text-ink">{t.no_answer}</div><div className="text-[10px] text-ink-muted">No answer</div></div>
        <div className="rounded-lg bg-white/60 py-1.5"><div className={`text-sm font-bold tabular-nums ${pct >= limit ? "text-danger" : "text-ink"}`}>{t.abandoned}</div><div className="text-[10px] text-ink-muted">Abandoned</div></div>
      </div>
      {/* abandon rate vs the 3% limit (scale 0-6%) */}
      <div className="mt-3">
        <div className="flex justify-between text-[11px]"><span className="text-ink-muted">Abandon rate</span><b className={pct >= limit ? "text-danger" : "text-ink"}>{pct}% <span className="font-normal text-ink-faint">/ {limit}% max</span></b></div>
        <div className="relative mt-1 h-1.5 rounded-full bg-black/5">
          <div className={`h-full rounded-full ${pct >= limit ? "bg-danger" : pct >= limit * 0.66 ? "bg-pending" : "bg-success"}`} style={{ width: `${Math.min(100, (pct / (limit * 2)) * 100)}%` }} />
          <span className="absolute -top-0.5 h-2.5 w-0.5 rounded bg-danger/70" style={{ left: "50%" }} title={`${limit}% limit`} />
        </div>
      </div>
    </Panel>
  );
}

function PacingPanel({ s, onSave, busy }: { s: Settings; onSave: (p: Partial<Settings>) => Promise<boolean>; busy: boolean }) {
  // Only the fields the manager changed are kept here, so the page's 3-second
  // refresh never wipes an unsaved edit (it used to reset "Dials per day" to 3).
  const [edits, setEdits] = useState<Partial<Settings>>({});
  const d: Settings = { ...s, ...edits };
  const setD = (next: Settings) => {
    const e: Partial<Settings> = {};
    (Object.keys(next) as (keyof Settings)[]).forEach((k) => {
      if (next[k] !== s[k]) (e as Record<string, unknown>)[k] = next[k];
    });
    setEdits(e);
  };
  const changed = (Object.keys(edits) as (keyof Settings)[]).filter((k) => edits[k] !== s[k]);
  const dirty = changed.length > 0;
  async function save() {
    const patch: Partial<Settings> = {};
    changed.forEach((k) => { (patch as Record<string, unknown>)[k] = edits[k]; });
    if (await onSave(patch)) setEdits({});
  }
  const row = (label: string, hint: string, k: "lines_per_agent" | "max_lines" | "ring_seconds" | "number_daily_cap"
    | "predial_after_min" | "long_call_min" | "problem_predial_min" | "long_call_alert_min",
    min: number, max: number, step = 1, unit = "") => (
    <label className="flex items-center justify-between gap-3 py-1.5" title={hint}>
      <span className="text-xs text-ink-soft">{label}</span>
      <span className="flex items-center gap-1">
        <input type="number" min={min} max={max} step={step} value={d[k] as number} className={field}
          onChange={(e) => setD({ ...d, [k]: Number(e.target.value) })} />
        {unit && <span className="w-3 text-[11px] text-ink-faint">{unit}</span>}
      </span>
    </label>
  );
  return (
    <Panel title="Pacing" icon={I.sliders} tone="dsec-pending">
      <div className="divide-y divide-hairline-soft">
        {row("Lines per agent", "Calls dialed for each agent taking calls", "lines_per_agent", 1, 5, 0.5)}
        {row("Most lines at once", "Never more than 5", "max_lines", 1, 5)}
        {row("Ring time", "How long each call rings", "ring_seconds", 15, 45, 1, "s")}
        <label className="flex items-center justify-between gap-3 py-1.5" title="From 2% abandoned: half the extra lines. At 3%: 1 line per agent.">
          <span className="text-xs text-ink-soft">Ease off near 3% abandoned</span>
          <input type="checkbox" checked={d.auto_adjust} onChange={(e) => setD({ ...d, auto_adjust: e.target.checked })} className="h-4 w-4 accent-[var(--accent)]" />
        </label>
      </div>
      <div className="mb-1 mt-3 text-[11px] font-semibold uppercase tracking-wide text-ink-faint">Protect our numbers</div>
      <div className="divide-y divide-hairline-soft">
        <div className="flex items-center justify-between gap-3 py-1.5" title="Dials in a row per attempt (2 attempts a day, 3 h apart). 1 = no back-to-back redials, the least spam risk.">
          <span className="text-xs text-ink-soft">Dials in a row per attempt</span>
          <span className="dseg flex gap-0.5 rounded-lg p-0.5">
            {[1, 2, 3].map((v) => (
              <button key={v} type="button" onClick={() => setD({ ...d, dials_per_day: v })}
                className={`rounded-md px-3 py-0.5 text-xs font-semibold ${d.dials_per_day === v ? "dseg-on text-white" : "text-ink-muted hover:text-ink"}`}>{v}</button>
            ))}
          </span>
        </div>
        {row("Calls per number per day", "Each caller ID stops at this many calls a day (all dialers); the next number takes over", "number_daily_cap", 10, 200, 5)}
        <label className="flex items-center justify-between gap-3 py-1.5" title="A new number starts at 20 calls a day and grows to the limit over 2 weeks">
          <span className="text-xs text-ink-soft">Warm up new numbers</span>
          <input type="checkbox" checked={d.warmup} onChange={(e) => setD({ ...d, warmup: e.target.checked })} className="h-4 w-4 accent-[var(--accent)]" />
        </label>
      </div>
      <div className="mb-1 mt-3 text-[11px] font-semibold uppercase tracking-wide text-ink-faint" title="While an agent is talking, ONE line rings for them only near the end of the call. Nothing while they mark the disposition.">
        Agent on a call (minutes)
      </div>
      <div className="divide-y divide-hairline-soft">
        {row("Start next call at", "Call nearly over: 1 line rings for this agent", "predial_after_min", 1, 60, 1, "m")}
        {row("Stop dialing after", "A longer call: nothing rings for them until they are free", "long_call_min", 1, 60, 1, "m")}
        {row("Alert after", "Shows an alert on this page. The call is never cut.", "long_call_alert_min", 1, 120, 1, "m")}
      </div>
      {dirty && (
        <div className="mt-2 flex justify-end gap-1.5">
          <button onClick={() => setEdits({})} className={btn}>Cancel</button>
          <button onClick={save} disabled={busy} className="btn-glow rounded-lg px-3 py-1 text-xs font-bold text-white disabled:opacity-40">Save</button>
        </div>
      )}
    </Panel>
  );
}

function RulesPanel({ r }: { r: Overview["rules"] }) {
  const items = [
    `Calls ${hourLabel(r.hour_start)} – ${hourLabel(r.hour_end)} in each client's time zone`,
    `${r.dials_per_set === 1 ? "One dial" : `${r.dials_per_set} dials in a row`} per attempt · 2 attempts a day, 3 h apart · rejected call → stop for today`,
    `Each person always sees the same caller ID from us`,
    `${r.strict_24h_states.join(" / ")}: never more than 3 dials to a person in 24 hours`,
    `Each attempt a new hour → every hour tried, recycle queue`,
    `Voicemail: hang up at once, next dial`,
    `1 waiting → 1 line · ${r.queue_limit} waiting → dialing stops`,
    `${Math.round(r.hold_limit_seconds / 60)} min on hold → they pick a call-back time`,
    `A list dials for ${r.dnc_scrub_days} days after its national DNC check · Medicare rows are never dialed`,
    `Each number stops at its daily limit · new numbers start at ${r.warmup_start}/day`,
    `Agent on a call: 1 line rings near the end of the call · nothing while they mark the disposition`,
  ];
  return (
    <Panel title="How it dials" icon={I.info} tone="dsec-accent2">
      <ul className="space-y-1.5">
        {items.map((t) => (
          <li key={t} className="flex gap-2 text-xs text-ink-soft"><span className="mt-1.5 h-1 w-1 flex-shrink-0 rounded-full bg-accent" />{t}</li>
        ))}
      </ul>
    </Panel>
  );
}

// ---- page ---------------------------------------------------------------------------------

export default function ColdCalling() {
  const [ov, setOv] = useState<Overview | null>(null);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");
  const [period, setPeriod] = useState<PeriodSel>({ period: "today", from: isoDay(), to: isoDay() });
  const qs = period.period === "custom" ? `period=custom&from=${period.from}&to=${period.to}` : `period=${period.period}`;

  const load = useCallback(async () => {
    try {
      setOv(await api<Overview>(`/cold/overview?${qs}`));
      setErr("");
    } catch (e) {
      setErr(errText(e, "Couldn't load the Power Dialer."));
    }
  }, [qs]);

  useEffect(() => {
    load();
    const id = setInterval(load, 3000);
    const s = getSocket();
    const evts = ["cold:updated", "voice:dialer_updated"];
    evts.forEach((e) => s.on(e, load));
    return () => {
      clearInterval(id);
      evts.forEach((e) => s.off(e, load));
    };
  }, [load]);

  async function save(patch: Partial<Settings>): Promise<boolean> {
    setBusy(true);
    try {
      await api("/cold/settings", { method: "PUT", body: JSON.stringify(patch) });
      await load();
      return true;
    } catch (e) {
      setErr(errText(e, "Couldn't save."));
      return false;
    } finally {
      setBusy(false);
    }
  }

  if (!ov) return <div className="glass rounded-2xl p-5 text-sm text-ink-muted">{err || "Loading…"}</div>;
  const s = ov.settings;
  const r = ov.rules;
  const live = ov.live;
  const limit = r.abandon_limit_pct;
  const counts: Record<string, number> = {};
  for (const l of ov.lists) {
    counts.READY = (counts.READY || 0) + l.leads.READY + l.leads.DIALING;
    for (const k of ["CALLBACK", "REACHED", "RECYCLED", "DNC"] as const) counts[k] = (counts[k] || 0) + l.leads[k];
  }
  const eased = live.ratio < s.lines_per_agent;
  const needDnc = ov.lists.filter((l) => l.status === "RUNNING" && !l.dnc_ok).length;

  return (
    <div className="space-y-4">
      {/* Header */}
      <div className="glass flex flex-wrap items-center gap-x-4 gap-y-2 rounded-2xl px-5 py-3.5">
        <div>
          <h1 className="text-xl font-bold tracking-tight text-ink">Power Dialer</h1>
          <p className="text-xs text-ink-muted">Calls uploaded lists we never texted and puts live answers through to agents.</p>
        </div>
        <div className="flex flex-wrap gap-1.5">
          {!ov.available && <Pill tone="danger">Calling not configured</Pill>}
          {ov.simulate && <Pill tone="info">Simulator · no real calls</Pill>}
          {err && <Pill tone="danger">{err}</Pill>}
          {live.inbound_waiting > 0 && <Pill tone="pending">A caller is waiting · dialing paused</Pill>}
          {live.worst_abandon_pct >= limit && <Pill tone="danger">A list is at {live.worst_abandon_pct}% abandoned</Pill>}
          {s.enabled && live.numbers_full && <Pill tone="danger">Every number is at today's limit · dialing waits</Pill>}
          {s.enabled && live.why_idle && !live.numbers_full && live.inbound_waiting === 0 && (
            <Pill tone="pending">Not dialing: {live.why_idle}</Pill>
          )}
          {live.long_calls?.map((c) => (
            <Pill key={c.user_id} tone="danger">⏱ {c.name} on a call {c.minutes} min</Pill>
          ))}
          {needDnc > 0 && <Pill tone="pending">{needDnc} list{needDnc === 1 ? "" : "s"} waiting for a DNC check</Pill>}
        </div>
        <label className={`ml-auto flex items-center gap-2.5 rounded-xl border border-hairline-soft bg-white/60 px-3 py-1.5 ${busy || (!s.enabled && !ov.available) ? "cursor-not-allowed opacity-50" : "cursor-pointer"}`}>
          <span className={`text-sm font-semibold ${s.enabled ? "text-success" : "text-ink-muted"}`}>{s.enabled ? "Dialing on" : "Dialing off"}</span>
          <button type="button" role="switch" aria-checked={s.enabled} aria-label="Power Dialer"
            onClick={() => save({ enabled: !s.enabled })} disabled={busy || (!s.enabled && !ov.available)}
            className={`relative h-6 w-11 flex-shrink-0 rounded-full transition-colors ${s.enabled ? "bg-success" : "bg-black/20"}`}>
            <span className={`absolute left-0.5 top-0.5 h-5 w-5 rounded-full bg-[#fff] shadow transition-transform ${s.enabled ? "translate-x-5" : ""}`} />
          </button>
        </label>
      </div>

      {/* Live tiles */}
      <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
        <Kpi label="Agents taking calls" value={live.agents_taking_calls} icon={I.users}
          tone={s.enabled && live.agents_taking_calls === 0 ? "pending" : "accent"}
          sub={live.agents_taking_calls
            ? `${live.capacity?.free ?? 0} free · ${live.capacity?.on_call ?? 0} on a call · ${live.capacity?.wrapup ?? 0} finishing a lead`
            : "Put agents on Power Dialer below; they pick Dialer"} />
        <Kpi label="Lines dialing" value={live.ringing} of={live.lines_target} icon={I.phone} tone="accent"
          bar={live.lines_target ? (live.ringing / live.lines_target) * 100 : 0}
          sub={!s.enabled ? "Dialing is off" : live.waiting === 1 ? "1 waiting → only 1 line" : live.waiting >= r.queue_limit ? "Queue full → stopped" : `Up to ${s.max_lines} at once`} />
        <Kpi label="Waiting for an agent" value={live.waiting} of={r.queue_limit} icon={I.clock}
          tone={live.waiting >= r.queue_limit ? "danger" : live.waiting ? "pending" : "success"}
          bar={(live.waiting / r.queue_limit) * 100} sub={live.waiting ? "On hold now" : "Nobody on hold"} />
        <Kpi label="Lines per agent" value={live.ratio.toFixed(1)} icon={I.gauge} tone={eased ? "pending" : "success"}
          sub={eased ? `Eased off from ${s.lines_per_agent} (abandon rate)` : `As set · worst list ${live.worst_abandon_pct}% abandoned`} />
      </div>

      {/* Main + side */}
      <div className="grid gap-4 xl:grid-cols-3">
        <div className="space-y-4 xl:col-span-2">
          <ListsPanel lists={ov.lists} removed={ov.removed_lists} reload={load} limitPct={limit} />
          <NumbersPanel numbers={ov.numbers} byCarrier={ov.numbers_by_carrier} reload={load} />
          <PeoplePanel hourStart={r.hour_start} hourEnd={r.hour_end} counts={counts} dials={r.dials_per_set} />
        </div>
        <div className="space-y-4">
          <LivePanel live={live} alertMin={s.long_call_alert_min || 20} />
          <AgentCampaigns />
          <TodayPanel t={ov.today} limit={limit} period={period} onPeriod={setPeriod} />
          <PacingPanel s={s} onSave={save} busy={busy} />
          <RulesPanel r={r} />
        </div>
      </div>
    </div>
  );
}
