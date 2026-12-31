/* The browser tab's title carries how many approvals are waiting, so someone with the console in another tab sees it
   without any push notification: "(2) Pending approvals | Aegis". Nothing waiting: the plain title. */

import { useEffect } from "react";
import { usePendingApprovals } from "../api/queries";

export const BASE_TITLE = "Aegis";

export const titleFor = (pending: number) =>
  pending > 0 ? `(${pending}) Pending approval${pending === 1 ? "" : "s"} | ${BASE_TITLE}` : BASE_TITLE;

export function PendingTitle() {
  const pending = usePendingApprovals().data?.length ?? 0;
  useEffect(() => {
    document.title = titleFor(pending);
  }, [pending]);
  // Signing out leaves the plain title.
  useEffect(() => () => void (document.title = BASE_TITLE), []);
  return null;
}
