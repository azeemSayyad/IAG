import { useEffect, useMemo, useState } from "react";
import { api } from "../lib/api";

/* Sales Dashboard → Team activity (owner, 2026-12-14): how long agents work, where
   that time goes, calls and sales. Data: GET /sales-dashboard/activity (same numbers
   as the Agents page + the work-time log). Charts over sentences. */

type AgentRow = {
  user_id: string; name: string;
  online_seconds: number; break_seconds: number; talk_seconds: number; finishing_seconds: number; idle_seconds: number;
  calls: number; talked: number; voicemails: number; short_calls: number;
  deals: number; appointments: number; leads_worked: number;
};
type Activity = {
  totals: Omit<AgentRow, "user_id" | "name"> & { agents_working: number };
  agents: AgentRow[];
  funnel: { dialed: number; answered: number; voicemail: number; to_agent: number; conversations: number; sales: number };
  hours: { hour: number; calls: number; deals: number }[];
  days: { date: string; calls: number; deals: number }[] | null;
  work_time_since: string | null;
};

const C = { talk: "#3B82F6", wrap: "#8B5CF6", brk: "#F59E0B", idle: "#CBD5E1", sale: "#16A34A", call: "#6366F1" };

function hm(s: number): string {
  if (!s) return "0m";
  const h = Math.floor(s / 3600), m = Math.round((s % 3600) / 60);
  return h ? `${h}h ${String(m).padStart(2, "0")}m` : `${m}m`;
}
function pct(a: number, b: number): string { return b ? `${Math.round((a / b) * 100)}%` : "—"; }
function hourLabel(h: number): string { return h === 0 ? "12a" : h < 12 ? `${h}a` : h === 12 ? "12p" : `${h - 12}p`; }

function Tile({ label, value, sub, tone }: { label: string; value: string | number; sub?: string; tone: string }) {
  return (
    <div className="glass relative overflow-hidden rounded-2xl px-4 py-3.5">
      <span className="absolute inset-x-0 top-0 h-1" style={{ background: tone }} />
      <div className="text-[11px] font-bold uppercase tracking-wider text-ink-muted">{label}</div>
      <div className="mt-1 text-2xl font-extrabold tabular-nums text-ink">{value}</div>
      {sub && <div className="mt-0.5 text-xs font-semibold text-ink-muted">{sub}</div>}
    </div>
  );
}

function Card({ title, right, children }: { title: string; right?: React.ReactNode; children: React.ReactNode }) {
  return (
    <div className="glass h-full rounded-2xl p-4">
      <div className="mb-3 flex items-center justify-between gap-3">
        <h3 className="text-base font-bold text-ink">{title}</h3>
        {right}
      </div>
      {children}
    </div>
  );
}

function Legend({ items }: { items: [string, string][] }) {
  return (
    <div className="flex flex-wrap items-center gap-3 text-[11px] font-semibold text-ink-muted">
      {items.map(([c, l]) => (
        <span key={l} className="inline-flex items-center gap-1.5"><i className="h-2.5 w-2.5 rounded-sm" style={{ background: c }} />{l}</span>
      ))}
    </div>
  );
}

