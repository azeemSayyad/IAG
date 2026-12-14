import { NavLink, Outlet } from "react-router-dom";
import LiveMeeting from "./LiveMeeting";
import { useEffect, useRef, useState } from "react";
import { api } from "../lib/api";
import { getRole, isAdmin, isAdminClass, isOwner, smsDefaultRoute, canSeePowerDialer, canSeeAgents, canSeeQueue, canSeeManager, canSeeMonitoring, canSeeTraining, logout } from "../lib/auth";
import { getSocket } from "../lib/socket";
import { leadOfferedSound } from "../lib/sound";
import LeadOfferOverlay from "./LeadOfferOverlay";
import AgentLine from "./AgentLine";
import DialDrawer from "./DialDrawer";
import { applyMode } from "../lib/theme";

const ROLE_LABEL: Record<string, string> = {
  agent: "Agent",
  lead: "Team Leader",
  head: "Head Manager",
  manager: "Manager",
  tenant_admin: "Admin",
  super_admin: "Admin",
  admin: "Admin",
  dev: "Dev",
};

/* The native portal sidebar links (point back to the static portal pages).
   `hideRoles` mirrors the portal's own per-role filter (prefs-extras.js) so the
   /sms sidebar matches each role's portal pages exactly (no "dancing"). */
type PortalLink = { href: string; label: string; agentLabel?: string; icon: string; hideRoles?: string[] };

const PORTAL_LINKS: PortalLink[] = [
  // Sales Dashboard is an INTERNAL route (admin-only) — rendered separately as a
  // NavLink below, not here, since it lives inside this SPA (not a .html page).
  // CEO Dashboard is admin-only (#navCeo shows only for role "admin").
  { href: "/ceo-dashboard.html", label: "CEO Dashboard", icon: "ceo",
    hideRoles: ["agent", "lead", "manager", "head", "tenant_admin", "super_admin"] },
  { href: "/notifications.html", label: "Notifications", icon: "bell" },
];
// Hidden from the sidebar (owner, 2026-12-14) — pages and code kept; flip to
// true to bring a link back. prefs-extras.js hides the same two on portal pages.
const SHOW_ASK_BRAIN = false;
const SHOW_DID_FLEET = false;
// Topbar search bar removed from view (owner, 2026-12-14).
const SHOW_SEARCH = false;

const WORKSPACE_LINKS: PortalLink[] = [
  // Order mirrors the portal's runtime nav order (prefs-extras.js
  // normalizeWorkspaceOrder) so the sidebar list matches the static pages and
  // doesn't "dance" when moving between the SMS workspace and the portal.
  // Upload Leads hidden from the sidebar for ALL roles — its controls now live on
  // the SMS Manager page. Reversible: restore hideRoles to ["agent", "manager"].
  { href: "/upload-leads.html", label: "Upload Leads", icon: "upload", hideRoles: ["agent", "lead", "manager", "head", "tenant_admin", "super_admin", "admin"] },
  // All Deals (admins) / My Deals (agents) — only one shows per role.
  // My Deals is every user's own deal book — every role logs its own deals,
  // so this is shown to everyone (All Deals below stays the admin-wide view).
  { href: "/my-deals.html", label: "My Deals", icon: "deals", hideRoles: [] },
  { href: "/all-deals.html", label: "All Deals", icon: "deals", hideRoles: ["agent", "lead", "manager"] },
  { href: "/leaderboard.html", label: "Leaderboard", icon: "trophy" },
  // Hirees (agent onboarding review) — HIDDEN for every role until the flow is
  // in use (page kept). Restore hideRoles to ["agent", "lead", "manager"].
  { href: "/hirees.html", label: "Hirees", icon: "user-plus", hideRoles: ["agent", "lead", "manager", "head", "tenant_admin", "super_admin", "admin", "dev"] },
  // Applicant Inbox (admin↔hiree SMS) — HIDDEN for every role until the Hirees
  // flow exists (page kept). Restore hideRoles to ["agent", "lead", "manager"].
  { href: "/applicant-inbox.html", label: "Applicant Inbox", icon: "inbox", hideRoles: ["agent", "lead", "manager", "head", "tenant_admin", "super_admin", "admin", "dev"] },
  // Inbox — the ONE in-app messaging page, open to every role (admin ↔ agent,
  // agent ↔ agent, admin ↔ admin) plus the customer SMS threads. Carries the
  // unread badge (see dmUnread in the shell).
  { href: "/inbox.html", label: "Inbox", icon: "inbox", hideRoles: [] },
  { href: "/my-team.html", label: "My Team", icon: "users", hideRoles: ["agent", "tenant_admin", "super_admin", "admin"] },
  // Agent performance is reached via the switch on the Sales Dashboard (opens the
  // full page), so it's intentionally not a sidebar item.
  { href: "/analytics.html", label: "Analytics", icon: "chart", hideRoles: ["agent", "tenant_admin", "super_admin", "admin"] },
  // Compliance page HIDDEN (not removed): consolidated into Settings → Licenses &
  // Appointments. Uncomment to restore the nav entry.
  // { href: "/compliance.html", label: "Compliance", agentLabel: "My Licenses", icon: "shield" },
];

