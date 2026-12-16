/**
 * CM button on the Agents page (owner's "Carrier Mix + AOR Check" spec, 2026-12-16):
 * an agent's carrier mix — which carriers they sell in which state, and how
 * (HealthSherpa AOR / Direct Appointment / Not available). It decides the AOR the
 * Add Deal pop-up asks the agent to confirm (backend app/compliance/aor.py).
 *
 * Upload a CSV (preview first, then Save) or edit the rows here (Stan: agents'
 * carriers change constantly). Every save is a new version; old ones are kept and
 * can be downloaded.
 */
import { useCallback, useEffect, useState } from "react";
import { api, authedFetch } from "../lib/api";
import { getAccessToken } from "../lib/auth";
import { Drawer } from "./Drawer";

type Basis = "hs" | "direct" | "not_available";
type CmRow = { state: string; carrier: string; carrier_in_file?: string; sales_basis: Basis; label?: string; in_dropdown?: boolean; row?: number };
type Version = { id: string; filename: string | null; rows: number; live: boolean; uploaded_at: string | null; uploaded_by: string | null };
type Mix = { rows: CmRow[]; versions: Version[]; carriers: string[] };
type Preview = { rows: CmRow[]; errors: string[]; warnings: string[] };

const BASIS: { v: Basis; label: string }[] = [
  { v: "hs", label: "HealthSherpa AOR" },
  { v: "direct", label: "Direct Appointment" },
  { v: "not_available", label: "Not available" },
];
const btn = "rounded-lg bg-accent px-3 py-1.5 text-xs font-bold text-white hover:bg-accent-hover disabled:opacity-50";
const ghost = "rounded-lg border border-hairline bg-white px-3 py-1.5 text-xs font-semibold text-ink hover:bg-black/5 disabled:opacity-50";
const cell = "border-b border-hairline-soft px-2 py-1.5 text-left align-middle";
const input = "w-full rounded-md border border-hairline px-2 py-1 text-xs";

function reason(e: unknown): string {
  const text = e instanceof Error ? e.message : "";
  try {
    const d = JSON.parse(text.slice(text.indexOf("{"))).detail;
    if (typeof d === "string") return d;
  } catch { /* not JSON */ }
  return "Something went wrong. Try again.";
}
function link(path: string): string {
  return `/api/v1${path}?token=${encodeURIComponent(getAccessToken() || "")}`;
}
function basisPill(b: Basis) {
  const c = b === "hs" ? "bg-[#FEF3C7] text-[#92400E]" : b === "direct" ? "bg-[#DBEAFE] text-[#1E40AF]" : "bg-[#FEE2E2] text-[#B91C1C]";
  return <span className={`rounded-full px-2 py-0.5 text-[11px] font-semibold ${c}`}>{BASIS.find((x) => x.v === b)?.label ?? b}</span>;
}
function Carrier({ r }: { r: CmRow }) {
  const file = r.carrier_in_file || r.carrier;
  return (
    <span>
      <span className="text-ink">{file}</span>
      {r.in_dropdown === false
        ? <span className="ml-1 text-[11px] text-ink-faint">· not on Add Deal — never matches</span>
        : file !== r.carrier ? <span className="ml-1 text-[11px] font-semibold text-accent">→ {r.carrier}</span> : null}
    </span>
  );
}

