import { useCallback, useEffect, useRef, useState } from "react";
import { api, apiUpload } from "../lib/api";
import { Drawer, DrawerSection, Field, drawerCtl } from "./Drawer";
import { TemplatePicker } from "./hs/HsTemplatePicker";

/*
 * LeadsTools — a native-React copy of the three Upload-Leads admin sections
 * (Pause-sending button, First-message editor, Campaign manager) so they can
 * sit ABOVE the SMS Manager. It calls the EXACT same backend endpoints the
 * portal's upload-leads.html calls via window.__ebAPI:
 *   __ebAPI.get('/ingestion/...')  ==  <origin>/api/v1/ingestion/...
 *   api('/ingestion/...')          ==  /api/v1/ingestion/...      (same URL)
 * Same Bearer access_token, same routes -> identical behaviour. No backend or
 * send-path change, so the first-template-only lockdown is untouched.
 *
 * Why native React and not an iframe of upload-leads.html: every section there
 * starts display:none and only becomes visible after its API call resolves, so
 * in a frame (where it didn't resolve) the whole thing rendered blank. This
 * component renders unconditionally and uses the SMS-UI's own working auth.
 *
 * Styling: uses the SMS Manager's own theme classes (glass cards, text-ink,
 * bg-success/danger/pending/accent) so it matches the surrounding UI and dark
 * mode — no hardcoded colours.
 */

// Per-upload limits for the direct-to-pool CSV (mirrors the backend:
// pool_ingest.MAX_ROWS and routers/pool.MAX_UPLOAD_BYTES).
const POOL_MAX_ROWS = 20000;
const POOL_MAX_BYTES = 30 * 1024 * 1024;

// One admin CSV upload that went STRAIGHT into the agent pool (no SMS).
type PoolBatch = {
  id: string; name: string; total_rows: number; imported: number;
  skipped_duplicates: number; skipped_dnc: number; failed: number; columns: string[];
  in_pool: number; working: number; done: number; appointments: number; sales: number;
  // Serving order (top = first), pause state, and which list agents get right now.
  priority: number | null; paused: boolean; paused_at: string | null; serving: boolean;
  created_at: string | null;
};

type Campaign = {
  id: string; name: string; send_state: string;
  total_leads: number; sent: number; delivered: number; remaining: number;
  yes: number; failed: number; drip_leads: number; drip_minutes: number;
  first_template?: string | null;   // the campaign's stored first message (null = backend default)
};

// Campaigns send through the provider switched on in Settings -> Texting
// (Telnyx / Engage Cloud) — there is no per-campaign provider.
type TextingStatus = { active: string; providers: { id: string; label: string; ready: boolean }[] };

// Per-campaign first-message rules, enforced in the UI as you type and again on
// launch: a hard 160-char cap, NO emoji, and NO em/en-dashes. Keeps the body a
// plain, carrier-friendly single SMS. Only the message BODY is sanitised; the
// send path still tags it kind="first_template", so the first-template-only
// lockdown is untouched.
const CAMPAIGN_TMPL_MAX = 160;
// The default first message every new campaign is pre-filled with (editable per
// campaign before launch). Plain, carrier-friendly, under 160 chars.
const DEFAULT_FIRST_MSG = "Hey {first_name},it's Michael. Your health coverage might be flagged possible lapse. $0/mo before close. Reply YES, takes 2 min.";
function sanitizeTemplate(s: string): string {
  return (s || "")
    // any Unicode dash (hyphen .. horizontal-bar, U+2010-2015, plus minus U+2212) -> plain hyphen
    .replace(/[\u2010-\u2015\u2212]/g, "-")
    // strip emoji pictographs + regional-indicator flags + variation selector + keycap + ZWJ
    .replace(/[\p{Extended_Pictographic}\u{1F1E6}-\u{1F1FF}\uFE0F\u20E3\u200D]/gu, "")
    .slice(0, CAMPAIGN_TMPL_MAX);
}

// [label, badge-classes] per campaign send_state — themed tones (mirrors campBadge()).
const CAMP_BADGE: Record<string, [string, string]> = {
  running: ["Running", "bg-success/15 text-success"],
  ready:   ["Ready",   "bg-black/5 text-ink-muted"],
  paused:  ["Paused",  "bg-pending/15 text-pending"],
  stopped: ["Stopped", "bg-danger/15 text-danger"],
};

