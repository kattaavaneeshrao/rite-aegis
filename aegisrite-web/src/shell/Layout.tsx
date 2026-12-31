/* The console's frame: rail, top bar, ticker and the page (the prototype's render()). Pages render only once the
   backend has listed the applications, since most pages work on the selected one; until an Admin registers the
   first, every page says so (NoApplicationsNotice) and Admins see Applications & Environments in place of the page.
   The setup pages that need no application open regardless. */

import { Outlet, useLocation } from "react-router-dom";
import { AskPanel } from "../ask/AskPanel";
import { AskProvider, useAsk } from "../ask/context";
import { useScope } from "../console";
import { Apps } from "../pages/Apps";
import { useSession } from "../session";
import { Empty, Failed, Loading } from "../ui/kit";
import { NoApplicationsNotice } from "./NoApplicationsNotice";
import { PageBoundary } from "./PageBoundary";
import { CommandBar } from "../search/CommandBar";
import { Rail } from "./Rail";
import { Ticker } from "./Ticker";
import { Topbar } from "./Topbar";

// Pages that work without a selected application: what an Admin sets up first.
const SETUP_PAGES = new Set(["inbox", "apps", "people", "agents", "audit", "display"]);

export function Layout() {
  return (
    <AskProvider>
      <Frame />
    </AskProvider>
  );
}

function Frame() {
  const { product, env, loading, error } = useScope();
  const { can } = useSession();
  const { open, width } = useAsk();
  const path = useLocation().pathname;
  const section = path.split("/")[1] ?? "";
  const setupPage = SETUP_PAGES.has(section);
  const noApplications = !loading && !error && !product;
  return (
    <>
      <Rail />
      <CommandBar />
      {/* The open panel takes the right of the screen; the page makes room for it. */}
      <div className="frame" style={open ? { paddingRight: `min(${width}px, 100vw)` } : undefined}>
        <Topbar />
        {product && env && <Ticker />}
        <main className="page">
          {/* A page that fails to draw says so here, and the rest of the console keeps working. */}
          <PageBoundary page={path}>
          {noApplications && (
            // the registration form is below on Applications & Environments and, for Admins, on every page that needs an application
            <NoApplicationsNotice admin={can.admin} formBelow={section === "apps" || (!setupPage && can.admin)} />
          )}
          {loading ? (
            <Loading what="the applications" />
          ) : error ? (
            <Failed what="the applications" error={error} />
          ) : setupPage ? (
            <Outlet />
          ) : !product ? (
            // Nothing is set up in advance: an Admin registers the first application here; everyone else has the notice.
            can.admin ? <Apps /> : null
          ) : !env ? (
            <Empty title={`${product.name} has no environments yet.`} action={{ label: "Open Applications", to: "/apps" }}>An Admin adds one under Applications &amp; Environments.</Empty>
          ) : (
            <Outlet />
          )}
          </PageBoundary>
        </main>
      </div>
      {product && env && <AskPanel />}
    </>
  );
}
