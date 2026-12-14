/* Which Zoom meeting this tab is in (2026-12-12). The meeting window is mounted once in
 * PortalShell (components/LiveMeeting.tsx), so moving between portal screens never leaves it. */
import { useSyncExternalStore } from "react";

let current: string | null = null;
const subs = new Set<() => void>();

export function joinMeeting(id: string) {
  if (current === id) return;
  current = id;
  subs.forEach((f) => f());
}

export function leaveMeeting() {
  current = null;
  subs.forEach((f) => f());
}

export function liveMeetingId(): string | null {
  return current;
}

export function useLiveMeeting(): string | null {
  return useSyncExternalStore(
    (f) => { subs.add(f); return () => { subs.delete(f); }; },
    () => current,
  );
}
