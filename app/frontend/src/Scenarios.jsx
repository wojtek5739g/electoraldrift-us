import { DEFAULT_SCENARIO } from "./useNowcast.js";

// Sliders: id = API parameter; effect = Model 2 feature whose estimate is shown under the slider.
const SLIDERS = [
  { id: "swing_pp", label: "National swing", min: -10, max: 10, step: 0.5,
    show: (v) => (v === 0 ? "none" : `${v > 0 ? "R" : "D"} +${Math.abs(v).toFixed(1)} pp`),
    note: "Shifts every county's margin by the same amount (Model 1 input)." },
  { id: "rain_mm", label: "Extra rain on election day", min: 0, max: 50, step: 1, unit: "mm", effect: "precip_10mm", per: "10 mm" },
  { id: "gust_kmh", label: "Wind gusts", min: -20, max: 40, step: 5, unit: "km/h", effect: "gust_10kmh", per: "10 km/h",
    caveat: "Estimated as positive; most likely a proxy for other conditions on windy days, not a causal effect." },
  { id: "temp_c", label: "Max temperature", min: -15, max: 15, step: 1, unit: "°C", effect: "temp_10c", per: "10 °C" },
  { id: "accidents_rel", label: "Road accidents (what-if)", min: 0, max: 3, step: 0.5, unit: "× usual", effect: "accidents_rel_c",
    per: "+1 relative level", caveat: "What-if only: no live accident data (US Accidents ends in 2023)." },
];
const ALERTS = [
  { id: "warning_any", label: "Any NWS warning" },
  { id: "advisory_any", label: "Any NWS advisory" },
  { id: "flood_alert", label: "Flood alert" },
  { id: "wind_alert", label: "Wind alert" },
];

const pct = (x) => `${x >= 1 ? "+" : "−"}${Math.abs((x - 1) * 100).toFixed(1)}%`;
const signed = (v, unit) => `${v > 0 ? "+" : v < 0 ? "−" : ""}${Math.abs(v)}${unit ? ` ${unit}` : ""}`;

function Effect({ e, per }) {
  if (!e) return null;
  const sig = e.p_value != null && e.p_value < 0.05;
  return (
    <small className="eff" title={`Model 2 (${e.model}), p = ${e.p_value?.toFixed(3)}`}>
      {pct(e.irr)} election-day votes{per ? ` per ${per}` : ""} · 95% CI {pct(e.irr_low)} to {pct(e.irr_high)}
      {!sig && <em> not significant</em>}
    </small>
  );
}

/** What-if controls for the nowcast. All changes apply to every NC county on top of the base conditions. */
export default function Scenarios({ scenario, setScenario, info, enabled }) {
  const set = (k, v) => setScenario((s) => ({ ...s, [k]: v }));
  const toggle = (a) => setScenario((s) => ({ ...s, alerts: s.alerts.includes(a) ? s.alerts.filter((x) => x !== a) : [...s.alerts, a] }));
  const changed = JSON.stringify(scenario) !== JSON.stringify(DEFAULT_SCENARIO);
  const eff = info?.effects ?? {};

  return (
    <section className={enabled ? "" : "disabled-block"} aria-disabled={!enabled}>
      <h2>Scenarios {changed && enabled && <button className="reset" onClick={() => setScenario(DEFAULT_SCENARIO)}>Reset</button>}</h2>
      {!enabled && <p className="hint">Switch to the nowcast view to use the sliders.</p>}
      {SLIDERS.map((s) => (
        <label key={s.id} className="slider">
          <span className="sl-head"><span>{s.label}</span>
            <b>{s.show ? s.show(scenario[s.id]) : signed(scenario[s.id], s.unit)}</b></span>
          <input type="range" min={s.min} max={s.max} step={s.step} value={scenario[s.id]} disabled={!enabled}
            onChange={(e) => set(s.id, Number(e.target.value))} />
          {s.effect ? <Effect e={eff[s.effect]} per={s.per} /> : <small className="eff">{s.note}</small>}
          {s.caveat && <small className="caveat">{s.caveat}</small>}
        </label>
      ))}
      <div className="alerts">
        <span className="sl-head"><span>NWS alerts in every county</span></span>
        {ALERTS.map((a) => (
          <label key={a.id} className="row alert-row">
            <input type="checkbox" checked={scenario.alerts.includes(a.id)} disabled={!enabled || !eff[a.id]}
              onChange={() => toggle(a.id)} />
            <span>{a.label}{eff[a.id] ? <Effect e={eff[a.id]} /> : <small className="eff"> too rare to estimate</small>}</span>
          </label>
        ))}
      </div>
    </section>
  );
}
