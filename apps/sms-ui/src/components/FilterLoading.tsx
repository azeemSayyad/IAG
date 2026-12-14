import type { ReactNode } from "react";

/* Shown while a page reloads for a NEW filter (date range / period): the old numbers
   are dimmed and a "Loading…" pill sits on top, so nobody reads last range's data as
   the new one. Background refreshes don't use it. (owner, 2026-12-14) */
export default function FilterLoading({ show, children }: { show: boolean; children: ReactNode }) {
  return (
    <div className="relative" aria-busy={show}>
      <div className={`transition-opacity duration-200 ${show ? "pointer-events-none select-none opacity-40" : ""}`}>
        {children}
      </div>
      {show && (
        <div className="pointer-events-none absolute inset-x-0 top-0 z-20 flex justify-center pt-24">
          <div className="sticky top-24 flex items-center gap-2.5 rounded-full border border-hairline bg-white px-4 py-2 text-sm font-semibold text-ink shadow-lg">
            <span className="inline-block h-4 w-4 animate-spin rounded-full border-2 border-accent/25 border-t-accent" />
            Loading…
          </div>
        </div>
      )}
    </div>
  );
}
