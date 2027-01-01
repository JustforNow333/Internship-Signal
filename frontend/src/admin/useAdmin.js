import { useCallback, useEffect, useRef, useState } from "react";

// One GET of /api/admin/*. The last answer stays on screen while the next one
// loads, and a late answer to an earlier question is dropped. `data` is only an
// answer from `path`; `latestAnswer` may be from the section shown before.
export function useAdmin(client, path, params) {
  const [state, setState] = useState({ status: "loading", data: null, path: null, error: null });
  const latest = useRef(0);
  const query = JSON.stringify(params);
  const load = useCallback(() => {
    const asked = ++latest.current;
    setState((current) => ({ ...current, status: "loading", error: null }));
    client.admin(path, JSON.parse(query)).then(
      (data) =>
        asked === latest.current && setState({ status: "ready", data, path, error: null }),
      (error) =>
        asked === latest.current && setState((current) => ({ ...current, status: "error", error })),
    );
  }, [client, path, query]);
  useEffect(() => {
    load();
    return () => {
      latest.current += 1;
    };
  }, [load]);
  return {
    status: state.status,
    error: state.error,
    data: state.path === path ? state.data : null,
    latestAnswer: state.data,
    reload: load,
  };
}
