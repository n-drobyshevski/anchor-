// One GET (or several) per screen, refetched after every write the screen
// makes and whenever the Mini App comes back into view. No SSE here: an
// EventSource cannot carry the bearer token.
import { useCallback, useEffect, useState } from '../../vendor/hooks.module.js';
import { on } from './tg.js';

const reloaders = new Set();

// Telegram tells a Mini App when it is shown again (iOS/Android keep it
// alive in the background): everything on screen may be stale by then.
on('visibility_changed', (data) => {
  if (data && data.is_visible) for (const fn of reloaders) fn();
});
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'visible') for (const fn of reloaders) fn();
});

// `paths` -> { data: [bodies] | null, failed, reload }.
export function useLoad(get, paths) {
  const key = paths.join('|');
  const [state, setState] = useState({ data: null, failed: false });
  const reload = useCallback(async () => {
    const results = await Promise.all(paths.map((p) => (p ? get(p) : Promise.resolve({ ok: true, data: null }))));
    if (results.every((r) => r.ok)) setState({ data: results.map((r) => r.data), failed: false });
    else setState((prev) => ({ data: prev.data, failed: true }));
  }, [key]);
  useEffect(() => {
    reload();
    reloaders.add(reload);
    return () => reloaders.delete(reload);
  }, [reload]);
  return { ...state, reload };
}
