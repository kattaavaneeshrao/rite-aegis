/* The top bar: the application and environment switcher, the kill switch and the account card (the prototype's). */

import { useEffect, useRef, useState } from "react";
import { useMatch, useNavigate } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { fetchProfile, PHOTO_URL } from "../api/auth";
import { tileOf, useScope } from "../console";
import { SearchTrigger } from "../search/CommandBar";
import { useSession } from "../session";
import { Chip, Icon, MODE, ModeChip, rel } from "../ui/kit";
import { useOverlays } from "../ui/overlays";
import { ChangePassword } from "./ChangePassword";
import { useKill } from "./useKill";

const ROLE_HINT: Record<string, string> = {
  Admin: "Everything, including People, releasing the kill switch and resuming agents",
  Operator: "Raises, closes and categorises incidents; approves plans",
  OnCall: "Approves plans; can stop automation",
  SecOps: "Approves plans; can stop automation",
  CodeOwner: "Approves plans; reviews code fixes",
};

/** Closes an open menu on a click elsewhere or Escape. */
function useMenu() {
  const [open, setOpen] = useState<string | null>(null);
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!open) return;
    const onDown = (e: MouseEvent) => !ref.current?.contains(e.target as Node) && setOpen(null);
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && setOpen(null);
    document.addEventListener("mousedown", onDown);
    window.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onDown);
      window.removeEventListener("keydown", onKey);
    };
  }, [open]);
  return { open, setOpen, ref };
}

export function Topbar() {
  const { products, product, env, setProduct, setEnv } = useScope();
  const { user, can } = useSession();
  const { toast } = useOverlays();
  const navigate = useNavigate();
  // An incident belongs to one application and environment: when the person switches either one from here, the
  // incident page would keep showing the old one, so leave it for the incidents list of the new choice.
  const onIncident = useMatch("/incident/:id") !== null;
  const leaveIncident = () => {
    if (onIncident) navigate("/action");
  };
  const { kill, on, toggle } = useKill();
  const menu = useMenu();
  const [changing, setChanging] = useState(false);

  if (!user) return null;
  const initials = user.name
    .split(" ")
    .map((w) => w[0])
    .join("")
    .slice(0, 2);

  return (
    <header className="topbar">
      {/* Until an Admin registers an application there is nothing to switch to. An application with no environment
          yet still shows the switcher, so the others stay one click away. */}
      {product ? (
      <div className="sw menu" ref={menu.open === "product" ? menu.ref : undefined}>
        <button className="sw__btn" onClick={() => menu.setOpen(menu.open === "product" ? null : "product")}>
          <span className="sw__tile">{tileOf(product)}</span>
          <span className="sw__txt">
            <b>{product.name}</b>
            <small>{env ? `${env.key} · ${MODE[env.mode]}` : "No environment yet"}</small>
          </span>
          <Icon name="chevron" />
        </button>
        {menu.open === "product" && (
          <div className="menu__pop menu__pop--left" style={{ minWidth: 300 }}>
            <div className="eyebrow" style={{ padding: "8px 10px 4px" }}>
              Application
            </div>
            {products.map((x) => (
              <button
                key={x.key}
                className={`menu__item ${x.key === product.key ? "is-on" : ""}`}
                onClick={() => {
                  if (x.key !== product.key) {
                    setProduct(x.key);
                    leaveIncident();
                    toast(`Now viewing ${x.name} · ${x.environments[0]?.key ?? "no environment"}.`, "info");
                  }
                  menu.setOpen(null);
                }}
              >
                {x.key === product.key ? (
                  <Icon name="check" />
                ) : (
                  <span className="sw__tile" style={{ width: 20, height: 20, fontSize: 10 }}>
                    {tileOf(x)}
                  </span>
                )}{" "}
                {x.name} <span className="spacer" />
                <span className="mono small muted">
                  {x.environments.length} env · {x.key}
                </span>
              </button>
            ))}
            <div className="menu__sep" />
            <div className="eyebrow" style={{ padding: "8px 10px 4px" }}>
              {product.name}'s environments
            </div>
            {product.environments.length === 0 && (
              <p className="hint" style={{ padding: "4px 10px 8px" }}>
                None yet. {can.admin ? "Add one under Applications & Environments." : "An Admin adds one under Applications & Environments."}
              </p>
            )}
            {product.environments.map((e) => (
              <button
                key={e.key}
                className={`menu__item ${e.key === env?.key ? "is-on" : ""}`}
                onClick={() => {
                  if (e.key !== env?.key) {
                    setEnv(e.key);
                    leaveIncident();
                  }
                  menu.setOpen(null);
                }}
              >
                <span className="mono">{e.key}</span>
                <span className="spacer" />
                <ModeChip m={e.mode} />
              </button>
            ))}
            {can.admin && (
              <>
                <div className="menu__sep" />
                {env && (
                  <button
                    className="menu__item"
                    onClick={() => {
                      menu.setOpen(null);
                      navigate(`/apps/${product.key}/${env.key}`);
                    }}
                  >
                    <Icon name="sliders" /> Set up {env.key}
                  </button>
                )}
                <button
                  className="menu__item"
                  onClick={() => {
                    menu.setOpen(null);
                    navigate("/apps");
                  }}
                >
                  <Icon name="plus" /> Add an environment…
                </button>
              </>
            )}
            <div className="menu__sep" />
            <p className="hint" style={{ padding: "4px 10px 8px" }}>
              Switching application opens its first environment; every page follows the choice.
            </p>
          </div>
        )}
      </div>
      ) : (
        <span className="muted small">No application registered yet</span>
      )}
      <SearchTrigger />
      <div className="topbar__end">
        {on && (
          <Chip tone="bad" icon={false}>
            <Icon name="alert" size={12} /> Automatic actions frozen
          </Chip>
        )}
        <button
          className={`kill ${on ? "kill--on" : ""}`}
          onClick={() => void toggle()}
          disabled={kill.isLoading || (on ? !can.admin : !can.stop)}
          title={
            kill.isError
              ? "The kill switch's state couldn't be read"
              : on
                ? can.admin
                  ? "Release the kill switch (Admin, recent sign-in)"
                  : "Only an Admin can release the kill switch"
                : can.stop
                  ? "Emergency stop for all automatic actions"
                  : "Your role cannot stop automation"
          }
        >
          <Icon name="power" />
          {on && <span>Kill switch ON · Release</span>}
        </button>
        <div className="menu" ref={menu.open === "account" ? menu.ref : undefined}>
          <button className="user" onClick={() => menu.setOpen(menu.open === "account" ? null : "account")}>
            <span className="avatar">{initials}</span>
            <span className="user__meta">
              <b>{user.name}</b>
              <small>{user.roles.join(", ")}</small>
            </span>
          </button>
          {menu.open === "account" && (
            <AccountCard
              initials={initials}
              close={() => menu.setOpen(null)}
              changePassword={() => {
                menu.setOpen(null);
                setChanging(true);
              }}
            />
          )}
        </div>
      </div>
      {changing && <ChangePassword close={() => setChanging(false)} />}
    </header>
  );
}

