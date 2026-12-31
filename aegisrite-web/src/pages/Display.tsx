/* Display settings (the prototype's displayTab): this browser only. */

import { setPrefs, usePrefs, type Prefs } from "../ui/prefs";

export function Display() {
  const p = usePrefs();
  const select = <K extends keyof Prefs>(key: K, options: [Prefs[K], string][]) => (
    <select className="ctl" value={p[key]} onChange={(e) => setPrefs({ [key]: e.target.value } as Partial<Prefs>)}>
      {options.map(([v, l]) => (
        <option key={v} value={v}>
          {l}
        </option>
      ))}
    </select>
  );
  return (
    <>
      <div className="page-head">
        <h1>Display</h1>
      </div>
      <section className="panel" style={{ maxWidth: 560 }}>
        <div className="panel__head">
          <h2>Display</h2>
          <span className="panel__meta">this browser only</span>
        </div>
        <label className="field">
          Theme{" "}
          {select("theme", [
            ["dark", "Dark"],
            ["light", "Light"],
          ])}
        </label>
        <label className="field">
          Time zone{" "}
          {select("timeZone", [
            ["UTC", "UTC (GMT)"],
            ["IST", "India Standard Time (IST)"],
            ["US_ET", "US Eastern"],
            ["US_PT", "US Pacific"],
          ])}
        </label>
        <label className="field">
          Time format{" "}
          {select("timeStyle", [
            ["24h", "24-hour"],
            ["12h", "12-hour"],
          ])}
        </label>
        <p className="hint">Aegis stores every time in UTC; this changes how they are shown.</p>
      </section>
    </>
  );
}
