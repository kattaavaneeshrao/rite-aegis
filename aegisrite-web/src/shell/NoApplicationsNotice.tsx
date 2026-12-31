/* Shown on every page while no application is registered. Most pages work on the selected application, so until an
   Admin registers one they show the registration form (Admins) or nothing (everyone else); this says why. */

import { Link } from "react-router-dom";
import { Icon } from "../ui/kit";

export function NoApplicationsNotice({ admin, formBelow }: { admin: boolean; formBelow: boolean }) {
  return (
    <div className="banner banner--warn" role="alert" style={{ marginBottom: 16 }}>
      <Icon name="alert" size={18} />
      <div className="banner__body">
        <b>There are no applications registered.</b>{" "}
        {!admin ? (
          <>Ask an Admin to register one under Applications &amp; Environments to proceed.</>
        ) : formBelow ? (
          <>Register one below to proceed: Incidents &amp; Approvals, the Dashboard, the System Map and the other pages work on an application.</>
        ) : (
          <>
            Register one to proceed: Incidents &amp; Approvals, the Dashboard, the System Map and the other pages work on an
            application. <Link to="/apps">Open Applications &amp; Environments</Link>
          </>
        )}
      </div>
    </div>
  );
}
