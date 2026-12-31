/* Under a database box's credentials: the statements that create the read-only monitoring user for its engine. */

import { Icon } from "../ui/kit";
import { useOverlays } from "../ui/overlays";
import { dbGrant } from "./dbGrants";

export function DbGrantHelp({ type, engine }: { type: string; engine: unknown }) {
  const { toast } = useOverlays();
  const g = type === "database" ? dbGrant(engine) : null;
  if (!g) return null;
  const sql = g.sql;
  return (
    <details className="grant-help" key={g.engine}>
      <summary>Create the read-only monitoring user</summary>
      <div className="grant-help__body">
        <p className="hint">{sql ? `Run this as an administrator of the ${g.engine} database, then enter the user and password above.` : g.note}</p>
        {sql && (
          <>
            <pre className="grant-help__sql" aria-label={`${g.engine} statements`}>
              {sql}
            </pre>
            <p className="hint">{g.note}</p>
            <button
              type="button"
              className="btn btn--sm"
              onClick={() =>
                void navigator.clipboard.writeText(sql).then(
                  () => toast("Statements copied.", "ok"),
                  () => toast("Couldn't copy: select the statements and copy them.", "warn"),
                )
              }
            >
              <Icon name="copy" /> Copy
            </button>
          </>
        )}
      </div>
    </details>
  );
}
