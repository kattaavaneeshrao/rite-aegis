/* Settings, Notifications, Email: the mail server, who is told, and which events are mailed. Beside Teams: the same events,
   sent to a default list and to the people involved. The password is never shown, only "Saved (ends 1234)". */

import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { emailSettingsKey, fetchEmailSettings, saveEmailSettings, sendTestEmail, type EmailSettings, type EmailTest } from "../api/emailSettings";
import { useSession } from "../session";
import { Chip, Failed, Loading, stamp } from "../ui/kit";
import { useOverlays } from "../ui/overlays";

const PRIORITIES = ["Critical", "High", "Medium", "Low"];
const ADDRESS = /^[^@\s,;<>]+@[^@\s,;<>]+$/;

/** The addresses in a box that takes commas, semicolons, spaces or new lines between them. */
export const parseAddresses = (text: string): string[] => text.split(/[\s,;]+/).filter(Boolean);

export function EmailNotifications() {
  const q = useQuery({ queryKey: emailSettingsKey, queryFn: fetchEmailSettings });
  const live = !!q.data && q.data.enabled && q.data.configured;
  return (
    <section className="panel" style={{ marginTop: 16 }} aria-labelledby="email-h">
      <div className="panel__head">
        <h2 id="email-h">Email</h2>
        {q.data && <Chip tone={live ? "ok" : "neutral"}>{live ? "On" : "Off"}</Chip>}
      </div>
      {q.isError ? (
        <Failed what="the email settings" error={q.error} />
      ) : !q.data ? (
        <Loading what="the email settings" />
      ) : (
        <EmailForm key={q.data.updated_at ?? q.data.source} saved={q.data} />
      )}
    </section>
  );
}

