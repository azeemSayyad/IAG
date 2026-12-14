/* The Zoom meeting this tab is in, on every portal screen (2026-12-12: going to another page
 * must not leave the meeting). Mounted once in PortalShell, outside the routed pages.
 *
 * Screens of this app (/sms/#/...) switch without a reload, so the meeting just keeps going.
 * The older portal pages (My Deals, Settings, …) are separate documents: opening one would reload
 * the tab and end the call, so while in a meeting their links open in a NEW tab instead. */
import { useCallback, useEffect, useState } from "react";
import { leaveMeeting, useLiveMeeting } from "../lib/liveMeeting";
import ZoomRoom from "./ZoomRoom";

export default function LiveMeeting() {
  const id = useLiveMeeting();
  const [toast, setToast] = useState("");
  const close = useCallback(() => leaveMeeting(), []);

  useEffect(() => {
    if (!id) return;
    const onClick = (e: MouseEvent) => {
      if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
      const a = (e.target as Element | null)?.closest?.("a[href]") as HTMLAnchorElement | null;
      if (!a || (a.target && a.target !== "_self") || a.hasAttribute("download")) return;
      let url: URL;
      try { url = new URL(a.href, location.href); } catch { return; }
      if (url.origin !== location.origin) return;
      // Same document (this app's screens) = fine; anything else would reload the tab.
      if (url.pathname === location.pathname && url.search === location.search) return;
      e.preventDefault();
      window.open(url.href, "_blank", "noopener");
      setToast("Opened in a new tab so your meeting keeps going here.");
      window.setTimeout(() => setToast(""), 4000);
    };
    document.addEventListener("click", onClick, true);
    return () => {
      document.removeEventListener("click", onClick, true);
    };
  }, [id]);

  return (
    <>
      {id && <ZoomRoom key={id} meetingId={id} onClose={close} />}
      {toast && (
        <div role="status" className="fixed bottom-4 left-1/2 z-[9399] -translate-x-1/2 rounded-xl bg-neutral-900 px-4 py-2 text-xs font-semibold text-white shadow-lg">
          {toast}
        </div>
      )}
    </>
  );
}