// Appointments lives in the "Leads" section (matches the static sidebar, where
// error-boundary.js moves it into the #sbSms group). Hidden for admin-class roles.
// Appointments is for EVERY role: head managers and admins run the same
// calendar the agents do, so nothing is hidden here any more.
const APPOINTMENTS_LINK: PortalLink = { href: "/appointments.html", label: "Appointments", icon: "calendar", hideRoles: [] };
// Each SMS link carries its own visibility check (see lib/auth):
//   Queue → agents + dev · Manager → manager-class + admin + dev · Monitoring → dev only.
const SMS_LINKS: { to: string; label: string; icon: string; show: () => boolean }[] = [
  { to: "/queue", label: "Lead Manager", icon: "queue", show: canSeeQueue },
  // HealthSherpa 2027 authorizations (Chrome extension): every signed-in role.
  { to: "/healthsherpa", label: "HealthSherpa Auth", icon: "shield", show: () => !!getRole() },
  { to: "/manager", label: "SMS Manager", icon: "users", show: canSeeManager },
  { to: "/dialer", label: "Auto Dialer", icon: "phone", show: canSeeManager },
  { to: "/cold", label: "Power Dialer", icon: "phone", show: canSeePowerDialer },
  // Agents (live status, their day, listen in): owner only (static sidebar: error-boundary.js).
  { to: "/agents", label: "Agents", icon: "headset", show: canSeeAgents },
  { to: "/monitoring", label: "SMS Monitoring", icon: "activity", show: canSeeMonitoring },
];