function EmailForm({ saved }: { saved: EmailSettings }) {
  const { withFreshSignIn } = useSession();
  const { ask, toast } = useOverlays();
  const queries = useQueryClient();
  const [on, setOn] = useState(saved.enabled);
  const [host, setHost] = useState(saved.host);
  const [port, setPort] = useState(String(saved.port));
  const [security, setSecurity] = useState<EmailSettings["security"]>(saved.security);
  const [username, setUsername] = useState(saved.username);
  const [password, setPassword] = useState("");
  const [removePassword, setRemovePassword] = useState(false);
  const [sender, setSender] = useState(saved.sender);
  const [recipients, setRecipients] = useState(saved.recipients.join("\n"));
  const [involved, setInvolved] = useState(saved.include_involved);
  const [priority, setPriority] = useState(saved.min_priority);
  const [events, setEvents] = useState<Set<string>>(new Set(saved.events.filter((e) => e.enabled).map((e) => e.kind)));
  const [testTo, setTestTo] = useState("");
  const [result, setResult] = useState<EmailTest | null>(null);
  const [testing, setTesting] = useState(false);

  const addresses = parseAddresses(recipients);
  const badAddress = addresses.find((a) => !ADDRESS.test(a));
  const portNumber = Number(port);
  const portOk = Number.isInteger(portNumber) && portNumber >= 1 && portNumber <= 65535;
  const senderBad = sender.trim() !== "" && !ADDRESS.test(sender.trim());
  const incomplete = on && (!host.trim() || !sender.trim());
  const valid = portOk && !badAddress && !senderBad && !incomplete;

  const toggle = (kind: string) =>
    setEvents((prev) => {
      const next = new Set(prev);
      if (next.has(kind)) next.delete(kind);
      else next.add(kind);
      return next;
    });

  const save = async () => {
    const reason = await ask({
      title: on ? "Save the email settings?" : "Save the email settings, with email off?",
      body: on ? "Aegis starts mailing the events you chose, from the moment you save." : "Aegis stops mailing events. Your settings are kept.",
      reason: "Reason",
      ok: "Save",
    });
    if (reason === null) return;
    try {
      const next = await withFreshSignIn(() =>
        saveEmailSettings({
          enabled: on,
          host: host.trim(),
          port: portNumber,
          security,
          username: username.trim(),
          // Left out keeps the saved password; "" removes it.
          ...(removePassword ? { password: "" } : password ? { password } : {}),
          sender: sender.trim(),
          recipients: addresses,
          include_involved: involved,
          min_priority: priority,
          events: [...events],
          reason,
        }),
      );
      queries.setQueryData(emailSettingsKey, next);
      toast("Email settings saved.", "ok");
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
    }
  };

  const test = async () => {
    setTesting(true);
    setResult(null);
    try {
      setResult(await sendTestEmail(parseAddresses(testTo)));
    } catch (err) {
      setResult({ ok: false, detail: err instanceof Error ? err.message : String(err), latency_ms: 0 });
    } finally {
      setTesting(false);
    }
  };

  const stored = saved.password_set && !removePassword;
  return (
    <div className="stack">
      <p className="lede">
        Aegis can email the events it sends to Microsoft Teams: to a list of addresses you choose, and to the people involved (the approver,
        the requester, the incident owner) when their address is in People &amp; roles. Each email links to the incident in Aegis. Choose
        below what is mailed, then use Send test email to check the server.
        {saved.source === "environment" && saved.configured ? " These values come from the server's SMTP settings until you save here." : ""}
      </p>
      <label className="row">
        <input type="checkbox" checked={on} onChange={(e) => setOn(e.target.checked)} /> <b>Send email notifications</b>
      </label>

      <div style={{ display: "grid", gap: 12, gridTemplateColumns: "repeat(auto-fit, minmax(240px, 1fr))" }}>
        <label className="field">
          <span className="field__label">SMTP host</span>
          <input className="ctl" value={host} onChange={(e) => setHost(e.target.value)} placeholder="smtp.example.com" />
        </label>
        <label className="field">
          <span className="field__label">Port</span>
          <input className="ctl" inputMode="numeric" value={port} onChange={(e) => setPort(e.target.value.replace(/[^0-9]/g, ""))} />
          {!portOk && <span className="field__error">Use 1 to 65535.</span>}
        </label>
        <label className="field">
          <span className="field__label">Security</span>
          <select className="ctl" value={security} onChange={(e) => setSecurity(e.target.value as EmailSettings["security"])}>
            <option value="STARTTLS">STARTTLS (usually port 587)</option>
            <option value="TLS">TLS from the start (usually port 465)</option>
            <option value="None">None (only inside a trusted network)</option>
          </select>
        </label>
        <label className="field">
          <span className="field__label">User name</span>
          <input className="ctl" value={username} onChange={(e) => setUsername(e.target.value)} autoComplete="off" />
        </label>
        <div className="field">
          <label className="field__label" htmlFor="email-password">
            Password
          </label>
          <input
            id="email-password"
            className="ctl"
            type="password"
            value={password}
            autoComplete="new-password"
            placeholder={stored ? "Leave empty to keep it" : ""}
            onChange={(e) => {
              setPassword(e.target.value);
              setRemovePassword(false);
            }}
          />
          <span className="hint">
            {stored ? `Saved (ends ${saved.password_hint || "..."}). Type to replace it.` : removePassword ? "It is removed when you save." : "None saved."}{" "}
            {stored && (
              <button type="button" className="btn btn--sm" onClick={() => setRemovePassword(true)}>
                Remove saved password
              </button>
            )}
          </span>
        </div>
        <label className="field">
          <span className="field__label">From address</span>
          <input className="ctl" value={sender} onChange={(e) => setSender(e.target.value)} placeholder="aegis@example.com" />
          {senderBad && <span className="field__error">That is not an email address.</span>}
        </label>
      </div>

      <label className="field">
        <span className="field__label">Default recipients (one per line)</span>
        <textarea className="ctl" rows={3} value={recipients} onChange={(e) => setRecipients(e.target.value)} placeholder="ops@example.com" />
        {badAddress ? (
          <span className="field__error" role="alert">
            {badAddress} is not an email address.
          </span>
        ) : (
          <span className="hint">These addresses get every email chosen below.</span>
        )}
      </label>
      <label className="row">
        <input type="checkbox" checked={involved} onChange={(e) => setInvolved(e.target.checked)} /> Also email the people involved in an event
      </label>
      <label className="row small">
        <span className="muted">Incidents opened or closed, from priority</span>
        <select className="ctl" aria-label="Notify from priority" value={priority} onChange={(e) => setPriority(e.target.value)}>
          {PRIORITIES.map((p) => (
            <option key={p}>{p}</option>
          ))}
        </select>
      </label>

      <fieldset className="field" style={{ border: 0, padding: 0, margin: 0 }}>
        <legend className="field__label">What is emailed</legend>
        <div className="stack" style={{ gap: 4 }}>
          {saved.events.map((e) => (
            <label key={e.kind} className="row">
              <input type="checkbox" checked={events.has(e.kind)} onChange={() => toggle(e.kind)} /> {e.label}
            </label>
          ))}
        </div>
        <span className="hint">
          An incident closing is only mailed when its opening was mailed. Approval and code fix emails are not held back by priority.
        </span>
      </fieldset>

      <div className="row">
        <button className="btn btn--primary" disabled={!valid} onClick={() => void save()}>
          Save email settings
        </button>
        {saved.updated_at && (
          <span className="hint">
            Saved {stamp(saved.updated_at)} by {saved.updated_by}
          </span>
        )}
      </div>

      <div className="stack" style={{ gap: 6 }}>
        <b>Send test email</b>
        <p className="hint">Uses the saved settings, so save first. Leave the box empty to send to the default recipients.</p>
        <div className="row">
          <input className="ctl" aria-label="Send the test to" placeholder="me@example.com (optional)" value={testTo} onChange={(e) => setTestTo(e.target.value)} />
          <button className="btn" disabled={testing || !saved.configured} onClick={() => void test()}>
            {testing ? "Sending..." : "Send test email"}
          </button>
        </div>
        {result && (
          <p role="status" className={result.ok ? "hint" : "field__error"}>
            {result.ok ? "Sent. " : "Not sent. "}
            {result.detail}
          </p>
        )}
      </div>
    </div>
  );
}
