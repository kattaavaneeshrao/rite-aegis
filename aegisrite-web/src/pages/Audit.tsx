/* Audit Ledger (the prototype's auditTab): every decision, change and action, newest first, and a check that the
   hash chain is intact. A second tab holds the Audit agent's interval reviews (Aegis v2). */

import { useState } from "react";
import { useNavigate, useParams } from "react-router-dom";
import { useInfiniteQuery } from "@tanstack/react-query";
import { api } from "../api/client";
import { fetchAuditBlocks } from "../api/incidents";
import type { AuditVerification } from "../api/types";
import { Chip, Failed, Icon, Loading, stamp } from "../ui/kit";
import { useOverlays } from "../ui/overlays";
import { AuditReports } from "./AuditReports";

const PAGE = 50;
const short = (h: string | null) => (h ? `${h.slice(0, 10)}…` : "");

export function Audit() {
  const navigate = useNavigate();
  const tab = useParams().tab === "reviews" ? "reviews" : "ledger";
  return (
    <>
      <div className="page-head">
        <h1>Audit Ledger</h1>
      </div>
      <div className="tabs">
        {[
          ["ledger", "Ledger"],
          ["reviews", "Interval reviews"],
        ].map(([id, label]) => (
          <button key={id} className={`tab ${tab === id ? "is-on" : ""}`} onClick={() => navigate(`/audit/${id}`)}>
            {label}
          </button>
        ))}
      </div>
      {tab === "ledger" ? <Ledger /> : <AuditReports />}
    </>
  );
}

function Ledger() {
  const { toast } = useOverlays();
  const [verified, setVerified] = useState<AuditVerification | null>(null);
  const [checking, setChecking] = useState(false);
  const blocks = useInfiniteQuery({
    queryKey: ["audit", "blocks"],
    queryFn: ({ pageParam }) => fetchAuditBlocks(PAGE, pageParam),
    initialPageParam: 0,
    getNextPageParam: (last, all) => (last.length < PAGE ? undefined : all.length * PAGE),
  });
  const rows = blocks.data?.pages.flat();
  const verify = async () => {
    setChecking(true);
    try {
      setVerified(await api<AuditVerification>("/api/v1/audit/verify"));
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
    } finally {
      setChecking(false);
    }
  };
  return (
    <>
      <p className="lede">Every decision, change and action, chained so that tampering shows.</p>
      <div className="row" style={{ marginBottom: 12 }}>
        {verified &&
          (verified.valid ? (
            <Chip tone="ok" icon={false}>
              <Icon name="check" size={12} /> Chain verified · {verified.total_blocks} blocks · tip {short(verified.tip_hash)}
            </Chip>
          ) : (
            <Chip tone="critical" icon={false}>
              <Icon name="octagon" size={12} /> Chain broken at block {verified.corrupted_sequence}: {verified.verification_message}
            </Chip>
          ))}
        <span className="spacer" />
        <button className="btn" onClick={() => void verify()} disabled={checking}>
          <Icon name="shield" /> {checking ? "Verifying…" : "Verify the chain"}
        </button>
      </div>
      {blocks.isError ? (
        <Failed what="the audit ledger" error={blocks.error} />
      ) : !rows ? (
        <Loading what="the audit ledger" />
      ) : (
        <>
          <div className="tbl-wrap">
            <table className="tbl">
              <thead>
                <tr>
                  <th scope="col">Seq</th>
                  <th scope="col">Time</th>
                  <th scope="col">Actor</th>
                  <th scope="col">Event</th>
                  <th scope="col">Target</th>
                  <th scope="col">Reason</th>
                  <th scope="col">Hash</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((b) => (
                  <tr key={b.id}>
                    <td className="mono">{b.sequence_number}</td>
                    <td className="small">{stamp(b.timestamp)}</td>
                    <td className="small">{b.actor ?? <span className="muted">not recorded</span>}</td>
                    <td className="mono small">{b.event_type}</td>
                    <td className="mono small">
                      {b.target_type} {b.target_id}
                    </td>
                    <td className="small">{b.reason}</td>
                    <td className="mono small muted" title={`prev ${b.prev_hash}`}>
                      {short(b.block_hash)}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {blocks.hasNextPage && (
            <div className="row" style={{ marginTop: 12 }}>
              <button className="btn btn--sm" onClick={() => void blocks.fetchNextPage()} disabled={blocks.isFetchingNextPage}>
                {blocks.isFetchingNextPage ? "Loading…" : "Load more"}
              </button>
            </div>
          )}
        </>
      )}
    </>
  );
}
