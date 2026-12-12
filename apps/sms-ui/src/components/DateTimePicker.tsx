/* Easy date + time picker (2026-12-12): quick day buttons, a small month calendar and
 * tap-to-pick time slots every 15 minutes. Value is the viewer's local time as
 * "YYYY-MM-DDTHH:mm" (same as <input type="datetime-local">). Past times can't be picked. */
import { useEffect, useMemo, useRef, useState } from "react";

const pad = (n: number) => String(n).padStart(2, "0");
const dayKey = (d: Date) => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
const sameDay = (a: Date, b: Date) => dayKey(a) === dayKey(b);
function parse(v: string): Date | null {
  const d = v ? new Date(v) : null;
  return d && !isNaN(d.getTime()) ? d : null;
}
function timeLabel(h: number, m: number) {
  return `${h % 12 || 12}:${pad(m)} ${h < 12 ? "AM" : "PM"}`;
}
const MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"];
const dateLabel = (d: Date) => `${pad(d.getMonth() + 1)}/${pad(d.getDate())}/${d.getFullYear()}`;
/** "12/13/2026", "12-13-26", "12/13" (next one), "Dec 13", "13 Dec 2026" -> a day, or null. */
function parseDate(raw: string, today: Date): Date | null {
  const t = raw.trim().toLowerCase().replace(/,/g, " ");
  let mo = -1, d = 0, y = 0;
  const num = t.match(/^(\d{1,2})[/.-](\d{1,2})(?:[/.-](\d{2,4}))?$/);
  if (num) { mo = +num[1] - 1; d = +num[2]; y = num[3] ? +num[3] : 0; }
  else {
    const a = t.match(/^([a-z]{3,})\.?\s+(\d{1,2})(?:\s+(\d{2,4}))?$/), b = t.match(/^(\d{1,2})\s+([a-z]{3,})\.?(?:\s+(\d{2,4}))?$/);
    const name = a ? a[1] : b ? b[2] : "";
    mo = MONTHS.indexOf(name.slice(0, 3));
    d = a ? +a[2] : b ? +b[1] : 0;
    y = a?.[3] ? +a[3] : b?.[3] ? +b[3] : 0;
  }
  if (mo < 0 || mo > 11 || d < 1 || d > 31) return null;
  if (y && y < 100) y += 2000;
  if (!y) { y = today.getFullYear(); if (new Date(y, mo, d) < today) y += 1; }
  const out = new Date(y, mo, d);
  return out.getMonth() === mo && out.getDate() === d ? out : null;
}
/** "8", "8pm", "8:30 pm", "830p", "20:30", "noon" -> [hour, minute], or null. */
function parseTime(raw: string): [number, number] | null {
  const t = raw.trim().toLowerCase().replace(/\s+/g, "").replace(/\./g, "");
  if (t === "noon") return [12, 0];
  if (t === "midnight") return [0, 0];
  const m = t.match(/^(\d{1,2})(?::?(\d{2}))?(a|am|p|pm)?$/);
  if (!m) return null;
  let h = +m[1];
  const min = m[2] ? +m[2] : 0;
  if (min > 59) return null;
  if (m[3]) { if (h < 1 || h > 12) return null; h = (h % 12) + (m[3].startsWith("p") ? 12 : 0); }
  else if (h > 23) return null;
  else if (h >= 1 && h <= 7 && !m[2]) h += 12;   // a bare "3" means 3 PM for a work meeting
  return [h, min];
}
const WEEK = ["S", "M", "T", "W", "T", "F", "S"];
const STEP = 15;

