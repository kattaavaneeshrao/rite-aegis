/* Warnings about the model links, from the service (`warnings` on an agent, a model and a save). Today: the Code reviewer
   using the same model as the Coding agent. Saving is never blocked by them. */

import { Icon } from "../ui/kit";

export const REVIEWER_NOT_INDEPENDENT = "The Code reviewer uses the same model as the Coding agent, so its review is not independent";

/** The warnings as a banner; nothing is drawn when there are none. */
export function ModelWarnings({ warnings }: { warnings?: string[] | null }) {
  if (!warnings?.length) return null;
  return (
    <div className="banner banner--warn" role="alert" style={{ margin: "8px 0" }}>
      <Icon name="octagon" size={18} />
      <div className="banner__body">{warnings.join(" ")}</div>
    </div>
  );
}
