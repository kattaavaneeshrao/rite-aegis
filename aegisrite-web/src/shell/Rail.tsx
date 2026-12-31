/* The left rail: the prototype's NAV. Daily work first; setup in an Admin group only Admins see. */

import { NavLink, useLocation } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { useInbox } from "../api/inbox";
import { useOversightSummary, usePendingApprovals, usePendingFixRecords, useReviews } from "../api/queries";
import { fetchOpenFindings, findingsKey } from "../pages/Security";
import { useScope } from "../console";
import { useSession } from "../session";
import { Icon } from "../ui/kit";

interface Item {
  to: string;
  label: string;
  icon: string;
  badge?: number;
  /** What the badge counts, for a hover. */
  badgeTitle?: string;
  tone?: "warn" | "bad" | "neutral";
  /** A page with no backend yet. */
  noApi?: boolean;
}

// Pages whose rail item is another's: an incident belongs to Incidents & Approvals.
const RAIL_OF: Record<string, string> = { incident: "action", display: "" };

export function Rail() {
  const { can } = useSession();
  const { product, loading, error } = useScope();
  // Operate and Review work on an application: until one is registered they are greyed out, not links
  const noApplications = !loading && !error && !product;
  const approvals = usePendingApprovals(product?.key);
  const reviews = useReviews();
  const inbox = useInbox();
  const fixRecords = usePendingFixRecords(product?.key, !!product && (can.approve || can.admin));
  const oversight = useOversightSummary(product?.key, !!product && (can.approve || can.admin));
  const findings = useQuery({
    queryKey: findingsKey(product?.key ?? ""),
    queryFn: () => fetchOpenFindings(product?.key ?? ""),
    enabled: !!product,
    refetchInterval: 60_000,
  });
  const here = useLocation().pathname.split("/")[1] || "inbox";
  const current = RAIL_OF[here] ?? here;

  const groups: { group: string; admin?: boolean; needsApplication?: boolean; items: Item[] }[] = [
    {
      group: "Operate",
      needsApplication: true,
      items: [
        { to: "inbox", label: "Action Required", icon: "bell", badge: inbox.data?.total, badgeTitle: "Things waiting on you", tone: "warn" },
        { to: "dashboard", label: "Dashboard", icon: "dashboard" },
        { to: "action", label: "Incidents & Approvals", icon: "zap", badge: approvals.data?.length, tone: "warn" },
        { to: "map", label: "System Map", icon: "map" },
        { to: "health", label: "System Health", icon: "activity" },
        { to: "reports", label: "Shift Reports", icon: "clip" },
      ],
    },
    {
      group: "Review",
      needsApplication: true,
      items: [
        { to: "detection", label: "Detect Review", icon: "radar", badge: reviews.data?.filter((r) => !r.verdict).length, tone: "neutral" },
        {
          to: "oversight",
          label: "Oversight",
          icon: "flag",
          badge: oversight.data?.unreviewed_serious,
          badgeTitle: "Serious reviews nobody has marked yet",
          tone: "bad",
        },
        { to: "security", label: "Security", icon: "shield", badge: findings.data?.length, tone: "bad" },
      ],
    },
    {
      group: "Admin",
      admin: true,
      items: [
        { to: "apps", label: "Applications & Environments", icon: "map" },
        { to: "settings", label: "Settings", icon: "sliders" },
        { to: "agents", label: "Agents & AI Models", icon: "bot" },
        { to: "governance", label: "Governance", icon: "power" },
        { to: "catalog", label: "Catalog", icon: "sliders", badge: fixRecords.data?.length, badgeTitle: "Fix records waiting for a decision", tone: "warn" },
        { to: "audit", label: "Audit Ledger", icon: "shield" },
      ],
    },
  ];

  return (
    <aside className="rail" aria-label="Primary">
      <NavLink className="brand" to="/">
        <img src="/brand/rite-mark.png" alt="" />
        <span className="brand__text">
          <b>Aegis</b>
          <small>by Rite</small>
        </span>
      </NavLink>
      <nav className="rail__nav">
        {groups
          .filter((g) => !g.admin || can.admin)
          .map((g) => (
            <div key={g.group}>
              <div className="rail__group">{g.group}</div>
              {g.items.map((n) =>
                noApplications && g.needsApplication ? (
                  <span
                    key={n.to}
                    className="rail__item rail__item--disabled"
                    aria-disabled="true"
                    title={`${n.label}: register an application first, under Applications & Environments`}
                  >
                    <Icon name={n.icon} size={18} />
                    <span className="rail__label">{n.label}</span>
                  </span>
                ) : (
                <NavLink
                  key={n.to}
                  to={`/${n.to}`}
                  className={`rail__item ${current === n.to ? "is-active" : ""}`}
                  title={`${n.label}${n.noApi ? " (needs backend API)" : ""}`}
                >
                  <Icon name={n.icon} size={18} />
                  <span className="rail__label">
                    {n.label}
                    {n.noApi && (
                      <>
                        {" "}
                        <span className="rail__api">API</span>
                      </>
                    )}
                  </span>
                  {!!n.badge && (
                    <span title={n.badgeTitle} className={`rail__badge ${n.tone === "bad" ? "rail__badge--bad" : n.tone === "neutral" ? "" : "rail__badge--warn"}`}>
                      {n.badge}
                    </span>
                  )}
                </NavLink>
                ),
              )}
            </div>
          ))}
      </nav>
      <div className="rail__foot">
        <div className="eyebrow" style={{ color: "var(--rite-sage)", fontSize: 10 }}>
          A Rite Software product
        </div>
        <img src="/brand/rite-wordmark-white.png" alt="Rite" />
      </div>
    </aside>
  );
}
