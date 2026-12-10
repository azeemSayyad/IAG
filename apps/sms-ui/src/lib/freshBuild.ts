import { lineState, manualLive, monitorActive } from "./voice";

/* Keep every tab on the newest build (Stan, 2026-12-10: an agent's Lead Manager,
   opened before an update, kept offering the Dialer the server now refused).

   Once a minute we read /sms/index.html and compare its app script with the one
   this tab runs. When they differ the tab reloads by itself — but ONLY when that
   can't hurt: no phone line open, no call (dialer or by hand), not listening in,
   and nobody typing. Otherwise a small bar says an update is ready, with a Reload
   button, and the tab keeps checking for a safe moment. */

const CHECK_MS = 60_000;

function scriptOf(html: string): string | null {
  const m = html.match(/src="[^"]*\/assets\/(index-[^"]+\.js)"/);
  return m ? m[1] : null;
}

function running(): string | null {
  const el = document.querySelector<HTMLScriptElement>('script[type="module"][src*="/assets/index-"]');
  const m = el?.src.match(/\/assets\/(index-[^/?#]+\.js)/);
  return m ? m[1] : null;
}

function safeToReload(): boolean {
  if (lineState() !== "off" || manualLive() || monitorActive()) return false;
  const el = document.activeElement as HTMLElement | null;
  const typing = !!el && (el.tagName === "TEXTAREA" || el.tagName === "INPUT" || el.isContentEditable)
    && !!(el as HTMLInputElement).value;
  return !typing;
}

function showBar(): void {
  if (document.getElementById("iagUpdateBar")) return;
  const bar = document.createElement("div");
  bar.id = "iagUpdateBar";
  bar.setAttribute("role", "status");
  bar.style.cssText = "position:fixed;left:50%;bottom:16px;transform:translateX(-50%);z-index:9999;"
    + "display:flex;align-items:center;gap:12px;padding:10px 14px;border-radius:12px;background:#1f2a5a;"
    + "color:#fff;font:600 13px/1.3 system-ui,sans-serif;box-shadow:0 8px 24px rgba(0,0,0,.25)";
  const text = document.createElement("span");
  text.textContent = "The portal was updated. Reload when you're free (not during a call).";
  const btn = document.createElement("button");
  btn.textContent = "Reload";
  btn.style.cssText = "border:0;border-radius:8px;padding:6px 12px;background:#fff;color:#1f2a5a;font-weight:700;cursor:pointer";
  btn.onclick = () => window.location.reload();
  bar.append(text, btn);
  document.body.appendChild(bar);
}

let started = false;

export function watchForNewBuild(): void {
  const mine = running();
  if (started || !mine) return;   // dev server (no built script): nothing to compare
  started = true;
  let stale = false;
  const check = async () => {
    try {
      if (!stale) {
        const res = await fetch(`/sms/index.html?t=${Date.now()}`, { cache: "no-store" });
        if (!res.ok) return;
        const latest = scriptOf(await res.text());
        stale = !!latest && latest !== mine;
      }
      if (!stale) return;
      if (safeToReload()) window.location.reload();
      else showBar();
    } catch {
      /* offline / deploying — try again next time */
    }
  };
  window.setInterval(check, CHECK_MS);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) check(); });
}
