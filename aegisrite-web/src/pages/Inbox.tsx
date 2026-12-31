/* The home page: everything that needs this person, grouped by kind, each with its one primary action. */

import { useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import { INBOX_GROUPS, INBOX_KEY, runInboxAction, useInbox, type InboxItem } from "../api/inbox";
import { Chip, Failed, Loading, Prio, Since, EmptyState } from "../ui/kit";
import { useOverlays } from "../ui/overlays";

export function Inbox() {
  const inbox = useInbox();
  if (inbox.isPending) return <Loading what="your inbox" />;
  if (inbox.error) return <Failed what="your inbox" error={inbox.error} />;
  const { items, total } = inbox.data;

  return (
    <>
      <div className="row">
        <h1>Action Required</h1>
        <span className="spacer" />
        {total > 0 && <Chip tone="warn">{total} waiting</Chip>}
      </div>
      {total === 0 ? (
        <EmptyState icon="bell" title="No actions required right now" action={{ label: "Go to the dashboard", to: "/dashboard" }}>
          Approvals, suspected incidents and reviews that wait for a person show up here.
        </EmptyState>
      ) : (
        INBOX_GROUPS.map((group) => {
          const rows = items.filter((i) => i.kind === group.kind);
          if (!rows.length) return null;
          return (
            <section className="panel" key={group.kind} aria-label={group.title}>
              <div className="panel__head">
                <h2>{group.title}</h2>
                <Chip>{rows.length}</Chip>
                <span className="spacer" />
                <span className="hint">{group.hint}</span>
              </div>
              {rows.map((item) => (
                <InboxRow key={item.id} item={item} />
              ))}
            </section>
          );
        })
      )}
    </>
  );
}

function InboxRow({ item }: { item: InboxItem }) {
  const navigate = useNavigate();
  const queries = useQueryClient();
  const { ask, toast } = useOverlays();
  const [busy, setBusy] = useState(false);
  const { action } = item;

  const act = async () => {
    if (action.type === "navigate") {
      navigate(action.target);
      return;
    }
    if (action.type === "external") {
      // Only a web address is opened, as every other pull-request link in the console: the link comes from the
      // SDLC service, and a javascript: or data: one must never run here.
      if (/^https?:\/\//i.test(action.target)) window.open(action.target, "_blank", "noopener,noreferrer");
      else toast("This link is not a web address, so it was not opened.", "bad");
      return;
    }
    const answer = await ask({ title: action.label, body: action.confirm ?? `${action.label}?`, ok: action.label });
    if (answer === null) return;
    setBusy(true);
    try {
      await runInboxAction(action);
      toast("Done.", "ok");
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
    } finally {
      setBusy(false);
      void queries.invalidateQueries({ queryKey: INBOX_KEY });
    }
  };

  return (
    <div className="row inbox__row" data-kind={item.kind}>
      <Prio p={item.priority} />
      <div style={{ flex: 1, minWidth: 220 }}>
        <div>
          <Link to={`/incident/${item.incident_id}`}>
            <b className="mono">{item.incident_key}</b>
          </Link>{" "}
          {item.incident_title}
        </div>
        <div className="small muted">
          {item.product} · {item.environment} · {item.detail}
        </div>
      </div>
      <Since iso={item.since} />
      <button type="button" className="btn btn--primary btn--sm" disabled={busy} onClick={() => void act()}>
        {action.label}
      </button>
    </div>
  );
}
