/* The console: sign-in, then the shell with every page of the prototype. */

import { Navigate, Route, Routes, useLocation } from "react-router-dom";
import { ConsoleProvider } from "./console";
import { ActionCenter } from "./pages/ActionCenter";
import { Agents } from "./pages/Agents";
import { Act } from "./pages/Act";
import { Apps } from "./pages/Apps";
import { Audit } from "./pages/Audit";
import { Catalog } from "./pages/Catalog";
import { ChoosePassword } from "./pages/ChoosePassword";
import { Dashboard } from "./pages/Dashboard";
import { Detection } from "./pages/Detection";
import { Display } from "./pages/Display";
import { EnvSetup } from "./pages/EnvSetup";
import { Governance } from "./pages/Governance";
import { Health } from "./pages/Health";
import { IncidentPage } from "./pages/Incident";
import { Inbox } from "./pages/Inbox";
import { Oversight } from "./pages/Oversight";
import { Reports } from "./pages/Reports";
import { Security } from "./pages/Security";
import { Settings } from "./pages/Settings";
import { SignIn } from "./pages/SignIn";
import { SystemMap } from "./pages/SystemMap";
import { SessionProvider, useSession } from "./session";
import { Layout } from "./shell/Layout";
import { PendingTitle } from "./shell/PendingTitle";
import { Empty } from "./ui/kit";
import { OverlayProvider } from "./ui/overlays";

function Gate() {
  const { user, loading } = useSession();
  // A one-time link to choose a password opens whether or not anyone is signed in here.
  const { pathname } = useLocation();
  if (pathname === "/password") return loading ? <div className="signin" /> : <ChoosePassword />;
  if (loading) return <div className="signin" />;
  if (!user) return <SignIn />;
  return (
    <ConsoleProvider>
      <PendingTitle />
      <Routes>
        <Route element={<Layout />}>
          <Route index element={<Navigate to="/inbox" replace />} />
          <Route path="act/:token" element={<Act />} />
          <Route path="inbox" element={<Inbox />} />
          <Route path="dashboard" element={<Dashboard />} />
          <Route path="action" element={<ActionCenter />} />
          <Route path="action/:tab" element={<ActionCenter />} />
          <Route path="incident/:id" element={<IncidentPage />} />
          <Route path="map" element={<SystemMap />} />
          <Route path="health" element={<Health />} />
          <Route path="health/:tab" element={<Health />} />
          <Route path="reports" element={<Reports />} />
          <Route path="detection" element={<Detection />} />
          <Route path="detection/:tab" element={<Detection />} />
          <Route path="security" element={<Security />} />
          <Route path="security/:tab" element={<Security />} />
          <Route path="governance" element={<Governance />} />
          <Route path="catalog" element={<Catalog />} />
          <Route path="catalog/:tab" element={<Catalog />} />
          <Route path="audit" element={<Audit />} />
          <Route path="audit/:tab" element={<Audit />} />
          <Route path="oversight" element={<Oversight />} />
          <Route path="apps" element={<Apps />} />
          <Route path="apps/:product/:env" element={<EnvSetup />} />
          <Route path="settings" element={<Settings />} />
          <Route path="settings/:section" element={<Settings />} />
          <Route path="agents/ai-models" element={<Navigate to="/settings/models" replace />} />
          <Route path="agents" element={<Agents />} />
          <Route path="agents/:tab" element={<Agents />} />
          <Route path="people" element={<Navigate to="/settings/people" replace />} />
          <Route path="display" element={<Display />} />
          <Route path="*" element={<Empty title="This page does not exist." action={{ label: "Go to the dashboard", to: "/dashboard" }}>Check the address, or use the menu on the left.</Empty>} />
        </Route>
      </Routes>
    </ConsoleProvider>
  );
}

export function App() {
  return (
    <OverlayProvider>
      <SessionProvider>
        <Gate />
      </SessionProvider>
    </OverlayProvider>
  );
}