export default function TeamActivity({ from, to, onLoaded }: { from: string; to: string; onLoaded?: (key: string) => void }) {
  const [d, setD] = useState<Activity | null>(null);
  const [err, setErr] = useState(false);

  useEffect(() => {
    let live = true;   // an answer for a range that's no longer selected is dropped
    const load = () => {
      const qs = new URLSearchParams({ from, to, _: String(Date.now()) });
      api<Activity>(`/sales-dashboard/activity?${qs.toString()}`)
        .then((r) => { if (!live) return; setD(r); setErr(false); onLoaded?.(`${from}|${to}`); })
        .catch(() => { if (!live) return; setErr(true); onLoaded?.(`${from}|${to}`); });
    };
    load();
    const t = window.setInterval(load, 30_000);
    return () => { live = false; window.clearInterval(t); };
  }, [from, to]); // eslint-disable-line react-hooks/exhaustive-deps

  const t = d?.totals;
  const agents = d?.agents ?? [];
  const maxOnline = Math.max(...agents.map((a) => Math.max(a.online_seconds, a.talk_seconds + a.finishing_seconds + a.break_seconds)), 1);
  const maxSales = Math.max(...agents.map((a) => a.deals), 1);
  const maxCalls = Math.max(...agents.map((a) => a.calls), 1);

  // Hours with anything in them, padded to a working day (8a–8p) so the chart has a shape.
  const hours = useMemo(() => {
    const hs = d?.hours ?? [];
    const used = hs.filter((h) => h.calls || h.deals).map((h) => h.hour);
    const lo = Math.min(8, ...used), hi = Math.max(20, ...used);
    return hs.filter((h) => h.hour >= lo && h.hour <= hi);
  }, [d]);
  const hourMax = Math.max(...hours.map((h) => h.calls), 1);
  const hourSaleMax = Math.max(...hours.map((h) => h.deals), 1);

  const f = d?.funnel;
  const funnel = f ? [
    { k: "Dialed", v: f.dialed, c: "#94A3B8" },
    { k: "Picked up", v: f.answered, c: "#6366F1" },
    { k: "Voicemail", v: f.voicemail, c: "#F59E0B" },
    { k: "Reached agent", v: f.to_agent, c: "#3B82F6" },
    { k: "Real conversation", v: f.conversations, c: "#0EA5E9" },
    { k: "Sales", v: f.sales, c: C.sale },
  ] : [];
  const funnelMax = Math.max(...funnel.map((x) => x.v), 1);

  const days = d?.days ?? null;
  const dayMax = Math.max(...(days ?? []).map((x) => x.calls), 1);
  const daySaleMax = Math.max(...(days ?? []).map((x) => x.deals), 1);

  if (!d) {
    return (
      <div className="glass mb-4 rounded-2xl p-6 text-sm text-ink-muted">
        {err ? "Couldn't load team activity. Trying again in 30 seconds." : "Loading team activity…"}
      </div>
    );
  }

  return (
    <div className="mb-4 flex flex-col gap-4">
      {/* KPI row */}
      <div className="grid grid-cols-2 gap-3 sm:grid-cols-3 xl:grid-cols-6">
        <Tile label="Sales" value={t!.deals} sub={`households · ${t!.appointments} appts`} tone={C.sale} />
        <Tile label="Work time" value={hm(t!.online_seconds)} sub={`${t!.agents_working} agent${t!.agents_working === 1 ? "" : "s"} working`} tone="#0F766E" />
        <Tile label="Talk time" value={hm(t!.talk_seconds)} sub={`${pct(t!.talk_seconds, t!.online_seconds)} of work time`} tone={C.talk} />
        <Tile label="Calls" value={t!.calls} sub={`${t!.talked} real conversations`} tone={C.call} />
        <Tile label="Close rate" value={pct(t!.deals, t!.talked)} sub="sales ÷ conversations" tone="#DB2777" />
        <Tile label="Break time" value={hm(t!.break_seconds)} sub={`${pct(t!.break_seconds, t!.online_seconds)} of work time`} tone={C.brk} />
      </div>

      <div className="grid grid-cols-1 gap-4 xl:grid-cols-5">
        {/* Where the time goes — one stacked bar per agent */}
        <div className="h-full xl:col-span-3">
          <Card title="Where agents' time goes"
            right={<Legend items={[[C.talk, "Talking"], [C.wrap, "Finishing"], [C.brk, "Break"], [C.idle, "Waiting"]]} />}>
            {agents.length === 0 ? <Empty /> : (
              <div className="flex flex-col gap-3">
                {agents.map((a) => {
                  const total = Math.max(a.online_seconds, a.talk_seconds + a.finishing_seconds + a.break_seconds);
                  const seg = (s: number) => `${(s / maxOnline) * 100}%`;
                  return (
                    <div key={a.user_id} className="grid items-center gap-3" style={{ gridTemplateColumns: "132px 1fr 72px" }}>
                      <span className="truncate text-xs font-bold text-ink" title={a.name}>{a.name}</span>
                      <div className="flex h-5 overflow-hidden rounded-md bg-black/5"
                        title={`Talking ${hm(a.talk_seconds)} · Finishing ${hm(a.finishing_seconds)} · Break ${hm(a.break_seconds)} · Waiting ${hm(a.idle_seconds)}`}>
                        <i style={{ width: seg(a.talk_seconds), background: C.talk }} />
                        <i style={{ width: seg(a.finishing_seconds), background: C.wrap }} />
                        <i style={{ width: seg(a.break_seconds), background: C.brk }} />
                        <i style={{ width: seg(a.idle_seconds), background: C.idle }} />
                      </div>
                      <span className="text-right text-xs font-extrabold tabular-nums text-ink">{hm(total)}</span>
                    </div>
                  );
                })}
              </div>
            )}
            {d.work_time_since && (
              <p className="mt-3 text-[11px] text-ink-muted">Work time is recorded from {new Date(d.work_time_since).toLocaleDateString("en-US", { month: "short", day: "numeric" })}.</p>
            )}
          </Card>
        </div>

        {/* Call funnel */}
        <div className="h-full xl:col-span-2">
          <Card title="Call funnel" right={<span className="text-[11px] font-semibold text-ink-muted">dialer calls</span>}>
            <div className="flex flex-col gap-2.5">
              {funnel.map((x, i) => (
                <div key={x.k} className="grid items-center gap-3" style={{ gridTemplateColumns: "118px 1fr 64px" }}>
                  <span className="text-xs font-semibold text-ink-soft">{x.k}</span>
                  <div className="h-5 rounded-md bg-black/5">
                    <div className="h-5 rounded-md transition-all duration-500" style={{ width: `${Math.max((x.v / funnelMax) * 100, x.v ? 2 : 0)}%`, background: x.c }} />
                  </div>
                  <span className="text-right text-xs tabular-nums text-ink">
                    <b className="font-extrabold">{x.v}</b>
                    {i > 0 && f!.dialed > 0 && <span className="ml-1 text-[10px] text-ink-muted">{pct(x.v, f!.dialed)}</span>}
                  </span>
                </div>
              ))}
            </div>
          </Card>
        </div>
      </div>

      <div className="grid grid-cols-1 gap-4 xl:grid-cols-5">
        {/* Calls + sales by hour */}
        <div className="h-full xl:col-span-3">
          <Card title="Calls & sales by hour" right={<Legend items={[[C.call, "Calls"], [C.sale, "Sales"]]} />}>
            <div className="flex h-44 items-end gap-1.5">
              {hours.map((h) => (
                <div key={h.hour} className="flex h-full flex-1 flex-col items-center justify-end gap-1" title={`${hourLabel(h.hour)}: ${h.calls} calls, ${h.deals} sales`}>
                  {h.deals > 0 && (
                    <span className="flex h-5 min-w-5 items-center justify-center rounded-full px-1 text-[10px] font-extrabold text-white"
                      style={{ background: C.sale, opacity: 0.55 + 0.45 * (h.deals / hourSaleMax) }}>{h.deals}</span>
                  )}
                  <div className="w-full rounded-t-md transition-all duration-500"
                    style={{ height: `${(h.calls / hourMax) * 100}%`, minHeight: h.calls ? 3 : 0, background: `linear-gradient(180deg, ${C.call}, #818CF8)` }} />
                  <span className="text-[10px] font-semibold text-ink-muted">{hourLabel(h.hour)}</span>
                </div>
              ))}
            </div>
          </Card>
        </div>

        {/* Agent scoreboard */}
        <div className="h-full xl:col-span-2">
          <Card title="Agent scoreboard">
            {agents.length === 0 ? <Empty /> : (
              <div className="overflow-x-auto">
                <table className="w-full text-xs">
                  <thead>
                    <tr className="text-left text-[10px] font-bold uppercase tracking-wider text-ink-muted">
                      <th className="pb-2">Agent</th><th className="pb-2">Sales</th><th className="pb-2">Calls</th>
                      <th className="pb-2 text-right">Sales / hr</th>
                    </tr>
                  </thead>
                  <tbody>
                    {agents.map((a) => (
                      <tr key={a.user_id} className="border-t border-black/5">
                        <td className="max-w-[120px] truncate py-2 pr-2 font-bold text-ink" title={a.name}>{a.name}</td>
                        <td className="py-2 pr-2"><MiniBar v={a.deals} max={maxSales} color={C.sale} /></td>
                        <td className="py-2 pr-2"><MiniBar v={a.calls} max={maxCalls} color={C.call} /></td>
                        <td className="py-2 text-right font-extrabold tabular-nums text-ink">
                          {a.online_seconds >= 600 ? (a.deals / (a.online_seconds / 3600)).toFixed(1) : "—"}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </Card>
        </div>
      </div>

      {/* Per-day trend (ranges of a few days to ~2 months) */}
      {days && days.length > 1 && (
        <Card title="Sales and calls per day">
          {/* Two rows on the same dates: sales (green, above) and calls (purple, below). Numbers on every bar. */}
          {(() => {
            const label = (iso: string) => iso.slice(5).replace("-", "/");
            const every = days.length > 16 ? Math.ceil(days.length / 14) : 1;
            const Row = ({ name, color, k, max, flip }: { name: string; color: string; k: "deals" | "calls"; max: number; flip?: boolean }) => (
              <div className="grid items-stretch gap-3" style={{ gridTemplateColumns: "64px 1fr" }}>
                <span className={`flex items-center gap-1.5 text-xs font-bold text-ink ${flip ? "" : ""}`}>
                  <i className="h-2.5 w-2.5 rounded-sm" style={{ background: color }} />{name}
                </span>
                <div className={`flex h-20 gap-1 ${flip ? "items-start" : "items-end"}`}>
                  {days.map((x) => (
                    <div key={x.date} className={`flex h-full flex-1 flex-col items-center gap-0.5 ${flip ? "justify-start" : "justify-end"}`}
                      title={`${x.date}: ${x.deals} sales, ${x.calls} calls`}>
                      {!flip && x[k] > 0 && <span className="text-[10px] font-extrabold tabular-nums text-ink">{x[k]}</span>}
                      <div className={`w-full ${flip ? "rounded-b" : "rounded-t"}`}
                        style={{ height: `${(x[k] / max) * 80}%`, minHeight: x[k] ? 3 : 0, background: color }} />
                      {flip && x[k] > 0 && <span className="text-[10px] font-extrabold tabular-nums text-ink">{x[k]}</span>}
                    </div>
                  ))}
                </div>
              </div>
            );
            return (
              <div className="flex flex-col">
                <Row name="Sales" color={C.sale} k="deals" max={daySaleMax} />
                <div className="grid gap-3 py-1" style={{ gridTemplateColumns: "64px 1fr" }}>
                  <span />
                  <div className="flex gap-1 border-y border-black/5 py-1">
                    {days.map((x, i) => (
                      <span key={x.date} className="flex-1 text-center text-[10px] font-semibold text-ink-muted">
                        {i % every === 0 ? label(x.date) : ""}
                      </span>
                    ))}
                  </div>
                </div>
                <Row name="Calls" color={C.call} k="calls" max={dayMax} flip />
              </div>
            );
          })()}
        </Card>
      )}
    </div>
  );
}

function MiniBar({ v, max, color }: { v: number; max: number; color: string }) {
  return (
    <div className="flex items-center gap-2">
      <div className="h-2 w-16 rounded-full bg-black/5">
        <div className="h-2 rounded-full" style={{ width: `${(v / max) * 100}%`, background: color }} />
      </div>
      <span className="font-extrabold tabular-nums text-ink">{v}</span>
    </div>
  );
}

function Empty() {
  return <div className="py-8 text-center text-xs font-semibold text-ink-muted">No agent activity in this range.</div>;
}
