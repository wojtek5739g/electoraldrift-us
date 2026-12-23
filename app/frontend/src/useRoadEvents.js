import { useEffect, useMemo, useState } from "react";

export const SHOW_MIN = 5;          // a new event stays on the map this long
const FETCH_MS = 20_000;            // the data VM asks DriveNC once a minute

/** Live DriveNC road events. view "new": events that appeared in the last SHOW_MIN minutes, each removed when its
 *  time is up; view "all": everything active now. Fetches only while the overlay is on. */
export function useRoadEvents(enabled, view) {
  const [data, setData] = useState(null);
  const [error, setError] = useState(null);
  const [now, setNow] = useState(Date.now());

  useEffect(() => {
    if (!enabled) { setData(null); setError(null); return; }
    let alive = true;
    const load = () => fetch(`/api/live/NC/road-events?minutes=${view === "new" ? SHOW_MIN : 0}`)
      .then((r) => (r.ok ? r.json() : r.json().catch(() => ({})).then((b) => Promise.reject(b.detail ?? `HTTP ${r.status}`))))
      .then((d) => {
        if (!alive) return;
        // ages come from the server, so a wrong clock on this computer does not matter
        const t = Date.now();
        setData({ view, active: d.active, polledAt: t - d.poll_age_s * 1000,
          events: d.events.map((e) => ({ ...e, seenAt: t - e.age_s * 1000 })) });
        setNow(t);
        setError(null);
      })
      .catch((e) => alive && setError(String(e)));
    setData(null);
    load();
    const id = setInterval(load, FETCH_MS);
    return () => { alive = false; clearInterval(id); };
  }, [enabled, view]);

  // one tick per second: countdown, fading and removal
  useEffect(() => {
    if (!enabled) return;
    const id = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(id);
  }, [enabled]);

  const events = useMemo(() => {
    if (!data) return [];
    if (data.view === "all") return data.events.map((e) => ({ ...e, left: 1 }));
    return data.events.map((e) => ({ ...e, left: 1 - (now - e.seenAt) / (SHOW_MIN * 60_000) })).filter((e) => e.left > 0);
  }, [data, now]);

  return { events, active: data?.active, polledAt: data?.polledAt, now, loading: enabled && !data && !error, error };
}
