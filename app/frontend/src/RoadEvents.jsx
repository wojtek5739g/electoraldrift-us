import { SHOW_MIN } from "./useRoadEvents.js";

export const KINDS = {
  accident: { label: "Accident", color: [214, 69, 0] },
  closure: { label: "Full closure", color: [91, 33, 182] },
  other: { label: "Road work, other", color: [82, 92, 108] },
};
const VIEWS = [{ id: "new", label: `New (${SHOW_MIN} min)` }, { id: "all", label: "All active" }];
const time = (t) => (t ? new Date(t).toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" }) : "–");
const dateTime = (t) => (t ? new Date(t).toLocaleString("en-GB", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" }) : "unknown");
const countdown = (left) => {
  const s = Math.max(0, Math.round(left * SHOW_MIN * 60));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
};
const rgb = (k) => `rgb(${KINDS[k].color.join(",")})`;

/** Tooltip of one event on the map. */
export function EventTip({ x, y, e, view }) {
  return (
    <div className="tip" style={{ left: x + 12, top: y + 12 }}>
      <strong>{e.type || KINDS[e.kind].label}</strong>
      <div>{[e.road, e.direction].filter(Boolean).join(" · ") || "Road not given"}</div>
      <div>{e.county ? `${e.county} County` : "County not given"}{e.severity ? ` · severity: ${e.severity}` : ""}</div>
      {e.full_closure && <div>Road fully closed</div>}
      <div>Appeared {dateTime(e.first_seen)}</div>
      <div>Official start {dateTime(e.start)}</div>
      {view === "new" && <div className="ev-left">Disappears in {countdown(e.left)}</div>}
    </div>
  );
}

/** Switch, view choice and list for the live road events. */
export default function RoadEvents({ on, setOn, view, setView, live, onPick }) {
  const stale = live.polledAt && live.now - live.polledAt > 5 * 60_000;
  return (
    <div className="ev">
      <label className="row"><input type="checkbox" role="switch" checked={on} onChange={(e) => setOn(e.target.checked)} /> Live road events (DriveNC)</label>
      {on && (
        <div className="ev-body">
          <div className="chips">
            {VIEWS.map((v) => (
              <button key={v.id} className={view === v.id ? "chip active" : "chip"} aria-pressed={view === v.id} onClick={() => setView(v.id)}>{v.label}</button>
            ))}
          </div>
          {live.error && <p className="error">Live events not available: {live.error}</p>}
          {live.loading && <p className="hint">Loading…</p>}
          {live.polledAt && (
            <>
              <p className={stale ? "error" : "hint"}>{stale ? "Outdated: last update " : "Updated "}{time(live.polledAt)} · {live.events.length} shown · {live.active} active in NC</p>
              <div className="ev-keys">{Object.entries(KINDS).map(([k, v]) => <span key={k}><i style={{ background: rgb(k) }} />{v.label}</span>)}</div>
              {view === "new" && live.events.length === 0 && <p className="hint">Nothing new in the last {SHOW_MIN} minutes. New events appear here by themselves.</p>}
              {live.events.length > 0 && (
                <ul className="ev-list">
                  {live.events.slice(0, 8).map((e) => (
                    <li key={e.id}>
                      <button onClick={() => onPick(e)} title="Show on the map">
                        <i style={{ background: rgb(e.kind) }} />
                        <span>{e.type || KINDS[e.kind].label}<small>{[e.road, e.county].filter(Boolean).join(", ")}</small></span>
                        <b>{time(e.first_seen)}{view === "new" && <small>{countdown(e.left)} left</small>}</b>
                      </button>
                    </li>
                  ))}
                </ul>
              )}
              {live.events.length > 8 && <p className="hint">Newest 8 listed; all {live.events.length} are on the map.</p>}
            </>
          )}
        </div>
      )}
    </div>
  );
}