export function CarrierMixDrawer({ who, onClose }: { who: { id: string; name: string } | null; onClose: () => void }) {
  const [mix, setMix] = useState<Mix | null>(null);
  const [err, setErr] = useState("");
  const [busy, setBusy] = useState(false);
  const [preview, setPreview] = useState<{ file: File; p: Preview } | null>(null);
  const [edit, setEdit] = useState<CmRow[] | null>(null);
  const [askDiscard, setAskDiscard] = useState(false);

  const load = useCallback(() => {
    if (!who) return;
    api<Mix>(`/agents-admin/agents/${who.id}/carrier-mix`).then((r) => { setMix(r); setErr(""); }).catch((e) => setErr(reason(e)));
  }, [who]);
  useEffect(() => { setMix(null); setErr(""); setPreview(null); setEdit(null); setAskDiscard(false); load(); }, [load]);

  async function post(path: string, file: File) {
    const fd = new FormData();
    fd.append("file", file);
    const res = await authedFetch(path, { method: "POST", body: fd });
    const body = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(JSON.stringify(body));
    return body;
  }
  async function choose(file: File | undefined) {
    if (!who || !file) return;
    setBusy(true); setErr(""); setEdit(null);
    try { setPreview({ file, p: (await post(`/agents-admin/agents/${who.id}/carrier-mix/preview`, file)) as Preview }); }
    catch (e) { setErr(reason(e)); }
    finally { setBusy(false); }
  }
  async function saveUpload() {
    if (!who || !preview) return;
    setBusy(true); setErr("");
    try { setMix((await post(`/agents-admin/agents/${who.id}/carrier-mix`, preview.file)) as Mix); setPreview(null); }
    catch (e) { setErr(reason(e)); }
    finally { setBusy(false); }
  }
  async function saveEdit() {
    if (!who || !edit) return;
    setBusy(true); setErr("");
    try {
      const rows = edit.filter((r) => r.state.trim() || (r.carrier_in_file || r.carrier).trim())
        .map((r) => ({ state: r.state, carrier: r.carrier_in_file || r.carrier, sales_basis: r.sales_basis }));
      setMix(await api<Mix>(`/agents-admin/agents/${who.id}/carrier-mix/rows`, { method: "POST", body: JSON.stringify({ rows }) }));
      setEdit(null);
    } catch (e) { setErr(reason(e)); }
    finally { setBusy(false); }
  }
  const setRow = (i: number, patch: Partial<CmRow>) =>
    setEdit((rows) => rows && rows.map((r, j) => (j === i ? { ...r, ...patch } : r)));

  const live = mix?.versions.find((v) => v.live);
  const mode = preview ? "preview" : edit ? "edit" : "view";
  // Escape / scrim / ✕ while editing or previewing would throw the work away: ask first.
  const close = () => { if (mode === "view") onClose(); else setAskDiscard(true); };
  const discard = () => { setAskDiscard(false); setPreview(null); setEdit(null); onClose(); };

  return (
    <Drawer open={!!who} icon="🗂️" onClose={close} title={who ? `${who.name} — carrier mix` : "Carrier mix"}
      sub="Which carriers they sell in each state, and how. It decides the AOR the agent confirms after Log Sale."
      footer={
        askDiscard ? (
          <>
            <span className="mr-auto self-center text-xs font-bold text-[#92400E]">
              {mode === "edit" ? "Discard your changes?" : "Close without saving this upload?"}</span>
            <button className={ghost} onClick={() => setAskDiscard(false)}>Keep editing</button>
            <button className={`${ghost} text-danger`} onClick={discard}>Discard</button>
          </>
        ) : mode === "preview" ? (
          <>
            <button className={ghost} disabled={busy} onClick={() => setPreview(null)}>Cancel</button>
            <button className={btn} disabled={busy || !!preview?.p.errors.length} onClick={saveUpload}>
              {busy ? "Saving…" : "Save — make it live"}</button>
          </>
        ) : mode === "edit" ? (
          <>
            <button className={ghost} disabled={busy} onClick={() => setEdit(null)}>Cancel</button>
            <button className={btn} disabled={busy} onClick={saveEdit}>{busy ? "Saving…" : "Save changes"}</button>
          </>
        ) : <button className={ghost} onClick={onClose}>Close</button>
      }>
      {err && <div role="alert" className="mb-3 rounded-lg border border-danger/30 bg-danger/10 px-3 py-2 text-xs font-semibold text-danger">{err}</div>}
      {mode === "view" && (
        <div className="mb-3 flex flex-wrap items-center gap-2">
          <label className={`${btn} cursor-pointer`}>
            <input type="file" accept=".csv,text/csv" className="hidden" disabled={busy}
              onChange={(e) => { choose(e.target.files?.[0]); e.target.value = ""; }} />
            {busy ? "Reading…" : "⬆ Upload CSV"}
          </label>
          <button className={ghost} disabled={!mix} onClick={() => setEdit((mix?.rows || []).map((r) => ({ ...r })))}>✎ Edit rows</button>
          {live && <a className={ghost} href={link(`/agents-admin/carrier-mix/${live.id}.csv`)}>⬇ Download current</a>}
          <a className={ghost} href={link("/agents-admin/carrier-mix/template.csv")}>CSV template</a>
        </div>
      )}

      {mode === "preview" && preview && (
        <div className="mb-3 space-y-2">
          <p className="text-sm text-ink"><b>Preview of {preview.file.name}</b> — nothing is saved until you press Save.</p>
          {preview.p.errors.length > 0 && (
            <div className="rounded-lg border border-danger/30 bg-danger/10 px-3 py-2 text-xs text-danger">
              <b>Fix these in the file, then upload again:</b>
              <ul className="ml-4 list-disc">{preview.p.errors.map((x) => <li key={x}>{x}</li>)}</ul>
            </div>
          )}
          {preview.p.warnings.length > 0 && (
            <details className="rounded-lg border border-[#FCD34D] bg-[#FFFBEB] px-3 py-2 text-xs text-[#92400E]">
              <summary className="cursor-pointer font-semibold">{preview.p.warnings.length} carrier{preview.p.warnings.length === 1 ? " isn't" : "s aren't"} on the Add Deal list (saved, but no sale will match)</summary>
              <ul className="ml-4 mt-1 list-disc">{preview.p.warnings.map((x) => <li key={x}>{x}</li>)}</ul>
            </details>
          )}
        </div>
      )}

      {!mix ? <p className="py-8 text-center text-sm text-ink-muted">{err ? "" : "Loading…"}</p> : (() => {
        const rows = mode === "preview" ? preview!.p.rows : mode === "edit" ? edit! : mix.rows;
        if (mode === "view" && !rows.length) return (
          <p className="mb-4 rounded-lg bg-black/[0.03] px-3 py-4 text-center text-sm text-ink-muted">
            No carrier mix yet. Until one is uploaded, the AOR follows the EAP box on Add Deal.</p>
        );
        return (
          <div className="mb-4 overflow-x-auto">
            <table className="w-full text-xs">
              <thead><tr className="text-ink-faint">
                <th className={`${cell} w-14`}>State</th><th className={cell}>Carrier</th><th className={`${cell} w-44`}>Sales basis</th>
                {mode === "edit" && <th className={`${cell} w-8`} />}
              </tr></thead>
              <tbody>
                {rows.map((r, i) => mode === "edit" ? (
                  <tr key={i}>
                    <td className={cell}><input className={input} maxLength={2} value={r.state}
                      onChange={(e) => setRow(i, { state: e.target.value.toUpperCase() })} /></td>
                    <td className={cell}><input className={input} list="cm-carriers" value={r.carrier_in_file || r.carrier}
                      onChange={(e) => setRow(i, { carrier_in_file: e.target.value, carrier: e.target.value })} /></td>
                    <td className={cell}>
                      <select className={input} value={r.sales_basis} onChange={(e) => setRow(i, { sales_basis: e.target.value as Basis })}>
                        {BASIS.map((b) => <option key={b.v} value={b.v}>{b.label}</option>)}
                      </select></td>
                    <td className={cell}><button className="text-ink-faint hover:text-danger" title="Remove row"
                      onClick={() => setEdit((x) => x && x.filter((_, j) => j !== i))}>✕</button></td>
                  </tr>
                ) : (
                  <tr key={i}>
                    <td className={`${cell} font-semibold`}>{r.state}</td>
                    <td className={cell}><Carrier r={r} /></td>
                    <td className={cell}>{basisPill(r.sales_basis)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
            {mode === "edit" && (
              <>
                <datalist id="cm-carriers">{mix.carriers.map((c) => <option key={c} value={c} />)}</datalist>
                <button className={`${ghost} mt-2`} onClick={() => setEdit((x) => [...(x || []), { state: "", carrier: "", sales_basis: "hs" }])}>＋ Add row</button>
                <p className="mt-2 text-[11px] text-ink-muted">Carrier: pick one from the Add Deal list (or type the full name — "Blue Cross and Blue Shield of Texas" counts as BCBS). Saving makes a new version; the old one stays below.</p>
              </>
            )}
          </div>
        );
      })()}

      {mix && mix.versions.length > 0 && (
        <>
          <h3 className="mb-1.5 text-xs font-bold uppercase tracking-wide text-ink-faint">Versions</h3>
          <ul className="divide-y divide-hairline-soft">
            {mix.versions.map((v) => (
              <li key={v.id} className="flex items-center justify-between gap-2 py-2 text-xs">
                <div className="min-w-0">
                  <span className="font-semibold text-ink">{v.uploaded_at ? new Date(v.uploaded_at).toLocaleString() : ""}</span>
                  {v.live && <span className="ml-2 rounded-full bg-success/10 px-2 py-0.5 font-bold text-success">Live</span>}
                  <div className="truncate text-ink-muted">{v.filename || "—"} · {v.rows} rows{v.uploaded_by ? ` · by ${v.uploaded_by}` : ""}</div>
                </div>
                <a className={ghost} href={link(`/agents-admin/carrier-mix/${v.id}.csv`)}>⬇ CSV</a>
              </li>
            ))}
          </ul>
        </>
      )}
    </Drawer>
  );
}
