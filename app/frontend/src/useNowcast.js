import { useEffect, useRef, useState } from "react";

export const DEFAULT_SCENARIO = { swing_pp: 0, rain_mm: 0, gust_kmh: 0, temp_c: 0, accidents_rel: 0, alerts: [] };

const query = (s) => {
  const p = new URLSearchParams();
  for (const [k, v] of Object.entries(s)) {
    if (k === "alerts") { if (v.length) p.set("alerts", v.join(",")); }
    else if (v !== 0) p.set(k, String(v));
  }
  const q = p.toString();
  return q ? `?${q}` : "";
};

/** Nowcast for NC under the given scenario: fetched from /api/nowcast/NC, debounced while sliders move.
 *  Keeps showing the last result until the next one arrives, so the map does not flash. */
export function useNowcast(enabled, scenario) {
  const [result, setResult] = useState(null);
  const [info, setInfo] = useState(null);
  const [error, setError] = useState(null);
  const [loading, setLoading] = useState(false);
  const seq = useRef(0);
  const key = query(scenario);

  useEffect(() => {
    if (!enabled || info) return;
    fetch("/api/nowcast/NC/info")
      .then((r) => (r.ok ? r.json() : r.json().then((b) => Promise.reject(b.detail ?? r.statusText))))
      .then(setInfo).catch((e) => setError(String(e)));
  }, [enabled, info]);

  useEffect(() => {
    if (!enabled) return;
    const id = ++seq.current;
    setLoading(true);
    const t = setTimeout(() => {
      fetch(`/api/nowcast/NC${key}`)
        .then((r) => (r.ok ? r.json() : r.json().then((b) => Promise.reject(b.detail ?? r.statusText))))
        .then((res) => { if (id === seq.current) { setResult(res); setError(null); } })
        .catch((e) => { if (id === seq.current) setError(String(e)); })
        .finally(() => { if (id === seq.current) setLoading(false); });
    }, 120);
    return () => clearTimeout(t);
  }, [enabled, key]);

  return { result, info, error, loading };
}
