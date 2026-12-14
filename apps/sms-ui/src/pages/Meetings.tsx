/* Meetings (Stan, 2026-12-03) — Zoom only since 2026-12-12: the server creates the meeting on our
 * Zoom account and people join it right here (components/ZoomRoom.tsx, ?join=<id>). Older meetings
 * made with a Google Meet link still show, open in a new tab and keep their link when edited. super_admin manages, everyone else
 * sees the meetings they are invited to. The reminder popup is apps/frontendall/meeting-reminder.js. */
import { useCallback, useEffect, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { api } from "../lib/api";
import { canSeeQueue, canSeeTraining } from "../lib/auth";
import { getSocket } from "../lib/socket";
import { Drawer, Field, drawerCtl } from "../components/Drawer";
import { joinMeeting, useLiveMeeting } from "../lib/liveMeeting";
import DateTimePicker from "../components/DateTimePicker";
import { useConfirm, type ConfirmOpts } from "../components/hs/ui";

type Meeting = {
  id: string; title: string; notes: string | null; link: string; starts_at: string; minutes: number;
  provider: "meet" | "zoom"; join_url: string;
  host: string; everyone: boolean; past: boolean; live: boolean;
  user_ids?: string[] | null; people?: string[];
};
type List = { can_manage: boolean; zoom_ready?: boolean; upcoming: Meeting[]; past: Meeting[] };
type Person = { id: string; name: string; role: string };
type Form = { provider: "meet" | "zoom"; title: string; link: string; start: string; minutes: number; notes: string; everyone: boolean; ids: string[] };

const btnCls = "rounded-lg bg-accent px-3 py-1.5 text-xs font-bold text-white disabled:opacity-50";
const btnGhost = "rounded-lg border border-hairline px-3 py-1.5 text-xs font-semibold text-ink-muted hover:bg-black/5 hover:text-ink disabled:opacity-50";
const LENGTHS = [15, 30, 45, 60, 90, 120, 180];
const DEFAULT_LENGTH = 60;   // length is optional; not picked = this (reminders + Zoom need an end)

/** A Date as the value of <input type="datetime-local"> (the viewer's own time). */
function localInput(d: Date): string {
  return new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
}
function blank(): Form {
  const d = new Date();
  d.setHours(d.getHours() + 1, 0, 0, 0);
  return { provider: "zoom", title: "", link: "", start: localInput(d), minutes: 0, notes: "", everyone: true, ids: [] };
}
function when(m: Meeting): string {
  const d = new Date(m.starts_at);
  const tomorrow = new Date();
  tomorrow.setDate(tomorrow.getDate() + 1);
  const day = d.toDateString() === new Date().toDateString() ? "Today"
    : d.toDateString() === tomorrow.toDateString() ? "Tomorrow"
    : d.toLocaleDateString([], { weekday: "short", month: "short", day: "numeric" });
  return `${day}, ${d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit", timeZoneName: "short" })}`;
}
const clock = (d: Date) => d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
/** "7:06 – 8:06 PM GMT+5:30" */
function range(m: Meeting): string {
  const a = new Date(m.starts_at), b = new Date(a.getTime() + m.minutes * 60000);
  const tz = a.toLocaleTimeString([], { timeZoneName: "short" }).split(" ").pop();
  return `${clock(a)} – ${clock(b)} ${tz}`;
}
function length(min: number): string {
  return min < 60 ? `${min} min` : min % 60 ? `${Math.floor(min / 60)} h ${min % 60} min` : `${min / 60} h`;
}
function span(ms: number): string {
  const min = Math.max(1, Math.round(ms / 60000));
  if (min < 60) return `${min} min`;
  const h = Math.floor(min / 60);
  if (h < 24) return min % 60 ? `${h} h ${min % 60} min` : `${h} h`;
  const d = Math.round(h / 24);
  return `${d} day${d === 1 ? "" : "s"}`;
}
function startsIn(m: Meeting, now: number): string {
  const ms = new Date(m.starts_at).getTime() - now;
  return ms <= 0 ? "Starting" : `Starts in ${span(ms)}`;
}
function endsIn(m: Meeting, now: number): string {
  const ms = new Date(m.starts_at).getTime() + m.minutes * 60000 - now;
  return ms > 0 ? `ends in ${span(ms)}` : "running over time";
}
function Avatar({ name, light = false }: { name: string; light?: boolean }) {
  const ini = name.split(/\s+/).filter(Boolean).slice(0, 2).map((w) => w[0]).join("").toUpperCase();
  return (
    <span className={`inline-flex h-6 w-6 items-center justify-center rounded-full text-[10px] font-bold ${
      light ? "bg-white/25 text-white" : "bg-accent/15 text-accent"}`}>{ini || "?"}</span>
  );
}

/** The server's own message when it sent one. */
function reason(e: unknown): string {
  const text = e instanceof Error ? e.message : "";
  try {
    const d = JSON.parse(text.slice(text.indexOf("{"))).detail;
    if (typeof d === "string") return d;
    if (d?.[0]?.msg) return String(d[0].msg).replace(/^Value error, /, "");
  } catch { /* not JSON */ }
  return "Something went wrong. Try again.";
}

export default function Meetings() {
  const [list, setList] = useState<List | null>(null);
  const [err, setErr] = useState("");
  const [people, setPeople] = useState<Person[]>([]);
  const [open, setOpen] = useState(false);
  const [editing, setEditing] = useState<Meeting | null>(null);
  const [f, setF] = useState<Form>(blank);
  const [formErr, setFormErr] = useState("");
  const [q, setQ] = useState("");
  const [busy, setBusy] = useState(false);
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => { const iv = window.setInterval(() => setNow(Date.now()), 30000); return () => window.clearInterval(iv); }, []);
  const [params, setParams] = useSearchParams();
  // The meeting window lives in PortalShell (components/LiveMeeting.tsx) so it survives
  // moving to other screens. ?join=<id> (reminder cards, links) just starts it.
  const joining = useLiveMeeting();
  const asked = params.get("join");
  useEffect(() => {
    if (!asked) return;
    joinMeeting(asked);
    setParams({}, { replace: true });
  }, [asked, setParams]);

  const load = useCallback(() => {
    api<List>("/meetings")
      .then((r) => { setList(r); setErr(""); })
      .catch(() => setErr("Couldn't load meetings. Trying again soon."));
  }, []);
  useEffect(() => {
    load();
    const iv = window.setInterval(load, 30000);
    const s = getSocket();
    const onMsg = (d: { kind?: string } | null) => { if (d?.kind === "meeting") load(); };
    s.on("inapp_message", onMsg);
    return () => { window.clearInterval(iv); s.off("inapp_message", onMsg); };
  }, [load]);

  const manage = !!list?.can_manage;

  const show = (m: Meeting | null) => {
    setEditing(m);
    setF(m ? { provider: m.provider, title: m.title, link: m.link, start: localInput(new Date(m.starts_at)), minutes: m.minutes,
               notes: m.notes || "", everyone: m.everyone, ids: m.user_ids || [] } : blank());
    setFormErr(""); setQ(""); setOpen(true);
    api<Person[]>("/meetings/people").then(setPeople)
      .catch(() => setFormErr("Couldn't load the list of people. Close this and try again."));
  };

  const zoomForm = f.provider === "zoom";
  const valid = !!f.title.trim() && (zoomForm || !!f.link.trim()) && !!f.start && (f.everyone || f.ids.length > 0);
  const save = async () => {
    setBusy(true);
    // Time not touched: send the stored one back, so nobody is told it changed.
    const same = editing && f.start === localInput(new Date(editing.starts_at));
    const body = JSON.stringify({
      provider: f.provider, title: f.title, link: zoomForm ? "" : f.link, notes: f.notes, minutes: f.minutes || DEFAULT_LENGTH,
      starts_at: same ? editing.starts_at : new Date(f.start).toISOString(),
      user_ids: f.everyone ? null : f.ids,
    });
    try {
      await api(editing ? `/meetings/${editing.id}` : "/meetings", { method: editing ? "PUT" : "POST", body });
      setOpen(false);
      load();
    } catch (e) {
      setFormErr(reason(e));
    } finally {
      setBusy(false);
    }
  };

  const [confirm, confirmEl] = useConfirm();
  const act = async (path: string, method: string, ask: ConfirmOpts) => {
    if ((await confirm(ask)) !== true) return;
    setBusy(true);
    try {
      await api(path, { method });
      load();
    } catch (e) {
      setErr(reason(e));
    } finally {
      setBusy(false);
    }
  };

  const toggle = (id: string) =>
    setF((p) => ({ ...p, ids: p.ids.includes(id) ? p.ids.filter((x) => x !== id) : [...p.ids, id] }));
  const found = people.filter((p) => p.name.toLowerCase().includes(q.trim().toLowerCase()));

  const join = (m: Meeting) => m.provider === "zoom"
    ? <button className={`${btnCls} px-4 py-2`} disabled={joining === m.id}
              onClick={() => joinMeeting(m.id)}>{joining === m.id ? "In meeting" : "Join meeting"}</button>
    : <a className={`${btnCls} px-4 py-2`} href={m.link} target="_blank" rel="noopener noreferrer">Join meeting</a>;

  const adminActions = (m: Meeting, light = false) => {
    if (!manage) return null;
    const cls = light
      ? "rounded-lg bg-white/15 px-3 py-1.5 text-xs font-semibold text-white hover:bg-white/25 disabled:opacity-50"
      : btnGhost;
    return (
      <>
        {!m.past && <button className={cls} disabled={busy} onClick={() => show(m)}>Edit</button>}
        {m.live && (
          <button className={cls} disabled={busy}
                  onClick={() => act(`/meetings/${m.id}/done`, "POST", {
                    title: `Mark "${m.title}" as done?`, icon: "✅", confirmLabel: "Mark done",
                    points: ["It moves to Past and the reminder cards go away.",
                             "Anyone still in the Zoom call can stay; nobody is removed."],
                  })}>Mark done</button>
        )}
        <button className={cls} disabled={busy}
                onClick={() => act(`/meetings/${m.id}`, "DELETE", m.past ? {
                  title: `Remove "${m.title}"?`, tone: "danger", confirmLabel: "Remove",
                  body: "It's taken off the Past list. Nobody is told.",
                } : {
                  title: `Cancel "${m.title}"?`, tone: "danger", icon: "🚫",
                  confirmLabel: "Cancel meeting", cancelLabel: "Keep it",
                  points: ["Everyone invited gets a notification that it's cancelled.",
                           "The Zoom meeting is deleted, so its link stops working."],
                  note: "This can't be undone. To change the time instead, use Edit.",
                })}>
          {m.past ? "Remove" : "Cancel"}
        </button>
      </>
    );
  };

  const invited = (m: Meeting) => m.everyone ? "Everyone" : manage
    ? `${(m.people || []).length} ${(m.people || []).length === 1 ? "person" : "people"}` : "You";

  /* A meeting running now: the big card at the top. */
  const liveCard = (m: Meeting) => (
    <div key={m.id} className="relative overflow-hidden rounded-2xl bg-gradient-to-br from-accent to-accent2 p-5 text-white shadow-lg">
      <div className="pointer-events-none absolute -right-10 -top-10 h-40 w-40 rounded-full bg-white/10" />
      <div className="pointer-events-none absolute -bottom-12 right-24 h-32 w-32 rounded-full bg-white/5" />
      <div className="relative flex flex-wrap items-center justify-between gap-4">
        <div className="min-w-0">
          <div className="mb-1 flex items-center gap-2 text-[11px] font-bold uppercase tracking-wider text-white/90">
            <span className="relative flex h-2.5 w-2.5">
              <span className="absolute inline-flex h-full w-full animate-ping rounded-full bg-red-400 opacity-75" />
              <span className="relative inline-flex h-2.5 w-2.5 rounded-full bg-red-500" />
            </span>
            Live now
          </div>
          <h3 className="text-xl font-extrabold [overflow-wrap:anywhere]">{m.title}</h3>
          <p className="mt-0.5 text-sm text-white/85">
            {range(m)} · {endsIn(m, now)}
          </p>
          <div className="mt-3 flex flex-wrap items-center gap-2 text-xs text-white/85">
            {m.host && <span className="flex items-center gap-1.5"><Avatar name={m.host} light /> Hosted by {m.host}</span>}
            <span className="rounded-full bg-white/15 px-2 py-0.5">👥 {invited(m)}</span>
          </div>
        </div>
        <div className="flex w-full flex-col items-stretch gap-2 sm:w-auto sm:items-end">
          {m.provider === "zoom" ? (
            <button className="rounded-xl bg-white px-5 py-2.5 text-sm font-extrabold text-accent shadow-md transition hover:scale-[1.03] disabled:opacity-60"
                    disabled={joining === m.id} onClick={() => joinMeeting(m.id)}>
              {joining === m.id ? "You're in" : "Join now →"}
            </button>
          ) : (
            <a className="rounded-xl bg-white px-5 py-2.5 text-sm font-extrabold text-accent shadow-md"
               href={m.link} target="_blank" rel="noopener noreferrer">Join now →</a>
          )}
          <div className="flex gap-1.5">{adminActions(m, true)}</div>
        </div>
      </div>
      {m.notes && <p className="relative mt-3 whitespace-pre-wrap rounded-lg bg-white/10 px-3 py-2 text-xs text-white/90 [overflow-wrap:anywhere]">{m.notes}</p>}
    </div>
  );

  /* An upcoming meeting: date tile, time, countdown, host. */
  const card = (m: Meeting) => {
    const d = new Date(m.starts_at);
    const soon = d.getTime() - now < 60 * 60000;
    return (
      <li key={m.id} className="group flex flex-wrap items-center gap-4 rounded-2xl border border-hairline bg-white/70 p-4 shadow-sm transition hover:-translate-y-0.5 hover:border-accent/30 hover:shadow-md">
        <div className="flex w-16 shrink-0 flex-col items-center overflow-hidden rounded-xl border border-hairline bg-white text-center shadow-sm">
          <div className="w-full bg-accent py-0.5 text-[10px] font-bold uppercase tracking-wider text-white">
            {d.toLocaleDateString([], { month: "short" })}
          </div>
          <div className="pt-1 text-2xl font-extrabold leading-none text-ink">{d.getDate()}</div>
          <div className="pb-1.5 text-[10px] font-semibold uppercase text-ink-muted">{d.toLocaleDateString([], { weekday: "short" })}</div>
        </div>
        <div className="min-w-0 flex-1 basis-56">
          <div className="flex flex-wrap items-center gap-2">
            <h3 className="text-base font-bold text-ink [overflow-wrap:anywhere]">{m.title}</h3>
            <span className={`rounded-full px-2 py-0.5 text-[11px] font-bold ${soon ? "bg-amber-500/15 text-amber-700" : "bg-accent/10 text-accent"}`}>
              {startsIn(m, now)}
            </span>
          </div>
          <p className="mt-0.5 text-sm text-ink-soft">🕒 {range(m)} <span className="text-ink-faint">· {length(m.minutes)}</span></p>
          <div className="mt-2 flex flex-wrap items-center gap-2 text-xs text-ink-muted">
            {m.host && <span className="flex items-center gap-1.5"><Avatar name={m.host} /> {m.host}</span>}
            <span className="rounded-full bg-black/5 px-2 py-0.5" title={manage && !m.everyone ? (m.people || []).join(", ") : undefined}>
              👥 {invited(m)}
            </span>
          </div>
          {m.notes && <p className="mt-2 line-clamp-2 whitespace-pre-wrap text-xs text-ink-soft [overflow-wrap:anywhere]">{m.notes}</p>}
        </div>
        <div className="flex flex-wrap items-center gap-1.5">
          {adminActions(m)}
          {join(m)}
        </div>
      </li>
    );
  };

  const pastRow = (m: Meeting) => (
    <li key={m.id} className="flex flex-wrap items-center gap-3 py-2.5">
      <span className="flex h-7 w-7 shrink-0 items-center justify-center rounded-full bg-success/15 text-xs font-bold text-success">✓</span>
      <div className="min-w-0 flex-1">
        <div className="truncate text-sm font-semibold text-ink-soft">{m.title}</div>
        <div className="text-xs text-ink-faint">{when(m)} · {length(m.minutes)}{m.host && ` · ${m.host}`}</div>
      </div>
      {adminActions(m)}
    </li>
  );

  const live = list?.upcoming.filter((m) => m.live) || [];
  const later = list?.upcoming.filter((m) => !m.live) || [];

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-center gap-3">
          <div className="flex h-11 w-11 items-center justify-center rounded-2xl bg-gradient-to-br from-accent to-accent2 text-xl shadow-md">📹</div>
          <div>
            <h1 className="text-2xl font-extrabold text-ink">Meetings</h1>
            <p className="text-xs text-ink-muted">Join right here in the portal · times in your time zone</p>
          </div>
        </div>
        <div className="flex items-center gap-2">
          {list && (
            <div className="hidden items-center gap-1.5 sm:flex">
              {!!live.length && <span className="rounded-full bg-red-500/10 px-2.5 py-1 text-xs font-bold text-red-600">● {live.length} live</span>}
              <span className="rounded-full bg-accent/10 px-2.5 py-1 text-xs font-bold text-accent">{later.length} upcoming</span>
            </div>
          )}
          {manage && (
            <button className="rounded-xl bg-accent px-4 py-2 text-sm font-bold text-white shadow-md transition hover:bg-accent-hover hover:shadow-lg"
                    onClick={() => show(null)}>+ New meeting</button>
          )}
        </div>
      </div>

      {err && (
        <div role="alert" className="rounded-lg border border-danger/30 bg-danger/10 px-3 py-2 text-xs font-semibold text-danger">{err}</div>
      )}

      {canSeeQueue() && !!list?.upcoming.length && (
        <div className="flex items-center gap-2 rounded-xl border border-accent/20 bg-accent/5 px-3 py-2 text-xs text-ink-soft">
          <span className="text-base">💡</span>
          <span>Before you join, finish your call and go Offline in{" "}
            <Link className="font-semibold text-ink underline" to="/queue">Lead Manager</Link>, so no calls or leads come in.</span>
        </div>
      )}


      {live.map(liveCard)}

      <section>
        <h2 className="mb-2 text-xs font-bold uppercase tracking-wider text-ink-faint">Upcoming</h2>
        {!list ? (
          <div className="space-y-2">
            {[0, 1].map((i) => <div key={i} className="h-24 animate-pulse rounded-2xl bg-white/50" />)}
          </div>
        ) : later.length ? (
          <ul className="space-y-2.5">{later.map(card)}</ul>
        ) : (
          <div className="flex flex-col items-center rounded-2xl border border-dashed border-hairline bg-white/40 px-4 py-10 text-center">
            <div className="mb-3 flex h-14 w-14 items-center justify-center rounded-full bg-accent/10 text-2xl">🗓️</div>
            <p className="text-sm font-bold text-ink">{live.length ? "Nothing else planned" : "No meetings planned"}</p>
            <p className="mt-0.5 text-xs text-ink-muted">
              {manage ? "Schedule one and everyone invited gets a reminder." : "You'll get a notification when you're invited."}
            </p>
            {manage && <button className={`${btnCls} mt-4 px-4 py-2`} onClick={() => show(null)}>+ New meeting</button>}
          </div>
        )}
      </section>

      {!!list?.past.length && (
        <section className="glass rounded-2xl p-4">
          <div className="flex flex-wrap items-baseline justify-between gap-2">
            <h2 className="text-xs font-bold uppercase tracking-wider text-ink-faint">Past</h2>
            {canSeeTraining() && (
              <p className="text-xs text-ink-muted">
                {manage ? "Recorded it? Add the video to " : "Recordings, when there are any, are in "}
                <Link className="font-semibold text-ink underline" to="/training">Training</Link>.
              </p>
            )}
          </div>
          <ul className="mt-1 divide-y divide-hairline-soft">{list.past.map(pastRow)}</ul>
        </section>
      )}

      <Drawer
        open={open} icon="📹" onClose={() => setOpen(false)}
        title={editing ? "Edit meeting" : "New meeting"}
        sub={editing ? "Invited people are told if the time or the link changes." : "Invited people get a notification now and a reminder 10 minutes before."}
        footer={
          <>
            <button className={btnGhost} onClick={() => setOpen(false)}>Close</button>
            <button className={btnCls} disabled={busy || !valid} onClick={save}>
              {busy ? "Saving…" : editing ? "Save changes" : "Create meeting"}
            </button>
          </>
        }
      >
        {formErr && (
          <div role="alert" className="rounded-lg border border-danger/30 bg-danger/10 px-3 py-2 text-xs font-semibold text-danger">{formErr}</div>
        )}
        <Field label="Title" required>
          <input className={drawerCtl} maxLength={160} placeholder="e.g. Monday training" value={f.title}
                 onChange={(e) => setF({ ...f, title: e.target.value })} />
        </Field>
        {!zoomForm ? (
          /* Older meetings made with a Google Meet link keep their link. */
          <Field label="Google Meet link" required>
            <input className={drawerCtl} placeholder="https://meet.google.com/abc-defg-hij" value={f.link}
                   onChange={(e) => setF({ ...f, link: e.target.value })} />
          </Field>
        ) : !editing && list && !list.zoom_ready ? (
          <div role="alert" className="rounded-lg border border-danger/30 bg-danger/10 px-3 py-2 text-xs font-semibold text-danger">
            Zoom isn't set up on the server yet, so meetings can't be created.
          </div>
        ) : null}
        <Field label="Date and time" required plain>
          <DateTimePicker value={f.start} onChange={(v) => setF((p) => ({ ...p, start: v }))} />
        </Field>
        <Field label="Length (optional)" plain
               hint={!f.minutes ? `Not set: counted as ${DEFAULT_LENGTH} min. Tap again to clear.`
                 : zoomForm ? (f.minutes > 40 ? "Free Zoom ends at 40 min" : undefined)
                 : f.minutes > 60 ? "Free Google Meet ends at 60 min" : undefined}>
          <div className="flex gap-1.5 overflow-x-auto pb-1 [scrollbar-width:thin]" role="radiogroup" aria-label="Length">
            {(LENGTHS.includes(f.minutes) || !f.minutes ? LENGTHS : [...LENGTHS, f.minutes].sort((a, b) => a - b)).map((n) => (
              <button key={n} type="button" role="radio" aria-checked={f.minutes === n}
                      className={`shrink-0 ${f.minutes === n ? btnCls : btnGhost}`}
                      onClick={() => setF((p) => ({ ...p, minutes: p.minutes === n ? 0 : n }))}>
                {n < 60 ? `${n} min` : n % 60 ? `${Math.floor(n / 60)} h ${n % 60}` : `${n / 60} h`}
              </button>
            ))}
          </div>
        </Field>
        <Field label="Who is invited" required plain>
          <div className="flex gap-2" role="radiogroup" aria-label="Who is invited">
            {([[true, "Everyone"], [false, "Selected people"]] as const).map(([v, label]) => (
              <button key={label} type="button" role="radio" aria-checked={f.everyone === v}
                      className={`flex-1 ${f.everyone === v ? btnCls : btnGhost}`}
                      onClick={() => setF({ ...f, everyone: v })}>{label}</button>
            ))}
          </div>
          {!f.everyone && (
            <div className="mt-2 rounded-xl border border-hairline p-2">
              <input className={drawerCtl} placeholder="Search people" aria-label="Search people" value={q}
                     onChange={(e) => setQ(e.target.value)} />
              <div className="mt-2 max-h-52 overflow-y-auto">
                {found.map((p) => (
                  <label key={p.id} className="flex cursor-pointer items-center gap-2 rounded-lg px-2 py-1.5 text-sm text-ink hover:bg-black/5">
                    <input type="checkbox" checked={f.ids.includes(p.id)} onChange={() => toggle(p.id)} />
                    {p.name}
                    <span className="ml-auto text-[11px] text-ink-faint">{p.role.replace(/_/g, " ")}</span>
                  </label>
                ))}
              </div>
              <p className="px-2 pt-1 text-[11px] text-ink-faint">{f.ids.length} selected</p>
            </div>
          )}
        </Field>
        <Field label="Notes">
          <textarea className={drawerCtl} rows={3} maxLength={2000} placeholder="Optional" value={f.notes}
                    onChange={(e) => setF({ ...f, notes: e.target.value })} />
        </Field>
      </Drawer>
      {confirmEl}
    </div>
  );
}
