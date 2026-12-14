/* Contacts → Websites & passwords. super_admin + dev only (backend /contacts/logins).
 *
 * The logins the company uses (carrier portals, HealthSherpa, vendors…). The list
 * never carries passwords: the eye / Copy asks GET /contacts/logins/{id}/password,
 * which the server audits, and a shown password hides itself again after 30 s.
 * Passwords are stored encrypted. Edit, Delete and Copy are always visible
 * (no hover-only controls — the page is used on an iPad).
 */
import { useCallback, useEffect, useMemo, useState, type ReactNode } from "react";
import { api } from "../lib/api";
import { Drawer, Field, drawerCtl } from "./Drawer";

type Login = {
  id: string;
  name: string;
  url: string | null;
  username: string | null;
  notes: string | null;
  has_password: boolean;
  updated_at?: string | null;
  updated_by_name?: string | null;
};

const BLANK = { name: "", url: "", username: "", password: "", notes: "" };
const HIDE_AFTER_MS = 30_000;

const inputCls = "rounded-lg border border-hairline bg-white px-2 py-1.5 text-xs text-ink";
const btnCls = "rounded-lg bg-accent px-3 py-1.5 text-xs font-bold text-white disabled:opacity-50";
const btnGhost = "rounded-lg border border-hairline px-3 py-1.5 text-xs font-semibold text-ink-muted hover:bg-black/5 hover:text-ink disabled:opacity-50";

/** Only http(s) links are opened; "portal.com" becomes https://portal.com. */
function safeHref(url: string | null): string | null {
  const raw = (url || "").trim();
  if (!raw) return null;
  try {
    const u = new URL(/^[a-z][a-z0-9+.-]*:/i.test(raw) ? raw : `https://${raw}`);
    return u.protocol === "https:" || u.protocol === "http:" ? u.href : null;
  } catch {
    return null;
  }
}

function hostOf(url: string | null): string {
  const h = safeHref(url);
  if (!h) return url || "";
  return new URL(h).host.replace(/^www\./, "");
}

/** Copy text. `ClipboardItem` with a promise keeps the tap's permission while the
 *  password is fetched (Safari / iPad refuse a write after an await otherwise). */
async function copyText(get: string | Promise<string>): Promise<void> {
  const CI = (window as unknown as { ClipboardItem?: typeof ClipboardItem }).ClipboardItem;
  if (typeof get !== "string" && CI && navigator.clipboard?.write) {
    const blob = Promise.resolve(get).then((t) => new Blob([t], { type: "text/plain" }));
    await navigator.clipboard.write([new CI({ "text/plain": blob })]);
    return;
  }
  const text = await get;
  if (navigator.clipboard && window.isSecureContext) {
    await navigator.clipboard.writeText(text);
    return;
  }
  const ta = document.createElement("textarea");
  ta.value = text;
  ta.style.position = "fixed";
  ta.style.opacity = "0";
  document.body.appendChild(ta);
  ta.select();
  document.execCommand("copy");
  ta.remove();
}

