// A half-finished setup is remembered for this browser tab only, and separately
// for each account, so that reloading the page does not start it again.
const storageKey = (userId) => `findsooner.onboarding.${userId}`;

export function storedDraft(userId) {
  if (!userId) return null;
  try {
    const draft = JSON.parse(window.sessionStorage.getItem(storageKey(userId)));
    const usable =
      Number.isInteger(draft?.step) &&
      draft.step >= 1 &&
      draft.step <= 4 &&
      Array.isArray(draft.roles?.role_ids) &&
      Array.isArray(draft.roles?.role_tracks) &&
      Array.isArray(draft.companyIds);
    return usable ? draft : null;
  } catch {
    return null;
  }
}

export function storeDraft(userId, draft) {
  if (!userId) return;
  try {
    window.sessionStorage.setItem(storageKey(userId), JSON.stringify(draft));
  } catch {
    // Storage can be full or blocked; setup still works for this visit.
  }
}

export function clearDraft(userId) {
  if (!userId) return;
  try {
    window.sessionStorage.removeItem(storageKey(userId));
  } catch {
    // Nothing to forget if it cannot be reached.
  }
}

// On sign-out or an account change nothing of the last account stays behind.
export function clearAllDrafts() {
  try {
    Object.keys(window.sessionStorage)
      .filter((key) => key.startsWith(storageKey("")))
      .forEach((key) => window.sessionStorage.removeItem(key));
  } catch {
    // Nothing to forget if it cannot be reached.
  }
}
