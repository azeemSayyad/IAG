import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { api } from "../lib/api";
import { getSocket } from "../lib/socket";
import type { VoiceMode } from "../lib/workMode";

/* Admins decide which dialer calls each agent takes (Stan, 2026-11-26) — agents
   themselves only pick Leads or Dialer in Lead Manager.
   GET / POST /voice/dialer/assignments  ->  sms_queue_agents.voice_mode. */

type Row = {
  user_id: string; name: string; mode: VoiceMode; status: string; on_dialer: boolean;
  set_by: string | null; set_at: string | null;
};

const OPTIONS: [VoiceMode, string, string][] = [
  ["yes", "Auto dialer", "People who replied YES to our texts"],
  ["cold", "Power Dialer", "Lists we never texted — a waiting YES reply still comes first"],
  ["both", "Both", "YES replies first, Power Dialer too"],
];

const when = (iso: string | null) => {
  if (!iso) return "";
  const d = new Date(iso);
  const today = d.toDateString() === new Date().toDateString();
  return today ? `today ${d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" })}`
    : d.toLocaleDateString([], { month: "short", day: "numeric" });
};

export default function AgentCampaigns() {
  const [rows, setRows] = useState<Row[] | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [err, setErr] = useState("");

  const load = useCallback(async () => {
    try {
      setRows(await api<Row[]>("/voice/dialer/assignments"));
    } catch {
      /* transient */
    }
  }, []);
  useEffect(() => {
    load();
    const id = setInterval(load, 15000);
    const s = getSocket();
    s.on("voice:dialer_updated", load);
    return () => { clearInterval(id); s.off("voice:dialer_updated", load); };
  }, [load]);

  async function assign(user_id: string, mode: VoiceMode) {
    setBusy(user_id);
    try {
      setRows(await api<Row[]>("/voice/dialer/assignments", { method: "POST", body: JSON.stringify({ user_id, mode }) }));
      setErr("");
    } catch {
      setErr("Couldn't change that agent. Try again.");
    } finally {
      setBusy(null);
    }
  }

  async function assignAll(mode: VoiceMode) {
    setBusy("all");
    try {
      setRows(await api<Row[]>("/voice/dialer/assignments/all", { method: "POST", body: JSON.stringify({ mode }) }));
      setErr("");
    } catch {
      setErr("Couldn't change all agents. Try again.");
    } finally {
      setBusy(null);
    }
  }
  // Everyone on the same campaign -> that button shows as selected in "All agents".
  const allMode = rows && rows.length > 0 && rows.every((r) => r.mode === rows[0].mode) ? rows[0].mode : null;

  // The list shows 3 agents; the rest scroll (owner: "All agents" + 3 rows).
  const listRef = useRef<HTMLUListElement | null>(null);
  const [listMax, setListMax] = useState<number | undefined>(undefined);
  useLayoutEffect(() => {
    const ul = listRef.current;
    const third = ul?.children[2] as HTMLElement | undefined;
    setListMax(ul && third ? third.offsetTop - ul.offsetTop + third.offsetHeight : undefined);
  }, [rows]);

  const counts = (m: VoiceMode) => (rows || []).filter((r) => r.mode === m).length;

  return (
    <section className="dsec dsec-accent2 relative rounded-2xl px-4 pb-4 pt-3.5">
      <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <span className="dsec-badge grid h-7 w-7 place-items-center rounded-lg text-white">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={2} strokeLinecap="round" strokeLinejoin="round" className="h-3.5 w-3.5" aria-hidden>
              <path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2M9 11a4 4 0 1 0 0-8 4 4 0 0 0 0 8M23 21v-2a4 4 0 0 0-3-3.87M16 3.13a4 4 0 0 1 0 7.75" />
            </svg>
          </span>
          <h2 className="text-sm font-bold text-ink">Agents</h2>
        </div>
        <span className="text-[11px] text-ink-faint" title="Agents only choose Leads or Dialer. You pick which calls their Dialer takes.">
          {rows ? `${counts("yes")} Auto · ${counts("cold")} Power · ${counts("both")} Both` : ""}
        </span>
      </div>
      <p className="mb-2 text-[11px] text-ink-muted">Which calls each agent's Dialer takes. Changes apply at once.</p>
      {err && <p className="mb-2 rounded-lg bg-danger/10 px-3 py-1.5 text-xs text-danger">{err}</p>}
      {rows && rows.length > 0 && (
        <div className="mb-2 rounded-xl border border-accent/25 bg-accent/5 px-3 py-2">
          <div className="flex items-center gap-2">
            <span className="text-sm font-bold text-ink">All agents</span>
            <span className="text-[11px] text-ink-faint">{rows.length} · sets everyone at once</span>
          </div>
          <div className="dseg mt-1.5 flex gap-0.5 rounded-lg p-0.5" role="group" aria-label="Set all agents">
            {OPTIONS.map(([m, label, hint]) => (
              <button key={m} type="button" title={`Everyone: ${hint}`}
                onClick={() => allMode !== m && assignAll(m)} disabled={busy !== null}
                className={`flex-1 whitespace-nowrap rounded-md px-2 py-1 text-xs font-semibold transition disabled:opacity-50 ${allMode === m ? "dseg-on text-white" : "text-ink-muted hover:text-ink"}`}>
                {label}
              </button>
            ))}
          </div>
        </div>
      )}
      {!rows ? (
        <p className="rounded-xl border border-dashed border-hairline px-3 py-4 text-center text-xs text-ink-faint">Loading…</p>
      ) : rows.length === 0 ? (
        <p className="rounded-xl border border-dashed border-hairline px-3 py-4 text-center text-xs text-ink-faint">No agents yet.</p>
      ) : (
        <ul ref={listRef} className="space-y-1.5 overflow-y-auto pr-0.5" style={{ maxHeight: listMax }}>
          {rows.map((r) => (
            <li key={r.user_id} className="rounded-xl border border-hairline-soft bg-white/60 px-3 py-2">
              <div className="flex items-center gap-2">
                <span className={`h-2 w-2 flex-shrink-0 rounded-full ${r.on_dialer ? "animate-pulse bg-success" : r.status !== "OFFLINE" ? "bg-accent" : "bg-black/20"}`}
                  title={r.on_dialer ? "On the Dialer now" : r.status !== "OFFLINE" ? "Online (Leads)" : "Offline"} />
                <span className="truncate text-sm font-semibold text-ink" title={r.name}>{r.name}</span>
                {r.set_by && <span className="ml-auto truncate text-[10px] text-ink-faint" title={`Set by ${r.set_by}`}>{r.set_by} · {when(r.set_at)}</span>}
              </div>
              <div className="dseg mt-1.5 flex gap-0.5 rounded-lg p-0.5" role="radiogroup" aria-label={`Calls for ${r.name}`}>
                {OPTIONS.map(([m, label, hint]) => (
                  <button key={m} type="button" role="radio" aria-checked={r.mode === m} title={hint}
                    onClick={() => r.mode !== m && assign(r.user_id, m)} disabled={busy === r.user_id || busy === "all"}
                    className={`flex-1 whitespace-nowrap rounded-md px-2 py-1 text-xs font-semibold transition disabled:opacity-50 ${r.mode === m ? "dseg-on text-white" : "text-ink-muted hover:text-ink"}`}>
                    {label}
                  </button>
                ))}
              </div>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