export default function SiteLogins({ tabs }: { tabs: ReactNode }) {
  const [rows, setRows] = useState<Login[]>([]);
  const [loaded, setLoaded] = useState(false);
  const [q, setQ] = useState("");
  const [open, setOpen] = useState(false);
  const [editing, setEditing] = useState<Login | null>(null);
  const [f, setF] = useState(BLANK);
  const [showPw, setShowPw] = useState(false);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [shown, setShown] = useState<Record<string, string>>({});
  const [copied, setCopied] = useState<string | null>(null);
  const [confirmDel, setConfirmDel] = useState<Login | null>(null);

  const load = useCallback(() => {
    api<Login[]>("/contacts/logins")
      .then((r) => { setRows(Array.isArray(r) ? r : []); setErr(null); })
      .catch((e: Error) => setErr(e.message))
      .finally(() => setLoaded(true));
  }, []);
  useEffect(() => { load(); }, [load]);

  const list = useMemo(() => {
    const t = q.trim().toLowerCase();
    if (!t) return rows;
    return rows.filter((r) => [r.name, r.url, r.username, r.notes]
      .some((v) => (v || "").toLowerCase().includes(t)));
  }, [rows, q]);

  const fetchPw = (id: string) =>
    api<{ password: string }>(`/contacts/logins/${id}/password`).then((r) => r.password || "");

  const flash = (key: string) => {
    setCopied(key);
    window.setTimeout(() => setCopied((c) => (c === key ? null : c)), 1500);
  };

  const toggleShow = (r: Login) => {
    if (shown[r.id] !== undefined) {
      setShown(({ [r.id]: _, ...rest }) => rest);
      return;
    }
    fetchPw(r.id)
      .then((pw) => {
        setShown((s) => ({ ...s, [r.id]: pw }));
        window.setTimeout(() => setShown(({ [r.id]: _, ...rest }) => rest), HIDE_AFTER_MS);
      })
      .catch((e: Error) => setErr(e.message));
  };

  const copyPw = (r: Login) => {
    const known = shown[r.id];
    copyText(known !== undefined ? known : fetchPw(r.id))
      .then(() => flash(`pw-${r.id}`))
      .catch((e: Error) => setErr(`Couldn't copy: ${e.message}`));
  };

  const copyUser = (r: Login) => {
    copyText(r.username || "").then(() => flash(`u-${r.id}`))
      .catch((e: Error) => setErr(`Couldn't copy: ${e.message}`));
  };

  const startAdd = () => { setEditing(null); setF(BLANK); setShowPw(false); setOpen(true); };
  const startEdit = (r: Login) => {
    setEditing(r);
    setF({ name: r.name, url: r.url || "", username: r.username || "", password: "", notes: r.notes || "" });
    setShowPw(false);
    setOpen(true);
  };
  const close = () => { setOpen(false); setEditing(null); setF(BLANK); };
  const valid = !!f.name.trim();

  const save = () => {
    if (!valid) return;
    setBusy(true);
    const body: Record<string, string | null> = {
      name: f.name.trim(),
      url: f.url.trim() || null,
      username: f.username.trim() || null,
      notes: f.notes.trim() || null,
    };
    // Editing: a blank password box means "keep the current one".
    if (!editing || f.password) body.password = f.password || null;
    const req = editing
      ? api(`/contacts/logins/${editing.id}`, { method: "PATCH", body: JSON.stringify(body) })
      : api("/contacts/logins", { method: "POST", body: JSON.stringify(body) });
    req.then(() => {
      if (editing) setShown(({ [editing.id]: _, ...rest }) => rest);
      load(); close(); setErr(null);
    })
      .catch((e: Error) => setErr(e.message))
      .finally(() => setBusy(false));
  };

  const remove = (r: Login) => {
    setBusy(true);
    api(`/contacts/logins/${r.id}`, { method: "DELETE" })
      .then(() => { setConfirmDel(null); load(); })
      .catch((e: Error) => setErr(e.message))
      .finally(() => setBusy(false));
  };

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <h1 className="text-xl font-extrabold text-ink">Contacts</h1>
          <p className="text-xs text-ink-muted">
            Websites we use and their logins. Passwords are stored encrypted, and each time one is shown or copied it's logged.
          </p>
          {tabs && <div className="mt-2">{tabs}</div>}
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <div className="relative">
            <svg className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-ink-faint"
                 viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round">
              <circle cx="11" cy="11" r="7" /><path d="m21 21-4.3-4.3" />
            </svg>
            <input className={`${inputCls} w-56 pl-7`} value={q}
                   placeholder="Search site, link, username…"
                   onChange={(e) => setQ(e.target.value)} />
            {q && (
              <button onClick={() => setQ("")} aria-label="Clear search"
                      className="absolute right-2 top-1/2 -translate-y-1/2 text-ink-faint hover:text-ink">×</button>
            )}
          </div>
          <button className={btnCls} onClick={startAdd}>+ Add website</button>
        </div>
      </div>

      {err && (
        <div className="flex items-start justify-between gap-2 rounded-lg border border-danger/30 bg-danger/10 px-3 py-2 text-xs font-semibold text-danger">
          <span>{err}</span>
          <button onClick={() => setErr(null)} aria-label="Dismiss">×</button>
        </div>
      )}

      <div className="glass rounded-2xl p-4">
        <div className="flex flex-wrap items-baseline justify-between gap-2">
          <h2 className="text-base font-bold text-ink">
            {q ? `${list.length} of ${rows.length}` : `${rows.length} ${rows.length === 1 ? "website" : "websites"}`}
          </h2>
          <span className="text-xs text-ink-faint">Only super admins can see this tab</span>
        </div>

        {!loaded ? (
          <Empty>Loading…</Empty>
        ) : rows.length === 0 ? (
          <Empty>
            No websites saved yet.{" "}
            <button className="font-semibold text-accent underline" onClick={startAdd}>Add the first one</button>
          </Empty>
        ) : list.length === 0 ? (
          <Empty>
            Nothing matches “{q}”.{" "}
            <button className="font-semibold text-accent underline" onClick={() => setQ("")}>Show all {rows.length}</button>
          </Empty>
        ) : (
          <div className="mt-2 divide-y divide-hairline-soft">
            {list.map((r) => {
              const href = safeHref(r.url);
              const pw = shown[r.id];
              return (
                <div key={r.id} className="flex flex-wrap items-center gap-x-4 gap-y-2 py-2.5">
                  <span className="grid h-9 w-9 shrink-0 place-items-center rounded-full bg-accent/10 text-base"
                        aria-hidden="true">🔐</span>

                  <div className="min-w-0 flex-1 basis-48">
                    <div className="truncate text-sm font-bold text-ink">{r.name}</div>
                    <div className="truncate text-xs text-ink-faint">
                      {href ? (
                        <a href={href} target="_blank" rel="noopener noreferrer"
                           className="text-accent hover:underline">{hostOf(r.url)} ↗</a>
                      ) : (r.url || "no link")}
                      {r.notes && <span title={r.notes}>{" · "}{r.notes}</span>}
                    </div>
                  </div>

                  {/* Username + password: each with its own Copy, always visible. */}
                  <div className="flex min-w-0 shrink-0 flex-col gap-1 text-xs">
                    <div className="flex items-center gap-1.5">
                      <span className="w-16 text-ink-faint">Username</span>
                      <span className="max-w-[14rem] truncate font-semibold text-ink-soft">
                        {r.username || <span className="font-normal text-ink-faint">—</span>}
                      </span>
                      {r.username && (
                        <SmallBtn onClick={() => copyUser(r)}>{copied === `u-${r.id}` ? "Copied ✓" : "Copy"}</SmallBtn>
                      )}
                    </div>
                    <div className="flex items-center gap-1.5">
                      <span className="w-16 text-ink-faint">Password</span>
                      {r.has_password ? (
                        <>
                          <span className="max-w-[14rem] truncate font-mono font-semibold text-ink-soft">
                            {pw !== undefined ? pw : "••••••••"}
                          </span>
                          <SmallBtn onClick={() => toggleShow(r)}>{pw !== undefined ? "Hide" : "Show"}</SmallBtn>
                          <SmallBtn onClick={() => copyPw(r)}>{copied === `pw-${r.id}` ? "Copied ✓" : "Copy"}</SmallBtn>
                        </>
                      ) : (
                        <span className="text-ink-faint">—</span>
                      )}
                    </div>
                  </div>

                  <div className="flex shrink-0 items-center gap-1">
                    <button className={btnGhost} onClick={() => startEdit(r)}>Edit</button>
                    <button className="rounded-lg border border-danger/30 px-3 py-1.5 text-xs font-semibold text-danger hover:bg-danger/10"
                            onClick={() => setConfirmDel(r)}>Delete</button>
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </div>

      <Drawer
        open={open}
        title={editing ? "Edit website" : "Add website"}
        sub={editing ? "Leave the password empty to keep the current one." : "Only the name is required."}
        icon="🔐"
        tone="#2563EB"
        onClose={close}
        footer={
          <>
            <button className={btnGhost} onClick={close}>Cancel</button>
            <button className={btnCls} disabled={busy || !valid} onClick={save}>
              {busy ? "Saving…" : editing ? "Save changes" : "Add website"}
            </button>
          </>
        }
      >
        <Field label="Name" required>
          <input className={drawerCtl} placeholder="e.g. HealthSherpa" value={f.name}
                 onChange={(e) => setF({ ...f, name: e.target.value })} />
        </Field>
        <Field label="Website link">
          <input className={drawerCtl} type="url" inputMode="url" autoCapitalize="none"
                 placeholder="https://www.healthsherpa.com" value={f.url}
                 onChange={(e) => setF({ ...f, url: e.target.value })} />
        </Field>
        <Field label="Username or email">
          <input className={drawerCtl} autoCapitalize="none" autoCorrect="off" autoComplete="off"
                 placeholder="name@company.com" value={f.username}
                 onChange={(e) => setF({ ...f, username: e.target.value })} />
        </Field>
        <Field label="Password" hint={editing && editing.has_password ? "A password is saved. Type a new one only to change it." : undefined}>
          <div className="flex gap-1.5">
            <input className={`${drawerCtl} font-mono`} type={showPw ? "text" : "password"}
                   autoCapitalize="none" autoCorrect="off" autoComplete="new-password"
                   placeholder={editing && editing.has_password ? "•••••••• (unchanged)" : ""}
                   value={f.password} onChange={(e) => setF({ ...f, password: e.target.value })} />
            <button type="button" className={btnGhost} onClick={() => setShowPw((v) => !v)}>
              {showPw ? "Hide" : "Show"}
            </button>
          </div>
        </Field>
        <Field label="Notes">
          <textarea className={drawerCtl} rows={3} placeholder="Optional (account number, who uses it, 2FA phone…)"
                    value={f.notes} onChange={(e) => setF({ ...f, notes: e.target.value })} />
        </Field>
      </Drawer>

      <Drawer
        open={!!confirmDel}
        title="Delete website?"
        sub={confirmDel ? <>Remove <b>{confirmDel.name}</b> and its saved login?</> : undefined}
        icon="🗑️"
        tone="#DC2626"
        onClose={() => setConfirmDel(null)}
        footer={
          <>
            <button className={btnGhost} onClick={() => setConfirmDel(null)}>Cancel</button>
            <button className="rounded-lg bg-danger px-3 py-1.5 text-xs font-bold text-white disabled:opacity-50"
                    disabled={busy} onClick={() => confirmDel && remove(confirmDel)}>
              {busy ? "Deleting…" : "Delete"}
            </button>
          </>
        }
      >
        <p className="text-sm text-ink-muted">It disappears from this list for everyone.</p>
      </Drawer>
    </div>
  );
}

function SmallBtn({ onClick, children }: { onClick: () => void; children: ReactNode }) {
  return (
    <button onClick={onClick}
            className="rounded-md border border-hairline px-1.5 py-0.5 text-[0.68rem] font-semibold text-ink-muted hover:bg-black/5 hover:text-ink">
      {children}
    </button>
  );
}

function Empty({ children }: { children: ReactNode }) {
  return <div className="py-10 text-center text-sm text-ink-muted">{children}</div>;
}
