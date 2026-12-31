/* "Revert PR": one click, with a reason, asks the SDLC service to open a pull request that undoes the merged fix. It shows
   when Post QA failed (the work ended after its retry, or the deployment was never confirmed) or the fix is merged,
   deploying, being verified or resolved. Nothing is merged by Aegis: the revert pull request is opened on the code host
   and a person merges it there, so after the click this shows "Revert PR #n opened - View on GitHub". */

import { useState } from "react";
import { ApiError, post } from "../api/client";
import type { CodeWork } from "../api/types";
import { useSession } from "../session";
import { Icon } from "../ui/kit";
import { useOverlays } from "../ui/overlays";
import { useRefreshIncident } from "./parts";

/** Aegis's endpoint in front of the SDLC service's `POST /v1/work-items/{id}/revert` (approver roles; 409 NOT_MERGED, 409
    REVERT_ALREADY_OPENED, 422 REVERT_NOT_SUPPORTED when the code host cannot revert). It answers with the code fix. */
export const revertCodeFix = (id: string, reason: string) => post<CodeWork>(`/api/v1/incidents/${id}/sdlc/revert`, { reason: reason.trim() });

/** The statuses in which the pull request was merged, however far the service took it since. */
const MERGED = ["MERGED", "DEPLOYING", "POST_QA", "RESOLVED"];
/** A work item that failed after the merge: the deployment was not confirmed, or Post QA failed again after its retry. */
const FAILED_AFTER_MERGE = ["deploy_not_confirmed", "post_qa_retry_exhausted"];

export const canRevert = (work: Pick<CodeWork, "status" | "end_reason" | "work_item_id">): boolean =>
  !!work.work_item_id && (MERGED.includes(work.status) || (work.status === "FAILED" && FAILED_AFTER_MERGE.includes(work.end_reason ?? "")));

const link = (url: string | null | undefined) => (url && /^https?:\/\//i.test(url) ? url : null);

export function RevertPrButton({ id, work }: { id: string; work: CodeWork }) {
  const { can } = useSession();
  const { ask, toast } = useOverlays();
  const refresh = useRefreshIncident();
  const [sending, setSending] = useState(false);
  const [opened, setOpened] = useState<{ url: string | null; number: number | null } | null>(null);

  const url = opened?.url ?? work.revert_pr_url ?? null;
  const number = opened?.number ?? work.revert_pr_number ?? null;
  if (opened || url || number !== null) {
    const href = link(url);
    return (
      <div className="row small" role="status">
        <Icon name="check" size={16} />
        <span>
          Revert PR{number !== null ? ` #${number}` : ""} opened -{" "}
          {href ? (
            <a href={href} target="_blank" rel="noopener noreferrer">
              View on GitHub
            </a>
          ) : (
            <span className="mono">{url}</span>
          )}
        </span>
      </div>
    );
  }
  if (!can.approve || !canRevert(work)) return null;

  const revert = async () => {
    const reason = await ask({
      title: "Revert this fix?",
      body: "The SDLC service opens a pull request on the code host that undoes the merged fix. Aegis never merges it: a person reviews and merges it there.",
      reason: "Why is it reverted?",
      ok: "Open revert PR",
      tone: "bad",
    });
    if (reason === null) return;
    setSending(true);
    try {
      const done = await revertCodeFix(id, reason);
      setOpened({ url: done.revert_pr_url ?? null, number: done.revert_pr_number ?? null });
      toast("The revert pull request is open. Review and merge it on the code host.", "ok");
    } catch (err) {
      if (err instanceof ApiError && (err.status === 409 || err.status === 422)) toast(err.message, "info");
      else toast(err instanceof Error ? err.message : String(err), "bad");
    } finally {
      setSending(false);
      refresh(id);
    }
  };

  return (
    <div className="row small">
      <span className="muted">The fix is merged. If it misbehaves, revert it.</span>
      <span className="spacer" />
      <button className="btn btn--sm btn--bad" onClick={() => void revert()} disabled={sending}>
        <Icon name="x" /> {sending ? "Opening…" : "Revert PR"}
      </button>
    </div>
  );
}