export default function DateTimePicker({ value, onChange }: { value: string; onChange: (v: string) => void }) {
  const picked = parse(value);
  const today = new Date();
  today.setHours(0, 0, 0, 0);
  const tomorrow = new Date(today);
  tomorrow.setDate(today.getDate() + 1);

  const [month, setMonth] = useState(() => {
    const d = picked || new Date();
    return new Date(d.getFullYear(), d.getMonth(), 1);
  });
  const [calOpen, setCalOpen] = useState(false);
  const slotsRef = useRef<HTMLDivElement>(null);
  const daysRef = useRef<HTMLDivElement>(null);
  // Typed boxes: plain text, kept in step with the buttons unless the person is typing in them.
  const [editing, setEditing] = useState<"" | "date" | "time">("");
  const [dateText, setDateText] = useState("");
  const [timeText, setTimeText] = useState("");
  const [dateBad, setDateBad] = useState(false);
  const [timeBad, setTimeBad] = useState(false);
  useEffect(() => {
    const d = parse(value);
    if (editing !== "date") setDateText(d ? dateLabel(d) : "");
    if (editing !== "time") setTimeText(d ? timeLabel(d.getHours(), d.getMinutes()) : "");
  }, [value]); // eslint-disable-line react-hooks/exhaustive-deps
  const field = "rounded-lg border border-hairline bg-white px-3 py-2 text-sm font-bold text-ink placeholder:font-normal placeholder:text-ink-faint focus:border-accent focus:outline-none focus:ring-2 focus:ring-accent/30";
  const bad = "border-danger/60 ring-2 ring-danger/20";

  const day = picked ? new Date(picked.getFullYear(), picked.getMonth(), picked.getDate()) : today;
  const hh = picked ? picked.getHours() : 9;
  const mm = picked ? picked.getMinutes() : 0;

  const set = (d: Date, h: number, m: number) => onChange(`${dayKey(d)}T${pad(h)}:${pad(m)}`);
  const now = new Date();
  const isPast = (d: Date, h: number, m: number) => {
    const t = new Date(d);
    t.setHours(h, m, 0, 0);
    return t.getTime() < now.getTime() - 5 * 60000;
  };
  const pickDay = (d: Date) => {
    // Keep the chosen time; if that's already gone today, take the next free slot.
    if (isPast(d, hh, mm)) {
      const n = new Date(now.getTime() + STEP * 60000);
      const m = Math.ceil(n.getMinutes() / STEP) * STEP;
      const t = new Date(n);
      t.setMinutes(m, 0, 0);
      set(d, t.getHours(), t.getMinutes());
    } else set(d, hh, mm);
    setCalOpen(false);
  };

  // Quick days: today, tomorrow and the next 12 days (one scrolling row).
  const quick = useMemo(() => Array.from({ length: 14 }, (_, i) => {
    const d = new Date(today);
    d.setDate(today.getDate() + i);
    return d;
  }), [dayKey(today)]); // eslint-disable-line react-hooks/exhaustive-deps

  const slots = useMemo(() => {
    const out: [number, number][] = [];
    for (let h = 0; h < 24; h++) for (let m = 0; m < 60; m += STEP) out.push([h, m]);
    return out;
  }, []);

  // Bring the chosen day and time (or 8 AM) into view.
  useEffect(() => {
    const row = daysRef.current, chipEl = row?.querySelector<HTMLElement>("[data-on='1']");
    if (row && chipEl) row.scrollLeft = chipEl.offsetLeft - row.offsetLeft - 8;
    const box = slotsRef.current;
    // An off-slot time (e.g. 7:06) has no button: go to its hour instead of midnight.
    const el = box?.querySelector<HTMLElement>("[data-on='1']")
      || box?.querySelector<HTMLElement>(`[data-h='${picked ? hh : 8}']`);
    if (box && el) {
      const top = el.offsetTop - box.offsetTop;
      // Only scroll when the chosen time is out of sight (clicking a visible one doesn't jump).
      if (top < box.scrollTop || top + el.offsetHeight > box.scrollTop + box.clientHeight) box.scrollTop = top - 8;
    }
  }, [dayKey(day), hh, mm]); // eslint-disable-line react-hooks/exhaustive-deps

  const cells = useMemo(() => {
    const first = new Date(month);
    first.setDate(1 - first.getDay());
    return Array.from({ length: 42 }, (_, i) => {
      const d = new Date(first);
      d.setDate(first.getDate() + i);
      return d;
    });
  }, [month]);

  const chip = (on: boolean, off = false) =>
    `rounded-lg border px-2.5 py-1.5 text-xs font-semibold transition ${
      on ? "border-accent bg-accent text-white shadow-sm"
        : off ? "cursor-not-allowed border-hairline-soft text-ink-faint opacity-40"
        : "border-hairline text-ink hover:border-accent/50 hover:bg-accent/5"}`;

  const nameOf = (d: Date) => sameDay(d, today) ? "Today" : sameDay(d, tomorrow) ? "Tomorrow"
    : d.toLocaleDateString([], { weekday: "short" });

  return (
    <div className="space-y-3 rounded-xl border border-hairline p-3">
      {/* The chosen time, highlighted at the top — and typable: both boxes take keyboard input. */}
      <div className="rounded-xl border-2 border-accent/40 bg-accent/10 p-3">
        <div className="mb-2 flex items-baseline justify-between gap-2">
          <span className="text-[11px] font-bold uppercase tracking-wide text-accent">Meeting starts</span>
          <span className="text-[11px] text-ink-faint">
            your time{picked ? ` (${picked.toLocaleTimeString([], { timeZoneName: "short" }).split(" ").pop()})` : ""}
          </span>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <input type="text" inputMode="text" aria-label="Date" placeholder="MM/DD/YYYY" value={dateText}
                 className={`${field} min-w-0 flex-1 ${dateBad ? bad : ""}`}
                 onFocus={() => setEditing("date")}
                 onChange={(e) => {
                   setDateText(e.target.value);
                   const nd = parseDate(e.target.value, today);
                   setDateBad(false);
                   if (nd) { setMonth(new Date(nd.getFullYear(), nd.getMonth(), 1)); set(nd, hh, mm); }
                 }}
                 onBlur={() => { setEditing(""); const ok = !!parseDate(dateText, today); setDateBad(!ok);
                                 if (ok && picked) setDateText(dateLabel(day)); }} />
          <span className="text-xs font-semibold text-ink-muted">at</span>
          <input type="text" aria-label="Time" placeholder="8:00 PM" value={timeText}
                 className={`${field} w-32 ${timeBad ? bad : ""}`}
                 onFocus={() => setEditing("time")}
                 onChange={(e) => {
                   setTimeText(e.target.value);
                   const t = parseTime(e.target.value);
                   setTimeBad(false);
                   if (t) set(day, t[0], t[1]);
                 }}
                 onBlur={() => { setEditing(""); const t = parseTime(timeText); setTimeBad(!t);
                                 if (t) setTimeText(timeLabel(t[0], t[1])); }} />
        </div>
        {(dateBad || timeBad) && (
          <p className="mt-1.5 text-[11px] font-semibold text-danger">
            {dateBad ? "Type the date like 12/13/2026 or Dec 13. " : ""}{timeBad ? "Type the time like 8:30 PM or 20:30." : ""}
          </p>
        )}
        <div className="mt-2 text-xs text-ink-soft">
          {picked ? (
            <>📅 <b className="text-ink">{picked.toLocaleDateString([], { weekday: "long", month: "long", day: "numeric" })}</b>
              {" at "}<b className="text-ink">{timeLabel(hh, mm)}</b>
              {isPast(day, hh, mm) && <span className="ml-1 font-semibold text-danger">· already passed</span>}</>
          ) : "Type a date and time, or pick below"}
        </div>
      </div>

      <div>
        <div className="mb-1.5 text-[11px] font-bold uppercase tracking-wide text-ink-faint">Day</div>
        <div className="flex items-stretch gap-1.5">
          {/* One row: the days scroll sideways, "Other" stays pinned on the right. */}
          <div ref={daysRef} className="flex min-w-0 flex-1 snap-x gap-1.5 overflow-x-auto pb-1 [scrollbar-width:thin]">
          {quick.map((d) => (
            <button key={dayKey(d)} type="button" className={`shrink-0 snap-start ${chip(sameDay(d, day))}`}
                    data-on={sameDay(d, day) ? "1" : undefined} onClick={() => pickDay(d)}>
              <span className="block leading-tight">{nameOf(d)}</span>
              <span className={`block text-[10px] font-medium leading-tight ${sameDay(d, day) ? "text-white/80" : "text-ink-muted"}`}>
                {d.toLocaleDateString([], { month: "short", day: "numeric" })}
              </span>
            </button>
          ))}
          </div>
          <button type="button" aria-expanded={calOpen}
                  className={`mb-1 shrink-0 ${chip(calOpen || !quick.some((d) => sameDay(d, day)))}`}
                  onClick={() => { setMonth(new Date(day.getFullYear(), day.getMonth(), 1)); setCalOpen((o) => !o); }}>
            <span className="block leading-tight">📅 Other</span>
            <span className="block text-[10px] font-medium leading-tight opacity-80">
              {quick.some((d) => sameDay(d, day)) ? "Pick a date" : day.toLocaleDateString([], { month: "short", day: "numeric" })}
            </span>
          </button>
        </div>

        {calOpen && (
          <div className="mt-2 rounded-xl border border-hairline bg-white/60 p-2">
            <div className="mb-1 flex items-center justify-between">
              <button type="button" aria-label="Previous month" className="rounded-md px-2 py-1 text-ink-muted hover:bg-black/5 disabled:opacity-30"
                      disabled={month <= new Date(today.getFullYear(), today.getMonth(), 1)}
                      onClick={() => setMonth(new Date(month.getFullYear(), month.getMonth() - 1, 1))}>‹</button>
              <span className="text-sm font-bold text-ink">{month.toLocaleDateString([], { month: "long", year: "numeric" })}</span>
              <button type="button" aria-label="Next month" className="rounded-md px-2 py-1 text-ink-muted hover:bg-black/5"
                      onClick={() => setMonth(new Date(month.getFullYear(), month.getMonth() + 1, 1))}>›</button>
            </div>
            <div className="grid grid-cols-7 gap-0.5 text-center">
              {WEEK.map((w, i) => <div key={i} className="py-1 text-[10px] font-bold text-ink-faint">{w}</div>)}
              {cells.map((d) => {
                const out = d.getMonth() !== month.getMonth();
                const past = d < today;
                const on = sameDay(d, day);
                return (
                  <button key={dayKey(d)} type="button" disabled={past} onClick={() => pickDay(d)}
                          className={`h-8 rounded-md text-xs font-semibold transition ${
                            on ? "bg-accent text-white" : past ? "text-ink-faint opacity-30"
                              : `${out ? "text-ink-faint" : "text-ink"} hover:bg-accent/10`} ${
                            sameDay(d, today) && !on ? "ring-1 ring-accent/40" : ""}`}>
                    {d.getDate()}
                  </button>
                );
              })}
            </div>
          </div>
        )}
      </div>

      <div>
        <div className="mb-1.5 text-[11px] font-bold uppercase tracking-wide text-ink-faint">Time</div>
        <div ref={slotsRef} className="grid max-h-36 grid-cols-4 gap-1.5 overflow-y-auto pr-1">
          {slots.map(([h, m]) => {
            const on = !!picked && h === hh && m === mm;
            const past = isPast(day, h, m);
            return (
              <button key={`${h}:${m}`} type="button" disabled={past} data-on={on ? "1" : undefined}
                      data-h={m === 0 ? h : undefined} className={chip(on, past)} onClick={() => set(day, h, m)}>
                {timeLabel(h, m)}
              </button>
            );
          })}
        </div>
      </div>

    </div>
  );
}