function Icon({ name }: { name: string }) {
  const common = {
    viewBox: "0 0 24 24",
    fill: "none",
    stroke: "currentColor",
    strokeLinecap: "round" as const,
    strokeLinejoin: "round" as const,
  };
  switch (name) {
    case "graduation":
      // Training — mortarboard; matches the static sidebar's injected Training icon.
      return (
        <svg {...common}>
          <path d="M22 10 12 5 2 10l10 5 10-5Z" />
          <path d="M6 12v5c0 1.5 3 3 6 3s6-1.5 6-3v-5" />
        </svg>
      );
    case "headset":
      // Agents page — matches the static sidebar's Agents icon (error-boundary.js).
      return (
        <svg {...common}>
          <path d="M3 14v-2a9 9 0 0 1 18 0v2" />
          <path d="M21 19a2 2 0 0 1-2 2h-1v-7h3z" />
          <path d="M3 19a2 2 0 0 0 2 2h1v-7H3z" />
        </svg>
      );
    case "video":
      // Meetings — camera; matches the static sidebar's injected Meetings icon.
      return (
        <svg {...common}>
          <rect x="2" y="6" width="14" height="12" rx="2" />
          <path d="m16 10 6-3v10l-6-3" />
        </svg>
      );
    case "broadcast":
      // DID Fleet — broadcast/signal tower; matches the static sidebar icon (error-boundary.js).
      return (
        <svg {...common}>
          <path d="M4.9 16.1a9 9 0 0 1 0-8.2" />
          <path d="M19.1 7.9a9 9 0 0 1 0 8.2" />
          <path d="M7.8 13.4a5 5 0 0 1 0-2.8" />
          <path d="M16.2 10.6a5 5 0 0 1 0 2.8" />
          <circle cx="12" cy="12" r="1.6" />
          <path d="M12 13.6V21" />
        </svg>
      );
    case "brain":
      return (
        <svg {...common}>
          <path d="M12 5a3 3 0 1 0-5.997.125 4 4 0 0 0-2.526 5.77 4 4 0 0 0 .556 6.588A4 4 0 1 0 12 18Z" />
          <path d="M12 5a3 3 0 1 1 5.997.125 4 4 0 0 1 2.526 5.77 4 4 0 0 1-.556 6.588A4 4 0 1 1 12 18Z" />
        </svg>
      );
    case "contacts":
      // Contacts — an address book with tabbed edge and a person on the page.
      return (
        <svg {...common}>
          <path d="M4 4h13a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H4z" />
          <path d="M4 8H2M4 12H2M4 16H2" />
          <circle cx="11.5" cy="10.5" r="2" />
          <path d="M8 16c.6-1.8 2-2.5 3.5-2.5s2.9.7 3.5 2.5" />
        </svg>
      );
    case "wallet":
      // Expenses — a wallet/billfold with a card peeking out.
      return (
        <svg {...common}>
          <path d="M3 7a2 2 0 0 1 2-2h12a2 2 0 0 1 2 2" />
          <path d="M3 7v10a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-6a2 2 0 0 0-2-2H5a2 2 0 0 1-2-2Z" />
          <circle cx="16.5" cy="13" r="1.2" />
        </svg>
      );
    case "ceo":
      return (
        <svg {...common}>
          <path d="M3 12a9 9 0 1 1 18 0" />
          <path d="M12 12l4-2" />
          <circle cx="12" cy="12" r="1.6" />
        </svg>
      );
    case "upload":
      return (
        <svg {...common}>
          <path d="M12 3v12" />
          <path d="m7 8 5-5 5 5" />
          <path d="M5 17v2a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2v-2" />
        </svg>
      );
    case "bell":
      return (
        <svg {...common}>
          <path d="M6 8a6 6 0 1 1 12 0c0 7 3 7 3 9H3c0-2 3-2 3-9Z" />
          <path d="M10 21a2 2 0 0 0 4 0" />
        </svg>
      );
    case "grid":
      return (
        <svg {...common}>
          <rect x="3" y="3" width="7" height="9" rx="2" />
          <rect x="14" y="3" width="7" height="5" rx="2" />
          <rect x="14" y="12" width="7" height="9" rx="2" />
          <rect x="3" y="16" width="7" height="5" rx="2" />
        </svg>
      );
    case "users":
      return (
        <svg {...common}>
          <circle cx="9" cy="7" r="4" />
          <path d="M3 21c0-3.5 3-6 6-6s6 2.5 6 6" />
          <path d="M16 3.5a4 4 0 0 1 0 7.5" />
          <path d="M22 21c0-3-2-5-5-5.5" />
        </svg>
      );
    case "user-plus":
      return (
        <svg {...common}>
          <path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2" />
          <circle cx="9" cy="7" r="4" />
          <path d="M19 8v6M22 11h-6" />
        </svg>
      );
    case "inbox":
      return (
        <svg {...common}>
          <path d="M3 12h6l2 3h2l2-3h6" />
          <path d="M3 7l2 12a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2l2-12" />
          <path d="M5 7l2-3h10l2 3" />
        </svg>
      );
    case "shield":
      return (
        <svg {...common}>
          <path d="M12 2 3 7v6c0 5 4 8 9 9 5-1 9-4 9-9V7Z" />
          <path d="M9 12l2 2 4-4" />
        </svg>
      );
    case "calendar":
      return (
        <svg {...common}>
          <rect x="3" y="5" width="18" height="16" rx="2" />
          <path d="M16 3v4M8 3v4M3 11h18" />
        </svg>
      );
    case "chart":
      return (
        <svg {...common}>
          <path d="M3 3v18h18" />
          <path d="M7 15l4-6 4 4 5-7" />
        </svg>
      );
    case "queue":
      return (
        <svg {...common}>
          <path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z" />
          <path d="M8 9h8M8 13h5" />
        </svg>
      );
    case "phone":
      return (
        <svg {...common}>
          <path d="M22 16.92v3a2 2 0 0 1-2.18 2 19.8 19.8 0 0 1-8.63-3.07 19.5 19.5 0 0 1-6-6A19.8 19.8 0 0 1 2.12 4.18 2 2 0 0 1 4.1 2h3a2 2 0 0 1 2 1.72c.13.96.36 1.9.7 2.81a2 2 0 0 1-.45 2.11L8.1 9.9a16 16 0 0 0 6 6l1.27-1.27a2 2 0 0 1 2.11-.45c.91.34 1.85.57 2.81.7A2 2 0 0 1 22 16.92Z" />
        </svg>
      );
    case "activity":
      return (
        <svg {...common}>
          <path d="M22 12h-4l-3 9L9 3l-3 9H2" />
        </svg>
      );
    case "check":
      return (
        <svg {...common}>
          <path d="M9 11l3 3L22 4" />
          <path d="M21 12v7a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11" />
        </svg>
      );
    case "deals":
      return (
        <svg {...common}>
          <path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z" />
          <path d="M14 2v6h6" />
          <path d="M9 13h6M9 17h4" />
        </svg>
      );
    case "trophy":
      return (
        <svg {...common}>
          <path d="M6 9H4.5a2.5 2.5 0 0 1 0-5H6" />
          <path d="M18 9h1.5a2.5 2.5 0 0 0 0-5H18" />
          <path d="M4 22h16" />
          <path d="M10 14.66V17c0 .55-.47.98-.97 1.21C7.85 18.75 7 20.24 7 22" />
          <path d="M14 14.66V17c0 .55.47.98.97 1.21C16.15 18.75 17 20.24 17 22" />
          <path d="M18 2H6v7a6 6 0 0 0 12 0V2Z" />
        </svg>
      );
    default:
      return null;
  }
}

