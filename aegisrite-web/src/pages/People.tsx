/* People (Admins, story A-02): who may sign in to Aegis and with which roles. Adding someone or resetting their password
   gives a one-time link to hand on, shown once: they choose their own password with it, so no Admin ever sees one.
   Every change needs a recent sign-in and a reason, and ends the person's sessions so it applies at once. */

import { useEffect, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { passwordLinkUrl, type Role } from "../api/auth";
import { addPerson, changePerson, fetchPeople, peopleKey, resetPassword, searchDirectory, type DirectoryPerson, type IssuedLink, type Person } from "../api/people";
import { useSession } from "../session";
import { Chip, Empty, Failed, Icon, Loading, Since } from "../ui/kit";
import { useOverlays } from "../ui/overlays";

const ROLE_HINT: Record<Role, string> = {
  Admin: "everything, People included",
  Operator: "incidents, approvals, stopping automation",
  OnCall: "approvals, stopping automation",
  SecOps: "approvals, stopping automation, security",
  CodeOwner: "approvals, code fixes",
};

function RolePicker({ roles, value, onChange }: { roles: Role[]; value: Role[]; onChange: (next: Role[]) => void }) {
  return (
    <div className="row" style={{ gap: 12 }}>
      {roles.map((r) => (
        <label key={r} className="row small" style={{ gap: 4, cursor: "pointer" }} title={ROLE_HINT[r]}>
          <input type="checkbox" checked={value.includes(r)} onChange={(e) => onChange(e.target.checked ? [...value, r] : value.filter((x) => x !== r))} />
          {r}
        </label>
      ))}
    </div>
  );
}

/** A one-time link, shown once for the Admin to hand on. */
function LinkBox({ who, link, onDone }: { who: string; link: IssuedLink; onDone: () => void }) {
  const { toast } = useOverlays();
  const url = passwordLinkUrl(link.token);
  return (
    <div className="banner banner--warn" style={{ marginTop: 12 }}>
      <Icon name="key" size={18} />
      <div className="banner__body" style={{ flex: 1 }}>
        <b>{link.purpose === "welcome" ? `Send ${who} this link to choose their password.` : `Send ${who} this link to choose a new password.`}</b> It works once,
        until {new Date(link.expires_at).toLocaleString()}, and isn't shown again.
        <div className="row" style={{ marginTop: 8, flexWrap: "nowrap" }}>
          <input className="ctl mono" readOnly value={url} onFocus={(e) => e.target.select()} style={{ flex: 1 }} />
          <button
            className="btn btn--sm"
            onClick={() =>
              void navigator.clipboard.writeText(url).then(
                () => toast("Link copied.", "ok"),
                () => toast("Couldn't copy: select the link and copy it.", "warn"),
              )
            }
          >
            <Icon name="copy" /> Copy
          </button>
          <button className="btn btn--sm" onClick={onDone}>
            Done
          </button>
        </div>
      </div>
    </div>
  );
}

function statusOf(p: Person): [string, "ok" | "warn" | "bad" | "neutral"] {
  if (!p.active) return ["Turned off", "neutral"];
  if (p.locked_until && new Date(p.locked_until).getTime() > Date.now()) return [`Locked until ${new Date(p.locked_until).toLocaleTimeString()}`, "bad"];
  if (p.must_change_password) return ["Chooses a password at next sign-in", "warn"];
  if (!p.has_password) return ["Hasn't chosen a password", "warn"];
  return ["Active", "ok"];
}

export function People() {
  const { can, config } = useSession();
  const list = useQuery({ queryKey: peopleKey, queryFn: fetchPeople, enabled: can.admin });
  const [link, setLink] = useState<{ who: string; link: IssuedLink } | null>(null);
  if (!can.admin) return <Empty title="People is for Admins.">Ask an Admin to add someone or change their roles.</Empty>;
  const passwords = !!config?.methods.includes("password");
  return (
    <>
      <div className="page-head">
        <h1>People</h1>
      </div>
      <p className="lede">
        Who may sign in to Aegis, and what each may do. Only the people here get in, {passwords ? "with a password they choose" : ""}
        {passwords && config?.methods.includes("microsoft") ? " or " : ""}
        {config?.methods.includes("microsoft") ? "with their Microsoft account" : ""}.
      </p>
      <AddPerson onLink={setLink} />
      {link && <LinkBox who={link.who} link={link.link} onDone={() => setLink(null)} />}
      <section className="panel" style={{ marginTop: 16 }}>
        <div className="panel__head">
          <h2>
            <Icon name="users" /> Everyone
          </h2>
          <span className="panel__meta">{list.data ? `${list.data.filter((p) => p.active).length} active` : ""}</span>
        </div>
        {list.isError ? (
          <Failed what="the people" error={list.error} />
        ) : !list.data ? (
          <Loading what="the people" />
        ) : (
          <div className="tbl-wrap">
            <table className="tbl">
              <thead>
                <tr>
                  <th scope="col">Person</th>
                  <th scope="col">Roles</th>
                  <th scope="col">Status</th>
                  <th scope="col">Last sign-in</th>
                  <th scope="col" />
                </tr>
              </thead>
              <tbody>
                {list.data.map((p) => (
                  <PersonRow key={p.id} p={p} onLink={setLink} />
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </>
  );
}

function AddPerson({ onLink }: { onLink: (l: { who: string; link: IssuedLink }) => void }) {
  const { config, withFreshSignIn } = useSession();
  const { ask, toast } = useOverlays();
  const queries = useQueryClient();
  const [email, setEmail] = useState("");
  const [name, setName] = useState("");
  const [roles, setRoles] = useState<Role[]>(["Operator"]);
  const [search, setSearch] = useState("");
  const [typed, setTyped] = useState("");
  const [picked, setPicked] = useState<DirectoryPerson | null>(null);
  useEffect(() => {
    const t = setTimeout(() => setTyped(search.trim()), 250);
    return () => clearTimeout(t);
  }, [search]);
  // Whether there is a company directory at all (an empty search says so), then who matches what is typed.
  const directory = useQuery({ queryKey: ["directory", typed], queryFn: () => searchDirectory(typed), staleTime: 30_000, retry: false });
  const fromDirectory = !!directory.data?.enabled;
  const who = fromDirectory ? picked : email.trim() && name.trim() ? { name: name.trim(), email: email.trim() } : null;
  const add = async () => {
    if (!who) return;
    const reason = await ask({
      title: `Add ${who.name} as ${roles.join(", ")}?`,
      body: config?.methods.includes("password")
        ? "Aegis gives you a one-time link for them to choose their password. Hand it to them yourself."
        : `They sign in with their Microsoft account (${who.email}).`,
      reason: "Reason",
      ok: "Add",
    });
    if (reason === null) return;
    try {
      const added = await withFreshSignIn(() => addPerson({ email: who.email, name: who.name, roles, reason }));
      setEmail("");
      setName("");
      setSearch("");
      setPicked(null);
      setRoles(["Operator"]);
      if (added.link) onLink({ who: added.person.name, link: added.link });
      toast(`${added.person.name} added.`, "ok");
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
    } finally {
      void queries.invalidateQueries({ queryKey: peopleKey });
    }
  };
  return (
    <section className="panel">
      <div className="panel__head">
        <h2>
          <Icon name="plus" /> Add someone
        </h2>
        <span className="panel__meta">Admin, recent sign-in</span>
      </div>
      <div className="row">
        {fromDirectory ? (
          picked ? (
            <span className="row" style={{ gap: 8 }}>
              <Chip tone="ok">{picked.name}</Chip>
              <span className="muted small mono">{picked.email}</span>
              <button className="btn btn--sm" onClick={() => setPicked(null)}>
                Change
              </button>
            </span>
          ) : (
            <input
              className="ctl"
              placeholder="Find someone in the company directory: a name or email"
              style={{ minWidth: 340 }}
              value={search}
              maxLength={64}
              onChange={(e) => setSearch(e.target.value)}
              aria-label="Search the company directory"
            />
          )
        ) : (
          <>
            <input className="ctl" type="email" placeholder="Email, e.g. jane@rite.digital" style={{ maxWidth: 260 }} value={email} maxLength={254} onChange={(e) => setEmail(e.target.value)} />
            <input className="ctl" placeholder="Name" style={{ maxWidth: 220 }} value={name} maxLength={128} onChange={(e) => setName(e.target.value)} />
          </>
        )}
        <RolePicker roles={config?.roles ?? []} value={roles} onChange={setRoles} />
        <button
          className="btn btn--sm btn--primary"
          onClick={() => void add()}
          disabled={!who || (!fromDirectory && !/^[^@\s]+@[^@\s]+$/.test(email.trim())) || !roles.length}
        >
          Add
        </button>
      </div>
      {fromDirectory && !picked && typed.length >= 2 && (
        <ul className="pick-list" role="listbox" aria-label="People in the company directory">
          {directory.isFetching && !directory.data?.people.length ? (
            <li className="muted small">Searching…</li>
          ) : directory.isError ? (
            <li className="muted small">The directory couldn't be searched just now. Try again in a moment.</li>
          ) : !directory.data?.people.length ? (
            <li className="muted small">Nobody in the directory starts with "{typed}".</li>
          ) : (
            directory.data.people.map((p) => (
              <li key={p.email}>
                <button className="pick-list__item" role="option" aria-selected="false" onClick={() => setPicked(p)}>
                  <b>{p.name}</b>
                  <span className="sub mono">{p.email}</span>
                  {(p.job_title || p.department) && <span className="muted small">{[p.job_title, p.department].filter(Boolean).join(" · ")}</span>}
                </button>
              </li>
            ))
          )}
        </ul>
      )}
    </section>
  );
}

function PersonRow({ p, onLink }: { p: Person; onLink: (l: { who: string; link: IssuedLink }) => void }) {
  const { config, user, withFreshSignIn } = useSession();
  const { ask, toast } = useOverlays();
  const queries = useQueryClient();
  const [editing, setEditing] = useState(false);
  const [name, setName] = useState(p.name);
  const [roles, setRoles] = useState<Role[]>(p.roles);
  const [label, tone] = statusOf(p);
  const me = user?.email === p.email;

  const run = async (title: string, body: string, ok: string, call: (reason: string) => Promise<unknown>, done: string) => {
    const reason = await ask({ title, body, reason: "Reason", ok, tone: ok === "Turn off" ? "bad" : "primary" });
    if (reason === null) return;
    try {
      await withFreshSignIn(() => call(reason));
      toast(done, "ok");
      setEditing(false);
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
    } finally {
      void queries.invalidateQueries({ queryKey: peopleKey });
    }
  };
  const save = () =>
    run(
      `Change ${p.name}?`,
      me ? "You'll be signed out, to sign in again with what changed." : "Their sessions end, so they sign in again with what changed.",
      "Save",
      (reason) => changePerson(p.id, { name: name.trim() !== p.name ? name.trim() : undefined, roles, reason }),
      `${p.name} changed.`,
    );
  const toggle = () =>
    run(
      p.active ? `Turn ${p.name} off?` : `Turn ${p.name} back on?`,
      p.active ? "They're signed out now and can't sign in until someone turns them back on." : "They can sign in again as before.",
      p.active ? "Turn off" : "Turn on",
      (reason) => changePerson(p.id, { active: !p.active, reason }),
      p.active ? `${p.name} turned off.` : `${p.name} turned back on.`,
    );
  const reset = () =>
    run(
      `Reset ${p.name}'s password?`,
      "Their current password stops working and they're signed out. You get a one-time link to send them.",
      "Reset",
      async (reason) => {
        const done = await resetPassword(p.id, reason);
        onLink({ who: p.name, link: done.link });
      },
      `${p.name}'s password reset.`,
    );

  return (
    <>
      <tr>
        <td>
          <b>{p.name}</b>
          {me && <span className="muted small"> (you)</span>}
          <span className="sub mono">{p.email}</span>
        </td>
        <td>
          <span className="row" style={{ gap: 4 }}>
            {p.roles.map((r) => (
              <Chip key={r} tone={r === "Admin" ? "ok" : "brand"}>
                {r}
              </Chip>
            ))}
          </span>
        </td>
        <td>
          <Chip tone={tone}>{label}</Chip>
        </td>
        <td className="small">{p.last_sign_in_at ? <Since iso={p.last_sign_in_at} /> : <span className="muted">never</span>}</td>
        <td className="num">
          <span className="row" style={{ gap: 6, justifyContent: "flex-end" }}>
            <button className="btn btn--sm" onClick={() => setEditing((x) => !x)}>
              {editing ? "Close" : "Change"}
            </button>
            {config?.methods.includes("password") && p.active && (
              <button className="btn btn--sm" onClick={() => void reset()}>
                Reset password
              </button>
            )}
          </span>
        </td>
      </tr>
      {editing && (
        <tr>
          <td colSpan={5}>
            <div className="row">
              <input className="ctl" style={{ maxWidth: 240 }} value={name} maxLength={128} onChange={(e) => setName(e.target.value)} />
              <RolePicker roles={config?.roles ?? []} value={roles} onChange={setRoles} />
              <button
                className="btn btn--sm btn--primary"
                disabled={!roles.length || !name.trim() || (name.trim() === p.name && [...roles].sort().join() === [...p.roles].sort().join())}
                onClick={() => void save()}
              >
                Save
              </button>
              <span className="spacer" />
              <button className={`btn btn--sm ${p.active ? "btn--bad" : ""}`} onClick={() => void toggle()}>
                {p.active ? "Turn off" : "Turn back on"}
              </button>
            </div>
            <p className="hint" style={{ marginTop: 6 }}>
              Added by {p.created_by}, <Since iso={p.created_at} />. The last active Admin can't be turned off or lose the role.
            </p>
          </td>
        </tr>
      )}
    </>
  );
}
