import { useState } from "react";
import { BrowserRouter, Route, Routes } from "react-router-dom";
import { Login } from "./components/Login";
import { Shell } from "./components/Shell";
import { getAdminKey, setAdminKey } from "./lib/api";
import { OverviewPage } from "./pages/Overview";
import { RequestsPage } from "./pages/Requests";
import { RequestDetailPage } from "./pages/RequestDetail";
import { ProvidersPage } from "./pages/Providers";
import { BreakersPage } from "./pages/Breakers";
import { QueuePage } from "./pages/Queue";
import { CostsPage } from "./pages/Costs";
import { ErrorsPage } from "./pages/Errors";
import { ConfigPage } from "./pages/Config";
import { AuditPage } from "./pages/Audit";
import { PlaygroundPage } from "./pages/Playground";

function NotFound() {
  return (
    <div className="state">
      <div className="state-icon">404</div>
      <h3>View not found</h3>
      <p>The console route you requested does not exist.</p>
    </div>
  );
}

export default function App() {
  const [connected, setConnected] = useState(() => Boolean(getAdminKey()));

  if (!connected) return <Login onConnect={() => setConnected(true)} />;

  return (
    <BrowserRouter basename="/dashboard">
      <Shell onDisconnect={() => { setAdminKey(""); setConnected(false); }}>
        <Routes>
          <Route path="/" element={<OverviewPage />} />
          <Route path="/requests" element={<RequestsPage />} />
          <Route path="/requests/:id" element={<RequestDetailPage />} />
          <Route path="/providers" element={<ProvidersPage />} />
          <Route path="/breakers" element={<BreakersPage />} />
          <Route path="/queue" element={<QueuePage />} />
          <Route path="/costs" element={<CostsPage />} />
          <Route path="/errors" element={<ErrorsPage />} />
          <Route path="/playground" element={<PlaygroundPage />} />
          <Route path="/config" element={<ConfigPage />} />
          <Route path="/audit" element={<AuditPage />} />
          <Route path="*" element={<NotFound />} />
        </Routes>
      </Shell>
    </BrowserRouter>
  );
}
