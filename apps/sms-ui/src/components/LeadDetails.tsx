import type { ReactNode } from "react";

/* Lead detail block for leads uploaded STRAIGHT to the pool (source=CSV_DIRECT).

   These leads never texted us — there is no conversation. The agent reads the
   number off the card and dials it on their own phone, so everything the
   uploaded row carried (carrier, plan, premium, dates, …) is laid out here in
   file order. Used compact in the offer popup and in full once accepted. */

export type DetailField = [string, string];

export type PoolLead = {
  id: string;
  phone_number: string;
  customer_name: string | null;
  address?: string | null;
  source?: string;
  details?: DetailField[];
};

// Leads with no text conversation: uploaded straight to the pool, or a cold-call list.
export const isPoolLead = (l: { source?: string } | null | undefined) =>
  !!l && (l.source === "CSV_DIRECT" || l.source === "COLD");
export const isColdLead = (l: { source?: string } | null | undefined) => !!l && l.source === "COLD";

/* Lead type = which script the agent uses (Stan, 2026-12-01). Each type has its
   own color everywhere a lead shows (offer popup, call screen pop, Lead Manager
   card). A call-back keeps its type's color and adds "CALL-BACK". */
export type LeadType = { key: "YES" | "POWER" | "LIST"; label: string; color: string; soft: string; hint: string };

export function leadType(source?: string): LeadType {
  if (source === "COLD")
    return { key: "POWER", label: "POWER", color: "#2563EB", soft: "#DBEAFE",
      hint: "Power Dialer list: they never texted us. Introduce yourself." };
  if (source === "CSV_DIRECT")
    return { key: "LIST", label: "LIST LEAD", color: "#EA580C", soft: "#FFEDD5",
      hint: "Uploaded list: no text was sent. Call from your phone." };
  return { key: "YES", label: "YES LEAD", color: "#16A34A", soft: "#DCFCE7",
    hint: "They texted us back. They asked for this call." };
}

/** Big colored bar for the top of a lead popup / card. */
export function LeadTypeBar({ source, callback, right, className = "" }: {
  source?: string; callback?: boolean; right?: ReactNode; className?: string;
}) {
  const t = leadType(source);
  return (
    <div data-testid="lead-type" data-type={t.key} className={`flex items-center gap-2.5 ${className}`}
      style={{ background: t.color, color: "#fff", padding: "10px 20px" }}>
      <div className="min-w-0">
        <div className="font-extrabold tracking-wide" style={{ fontSize: 18, lineHeight: 1.15 }}>
          {t.label}
          {callback && (
            <span className="ml-2 rounded-md px-1.5 py-0.5 align-middle"
              style={{ background: "#fff", color: t.color, fontSize: 12, letterSpacing: ".04em" }}>
              CALL-BACK
            </span>
          )}
        </div>
        <div style={{ fontSize: 12, opacity: 0.92, marginTop: 2 }}>
          {callback ? "Call-back: they've heard from us before. " : ""}{t.hint}
        </div>
      </div>
      {right && <div className="ml-auto flex-shrink-0">{right}</div>}
    </div>
  );
}

/** Small colored pill with the lead type (lists). */
export function SourceBadge({ source, callback, className = "" }: { source?: string; callback?: boolean; className?: string }) {
  const t = leadType(source);
  return (
    <span className={`inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[11px] font-bold ${className}`}
      style={{ background: t.soft, color: t.color }} title={t.hint}>
      {t.label}{callback ? " · CALL-BACK" : ""}
    </span>
  );
}

/** Label/value grid of the uploaded columns. `limit` trims for the popup. */
export function DetailGrid({ fields, limit, dense }: { fields?: DetailField[]; limit?: number; dense?: boolean }) {
  const all = (fields || []).filter(([, v]) => v);
  if (all.length === 0) return null;
  const shown = limit ? all.slice(0, limit) : all;
  const more = all.length - shown.length;
  return (
    <div>
      <dl className={`grid gap-x-4 ${dense ? "grid-cols-2 gap-y-1.5" : "grid-cols-1 gap-y-2 sm:grid-cols-2"}`}>
        {shown.map(([label, value]) => (
          <div key={label} className="min-w-0 rounded-lg border border-hairline-soft bg-white/60 px-2.5 py-1.5">
            <dt className="truncate text-[10px] font-semibold uppercase tracking-wide text-ink-faint">{label}</dt>
            <dd className={`break-words font-medium text-ink ${dense ? "text-[13px]" : "text-sm"}`}>{value}</dd>
          </div>
        ))}
      </dl>
      {more > 0 && (
        <div className="mt-1.5 text-[11px] text-ink-faint">+{more} more after you accept</div>
      )}
    </div>
  );
}
