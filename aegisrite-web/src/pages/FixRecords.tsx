/* Fix records, under Catalog (Aegis v2): after a fix held, the Verify agent drafts a record of the cause and what worked.
   A person approves it to add it to the knowledge base, where Diagnose and Planning find it next time, or rejects it. */

import { useState } from "react";
import { Link } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { AGENT_NAMES } from "../agents";
import { decideFixRecord, fetchFixRecords } from "../api/catalog";
import { ApiError } from "../api/client";
import type { FixRecord, FixRecordStatus } from "../api/types";
import { useHere } from "../console";
import { displayName } from "../incidents/wording";
import { useSession } from "../session";
import { Chip, Empty, Failed, Icon, Loading, Since, type Tone } from "../ui/kit";
import { useOverlays } from "../ui/overlays";

const PAGE = 50;
const STATUS_OPTIONS: { value: FixRecordStatus; label: string }[] = [
  { value: "pending", label: "Waiting for a decision" },
  { value: "approved", label: "Approved" },
  { value: "rejected", label: "Rejected" },
];
const STATUS_CHIP: Record<FixRecordStatus, [string, Tone]> = {
  pending: ["Waiting for a decision", "warn"],
  approved: ["Approved", "ok"],
  rejected: ["Rejected", "bad"],
};

export function FixRecords() {
  const { product } = useHere();
  const [status, setStatus] = useState<FixRecordStatus>("pending");
  const [limit, setLimit] = useState(PAGE);
  const q = useQuery({
    queryKey: ["fix-records", "list", product.key, status, limit],
    queryFn: () => fetchFixRecords({ product: product.key, status, limit }),
    refetchInterval: 30_000,
  });
  const empty = {
    pending: "Nothing is waiting. When a fix holds, Verify drafts a record and it appears here.",
    approved: "No record has been approved yet.",
    rejected: "No record has been rejected.",
  }[status];
  return (
    <div className="stack">
      <section className="panel">
        <div className="panel__head">
          <h2>
            <Icon name="bulb" /> Fix records for {product.name}
          </h2>
          {q.data && <span className="panel__meta">{q.data.length} shown</span>}
        </div>
        <p className="hint">
          What worked, written by {AGENT_NAMES.verify} once a fix held. An approved record joins the knowledge base, so the agents find it the next time the same fault appears.
        </p>
        <div className="row">
          <label className="small" htmlFor="fix-record-status">
            Show
          </label>
          <select
            id="fix-record-status"
            className="ctl"
            style={{ maxWidth: 220 }}
            value={status}
            onChange={(e) => {
              setStatus(e.target.value as FixRecordStatus);
              setLimit(PAGE);
            }}
          >
            {STATUS_OPTIONS.map((o) => (
              <option key={o.value} value={o.value}>
                {o.label}
              </option>
            ))}
          </select>
        </div>
      </section>
      {q.isError ? (
        <Failed what="the fix records" error={q.error} />
      ) : !q.data ? (
        <Loading what="the fix records" />
      ) : !q.data.length ? (
        <Empty title="No fix records.">{empty}</Empty>
      ) : (
        <>
          {q.data.map((r) => (
            <FixRecordCard key={r.id} r={r} />
          ))}
          {q.data.length >= limit && (
            <div>
              <button className="btn btn--sm" onClick={() => setLimit(limit + PAGE)}>
                Show more
              </button>
            </div>
          )}
        </>
      )}
    </div>
  );
}

/** Where an approved record is: in the knowledge base, or still on its way. */
export function KnowledgeNote({ r }: { r: FixRecord }) {
  if (r.status !== "approved") return null;
  return r.kb_pushed ? <Chip tone="ok">in knowledge base</Chip> : <Chip tone="warn">waiting to reach the knowledge base</Chip>;
}

export function FixRecordCard({ r }: { r: FixRecord }) {
  const { can, withFreshSignIn } = useSession();
  const { ask, toast } = useOverlays();
  const queries = useQueryClient();
  const [label, tone] = STATUS_CHIP[r.status] ?? [r.status, "neutral" as Tone];
  const pending = r.status === "pending";

  const decide = async (approve: boolean) => {
    const reason = await ask({
      title: approve ? "Approve this fix record?" : "Reject this fix record?",
      body: approve
        ? "It is added to the knowledge base, so the Diagnose and Decision agents can find it next time."
        : "It is not added to the knowledge base. The reason is kept with the record.",
      reason: "Reason",
      ok: approve ? "Approve" : "Reject",
      tone: approve ? "primary" : "bad",
    });
    if (reason === null) return;
    try {
      await withFreshSignIn(() => decideFixRecord(r.id, approve, reason));
      toast(approve ? "Approved: it goes to the knowledge base." : "Rejected: it stays out of the knowledge base.", approve ? "ok" : "info");
    } catch (err) {
      if (err instanceof ApiError && err.code === "ALREADY_DECIDED") {
        const by = err.details?.decided_by;
        toast(`It was already decided${typeof by === "string" && by ? `: ${by}` : ""}.`, "info");
      } else toast(err instanceof Error ? err.message : String(err), "bad");
    } finally {
      void queries.invalidateQueries({ queryKey: ["fix-records"] });
      void queries.invalidateQueries({ queryKey: ["incident", r.incident_id] });
    }
  };

  return (
    <section className={`panel ${pending ? "panel--flag-warn" : ""}`}>
      <div className="panel__head">
        <h2>
          <Icon name="wrench" /> {r.title}
        </h2>
        <Chip tone={tone}>{label}</Chip>
        <KnowledgeNote r={r} />
      </div>
      <div className="row small">
        <Link className="id" to={`/incident/${r.incident_id}`}>
          {r.incident_ref}
        </Link>
        <span className="mono muted">{r.environment}</span>
        <span className="muted">
          Drafted by {r.drafted_by === "verify" ? AGENT_NAMES.verify : "the fallback (no model draft)"} · <Since iso={r.drafted_at} />
        </span>
      </div>
      <div className="grid2">
        <div>
          <h3>Root cause</h3>
          <p className="small">{r.root_cause}</p>
        </div>
        <div>
          <h3>{r.resolution_type === "manual" ? "What fixed it (by hand)" : "What fixed it"}</h3>
          <p className="small">{r.resolution}</p>
          {r.actions.length > 0 && (
            <p className="small">
              {r.actions.map((a) => (
                <Chip key={a}>
                  <span className="mono">{a}</span>
                </Chip>
              ))}
            </p>
          )}
        </div>
      </div>
      <p className="small">
        <span className="muted">Verification:</span> {r.verification_outcome}
      </p>
      {r.decided_by && (
        <p className="small">
          <span className="muted">
            {r.status === "approved" ? "Approved" : "Rejected"} by {displayName(r.decided_by)}
            {r.decided_at ? <>, <Since iso={r.decided_at} /></> : null}:
          </span>{" "}
          {r.decision_reason}
        </p>
      )}
      {pending &&
        (can.approve ? (
          <div className="row">
            <button className="btn btn--sm btn--primary" onClick={() => void decide(true)}>
              Approve
            </button>
            <button className="btn btn--sm btn--bad" onClick={() => void decide(false)}>
              Reject
            </button>
          </div>
        ) : (
          <p className="hint">Only people who can approve actions decide fix records.</p>
        ))}
    </section>
  );
}
