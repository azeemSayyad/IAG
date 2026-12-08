import { useEffect, useRef, useState } from "react";

/** The 10 digits of a US number (no +1, no punctuation) — pastes cleanly into any
 *  dialer, e.g. Engage Cloud's while the portal can't dial (Telnyx off, 2026-12-09). */
export function dialDigits(raw: string | null | undefined): string {
  let d = (raw || "").replace(/\D/g, "");
  if (d.length === 11 && d.startsWith("1")) d = d.slice(1);
  return d || (raw || "");
}

async function copyText(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    /* fall back below */
  }
  // Older browsers / http: a hidden textarea + the browser's own copy.
  const ta = document.createElement("textarea");
  ta.value = text;
  ta.setAttribute("readonly", "");
  ta.style.position = "fixed";
  ta.style.opacity = "0";
  document.body.appendChild(ta);
  ta.select();
  let ok = false;
  try {
    ok = document.execCommand("copy");
  } catch {
    ok = false;
  }
  document.body.removeChild(ta);
  return ok;
}

/** One-click "Copy" for a lead's phone number. */
export default function CopyPhone({ phone, size = "md" }: { phone: string | null | undefined; size?: "sm" | "md" }) {
  const [state, setState] = useState<"idle" | "ok" | "fail">("idle");
  const timer = useRef<number | undefined>(undefined);
  useEffect(() => () => window.clearTimeout(timer.current), []);
  if (!phone) return null;

  const onClick = async (e: React.MouseEvent) => {
    e.stopPropagation();
    const ok = await copyText(dialDigits(phone));
    setState(ok ? "ok" : "fail");
    window.clearTimeout(timer.current);
    timer.current = window.setTimeout(() => setState("idle"), 1600);
  };

  const sm = size === "sm";
  const label = state === "ok" ? "Copied ✓" : state === "fail" ? "Copy failed" : "Copy";
  const color = state === "ok" ? "#1F7A4D" : state === "fail" ? "#B42318" : "var(--accent)";
  return (
    <button
      type="button"
      onClick={onClick}
      title={`Copy ${dialDigits(phone)} to paste into the dialer`}
      aria-label="Copy phone number"
      className="inline-flex flex-shrink-0 items-center gap-1 rounded-lg border font-semibold transition-colors hover:bg-accent/10"
      style={{
        color,
        borderColor: "currentColor",
        background: "transparent",
        fontSize: sm ? 11 : 13,
        padding: sm ? "1px 7px" : "4px 10px",
        lineHeight: 1.4,
        verticalAlign: "middle",
      }}
    >
      {state === "idle" && (
        <svg width={sm ? 11 : 13} height={sm ? 11 : 13} viewBox="0 0 24 24" fill="none" stroke="currentColor"
          strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden>
          <rect x="9" y="9" width="11" height="11" rx="2" />
          <path d="M5 15V6a2 2 0 0 1 2-2h9" />
        </svg>
      )}
      {label}
    </button>
  );
}
