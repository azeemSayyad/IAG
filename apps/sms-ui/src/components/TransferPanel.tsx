import { useEffect, useState } from "react";
import { api, errorDetail } from "../lib/api";
import { formatPhone } from "../lib/phone";

/* Blind transfer (Stan, 2026-12-18) — opened from the call dock (AgentLine) when an
   admin allowed transfers for this agent (Agents page).
   • Agent: a FREE agent with an open line takes the call, its lead card and the
     client's callbacks; this agent is free at once (nothing to mark).
   • Number: the client is connected to any phone number; our part of the call is
     over and this agent marks a result as usual. That part is not recorded.
   Backend: app/voice_dialer/call_controls.py. */

type Target = { user_id: string; name: string; free: boolean; status: string };

export default function TransferPanel({
  clientName,
  attemptId,
  onClose,
  onDone,
}: {
  clientName: string;
  attemptId: string;
  onClose: () => void;
  onDone: (attemptId: string, message: string) => void;
}) {
  const [tab, setTab] = useState<"agent" | "number">("agent");
  const [agents, setAgents] = useState<Target[] | null>(null);
  const [pick, setPick] = useState<Target | null>(null);
  const [number, setNumber] = useState("");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  useEffect(() => {
    if (tab !== "agent") return;
    let on = true;
    const load = () =>
      api<{ agents: Target[] }>("/voice/dialer/transfer/targets")
        .then((r) => on && setAgents(r.agents))
        .catch(() => on && setAgents((a) => a || []));
    load();
    const t = window.setInterval(load, 4000);
    return () => {
      on = false;
      window.clearInterval(t);
    };
  }, [tab]);

  // Someone picked went busy meanwhile: drop the choice.
  useEffect(() => {
    if (pick && agents && !agents.some((a) => a.user_id === pick.user_id && a.free)) setPick(null);
  }, [agents, pick]);

  const digits = number.replace(/\D/g, "");
  const numberOk = digits.length === 10 || (digits.length === 11 && digits.startsWith("1"));

  async function go() {
    setBusy(true);
    setErr(null);
    try {
      if (tab === "agent" && pick) {
        const r = await api<{ to: string }>("/voice/dialer/transfer", {
          method: "POST",
          body: JSON.stringify({ to_user_id: pick.user_id }),
        });
        onDone(attemptId, `Call transferred to ${r.to}. You're free for the next call.`);
      } else if (tab === "number" && numberOk) {
        const r = await api<{ to: string }>("/voice/dialer/transfer", {
          method: "POST",
          body: JSON.stringify({ number }),
        });
        onDone(attemptId, `Call transferred to ${formatPhone(r.to)}. Mark the result for this lead.`);
      }
    } catch (e) {
      setErr(errorDetail(e, "The transfer didn't go through — the call is still yours"));
    } finally {
      setBusy(false);
    }
  }

  const ready = tab === "agent" ? !!pick : numberOk;
  const target = tab === "agent" ? pick?.name : numberOk ? formatPhone(digits.slice(-10)) : "";

  return (
    <div
      data-testid="transfer-panel"
      className="fixed bottom-20 right-4 z-[9450] w-[22rem] max-w-[calc(100vw-2rem)] rounded-xl border border-hairline bg-white p-3.5 text-sm text-ink shadow-2xl"
    >
      <div className="mb-2 flex items-center justify-between">
        <div className="font-bold">Transfer {clientName}</div>
        <button onClick={onClose} className="rounded px-1.5 text-ink-muted hover:bg-black/5" aria-label="Close">
          ✕
        </button>
      </div>

      <div className="mb-3 flex gap-1 rounded-lg bg-black/5 p-1 text-xs font-semibold">
        {(["agent", "number"] as const).map((t) => (
          <button
            key={t}
            onClick={() => {
              setTab(t);
              setErr(null);
            }}
            className={`flex-1 rounded-md py-1.5 ${tab === t ? "bg-white text-ink shadow-sm" : "text-ink-muted hover:text-ink"}`}
          >
            {t === "agent" ? "To an agent" : "To a number"}
          </button>
        ))}
      </div>

      {tab === "agent" ? (
        <div className="max-h-56 overflow-y-auto">
          {agents === null ? (
            <div className="py-3 text-center text-xs text-ink-muted">Loading…</div>
          ) : agents.length === 0 ? (
            <div className="py-3 text-center text-xs text-ink-muted">
              No other agent has their phone line open right now.
            </div>
          ) : (
            agents.map((a) => (
              <button
                key={a.user_id}
                disabled={!a.free}
                onClick={() => setPick(a)}
                className={`mb-1 flex w-full items-center justify-between rounded-lg border px-2.5 py-2 text-left ${
                  pick?.user_id === a.user_id
                    ? "border-accent bg-accent/10"
                    : "border-hairline hover:bg-black/5 disabled:cursor-not-allowed disabled:opacity-50"
                }`}
              >
                <span className="font-semibold">{a.name}</span>
                <span className={`text-xs ${a.free ? "text-success" : "text-ink-muted"}`}>{a.status}</span>
              </button>
            ))
          )}
        </div>
      ) : (
        <div>
          <input
            autoFocus
            inputMode="tel"
            value={number}
            onChange={(e) => setNumber(e.target.value)}
            onKeyDown={(e) => e.key === "Enter" && ready && !busy && go()}
            placeholder="(555) 123-4567"
            className="w-full rounded-lg border border-hairline px-3 py-2 text-base tabular-nums"
          />
          <div className="mt-1.5 text-[11px] text-ink-muted">
            US numbers. The client hears "Please hold while we transfer your call". Our part of the call ends;
            the rest isn't recorded.
          </div>
        </div>
      )}

      {err && <div className="mt-2 rounded-lg bg-danger/10 px-2.5 py-1.5 text-xs font-semibold text-danger">{err}</div>}

      <button
        data-testid="transfer-go"
        disabled={!ready || busy}
        onClick={go}
        className="mt-3 w-full rounded-lg bg-accent py-2 text-sm font-bold text-white hover:bg-accent-hover disabled:opacity-50"
      >
        {busy ? "Transferring…" : ready ? `Transfer now to ${target}` : tab === "agent" ? "Pick a free agent" : "Enter a number"}
      </button>
      <div className="mt-1.5 text-center text-[11px] text-ink-muted">Blind transfer — you leave the call right away.</div>
    </div>
  );
}