function AccountCard({ initials, close, changePassword }: { initials: string; close: () => void; changePassword: () => void }) {
  const { user, signOut, can } = useSession();
  const navigate = useNavigate();
  const entra = user?.provider === "entra";
  const profile = useQuery({ queryKey: ["auth", "profile"], queryFn: fetchProfile, enabled: entra, retry: false });
  if (!user) return null;
  const role = user.roles[0] ?? "";
  const p = profile.data;
  return (
    <div className="menu__pop account" role="dialog" aria-label="Account">
      <div className="account__head">
        {p?.has_photo ? <img className="avatar avatar--lg" src={PHOTO_URL} alt="" /> : <span className="avatar avatar--lg">{initials}</span>}
        <div className="account__who">
          <b>{user.name}</b>
          <span className="muted small">{user.email}</span>
          <span className="row" style={{ marginTop: 4 }}>
            {user.roles.map((r) => (
              <Chip key={r} tone={r === "Admin" ? "ok" : "brand"}>
                {r}
              </Chip>
            ))}
          </span>
        </div>
      </div>
      {ROLE_HINT[role] && <p className="hint" style={{ marginTop: 12 }}>{ROLE_HINT[role]}.</p>}
      {p ? (
        <>
          <dl className="kv-rows">
            {p.job_title && (
              <div>
                <dt>Job title</dt>
                <dd>{p.job_title}</dd>
              </div>
            )}
            {p.department && (
              <div>
                <dt>Department</dt>
                <dd>{p.department}</dd>
              </div>
            )}
            {(p.city || p.country || p.office_location) && (
              <div>
                <dt>Location</dt>
                <dd>{[p.office_location ?? p.city, p.country].filter(Boolean).join(", ")}</dd>
              </div>
            )}
            {p.manager && (
              <div>
                <dt>Manager</dt>
                <dd>{p.manager.name}</dd>
              </div>
            )}
          </dl>
          <p className="hint" style={{ marginTop: 8 }}>
            <Icon name="info" size={12} /> Read from Microsoft once when you signed in and kept with your session. The
            browser holds only the session cookie.
          </p>
        </>
      ) : (
        <p className="hint" style={{ marginTop: 8 }}>
          {entra ? (profile.isLoading ? "Loading directory details…" : "Directory details unavailable.") : "Signed in with a password: no directory details."}
        </p>
      )}
      <div className="menu__sep" />
      <dl className="kv-rows" style={{ marginTop: 4 }}>
        <div>
          <dt>Signed in</dt>
          <dd>
            {entra ? "with Microsoft" : "with a password"}, {rel(user.auth_time)}
          </dd>
        </div>
        <div>
          <dt>Session</dt>
          <dd>ends when idle, or at {new Date(user.absolute_expires_at).toLocaleTimeString()} at the latest</dd>
        </div>
        <div>
          <dt>Can approve</dt>
          <dd>{can.approve ? "Yes" : "No"}</dd>
        </div>
      </dl>
      <div className="menu__sep" />
      <button
        className="menu__item"
        onClick={() => {
          close();
          navigate("/display");
        }}
      >
        <Icon name="sliders" /> Display settings
      </button>
      {!entra && (
        <button className="menu__item" onClick={changePassword}>
          <Icon name="key" /> Change password
        </button>
      )}
      <button className="menu__item" onClick={() => void signOut()}>
        <Icon name="logout" /> Sign out
      </button>
    </div>
  );
}
