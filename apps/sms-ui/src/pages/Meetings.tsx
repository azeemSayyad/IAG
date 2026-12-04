/* Meetings on Google Meet (Stan, 2026-12-03). The portal keeps the link, the time and
 * who is invited; the video opens in Google Meet. super_admin manages, everyone else
 * sees the meetings they are invited to. The reminder popup is apps/frontendall/meeting-reminder.js. */
import { useCallback, useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { api } from "../lib/api";
import { canSeeQueue, canSeeTraining } from "../lib/auth";
import { getSocket } from "../lib/socket";
import { Drawer, Field, drawerCtl } from "../components/Drawer";

type Meeting = {
  id: string; title: string; notes: string | null; link: string; starts_at: string; minutes: number;
  host: string; everyone: boolean; past: boolean; live: boolean;
  user_ids?: string[] | null; people?: string[];
};
type List = { can_manage: boolean; upcoming: Meeting[]; past: Meeting[] };
type Person = { id: string; name: string; role: string };
type Form = { title: string; link: string; start: string; minutes: number; notes: string; everyone: boolean; ids: string[] };

const btnCls = "rounded-lg bg-accent px-3 py-1.5 text-xs font-bold text-white disabled:opacity-50";
const btnGhost = "rounded-lg border border-hairline px-3 py-1.5 text-xs font-semibold text-ink-muted hover:bg-black/5 hover:text-ink disabled:opacity-50";
const LENGTHS = [15, 30, 45, 60, 90, 120, 180];

/** A Date as the value of <input type="datetime-local"> (the viewer's own time). */
function localInput(d: Date): string {
  return new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
}
function blank(): Form {
  const d = new Date();
  d.setHours(d.getHours() + 1, 0, 0, 0);
  return { title: "", link: "", start: localInput(d), minutes: 60, notes: "", everyone: true, ids: [] };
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
    setF(m ? { title: m.title, link: m.link, start: localInput(new Date(m.starts_at)), minutes: m.minutes,
               notes: m.notes || "", everyone: m.everyone, ids: m.user_ids || [] } : blank());
    setFormErr(""); setQ(""); setOpen(true);
    api<Person[]>("/meetings/people").then(setPeople)
      .catch(() => setFormErr("Couldn't load the list of people. Close this and try again."));
  };

  const valid = !!f.title.trim() && !!f.link.trim() && !!f.start && (f.everyone || f.ids.length > 0);
  const save = async () => {
    setBusy(true);
    // Time not touched: send the stored one back, so nobody is told it changed.
    const same = editing && f.start === localInput(new Date(editing.starts_at));
    const body = JSON.stringify({
      title: f.title, link: f.link, notes: f.notes, minutes: f.minutes,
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

  const act = async (path: string, method: string, ask: string) => {
    if (!window.confirm(ask)) return;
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

  const row = (m: Meeting) => (
    <li key={m.id} className="flex flex-wrap items-center gap-x-4 gap-y-2 py-3">
      <div className="min-w-0 flex-1 basis-60">
        <div className="flex items-center gap-2">
          <span className="text-sm font-bold text-ink [overflow-wrap:anywhere]">{m.title}</span>
          {m.live && <span className="rounded-full bg-success/15 px-2 py-0.5 text-[11px] font-bold text-success">Now</span>}
        </div>
        <div className="text-xs text-ink-muted">
          {when(m)} · {m.minutes} min{m.host && ` · Host: ${m.host}`}
        </div>
        {manage && (
          <div className="text-xs text-ink-faint">
            Invited: {m.everyone ? "Everyone" : (m.people || []).join(", ")}
          </div>
        )}
        {m.notes && <p className="mt-1 whitespace-pre-wrap text-xs text-ink-soft [overflow-wrap:anywhere]">{m.notes}</p>}
      </div>
      <div className="flex flex-wrap items-center gap-1.5">
        {manage && !m.past && <button className={btnGhost} disabled={busy} onClick={() => show(m)}>Edit</button>}
        {manage && m.live && (
          <button className={btnGhost} disabled={busy}
                  onClick={() => act(`/meetings/${m.id}/done`, "POST", `Mark "${m.title}" as done?`)}>Mark done</button>
        )}
        {manage && (
          <button className={btnGhost} disabled={busy}
                  onClick={() => act(`/meetings/${m.id}`, "DELETE", m.past
                    ? `Remove "${m.title}" from past meetings?`
                    : `Cancel "${m.title}"? Invited people will be told.`)}>
            {m.past ? "Remove" : "Cancel meeting"}
          </button>
        )}
        {!m.past && (
          <a className={btnCls} href={m.link} target="_blank" rel="noopener noreferrer">Join meeting</a>
        )}
      </div>
    </li>
  );

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <h1 className="text-xl font-extrabold text-ink">Meetings</h1>
          <p className="text-xs text-ink-muted">
            Meetings open in Google Meet in a new tab. Times are in your own time zone.
          </p>
        </div>
        {manage && <button className={btnCls} onClick={() => show(null)}>+ New meeting</button>}
      </div>

      {err && (
        <div role="alert" className="rounded-lg border border-danger/30 bg-danger/10 px-3 py-2 text-xs font-semibold text-danger">{err}</div>
      )}

      {canSeeQueue() && !!list?.upcoming.length && (
        <div className="rounded-lg border border-accent/25 bg-accent/5 px-3 py-2 text-xs text-ink-soft">
          Before you join, finish your call and go Offline in{" "}
          <Link className="font-semibold text-ink underline" to="/queue">Lead Manager</Link>, so no calls or leads come in.
        </div>
      )}

      <section className="glass rounded-2xl p-4">
        <h2 className="text-base font-bold text-ink">Upcoming</h2>
        {!list ? (
          <p className="py-8 text-center text-sm text-ink-muted">{err ? "" : "Loading…"}</p>
        ) : list.upcoming.length ? (
          <ul className="mt-1 divide-y divide-hairline-soft">{list.upcoming.map(row)}</ul>
        ) : (
          <p className="py-8 text-center text-sm text-ink-muted">No meetings planned.</p>
        )}
      </section>

      {!!list?.past.length && (
        <section className="glass rounded-2xl p-4">
          <h2 className="text-base font-bold text-ink">Past</h2>
          {canSeeTraining() && (
            <p className="text-xs text-ink-muted">
              {manage ? "Recorded it? Add the video to " : "Recordings, when there are any, are in "}
              <Link className="font-semibold text-ink underline" to="/training">Training</Link>.
            </p>
          )}
          <ul className="mt-1 divide-y divide-hairline-soft">{list.past.map(row)}</ul>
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
        <Field label="Google Meet link" required
               hint="In Google Meet: New meeting, then Create a meeting for later. Paste the link here.">
          <input className={drawerCtl} placeholder="https://meet.google.com/abc-defg-hij" value={f.link}
                 onChange={(e) => setF({ ...f, link: e.target.value })} />
        </Field>
        <a className="inline-block text-xs font-semibold text-ink underline" href="https://meet.google.com/"
           target="_blank" rel="noopener noreferrer">Open Google Meet</a>
        <div className="grid grid-cols-[3fr_2fr] gap-3">
          <Field label="Date and time" required hint="Your time zone">
            <input className={drawerCtl} type="datetime-local" value={f.start}
                   onChange={(e) => setF({ ...f, start: e.target.value })} />
          </Field>
          <Field label="Length" hint={f.minutes > 60 ? "Free Google Meet ends at 60 min" : undefined}>
            <select className={drawerCtl} value={f.minutes} onChange={(e) => setF({ ...f, minutes: +e.target.value })}>
              {LENGTHS.map((n) => <option key={n} value={n}>{n} min</option>)}
            </select>
          </Field>
        </div>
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
    </div>
  );
}