export default function LeadsTools() {
  // ---- toast (bottom-right, like the SMS Manager's kickNotice) ----
  const [toast, setToast] = useState<{ msg: string; tone: "accent" | "danger" } | null>(null);
  const toastTimer = useRef<number | null>(null);
  const showToast = useCallback((msg: string, tone: "accent" | "danger" = "accent") => {
    setToast({ msg, tone });
    if (toastTimer.current) window.clearTimeout(toastTimer.current);
    toastTimer.current = window.setTimeout(() => setToast(null), 3200);
  }, []);

  // ---- Pause / Resume (global send kill-switch) ----
  const [sendPaused, setSendPaused] = useState<boolean | null>(null);
  const loadSendState = useCallback(async () => {
    try { const r = await api<{ paused: boolean }>("/ingestion/sending/status"); setSendPaused(!!r?.paused); }
    catch { /* leave unchanged if not permitted */ }
  }, []);
  const toggleSend = useCallback(async () => {
    const paused = sendPaused === true;
    if (!paused && !window.confirm("PAUSE all outbound sending?\n\nThis fully stops the first template, AI replies, follow-ups, reminders and the pacing engine for every lead until you press Resume.")) return;
    try {
      const r = await api<{ paused: boolean }>("/ingestion/sending/" + (paused ? "resume" : "stop"), { method: "POST", body: "{}" });
      setSendPaused(!!r?.paused);
      showToast(r?.paused ? "All sending PAUSED — nothing will send" : "Sending resumed", r?.paused ? "danger" : "accent");
    } catch { showToast("Could not change sending state", "danger"); }
  }, [sendPaused, showToast]);

  // ---- New-campaign autofill ----
  // Every new campaign's message box is pre-filled with DEFAULT_FIRST_MSG and is
  // freely editable before launch. (The backend keeps its own send-path fallback.)

  // ---- Automation engine on/off (capacity pacing + fatigue guard) ----
  // Live toggle of the two runtime engine flags via the manager endpoint (Redis
  // override; no redeploy). The first-template lockdown is NEVER exposed here.
  const [engine, setEngine] = useState<{ capacity: boolean; fatigue: boolean; capSrc?: string; fatSrc?: string; ceiling?: number } | null>(null);
  const loadEngine = useCallback(async () => {
    try {
      const r = await api<{ flags?: { capacity_pacing_enabled: boolean; fatigue_enabled: boolean; capacity_pacing_source?: string; fatigue_source?: string }; capacity?: { release_ceiling?: number } }>("/sms/manager/engine-status");
      if (r?.flags) setEngine({ capacity: !!r.flags.capacity_pacing_enabled, fatigue: !!r.flags.fatigue_enabled, capSrc: r.flags.capacity_pacing_source, fatSrc: r.flags.fatigue_source, ceiling: r.capacity?.release_ceiling });
    } catch { /* hidden if not permitted (non-manager) */ }
  }, []);
  const toggleEngine = useCallback(async (name: "CAPACITY_PACING_ENABLED" | "FATIGUE_ENABLED", enabled: boolean) => {
    try {
      await api<{ enabled: boolean }>("/sms/manager/engine-flag", { method: "POST", body: JSON.stringify({ name, enabled }) });
      showToast((name === "FATIGUE_ENABLED" ? "Fatigue guard " : "Capacity pacing ") + (enabled ? "ON" : "OFF"), enabled ? "accent" : "danger");
      await loadEngine();
    } catch { showToast("Could not change engine flag (permission or network)", "danger"); }
  }, [loadEngine, showToast]);

  // ---- Campaign manager (up to 5 CSV campaigns) ----
  const [campaigns, setCampaigns] = useState<Campaign[]>([]);
  const [rate, setRate] = useState<Record<string, { leads: number; minutes: number }>>({});
  const [uploading, setUploading] = useState(false);
  // New-campaign draft (load list -> enter message -> launch).
  const [draft, setDraft] = useState<{ file: File | null; fileName: string; message: string; name: string } | null>(null);
  // Per-campaign message (UI-side copy until the list refreshes).
  const [meta, setMeta] = useState<Record<string, { message: string }>>({});
  // Which provider campaigns send through (Settings -> Texting), shown read-only.
  const [texting, setTexting] = useState<TextingStatus | null>(null);
  useEffect(() => {
    api<TextingStatus>("/voice/texting/provider").then(setTexting).catch(() => { /* not permitted */ });
  }, []);
  const activeTexting = texting?.providers.find(p => p.id === texting.active);
  // Per-campaign collapse state (UI only) — click the header to collapse/expand.
  const [collapsed, setCollapsed] = useState<Record<string, boolean>>({});
  // Per-campaign inline rename: id -> draft name while editing (undefined = not editing).
  const [renameVal, setRenameVal] = useState<Record<string, string | undefined>>({});
  const loadCampaigns = useCallback(async () => {
    try {
      const r = await api<{ campaigns: Campaign[] }>("/ingestion/campaigns?_=" + Date.now()); // cache-bust
      const list = r?.campaigns || [];
      setCampaigns(list);
      // Seed editable drip values once per campaign — don't clobber in-progress edits on the 15s refresh.
      setRate(prev => { const next = { ...prev }; for (const c of list) if (!(c.id in next)) next[c.id] = { leads: c.drip_leads, minutes: c.drip_minutes }; return next; });
    } catch { /* hidden if not permitted */ }
  }, []);
  const openDraft = useCallback(() => {
    if (campaigns.length >= 5) { showToast("Up to 5 campaigns — stop/remove one first", "danger"); return; }
    // Pre-fill with the standard default message (editable before launch).
    setDraft({ file: null, fileName: "", message: sanitizeTemplate(DEFAULT_FIRST_MSG), name: "" });
  }, [campaigns.length, showToast]);
  const launchDraft = useCallback(async () => {
    if (!draft?.file) { showToast("Load a lead list (CSV) first", "danger"); return; }
    const cleanMsg = sanitizeTemplate(draft.message).trim();
    if (!cleanMsg) { showToast("Enter the first message for this campaign", "danger"); return; }
    const fd = new FormData();
    const campName = draft.name.trim() || draft.file.name.replace(/\.csv$/i, "");
    fd.append("file", draft.file); fd.append("name", campName);
    fd.append("first_template", cleanMsg);   // per-campaign message: 160 cap, no emoji/em-dash
    setUploading(true);
    try {
      const resp = await apiUpload<{ campaign?: { id?: string } }>("/ingestion/campaigns/upload", fd);
      const id = resp?.campaign?.id;
      if (id) setMeta(m => ({ ...m, [id]: { message: cleanMsg } }));
      showToast("Campaign created: " + campName, "accent");
      setDraft(null); await loadCampaigns();
    } catch (e) { showToast((e instanceof Error && e.message) || "Upload failed", "danger"); }
    finally { setUploading(false); }
  }, [draft, loadCampaigns, showToast]);
  const campAction = useCallback(async (id: string, act: string) => {
    try {
      if (act === "rate") {
        const e = rate[id];
        const r = await api<{ message?: string }>("/ingestion/campaigns/" + id + "/drip", { method: "POST", body: JSON.stringify({ leads: e?.leads, minutes: e?.minutes }) });
        showToast(r?.message || "Rate saved", "accent");
      } else if (act === "remove") {
        if (!window.confirm("Remove this campaign and its leads?")) return;
        await api("/ingestion/campaigns/" + id, { method: "DELETE" });
        showToast("Campaign removed", "accent"); await loadCampaigns();
      } else {
        const r = await api<{ message?: string }>("/ingestion/campaigns/" + id + "/" + act, { method: "POST", body: "{}" });
        showToast(r?.message || "Done", "accent"); await loadCampaigns();
      }
    } catch { showToast("Could not " + act + " — another campaign may be running", "danger"); await loadCampaigns(); }
  }, [rate, loadCampaigns, showToast]);

  // ---- Rename a campaign (admin) — display name only; never touches leads/sending ----
  const cancelRename = useCallback((id: string) => {
    setRenameVal(p => { const n = { ...p }; delete n[id]; return n; });
  }, []);
  const saveRename = useCallback(async (id: string) => {
    const name = (renameVal[id] || "").trim();
    if (!name) { showToast("Enter a campaign name", "danger"); return; }
    try {
      const res = await api<{ message?: string }>("/ingestion/campaigns/" + id + "/rename", { method: "POST", body: JSON.stringify({ name }) });
      showToast(res?.message || "Renamed", "accent");
      setRenameVal(p => { const n = { ...p }; delete n[id]; return n; });
      await loadCampaigns();
    } catch { showToast("Could not rename (admins only)", "danger"); }
  }, [renameVal, loadCampaigns, showToast]);

  // ---- Direct to agent pool: CSV -> sms_leads QUEUED, nothing texted ----
  // Same /sms/pool endpoints as upload-leads.html. Chosen PER upload (a separate
  // button from campaigns) so a file can never be routed the wrong way by a
  // hidden global switch.
  const [poolBatches, setPoolBatches] = useState<PoolBatch[]>([]);
  const [poolBusy, setPoolBusy] = useState(false);
  const [poolConfirm, setPoolConfirm] = useState<{ file: File; rows: number } | null>(null);
  const loadPool = useCallback(async () => {
    try { const r = await api<{ batches: PoolBatch[] }>("/sms/pool/batches?_=" + Date.now()); setPoolBatches(r?.batches || []); }
    catch { /* hidden if not permitted */ }
  }, []);
  const pickPoolFile = useCallback(() => {
    const inp = document.createElement("input"); inp.type = "file"; inp.accept = ".csv,text/csv";
    inp.addEventListener("change", (e) => {
      const f = (e.target as HTMLInputElement).files?.[0]; if (!f) return;
      if (!/\.csv$/i.test(f.name)) { showToast("Please choose a .csv file", "danger"); return; }
      if (f.size > POOL_MAX_BYTES) { showToast(`That file is ${(f.size / 1048576).toFixed(1)} MB — the limit is 30 MB per upload. Split it into smaller files.`, "danger"); return; }
      const rd = new FileReader();
      rd.onload = () => {
        const lines = String(rd.result || "").split(/\r?\n/).filter(l => l.trim());
        const rows = Math.max(0, lines.length - 1);
        if (!rows) { showToast("That file has no rows under the header", "danger"); return; }
        if (rows > POOL_MAX_ROWS) { showToast(`That file has ${rows.toLocaleString()} rows — the limit is 20,000 per upload. Split it into smaller files.`, "danger"); return; }
        setPoolConfirm({ file: f, rows });
      };
      rd.readAsText(f); // whole file: the row-limit check needs the real count
    });
    inp.click();
  }, [showToast]);
  const uploadPool = useCallback(async () => {
    const c = poolConfirm; if (!c) return;
    setPoolConfirm(null); setPoolBusy(true);
    const fd = new FormData(); fd.append("file", c.file); fd.append("name", c.file.name);
    try {
      const r = await apiUpload<{ summary?: { imported: number; skipped_duplicates: number; skipped_dnc: number; failed: number } }>("/sms/pool/upload", fd);
      const sm = r?.summary; const skipped = sm ? sm.skipped_duplicates + sm.skipped_dnc + sm.failed : 0;
      showToast(`${(sm?.imported || 0).toLocaleString()} leads added to the agent pool${skipped ? ` · ${skipped} skipped` : ""}`, "accent");
    } catch (e) { showToast((e as Error)?.message || "Upload failed", "danger"); }
    finally { setPoolBusy(false); await loadPool(); }
  }, [poolConfirm, loadPool, showToast]);
  // Serving order + pause. Lists are handed out strictly top to bottom; a paused
  // list's waiting leads are out of the pool until it is resumed.
  const [dragId, setDragId] = useState<string | null>(null);
  const [overId, setOverId] = useState<string | null>(null);
  const saveOrder = useCallback(async (ids: string[]) => {
    setPoolBatches(prev => ids.map(id => prev.find(b => b.id === id)!).filter(Boolean));  // optimistic
    try { await api("/sms/pool/batches/order", { method: "PUT", body: JSON.stringify({ batch_ids: ids }) }); showToast("List order saved — the top list is handed out first", "accent"); }
    catch (e) { showToast((e as Error)?.message || "Could not reorder", "danger"); }
    await loadPool();
  }, [loadPool, showToast]);
  const moveBatch = useCallback((id: string, to: number) => {
    const ids = poolBatches.map(b => b.id).filter(x => x !== id);
    ids.splice(Math.max(0, Math.min(to, ids.length)), 0, id);
    if (ids.join() !== poolBatches.map(b => b.id).join()) saveOrder(ids);
  }, [poolBatches, saveOrder]);
  const togglePause = useCallback(async (b: PoolBatch) => {
    try {
      await api(`/sms/pool/batches/${b.id}/pause`, { method: "POST", body: JSON.stringify({ paused: !b.paused }) });
      showToast(b.paused ? `${b.name} resumed — its leads are back in the pool` : `${b.name} paused — its leads are out of the pool`, "accent");
    } catch (e) { showToast((e as Error)?.message || "Could not change the list", "danger"); }
    await loadPool();
  }, [loadPool, showToast]);

  const removePool = useCallback(async (id: string) => {
    if (!window.confirm("Remove this list from the agent pool? Leads still waiting are pulled out; anything an agent already took stays.")) return;
    try { const r = await api<{ removed?: number }>("/sms/pool/batches/" + id, { method: "DELETE" }); showToast(`Removed ${r?.removed || 0} waiting leads from the pool`, "accent"); }
    catch (e) { showToast((e as Error)?.message || "Could not remove", "danger"); }
    await loadPool();
  }, [loadPool, showToast]);

  useEffect(() => {
    loadSendState(); loadCampaigns(); loadEngine(); loadPool();
    const id = window.setInterval(() => { loadCampaigns(); loadPool(); }, 15000); // keep campaign progress/state fresh
    return () => window.clearInterval(id);
  }, [loadSendState, loadCampaigns, loadEngine, loadPool]);

  // ---- shared theme classes (match the SMS Manager glass/ink theme) ----
  const inputCls = "h-9 rounded-lg border border-hairline bg-white px-2 text-center text-sm text-ink";
  // Fixed (non-inverting) tones so buttons read correctly in dark mode too —
  // `ink` is avoided because it flips to a light shade.
  const BTN_TONE: Record<string, string> = {
    success: "bg-success", danger: "bg-danger", pending: "bg-pending", primary: "bg-accent hover:bg-accent-hover",
  };
  const btnCls = (tone: keyof typeof BTN_TONE) =>
    `inline-flex h-9 items-center justify-center gap-1.5 whitespace-nowrap rounded-lg px-4 text-sm font-semibold text-white disabled:opacity-50 ${BTN_TONE[tone]}`;
  const outlineBtn = "inline-flex h-9 items-center rounded-lg border border-hairline px-4 text-sm font-semibold text-ink-muted hover:text-ink";

  return (
    <div className="space-y-4">
      {toast && (
        <div className={`fixed bottom-6 right-6 z-[60] rounded-lg px-4 py-2 text-sm font-semibold text-white shadow-lg ${toast.tone === "danger" ? "bg-danger" : "bg-ink"}`}>{toast.msg}</div>
      )}

      {/* Global send-paused banner */}
      {sendPaused && (
        <div role="alert" className="rounded-xl border border-danger/30 bg-danger/10 px-4 py-3 text-sm font-semibold text-danger">
          All outbound sending is PAUSED — the first template, AI replies, follow-ups, reminders and the pacing engine are all stopped. Nothing will send to any lead until you press Resume.
        </div>
      )}

      {/* Automation engine on/off — shows only when the manager engine endpoint is reachable */}
      {engine && (
        <section className="glass rounded-2xl p-5">
          <div className="mb-1 flex flex-wrap items-center justify-between gap-3">
            <div>
              <div className="text-base font-semibold text-ink">Automation engine</div>
              <p className="mt-1 text-[0.8125rem] text-ink-muted">Capacity-sized pacing &amp; fatigue guard. Toggles live (no redeploy). The first-template lockdown is never affected.</p>
            </div>
            {typeof engine.ceiling === "number" && <span className="rounded-full bg-black/5 px-2.5 py-0.5 text-xs font-semibold text-ink-muted">release ceiling {engine.ceiling}/tick</span>}
          </div>
          <div className="mt-3 flex flex-col gap-2.5">
            {([
              ["Capacity pacing", "CAPACITY_PACING_ENABLED", engine.capacity, engine.capSrc, "Releases only as many leads as free licensed agents can absorb, per state."],
              ["Fatigue guard", "FATIGUE_ENABLED", engine.fatigue, engine.fatSrc, "Skips a number texted too recently (per-phone frequency cap + cooldown)."],
            ] as [string, "CAPACITY_PACING_ENABLED" | "FATIGUE_ENABLED", boolean, string | undefined, string][]).map(([label, flag, on, src, desc]) => (
              <div key={flag} className="flex items-center justify-between gap-3 rounded-xl border border-hairline-soft bg-black/5 px-4 py-3">
                <div className="min-w-0">
                  <div className="flex items-center gap-2 text-sm font-semibold text-ink">{label}
                    <span className={`rounded-full px-2 py-0.5 text-[0.62rem] font-bold uppercase ${on ? "bg-success/15 text-success" : "bg-black/10 text-ink-faint"}`}>{on ? "On" : "Off"}</span>
                    {src === "override" && <span className="text-[0.62rem] text-ink-faint">manual override</span>}
                  </div>
                  <div className="mt-0.5 text-xs text-ink-muted">{desc}</div>
                </div>
                <button type="button" role="switch" aria-checked={on} onClick={() => toggleEngine(flag, !on)}
                  className={`relative h-6 w-11 shrink-0 rounded-full transition-colors ${on ? "bg-success" : "bg-black/25"}`}>
                  <span className={`absolute top-0.5 h-5 w-5 rounded-full bg-white shadow transition-transform ${on ? "translate-x-[22px]" : "translate-x-0.5"}`} />
                </button>
              </div>
            ))}
          </div>
          <p className="mt-2.5 text-xs text-ink-faint">The master switch <code>SAME_DAY_PACING_ENABLED</code> must also be on (server env) for pacing to release — these two control the engine on top of it.</p>
        </section>
      )}

      {/* Campaigns */}
      <section className="glass rounded-2xl p-5">
        <div className="mb-1 flex flex-wrap items-center justify-between gap-3">
          <div>
            <div className="text-base font-semibold text-ink">Campaigns</div>
            <p className="mt-1 text-[0.8125rem] text-ink-muted">Upload up to 5 CSVs — each runs independently. Only one campaign sends at a time.</p>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            {/* Pause/Resume — moved here beside New campaign (same toggleSend backend, unchanged). */}
            <button type="button" onClick={toggleSend} className={`inline-flex h-9 items-center gap-2 rounded-lg px-4 text-sm font-semibold text-white ${sendPaused ? "bg-success" : "bg-danger"}`}>
              <svg viewBox="0 0 24 24" width="15" height="15" fill="currentColor"><rect x="6" y="6" width="12" height="12" rx="2" /></svg>
              {sendPaused ? "Resume sending" : "Pause sending"}
            </button>
            <button type="button" onClick={openDraft} disabled={uploading} className="inline-flex h-9 items-center rounded-lg bg-accent px-4 text-sm font-semibold text-white hover:bg-accent-hover disabled:opacity-65">+ New campaign</button>
          </div>
        </div>

        {/* New-campaign drawer (same look as the Auto Dialer's): list -> message -> launch */}
        <Drawer open={!!draft} title="New campaign" icon="💬" onClose={() => setDraft(null)}
          sub={<>Upload the list and pick the message. Texts go to the lead pool's agents when people reply YES.</>}
          footer={<>
            <button type="button" onClick={() => setDraft(null)} className={outlineBtn}>Cancel</button>
            <button type="button" onClick={launchDraft} disabled={uploading || !draft?.file || !draft?.message.trim()} className={btnCls("success")}>
              {uploading ? "Launching…" : "Launch campaign"}
            </button>
          </>}>
          {draft && (<>
            <DrawerSection icon="📄" title="The list" sub="CSV with a phone column — first name is used if present.">
              <Field label="Campaign name">
                <input value={draft.name} onChange={e => setDraft(d => (d ? { ...d, name: e.target.value } : d))} className={drawerCtl}
                  placeholder={draft.fileName ? draft.fileName.replace(/\.csv$/i, "") : "e.g. Florida renewals — Dec"} />
              </Field>
              <Field label="CSV file" required plain>
                <label className="flex cursor-pointer items-center gap-3 rounded-xl border border-dashed border-hairline bg-black/[0.03] px-3.5 py-3 text-sm hover:border-accent">
                  <span aria-hidden className="text-lg">⬆️</span>
                  <span className="min-w-0 flex-1 truncate text-ink">{draft.fileName || "Choose a .csv file"}</span>
                  {draft.file && <span className="text-xs text-ink-faint">{(draft.file.size / 1024).toFixed(0)} KB</span>}
                  <input type="file" accept=".csv,text/csv" className="hidden"
                    onChange={e => { const f = e.target.files?.[0]; if (f) setDraft(d => (d ? { ...d, file: f, fileName: f.name } : d)); }} />
                </label>
              </Field>
              <p className="text-[11px] text-ink-faint">Anyone on Do-Not-Call or already sold is never texted.</p>
            </DrawerSection>
            <DrawerSection icon="✍️" title="The message" sub="The first text everyone in this campaign gets." tone="accent2">
              {/* The approved library (same as the Auto Dialer / HealthSherpa) — pick, then edit below.
                  The library writes [Name]; this send path fills {first_name}. */}
              <TemplatePicker hsOnlyWarnings={false}
                value={draft.message.replace(/\{first_name\}/g, "[Name]")}
                onPick={t => setDraft(d => (d ? { ...d, message: sanitizeTemplate(t.replace(/\[Name\]/g, "{first_name}")) } : d))} />
              <textarea rows={4} maxLength={CAMPAIGN_TMPL_MAX} value={draft.message}
                onChange={e => setDraft(d => (d ? { ...d, message: sanitizeTemplate(e.target.value) } : d))}
                placeholder="Enter the first text this campaign sends…" className={`${drawerCtl} mt-2 resize-y leading-relaxed`} />
              <div className="mt-2 rounded-xl bg-accent/8 px-3 py-2">
                <div className="mb-1 flex items-center justify-between text-[0.65rem] font-bold uppercase tracking-wide text-ink-faint">
                  <span>Preview · Maria gets</span>
                  <span>{draft.message.length}/{CAMPAIGN_TMPL_MAX}</span>
                </div>
                <p className="whitespace-pre-wrap text-[13px] leading-relaxed text-ink">{draft.message.replace(/\{first_name\}/g, "Maria") || "—"}</p>
              </div>
              <ul className="mt-1.5 space-y-0.5 text-[11px] text-ink-faint">
                <li>{"{first_name}"} becomes each person's first name. No emoji or dashes, 160 characters max.</li>
                {draft.message && !/\bstop\b/i.test(draft.message) && (
                  <li className="font-semibold text-pending">No STOP line — add "STOP to opt out" (nothing adds it for you here).</li>
                )}
              </ul>
            </DrawerSection>
            <div className="text-xs text-ink-muted">
              Sends through <span className="font-semibold text-ink">{activeTexting?.label || "the texting provider"}</span>
              {activeTexting && !activeTexting.ready && <span className="font-semibold text-danger"> (not set up — nothing will send)</span>}
              {" "}— change it in Settings → Texting.
            </div>
          </>)}
        </Drawer>

        <div className="mt-3.5 flex flex-col gap-3">
          {campaigns.length === 0 && <div className="text-sm text-ink-muted">No campaigns yet — upload a CSV to create one.</div>}
          {campaigns.map(c => {
            const st = c.send_state;
            const badge = CAMP_BADGE[st] || CAMP_BADGE.ready;
            const r = rate[c.id] || { leads: c.drip_leads, minutes: c.drip_minutes };
            return (
              <div key={c.id} className="flex flex-col gap-3.5 rounded-xl border border-hairline-soft bg-black/5 px-4 py-4">
                <div className="flex w-full items-center justify-between gap-3">
                  {renameVal[c.id] !== undefined ? (
                    /* Inline rename (admin) — display name only; sending is untouched. */
                    <div className="flex w-full min-w-0 items-center gap-2">
                      <input autoFocus type="text" maxLength={255} value={renameVal[c.id] || ""}
                        onChange={e => setRenameVal(p => ({ ...p, [c.id]: e.target.value }))}
                        onKeyDown={e => { if (e.key === "Enter") saveRename(c.id); else if (e.key === "Escape") cancelRename(c.id); }}
                        placeholder="Campaign name"
                        className="h-8 min-w-0 flex-1 rounded-lg border border-accent/50 bg-white px-2.5 text-sm font-semibold text-ink" />
                      <button type="button" onClick={() => saveRename(c.id)} className="inline-flex h-8 shrink-0 items-center rounded-lg bg-accent px-3 text-xs font-semibold text-white hover:bg-accent-hover">Save</button>
                      <button type="button" onClick={() => cancelRename(c.id)} className="inline-flex h-8 shrink-0 items-center rounded-lg border border-hairline px-2.5 text-xs font-semibold text-ink-muted hover:text-ink">Cancel</button>
                    </div>
                  ) : (<>
                    <button type="button" onClick={() => setCollapsed(p => ({ ...p, [c.id]: !p[c.id] }))}
                      aria-expanded={!collapsed[c.id]} className="flex min-w-0 flex-1 items-center gap-2 text-left">
                      <svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round" className={`shrink-0 text-ink-faint transition-transform ${collapsed[c.id] ? "" : "rotate-90"}`}><path d="M9 6l6 6-6 6" /></svg>
                      <span className="break-words text-base font-bold text-ink">{c.name || "Campaign"}</span>
                    </button>
                    <span className="flex shrink-0 items-center gap-2">
                      <span className={`rounded-full px-2.5 py-0.5 text-xs font-bold ${badge[1]}`}>{badge[0]}</span>
                      {/* Rename (admin): inline-edit the campaign's display name. */}
                      <button type="button" onClick={() => setRenameVal(p => ({ ...p, [c.id]: c.name || "" }))} title="Rename campaign"
                        className="inline-flex h-7 items-center rounded-lg border border-hairline px-2.5 text-xs font-semibold text-ink-muted hover:text-ink">Rename</button>
                      {/* Remove beside the status badge — same delete endpoint, unchanged. */}
                      <button type="button" onClick={() => campAction(c.id, "remove")} title="Remove campaign"
                        className="inline-flex h-7 items-center rounded-lg border border-danger/30 px-2.5 text-xs font-semibold text-danger hover:bg-danger/10">Remove</button>
                    </span>
                  </>)}
                </div>
                {!collapsed[c.id] && (<>
                <div className="flex flex-wrap items-center gap-x-6 gap-y-2 border-y border-hairline-soft py-2.5">
                  {([["Leads", c.total_leads, "text-ink"], ["Sent", c.sent, "text-ink"], ["Delivered", c.delivered, "text-success"], ["Left", c.remaining, "text-ink"], ["Total yes", c.yes, "text-success"], ["Failed text", c.failed, "text-danger"]] as [string, number, string][]).map(([lab, val, col]) => (
                    <div key={lab} className="flex min-w-[58px] flex-col gap-0.5">
                      <span className="text-[0.64rem] font-bold uppercase tracking-wide text-ink-faint">{lab}</span>
                      <span className={`text-lg font-bold tabular-nums ${col}`}>{val || 0}</span>
                    </div>
                  ))}
                </div>
                {/* per-campaign message */}
                <div className="space-y-2">
                  <div className="rounded-lg border border-hairline-soft bg-white/40 px-3 py-2 text-xs text-ink-muted">
                    <span className="font-semibold text-ink-faint">Message: </span>{c.first_template || meta[c.id]?.message || "Uses the default first message"}
                  </div>
                </div>
                <div className="flex flex-wrap items-center justify-between gap-3">
                  <div className="flex items-center gap-1.5 text-[0.82rem] text-ink-muted">
                    send
                    <input type="number" min={1} max={5000} value={r.leads} onChange={e => setRate(p => ({ ...p, [c.id]: { ...r, leads: parseInt(e.target.value, 10) || 0 } }))} className={`${inputCls} w-16`} />
                    every
                    <input type="number" min={1} max={1440} value={r.minutes} onChange={e => setRate(p => ({ ...p, [c.id]: { ...r, minutes: parseInt(e.target.value, 10) || 0 } }))} className={`${inputCls} w-14`} />
                    min
                    <button type="button" onClick={() => campAction(c.id, "rate")} className={btnCls("primary")}>Save</button>
                  </div>
                  <div className="flex gap-1.5">
                    {/* Single start/stop toggle: running -> Stop; otherwise Start (resume if
                        paused, else run). Hits the same backend endpoints — unchanged. */}
                    {st === "running"
                      ? <button type="button" onClick={() => campAction(c.id, "stop")} className={btnCls("danger")}>Stop</button>
                      : <button type="button" onClick={() => campAction(c.id, st === "paused" ? "resume" : "run")} className={btnCls("success")}>Start</button>}
                  </div>
                </div>
                </>)}
              </div>
            );
          })}
        </div>
      </section>

      {/* Direct to agent pool — no SMS is ever sent for these leads */}
      <section className="glass rounded-2xl p-5">
        <div className="mb-1 flex flex-wrap items-center justify-between gap-3">
          <div>
            <div className="flex items-center gap-2 text-base font-semibold text-ink">
              Direct to agent pool
              <span className="rounded-full bg-success/15 px-2.5 py-0.5 text-[0.68rem] font-bold tracking-wide text-success">NO SMS SENT</span>
            </div>
            <p className="mt-1 text-[0.8125rem] text-ink-muted">Upload a list and it goes straight to the agent queue. Nobody is texted — agents are handed each person one at a time and call them from the details on the card.</p>
            <p className="mt-0.5 text-xs text-ink-faint">Limits: up to <b>20,000 rows</b> and <b>30 MB</b> per CSV. Needs a name and a phone column — every other column is shown to the agent.</p>
          </div>
          <button type="button" onClick={pickPoolFile} disabled={poolBusy} className="inline-flex h-9 items-center rounded-lg border-[1.5px] border-accent bg-white px-4 text-sm font-semibold text-accent hover:bg-accent/5 disabled:opacity-65">
            {poolBusy ? "Adding to pool…" : "+ Upload CSV to agent pool"}
          </button>
        </div>
        {poolBatches.length === 0 ? (
          <div className="py-2 text-[0.85rem] text-ink-faint">No lists in the pool yet — upload a CSV to hand leads straight to agents.</div>
        ) : (
          <div className="mt-2.5 space-y-2.5">
            <div className="flex flex-wrap items-center gap-x-4 gap-y-1 rounded-lg bg-black/[0.03] px-3 py-2 text-xs text-ink-muted">
              <span><b className="text-ink">Top list is handed out first</b>, one list at a time. Drag <span className="font-bold text-ink">⠿</span> or use ↑ ↓ to change the order.</span>
              <span className="inline-flex items-center gap-1"><span className="h-2 w-2 rounded-full bg-success" /> Serving now</span>
              <span className="inline-flex items-center gap-1"><span className="h-2 w-2 rounded-full bg-accent" /> Waiting its turn</span>
              <span className="inline-flex items-center gap-1"><span className="h-2 w-2 rounded-full bg-pending" /> Paused — out of the pool</span>
              <span className="text-ink-faint">Customers who replied to a campaign always come before every list.</span>
            </div>
            {poolBatches.map((b, idx) => {
              const skipped = b.skipped_duplicates + b.skipped_dnc + b.failed;
              const when = b.created_at ? new Date(b.created_at).toLocaleString([], { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }) : "";
              const stat = (label: string, val: number, cls = "text-ink", title?: string) => (
                <div className="flex min-w-[3.6rem] flex-col gap-0.5" title={title}>
                  <span className="text-[0.64rem] font-bold uppercase tracking-wide text-ink-faint">{label}</span>
                  <span className={`text-[1.05rem] font-bold tabular-nums ${cls}`}>{val || 0}</span>
                </div>
              );
              // One look tells the state: green ring + "Serving now" = agents get this
              // list right now; amber stripes + dimmed = paused (out of the pool);
              // plain accent rank = waiting its turn; grey = every lead handed out.
              const state = b.paused ? "paused" : b.serving ? "serving" : b.in_pool > 0 ? "waiting" : "done";
              const shell = {
                serving: "border-2 border-success bg-success/[0.06] shadow-[0_0_0_4px_rgba(79,130,104,0.14)]",
                waiting: "border border-hairline-soft bg-white/40",
                paused: "border-2 border-dashed border-pending/70 bg-[repeating-linear-gradient(135deg,rgba(156,120,66,0.09)_0_10px,transparent_10px_20px)]",
                done: "border border-hairline-soft bg-black/[0.02] opacity-70",
              }[state];
              const rankCls = {
                serving: "bg-success text-white", waiting: "bg-accent text-white",
                paused: "bg-pending/20 text-pending", done: "bg-black/10 text-ink-muted",
              }[state];
              return (
                <div key={b.id}
                  draggable
                  onDragStart={(e) => { setDragId(b.id); e.dataTransfer.effectAllowed = "move"; }}
                  onDragOver={(e) => { if (dragId && dragId !== b.id) { e.preventDefault(); setOverId(b.id); } }}
                  onDragLeave={() => setOverId(o => (o === b.id ? null : o))}
                  onDrop={(e) => { e.preventDefault(); if (dragId && dragId !== b.id) moveBatch(dragId, idx); setDragId(null); setOverId(null); }}
                  onDragEnd={() => { setDragId(null); setOverId(null); }}
                  className={`relative rounded-xl p-4 transition-all ${shell} ${dragId === b.id ? "scale-[0.99] opacity-50" : ""} ${overId === b.id ? "ring-2 ring-accent ring-offset-2" : ""}`}>
                  <div className="flex flex-wrap items-center justify-between gap-3">
                    <div className="flex min-w-0 items-center gap-3">
                      <span className="cursor-grab select-none text-lg leading-none text-ink-faint active:cursor-grabbing" title="Drag to change the order">⠿</span>
                      <span className={`flex h-9 w-9 shrink-0 items-center justify-center rounded-full text-sm font-extrabold tabular-nums ${rankCls}`} title={`Position ${idx + 1} in the serving order`}>{idx + 1}</span>
                      <div className="min-w-0">
                        <div className={`truncate text-[0.95rem] font-bold ${b.paused ? "text-ink-muted line-through decoration-pending/60" : "text-ink"}`}>{b.name}</div>
                        <div className="text-xs text-ink-faint">Uploaded {when}</div>
                      </div>
                    </div>
                    <div className="flex flex-wrap items-center gap-2">
                      {state === "serving" && (
                        <span className="inline-flex items-center gap-1.5 rounded-full bg-success px-3 py-1 text-xs font-bold text-white">
                          <span className="relative flex h-2 w-2"><span className="absolute inline-flex h-full w-full animate-ping rounded-full bg-white opacity-75" /><span className="relative inline-flex h-2 w-2 rounded-full bg-white" /></span>
                          Serving now · {b.in_pool} waiting
                        </span>
                      )}
                      {state === "waiting" && <span className="rounded-full bg-accent/12 px-3 py-1 text-xs font-bold text-accent">Up next · {b.in_pool} waiting</span>}
                      {state === "paused" && <span className="rounded-full bg-pending px-3 py-1 text-xs font-bold text-white">⏸ Paused · {b.in_pool} held out of pool</span>}
                      {state === "done" && <span className="rounded-full bg-black/5 px-3 py-1 text-xs font-bold text-ink-muted">All handed out</span>}
                      <div className="flex overflow-hidden rounded-lg border border-hairline">
                        <button type="button" disabled={idx === 0} onClick={() => moveBatch(b.id, idx - 1)} className="h-8 w-8 text-sm font-bold text-ink-muted hover:bg-black/5 hover:text-ink disabled:opacity-30" title="Move up (served sooner)" aria-label="Move up">↑</button>
                        <button type="button" disabled={idx === poolBatches.length - 1} onClick={() => moveBatch(b.id, idx + 1)} className="h-8 w-8 border-l border-hairline text-sm font-bold text-ink-muted hover:bg-black/5 hover:text-ink disabled:opacity-30" title="Move down (served later)" aria-label="Move down">↓</button>
                      </div>
                      <button type="button" onClick={() => togglePause(b)}
                        className={b.paused
                          ? "h-8 rounded-lg bg-success px-3.5 text-[0.8rem] font-semibold text-white hover:opacity-90"
                          : "h-8 rounded-lg border-[1.5px] border-pending px-3.5 text-[0.8rem] font-semibold text-pending hover:bg-pending/10"}
                        title={b.paused ? "Put this list's waiting leads back in the pool" : "Take this list's waiting leads out of the pool (nothing is deleted)"}>
                        {b.paused ? "▶ Resume" : "⏸ Pause"}
                      </button>
                    </div>
                  </div>
                  <div className={`my-3 flex flex-wrap items-center gap-5 border-y border-hairline-soft py-2.5 ${b.paused ? "opacity-60" : ""}`}>
                    {stat("Rows", b.total_rows)}
                    {stat("Added", b.imported, "text-success")}
                    {stat("In pool", b.in_pool)}
                    {stat("Working", b.working, "text-pending")}
                    {stat("Done", b.done)}
                    {stat("Appts", b.appointments, "text-success")}
                    {stat("Sales", b.sales, "text-success")}
                    {stat("Skipped", skipped, skipped ? "text-danger" : "text-ink-faint", `${b.skipped_duplicates} already in pool, already worked or duplicate · ${b.skipped_dnc} Do-Not-Call · ${b.failed} no usable name/phone`)}
                  </div>
                  <div className="flex flex-wrap items-center justify-between gap-3">
                    <div className="min-w-0 flex-1 text-xs text-ink-muted">
                      {b.columns?.length ? <>Agent card shows: {b.columns.map(c => <span key={c} className="mr-1 inline-block rounded-md bg-black/5 px-2 py-0.5 text-[0.7rem] font-semibold text-ink-muted">{c}</span>)}</> : "Name, phone and address only"}
                    </div>
                    <button type="button" onClick={() => removePool(b.id)} className="h-8 rounded-lg bg-black/40 px-3.5 text-[0.8rem] font-semibold text-white hover:bg-black/55" title="Pull the un-worked leads of this list back out of the pool">Remove from pool</button>
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </section>

      {/* Confirm before a list goes to the pool — the one place the admin picks "no SMS" for THIS file. */}
      {poolConfirm && (
        <div className="fixed inset-0 z-[9600] flex items-center justify-center bg-black/45 p-4" onClick={() => setPoolConfirm(null)}>
          <div className="glass w-full max-w-md rounded-2xl bg-white p-5" role="dialog" aria-modal="true" onClick={e => e.stopPropagation()}>
            <h3 className="text-lg font-bold text-ink">Add {poolConfirm.rows.toLocaleString()} leads to the agent pool?</h3>
            <div className="mb-3 break-all text-xs text-ink-muted">{poolConfirm.file.name} · {(poolConfirm.file.size / 1024).toFixed(poolConfirm.file.size < 10240 ? 1 : 0)} KB</div>
            <ul className="mb-4 ml-4 list-disc space-y-1 text-sm text-ink-soft">
              <li><b>No text messages will be sent.</b></li>
              <li>Agents get these leads one at a time, after anyone who has replied to a campaign. The list joins at the <b>bottom</b> of the order — move it up or pause others to serve it sooner.</li>
              <li>Numbers on the Do-Not-Call list, numbers already in the pool and customers an agent already worked are skipped.</li>
              <li>You can remove the whole list from the pool later in one click.</li>
            </ul>
            <div className="flex justify-end gap-2">
              <button type="button" onClick={() => setPoolConfirm(null)} className="rounded-lg border border-hairline px-3 py-2 text-sm font-medium text-ink-muted hover:text-ink">Cancel</button>
              <button type="button" onClick={uploadPool} className="rounded-lg bg-accent px-4 py-2 text-sm font-semibold text-white hover:bg-accent-hover">Yes, add to pool</button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
