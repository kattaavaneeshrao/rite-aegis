/* Settings, Accuracy: per agent, how often people gave a thumbs up over the last 30 and 90 days, and the latest
   reasons for a thumbs down. */

import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { fetchAccuracy, type AccuracyWindow } from "../api/feedback";
import { Empty, Failed, Loading } from "../ui/kit";
import { rel } from "../ui/kit";

export const percent = (w: AccuracyWindow) => (w.percent_up == null ? "No votes yet" : `${Math.round(w.percent_up)}% thumbs up (${w.up} of ${w.up + w.down})`);

export function AccuracySection() {
  const q = useQuery({ queryKey: ["feedback", "accuracy"], queryFn: fetchAccuracy });
  return (
    <>
      <p className="lede">How often people agreed with what each agent produced: thumbs up on the diagnosis, the fix and the code review.</p>
      {q.isError ? (
        <Failed what="the accuracy figures" error={q.error} />
      ) : !q.data ? (
        <Loading what="the accuracy figures" />
      ) : !q.data.length ? (
        <Empty title="No thumbs yet.">Give a thumbs up or down on an incident's diagnosis, fix or code review and it is counted here.</Empty>
      ) : (
        <div className="tbl-wrap">
          <table className="tbl">
            <thead>
              <tr>
                <th>Agent</th>
                <th>Last 30 days</th>
                <th>Last 90 days</th>
                <th>Latest thumbs-down reasons</th>
              </tr>
            </thead>
            <tbody>
              {q.data.map((a) => (
                <tr key={a.agent_key}>
                  <td>{a.name}</td>
                  <td>{percent(a.days_30)}</td>
                  <td>{percent(a.days_90)}</td>
                  <td>
                    {a.latest_down.length ? (
                      <ul className="bul small">
                        {a.latest_down.map((d, n) => (
                          <li key={n}>
                            {d.reason} <span className="muted">· {rel(d.given_at)} · </span>
                            <Link to={`/incident/${d.incident_id}`}>incident</Link>
                          </li>
                        ))}
                      </ul>
                    ) : (
                      <span className="muted small">None with a reason</span>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </>
  );
}
