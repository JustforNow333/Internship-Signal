// Reports the few things only the page can see (backend/HOSTED_ANALYTICS.md).
// Nothing is sent unless /api/me says recording is on. A report is never
// awaited and can never fail anything.

const VISIT_GAP_MS = 30 * 60 * 1000;

let send = null;
let account = null;
let lastVisit = 0;

export function clearActivity() {
  send = null;
  account = null;
  lastVisit = 0;
}

export function recordActivity(event) {
  try {
    send?.(event)?.catch?.(() => {});
  } catch {
    // Usage reporting is never worth an error in front of a student.
  }
}

// A visit is the signed-in app in front of someone: when it loads, and when it
// is looked at again after a while. There is no timer.
export function recordVisit() {
  if (!send || document.visibilityState === "hidden") return;
  if (Date.now() - lastVisit < VISIT_GAP_MS) return;
  lastVisit = Date.now();
  recordActivity({ type: "visit" });
}

export function configureActivity(client, me) {
  if (!me?.activity_tracking || !client.recordActivity) {
    clearActivity();
    return;
  }
  send = client.recordActivity;
  if (me.id !== account) lastVisit = 0;
  account = me.id;
  recordVisit();
}

// Props for a link to an employer: notes the click and leaves the link alone,
// so it opens at once whatever happens to the report.
export function applyClick(match, surface) {
  const report = () =>
    recordActivity({ type: "apply_clicked", match_id: match.id, surface });
  return {
    onClick: report,
    onAuxClick: (event) => {
      if (event.button === 1) report();
    },
  };
}