export default function PortalShell() {
  const role = getRole();
  const initials = (role || "AW")
    .replace(/_/g, " ")
    .split(" ")
    .map((w) => w[0])
    .join("")
    .slice(0, 2)
    .toUpperCase();

  const [, setConnected] = useState(false);
  const [navOpen, setNavOpen] = useState(false);
  // Sidebar collapse (icons-only). Shares the portal's `ebSidebar` key + the
  // `data-sidebar` html attribute so the choice persists across the portal and
  // the SMS workspace. The portal injects this toggle via prefs-extras.js, which
  // doesn't run on the React shell — so we render it here.
  const [collapsed, setCollapsed] = useState<boolean>(() => {
    try { return localStorage.getItem("ebSidebar") === "icons"; } catch { return false; }
  });
  // Profile photo: instant paint from the portal's cached value, then refresh
  // from /auth/me so the uploaded avatar shows on the SMS pages too (matching
  // the rest of the portal, which renders it via prefs-extras.js).
  const [avatar, setAvatar] = useState<string | null>(() => {
    try { return localStorage.getItem("ebAvatar"); } catch { return null; }
  });
  const [name, setName] = useState<string>(() => {
    try { return localStorage.getItem("ebName") || ""; } catch { return ""; }
  });
  const [menuOpen, setMenuOpen] = useState(false);
  const [ping, setPing] = useState<string | null>(null);
  // Unread notification count for the topbar bell (matches the static portal's
  // bell, which prefs-extras.js renders elsewhere but doesn't run in this shell).
  const [unread, setUnread] = useState(0);
  // Unread in-app DMs → badge on the sidebar Inbox link (the static pages get
  // the same number from prefs-extras.js updateInboxBadge).
  const [dmUnread, setDmUnread] = useState(0);
  const menuRef = useRef<HTMLDivElement>(null);
  const admin = isAdmin();          // strict — the Contacts link only
  const adminClass = isAdminClass(); // includes Head Manager
  const owner = isOwner();
  const roleKey = (role || "agent").toLowerCase();
  const roleLabel = ROLE_LABEL[roleKey] || "Admin";
  const agentView = roleKey === "agent";
  const smsLinks = SMS_LINKS.filter((l) => l.show());
  // Per-role filter that mirrors the portal pages exactly.
  const showLink = (l: PortalLink) => !(l.hideRoles || []).includes(roleKey);
  // Notifications is drawn last, at the bottom of the nav (owner, 2026-12-14).
  const portalLinks = PORTAL_LINKS.filter((l) => showLink(l) && l.href !== "/notifications.html");
  const notifLink = PORTAL_LINKS.find((l) => l.href === "/notifications.html");
  const workspaceLinks = WORKSPACE_LINKS.filter(showLink);

  // Reflect the collapse choice on <html data-sidebar> (the CSS keys off it) and
  // persist it so the portal pages pick up the same state.
  useEffect(() => {
    const v = collapsed ? "icons" : "labels";
    document.documentElement.setAttribute("data-sidebar", v);
    try { localStorage.setItem("ebSidebar", v); } catch { /* ignore */ }
  }, [collapsed]);

  useEffect(() => {
    const s = getSocket();
    setConnected(s.connected);
    const on = () => setConnected(true);
    const off = () => setConnected(false);
    const onPing = (p: { message?: string; phone_number?: string }) => {
      setPing(`${p?.message || "A manager pinged you about a lead."}${p?.phone_number ? ` (${p.phone_number})` : ""}`);
      leadOfferedSound();
      window.setTimeout(() => setPing(null), 7000);
    };
    s.on("connect", on);
    s.on("disconnect", off);
    s.on("sms:ping", onPing);
    return () => {
      s.off("connect", on);
      s.off("disconnect", off);
      s.off("sms:ping", onPing);
    };
  }, []);

  // Sidebar Inbox badge: unread in-app DMs addressed to me. Refreshed on load,
  // on every realtime DM event, when the tab regains focus, and every 30s.
  useEffect(() => {
    let alive = true;
    let timer: number | null = null;
    const refresh = () => {
      api<{ unread?: number }>("/inbox/dm/unread-count")
        .then((r) => { if (alive) setDmUnread(r?.unread || 0); })
        .catch(() => { /* keep the last count */ });
    };
    const refreshSoon = () => {
      if (timer) window.clearTimeout(timer);
      timer = window.setTimeout(refresh, 400);
    };
    refresh();
    const s = getSocket();
    // Hand announcement + meeting nudges to the shared popups (announcements.js,
    // meeting-reminder.js), which listen for the same window event the portal's api.js dispatches.
    const relay = (data: unknown) => {
      const kind = (data as { kind?: string } | null)?.kind;
      if (kind === "announcement" || kind === "meeting") {
        window.dispatchEvent(new CustomEvent("launchpad:realtime:inapp_message", { detail: data }));
      }
    };
    s.on("inapp_message", relay);
    s.on("inapp_message", refreshSoon);
    s.on("inapp_read", refreshSoon);
    s.on("connect", refreshSoon);
    window.addEventListener("focus", refreshSoon);
    const iv = window.setInterval(refresh, 30000);
    return () => {
      alive = false;
      if (timer) window.clearTimeout(timer);
      window.clearInterval(iv);
      s.off("inapp_message", relay);
      s.off("inapp_message", refreshSoon);
      s.off("inapp_read", refreshSoon);
      s.off("connect", refreshSoon);
      window.removeEventListener("focus", refreshSoon);
    };
  }, []);

  useEffect(() => {
    let alive = true;
    api<{ avatar_url?: string | null; first_name?: string; last_name?: string; email?: string }>("/auth/me")
      .then((u) => {
        if (!alive) return;
        const url = u?.avatar_url || null;
        setAvatar(url);
        const full = `${u?.first_name || ""} ${u?.last_name || ""}`.trim() || u?.email || "";
        if (full) {
          setName(full);
          try { localStorage.setItem("ebName", full); } catch { /* ignore */ }
        }
        try {
          if (url) localStorage.setItem("ebAvatar", url);
          else localStorage.removeItem("ebAvatar");
        } catch { /* ignore */ }
      })
      .catch(() => { /* keep cached avatar / name / initials */ });
    return () => { alive = false; };
  }, []);

  // Topbar bell unread count — same source the static portal bell uses.
  useEffect(() => {
    let alive = true;
    api<{ unread_count?: number }>("/notifications?page=1&size=1")
      .then((r) => { if (alive) setUnread(r?.unread_count || 0); })
      .catch(() => { /* no badge on error */ });
    return () => { alive = false; };
  }, []);

  // Close the account menu on outside-click / Escape.
  useEffect(() => {
    if (!menuOpen) return;
    const onClick = (e: MouseEvent) => {
      if (menuRef.current && !menuRef.current.contains(e.target as Node)) setMenuOpen(false);
    };
    const onKey = (e: KeyboardEvent) => { if (e.key === "Escape") setMenuOpen(false); };
    document.addEventListener("mousedown", onClick);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onClick);
      document.removeEventListener("keydown", onKey);
    };
  }, [menuOpen]);

  const onLogout = () => {
    try {
      localStorage.removeItem("ebRole");
      localStorage.removeItem("ebName");
      localStorage.removeItem("ebAvatar");
    } catch { /* ignore */ }
    logout();
  };

  return (
    <>
      <aside className={`sidebar${navOpen ? " open" : ""}`}>
        <a className="sb-brand" href={`/sms/#${smsDefaultRoute()}`}>
          {/* Brand mark served from the site root — the same asset the static
              portal uses. Full lockup is unreadable at sidebar size. */}
          <img className="sb-brand-logo" src="/assets/logo-mark.png" alt="Insurance Alliance Group" />
        </a>
        <nav className="sb-nav">
          {SHOW_ASK_BRAIN && (
            <a className="sb-item sb-featured" href="/ask-the-brain.html">
              <Icon name="brain" />
              <span className="sb-tip">Ask the Brain</span>
            </a>
          )}
          {portalLinks.map((l) => (
            <a key={l.href} className="sb-item" href={l.href}>
              <Icon name={l.icon} />
              <span className="sb-tip">{agentView && l.agentLabel ? l.agentLabel : l.label}</span>
            </a>
          ))}

          {/* Leads — the active section (Lead Manager + Appointments), internal hash routes */}
          <div className="sb-group open">
            <button className="sb-group-head" type="button">
              Leads
              <svg
                className="sb-chev"
                viewBox="0 0 24 24"
                fill="none"
                stroke="currentColor"
                strokeLinecap="round"
                strokeLinejoin="round"
              >
                <path d="m9 6 6 6-6 6" />
              </svg>
            </button>
            <div className="sb-group-body">
              {/* Lead Manager + SMS Manager first; SMS Monitoring is rendered AFTER the
                  admin dashboards below, to match the static sidebar order. */}
              {smsLinks.filter((l) => l.to !== "/monitoring").map((l) => (
                <NavLink
                  key={l.to}
                  to={l.to}
                  className={({ isActive }) =>
                    `sb-item${isActive ? " active" : ""}`
                  }
                  onClick={() => setNavOpen(false)}
                >
                  <Icon name={l.icon} />
                  <span className="sb-tip">{l.label}</span>
                </NavLink>
              ))}
              {/* Sales Dashboard (admin-class, Head Manager included) is bundled into
                  the SMS section, under SMS Manager. */}
              {adminClass && (
                <NavLink
                  to="/sales-dashboard"
                  className={({ isActive }) => `sb-item${isActive ? " active" : ""}`}
                  onClick={() => setNavOpen(false)}
                >
                  <Icon name="chart" />
                  <span className="sb-tip">Sales Dashboard</span>
                </NavLink>
              )}
              {/* DID Fleet (admin-only) — static portal page (did-fleet.html), in the SMS
                  section under Sales Dashboard, mirroring its placement + admin gating so the
                  SPA sidebar stays consistent with the static one (error-boundary.js #sbSms). */}
              {SHOW_DID_FLEET && adminClass && (
                <a className="sb-item" href="/did-fleet.html" aria-label="DID Fleet">
                  <Icon name="broadcast" />
                  <span className="sb-tip">DID Fleet</span>
                </a>
              )}
              {/* SMS Monitoring (dev-only) — placed AFTER the admin dashboards so the SPA
                  order matches the static sidebar (Lead Manager, SMS Manager, Sales
                  Dashboard, DID Fleet, SMS Monitoring). */}
              {canSeeMonitoring() && (
                <NavLink
                  to="/monitoring"
                  className={({ isActive }) => `sb-item${isActive ? " active" : ""}`}
                  onClick={() => setNavOpen(false)}
                >
                  <Icon name="activity" />
                  <span className="sb-tip">SMS Monitoring</span>
                </NavLink>
              )}
              {/* Appointments — in the Leads section (matches the static sidebar). */}
              {showLink(APPOINTMENTS_LINK) && (
                <a className="sb-item" href={APPOINTMENTS_LINK.href}>
                  <Icon name={APPOINTMENTS_LINK.icon} />
                  <span className="sb-tip">{APPOINTMENTS_LINK.label}</span>
                </a>
              )}
            </div>
          </div>

          <div className="sb-group open">
            <button className="sb-group-head" type="button">
              Workspaces
              <svg
                className="sb-chev"
                viewBox="0 0 24 24"
                fill="none"
                stroke="currentColor"
                strokeLinecap="round"
                strokeLinejoin="round"
              >
                <path d="m9 6 6 6-6 6" />
              </svg>
            </button>
            <div className="sb-group-body">
              {workspaceLinks.map((l) => (
                <a key={l.href} className="sb-item" href={l.href}>
                  <Icon name={l.icon} />
                  <span className="sb-tip">{agentView && l.agentLabel ? l.agentLabel : l.label}</span>
                  {l.href === "/inbox.html" && dmUnread > 0 && (
                    <span className="sb-badge">{dmUnread > 99 ? "99+" : dmUnread}</span>
                  )}
                </a>
              ))}
              {/* Training — INTERNAL SPA route for agents + admin-class + dev (the
                  static sidebar injects the same link via prefs-extras.js). */}
              {canSeeTraining() && (
                <NavLink
                  to="/training"
                  className={({ isActive }) => `sb-item${isActive ? " active" : ""}`}
                  onClick={() => setNavOpen(false)}
                >
                  <Icon name="graduation" />
                  <span className="sb-tip">Training</span>
                </NavLink>
              )}
              {/* Meetings — every role (static sidebar: prefs-extras.js). */}
              <NavLink
                to="/meetings"
                className={({ isActive }) => `sb-item${isActive ? " active" : ""}`}
                onClick={() => setNavOpen(false)}
              >
                <Icon name="video" />
                <span className="sb-tip">Meetings</span>
              </NavLink>
              {/* Expenses + Contacts are INTERNAL SPA routes, so they're NavLinks
                  rather than PortalLink hrefs — but they belong with the back-office
                  pages here, not in the Leads group. Mirrors the static sidebar
                  (services/error-boundary.js injects the same two). */}
              {owner && (
                <NavLink
                  to="/expenses"
                  className={({ isActive }) => `sb-item${isActive ? " active" : ""}`}
                  onClick={() => setNavOpen(false)}
                >
                  <Icon name="wallet" />
                  <span className="sb-tip">Expenses</span>
                </NavLink>
              )}
              {/* Contacts: strict admin — a Head Manager is deliberately excluded. */}
              {admin && (
                <NavLink
                  to="/contacts"
                  className={({ isActive }) => `sb-item${isActive ? " active" : ""}`}
                  onClick={() => setNavOpen(false)}
                >
                  <Icon name="contacts" />
                  <span className="sb-tip">Contacts</span>
                </NavLink>
              )}
            </div>
          </div>
          {notifLink && showLink(notifLink) && (
            <a className="sb-item" href={notifLink.href} style={{ marginTop: "auto" }}>
              <Icon name={notifLink.icon} />
              <span className="sb-tip">{notifLink.label}</span>
            </a>
          )}
        </nav>
        <div className="sb-bottom">
          <a className="sb-item" href="/settings.html" style={{flex: "0 1 auto"}}>
            <svg
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              strokeLinecap="round"
              strokeLinejoin="round"
            >
              <circle cx="12" cy="12" r="3" />
              <path d="M19.4 15a1.6 1.6 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.6 1.6 0 0 0-1.8-.3 1.6 1.6 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1A1.6 1.6 0 0 0 9 19.4a1.6 1.6 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.6 1.6 0 0 0 .3-1.8 1.6 1.6 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1A1.6 1.6 0 0 0 4.6 9a1.6 1.6 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.6 1.6 0 0 0 1.8.3H9a1.6 1.6 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1c0 .6.4 1.2 1 1.5a1.6 1.6 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.6 1.6 0 0 0-.3 1.8V9c.3.6.9 1 1.5 1H21a2 2 0 1 1 0 4h-.1c-.6 0-1.2.4-1.5 1Z" />
            </svg>
            <span className="sb-tip">Settings</span>
          </a>
          <button
            className="sb-item"
            type="button"
            onClick={logout}
            style={{ flex: "0 0 38px", width: "38px", padding: 0, justifyContent: "center" }}
          >
            <svg
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              strokeLinecap="round"
              strokeLinejoin="round"
            >
              <path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4" />
              <path d="m16 17 5-5-5-5" />
              <path d="M21 12H9" />
            </svg>
            <span className="sb-tip" style={{display:"none"}}>Log out</span>
          </button>
        </div>
        <button
          type="button"
          className="sb-collapse-btn"
          aria-label={collapsed ? "Expand sidebar" : "Collapse sidebar"}
          onClick={(e) => { e.stopPropagation(); setCollapsed((c) => !c); }}
        >
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeLinecap="round" strokeLinejoin="round">
            <path d="m15 18-6-6 6-6" />
          </svg>
        </button>
      </aside>

      <div
        className={`sb-overlay${navOpen ? " open" : ""}`}
        onClick={() => setNavOpen(false)}
      />

      <header className="topbar">
        <button
          className="menu-toggle"
          type="button"
          aria-label="Open menu"
          onClick={() => setNavOpen((v) => !v)}
        >
          <svg
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            strokeWidth={1.8}
            strokeLinecap="round"
            strokeLinejoin="round"
          >
            <path d="M3 6h18M3 12h18M3 18h18" />
          </svg>
        </button>
        {SHOW_SEARCH && <div className="search">
          <svg
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            strokeLinecap="round"
            strokeLinejoin="round"
          >
            <circle cx="11" cy="11" r="7" />
            <path d="m21 21-4.3-4.3" />
          </svg>
          <input placeholder="Search SMS leads, agents…" />
          <kbd className="flex-none rounded bg-black/5 px-1.5 py-0.5 text-[0.6875rem] font-semibold text-ink-muted">⌘K</kbd>
        </div>}
        <div className="tb-right">
          <ModeToggle />
          <a className="icon-btn" href="/notifications.html" aria-label="Notifications">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeLinecap="round" strokeLinejoin="round">
              <path d="M6 8a6 6 0 1 1 12 0c0 7 3 7 3 9H3c0-2 3-2 3-9Z" />
              <path d="M10 21a2 2 0 0 0 4 0" />
            </svg>
            {unread > 0 && <span className="nb-badge">{unread > 9 ? "9+" : unread}</span>}
          </a>
          <div className="relative" ref={menuRef}>
            <button
              className="avatar"
              type="button"
              aria-label="Account"
              aria-haspopup="menu"
              aria-expanded={menuOpen}
              onClick={() => setMenuOpen((v) => !v)}
              style={
                avatar
                  ? {
                      backgroundImage: `url(${avatar})`,
                      backgroundSize: "cover",
                      backgroundPosition: "center",
                      color: "transparent",
                    }
                  : undefined
              }
            >
              {initials}
            </button>
            {menuOpen && (
              <div
                role="menu"
                className="absolute right-0 z-50 mt-2 w-64 overflow-hidden rounded-2xl border border-hairline bg-white shadow-xl ring-1 ring-black/5"
              >
                <div className="border-b border-hairline-soft px-4 py-3">
                  <div className="text-[11px] font-semibold uppercase tracking-wide text-ink-faint">
                    Signed in as
                  </div>
                  <div className="mt-0.5 text-base font-bold text-ink">{name || roleLabel}</div>
                  <div className="text-sm text-ink-muted">{roleLabel}</div>
                </div>
                <a
                  href="/settings.html"
                  role="menuitem"
                  className="flex items-center gap-2.5 px-4 py-2.5 text-sm font-medium text-ink hover:bg-black/5"
                >
                  <svg className="h-4 w-4" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeLinecap="round" strokeLinejoin="round">
                    <circle cx="12" cy="12" r="3" />
                    <path d="M19.4 15a1.6 1.6 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.6 1.6 0 0 0-1.8-.3 1.6 1.6 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1A1.6 1.6 0 0 0 9 19.4a1.6 1.6 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.6 1.6 0 0 0 .3-1.8 1.6 1.6 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1A1.6 1.6 0 0 0 4.6 9a1.6 1.6 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.6 1.6 0 0 0 1.8.3H9a1.6 1.6 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1c0 .6.4 1.2 1 1.5a1.6 1.6 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.6 1.6 0 0 0-.3 1.8V9c.3.6.9 1 1.5 1H21a2 2 0 1 1 0 4h-.1c-.6 0-1.2.4-1.5 1Z" />
                  </svg>
                  Settings
                </a>
                <a
                  href="/notifications.html"
                  role="menuitem"
                  className="flex items-center gap-2.5 px-4 py-2.5 text-sm font-medium text-ink hover:bg-black/5"
                >
                  <svg className="h-4 w-4" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeLinecap="round" strokeLinejoin="round">
                    <path d="M6 8a6 6 0 1 1 12 0c0 7 3 7 3 9H3c0-2 3-2 3-9Z" />
                    <path d="M10 21a2 2 0 0 0 4 0" />
                  </svg>
                  Notifications
                </a>
                <div className="border-t border-hairline-soft" />
                <button
                  type="button"
                  role="menuitem"
                  onClick={onLogout}
                  className="flex w-full items-center gap-2.5 px-4 py-2.5 text-sm font-semibold text-danger hover:bg-danger/10"
                >
                  <svg className="h-4 w-4" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeLinecap="round" strokeLinejoin="round">
                    <path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4" />
                    <path d="m16 17 5-5-5-5" />
                    <path d="M21 12H9" />
                  </svg>
                  Log out
                </button>
              </div>
            )}
          </div>
        </div>
      </header>

      <main className="main">
        <Outlet />
      </main>

      {/* The Zoom meeting this tab is in: stays on while moving between screens */}
      <LiveMeeting />

      {/* Global blocking lead-offer modal — covers every SMS route */}
      <LeadOfferOverlay />

      {/* YES-reply auto dialer: headset line + live-call screen pop */}
      <AgentLine />

      {/* Manual dialing: the Dial drawer + its mini dock (opened from the
          Lead Manager / Auto Dialer pages) */}
      <DialDrawer />

      {/* Manager ping toast */}
      {ping && (
        <div className="fixed right-4 top-4 z-[9600] max-w-sm rounded-xl border border-pending/40 bg-white px-4 py-3 text-sm font-medium text-ink shadow-xl">
          🔔 {ping}
        </div>
      )}
    </>
  );
}


/** Light / dark switch in the topbar. Flips `ebMode` (the key Settings →
 *  Appearance and the static portal's header switch use), saved in this
 *  browser. Follows changes made elsewhere by watching html[data-mode]. */
function ModeToggle() {
  const read = () => document.documentElement.getAttribute("data-mode") === "dark";
  const [dark, setDark] = useState(read);
  useEffect(() => {
    const mo = new MutationObserver(() => setDark(read()));
    mo.observe(document.documentElement, { attributes: true, attributeFilter: ["data-mode"] });
    return () => mo.disconnect();
  }, []);
  const label = dark ? "Switch to light mode" : "Switch to dark mode";
  return (
    <button
      type="button"
      className="icon-btn"
      aria-label={label}
      aria-pressed={dark}
      title={label}
      onClick={() => {
        const next = dark ? "light" : "dark";
        try { localStorage.setItem("ebMode", next); } catch { /* private mode */ }
        applyMode(next);
      }}
    >
      {dark ? (
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeLinecap="round" strokeLinejoin="round">
          <circle cx="12" cy="12" r="4" />
          <path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4" />
        </svg>
      ) : (
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeLinecap="round" strokeLinejoin="round">
          <path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8Z" />
        </svg>
      )}
    </button>
  );
}
