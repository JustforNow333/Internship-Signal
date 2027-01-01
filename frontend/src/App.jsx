import { Suspense, lazy, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { clearActivity, configureActivity, recordVisit } from "./hosted/activity.js";
import { hiddenAsRemoved } from "./hosted/utils.js";
import { hostedApi } from "./hosted/api.js";
import AppShell from "./hosted/AppShell.jsx";
import {
  ForgotPasswordPage,
  ResetPasswordPage,
  SigninPage,
  SignupPage,
  VerificationPendingPage,
} from "./hosted/AuthPages.jsx";
import DashboardPage from "./hosted/DashboardPage.jsx";
import LandingPage from "./hosted/LandingPage.jsx";
import PrivacyPage from "./hosted/PrivacyPage.jsx";
import { SupportFooter } from "./hosted/Support.jsx";
import MatchesPage from "./hosted/MatchesPage.jsx";
import Onboarding from "./hosted/Onboarding.jsx";
import { NO_TAXONOMY } from "./hosted/RolePicker.jsx";
import SettingsPage from "./hosted/SettingsPage.jsx";
import WatchlistPage from "./hosted/WatchlistPage.jsx";
import { clearStoredFilters } from "./hosted/matchFilters.js";
import { clearAllDrafts } from "./hosted/onboardingDraft.js";
import { AsyncPanel, freshnessFor } from "./hosted/ui.jsx";

// Loaded only when the owner opens it; the server decides who that is.
const AdminPage = lazy(() => import("./admin/AdminPage.jsx"));

const APP_ROUTES = new Set([
  "/app/dashboard",
  "/app/matches",
  "/app/watchlist",
  "/app/settings",
]);
const PUBLIC_ROUTES = new Set([
  "/",
  "/signup",
  "/signin",
  "/forgot-password",
  "/reset-password",
  "/verify-email",
  "/privacy",
]);
const KNOWN_ROUTES = new Set([...PUBLIC_ROUTES, ...APP_ROUTES, "/onboarding"]);

const NO_WORKSPACE = { status: "idle", data: null, error: "" };
const NO_ONBOARDING = {
  status: "idle",
  companies: [],
  taxonomy: NO_TAXONOMY,
  error: "",
};

// Tells this browser's other tabs that the signed-in account changed. Only the
// time is stored, so nothing about an account is written.
const ACCOUNT_CHANGED_KEY = "findsooner.account-changed";

function announceAccountChange() {
  try {
    window.localStorage.setItem(ACCOUNT_CHANGED_KEY, String(Date.now()));
  } catch {
    // Blocked storage: other tabs learn of it from their next request.
  }
}

// The preference fields the backend reconciles matches on (see the
// preferences route); delivery-only fields never change the match list.
const MATCHING_PREFERENCE_FIELDS = [
  "role_ids",
  "role_tracks",
  "career_levels",
  "preferred_locations",
  "include_remote",
  "internship_season",
  "education_level",
  "class_standing",
];

function matchingPreferencesChanged(previous, saved) {
  if (!previous.include_recent_openings && saved.include_recent_openings)
    return true;
  return MATCHING_PREFERENCE_FIELDS.some(
    (field) => JSON.stringify(previous[field]) !== JSON.stringify(saved[field]),
  );
}

// The role taxonomy only widens what can be chosen, so a failed or missing
// request leaves the legacy categories rather than blocking the page.
function loadTaxonomy(client) {
  if (!client.getTaxonomy) return Promise.resolve(NO_TAXONOMY);
  return client.getTaxonomy().catch(() => NO_TAXONOMY);
}

function currentPath(initialPath) {
  const path = (initialPath || window.location.pathname).split("?")[0];
  if (path === "/app" || path === "/app/") return "/app/dashboard";
  return path.length > 1 ? path.replace(/\/+$/, "") : path;
}

function locationToken(initialPath) {
  const query = initialPath?.includes("?")
    ? initialPath.slice(initialPath.indexOf("?"))
    : window.location.search;
  return new URLSearchParams(query).get("token") || "";
}

export default function App({ client = hostedApi, initialPath }) {
  const [path, setPath] = useState(() => currentPath(initialPath));
  const [verificationEmail, setVerificationEmail] = useState("");
  const [verificationDeliveryAccepted, setVerificationDeliveryAccepted] =
    useState(null);
  const [sessionError, setSessionError] = useState("");
  const [accountNotice, setAccountNotice] = useState("");
  const [resource, setResource] = useState(NO_WORKSPACE);
  const [onboardingResource, setOnboardingResource] = useState(NO_ONBOARDING);
  // The token of an emailed link, held here once it leaves the address bar.
  const [linkToken, setLinkToken] = useState(() => locationToken(initialPath));
  useEffect(() => {
    if (!initialPath && linkToken && window.location.search)
      window.history.replaceState({}, "", window.location.pathname);
  }, [initialPath, linkToken]);

  // Counts account changes, so a late answer to an earlier account's request
  // is dropped rather than shown to the next one.
  const session = useRef(0);
  const forgetAccount = useCallback(() => {
    session.current += 1;
    clearActivity();
    clearStoredFilters();
    clearAllDrafts();
    setSessionError("");
    setResource(NO_WORKSPACE);
    setOnboardingResource(NO_ONBOARDING);
    setVerificationEmail("");
    setVerificationDeliveryAccepted(null);
  }, []);

  useEffect(() => {
    const onStorage = (event) => {
      if (event.key === ACCOUNT_CHANGED_KEY) forgetAccount();
    };
    window.addEventListener("storage", onStorage);
    return () => window.removeEventListener("storage", onStorage);
  }, [forgetAccount]);

  useEffect(() => {
    const onVisibility = () => recordVisit();
    document.addEventListener("visibilitychange", onVisibility);
    return () => document.removeEventListener("visibilitychange", onVisibility);
  }, []);

  const navigate = useCallback(
    (nextPath) => {
      setLinkToken("");
      if (!initialPath && window.location.pathname !== nextPath)
        window.history.pushState({}, "", nextPath);
      setPath(nextPath);
      window.scrollTo?.(0, 0);
    },
    [initialPath],
  );

  useEffect(() => {
    if (initialPath) return undefined;
    const onPopState = () => {
      setLinkToken("");
      setPath(currentPath());
    };
    window.addEventListener("popstate", onPopState);
    return () => window.removeEventListener("popstate", onPopState);
  }, [initialPath]);

  useEffect(() => {
    const onUnauthorized = () => {
      forgetAccount();
      navigate("/signin");
    };
    window.addEventListener("hosted-api-unauthorized", onUnauthorized);
    return () =>
      window.removeEventListener("hosted-api-unauthorized", onUnauthorized);
  }, [forgetAccount, navigate]);

  const loadWorkspace = useCallback(async () => {
    const asked = session.current;
    setResource((current) => ({ ...current, status: "loading", error: "" }));
    try {
      const [companies, me, preferences, watchlist, matches, taxonomy] =
        await Promise.all([
          client.listCompanies(),
          client.getMe(),
          client.getPreferences(),
          client.getWatchlist(),
          client.getMatches(),
          loadTaxonomy(client),
        ]);
      if (asked !== session.current) return;
      configureActivity(client, me);
      setResource({
        status: "ready",
        error: "",
        data: { companies, me, preferences, watchlist, matches, taxonomy },
      });
    } catch (error) {
      if (asked !== session.current) return;
      if (error.status === 401) {
        setResource(NO_WORKSPACE);
        navigate("/signin");
        return;
      }
      setResource({
        status: "error",
        data: null,
        error: error.message || "The account data request failed.",
      });
    }
  }, [client, navigate]);

  const loadOnboardingCompanies = useCallback(async () => {
    const asked = session.current;
    setOnboardingResource((current) => ({
      ...current,
      status: "loading",
      error: "",
    }));
    try {
      const [companies, me, taxonomy, preferences, watchlist] = await Promise.all([
        client.listCompanies(),
        client.getMe(),
        loadTaxonomy(client),
        client.getPreferences(),
        client.getWatchlist(),
      ]);
      if (asked !== session.current) return;
      // Before the setup screen mounts and reports that it was started.
      configureActivity(client, me);
      setOnboardingResource({
        status: "ready",
        userId: me.id,
        companies,
        taxonomy,
        preferences,
        watchlist,
        error: "",
      });
    } catch (error) {
      if (asked !== session.current) return;
      if (error.status === 401) {
        navigate("/signin");
        return;
      }
      setOnboardingResource({
        status: "error",
        companies: [],
        taxonomy: NO_TAXONOMY,
        error: error.message || "The company catalog request failed.",
      });
    }
  }, [client, navigate]);

  const logout = useCallback(async () => {
    setSessionError("");
    try {
      await client.logout();
    } catch (error) {
      setSessionError(error.message || "We couldn’t sign you out. Try again.");
      return;
    }
    forgetAccount();
    announceAccountChange();
    navigate("/signin");
  }, [client, forgetAccount, navigate]);

  // Deletion removes every session server-side and clears the cookie, so no
  // logout request follows. Account data is cleared only after the server
  // confirms; a failure rejects here and leaves everything in place.
  const deleteAccount = useCallback(
    async ({ password }) => {
      await client.deleteAccount({ password });
      forgetAccount();
      announceAccountChange();
      setAccountNotice("Your FindSooner account has been deleted.");
      navigate("/signin");
    },
    [client, forgetAccount, navigate],
  );

  useEffect(() => {
    if (APP_ROUTES.has(path) && resource.status === "idle") loadWorkspace();
  }, [loadWorkspace, path, resource.status]);

  useEffect(() => {
    if (
      path === "/onboarding" &&
      onboardingResource.status === "idle" &&
      !resource.data?.companies
    ) {
      loadOnboardingCompanies();
    }
  }, [
    loadOnboardingCompanies,
    onboardingResource.status,
    path,
    resource.data?.companies,
  ]);

  // What setup reads is fetched afresh on each visit: a finished setup changes it.
  useEffect(() => {
    if (path !== "/onboarding") setOnboardingResource(NO_ONBOARDING);
  }, [path]);

  const storedPreferences = useRef(null);
  storedPreferences.current = resource.data?.preferences ?? null;

  const savePreferences = useCallback(
    async (preferences) => {
      const asked = session.current;
      const previous = storedPreferences.current;
      const saved = await client.updatePreferences(preferences);
      if (asked !== session.current) return saved;
      setResource((current) =>
        current.data
          ? { ...current, data: { ...current.data, preferences: saved } }
          : current,
      );
      // The backend reconciles matches as part of the save, so a loaded
      // Active list is stale until it is reloaded. Without a loaded workspace
      // (onboarding) there is nothing cached to refresh.
      if (!previous || !matchingPreferencesChanged(previous, saved))
        return saved;
      let matches;
      try {
        matches = await client.getMatches();
      } catch {
        throw new Error(
          "Your preferences were saved, but your matches could not be refreshed. Reload the page to see your updated matches.",
        );
      }
      if (asked !== session.current) return saved;
      setResource((current) =>
        current.data
          ? { ...current, data: { ...current.data, matches } }
          : current,
      );
      return saved;
    },
    [client],
  );

  const updateMatch = useCallback(
    async (matchId, changes) => {
      const asked = session.current;
      const updated = await client.updateMatch(matchId, changes);
      if (asked !== session.current) return updated;
      setResource((current) => {
        if (!current.data) return current;
        const known = current.data.matches.some(
          (match) => match.id === matchId,
        );
        // A restored match may never have been in the loaded (active) list;
        // add it when it meets the API's default filter, as a reload would.
        const joinsActive =
          !known &&
          updated &&
          !updated.dismissed &&
          !updated.no_longer_matches_at;
        return {
          ...current,
          data: {
            ...current.data,
            matches: joinsActive
              ? [...current.data.matches, updated]
              : current.data.matches.map((match) =>
                  match.id === matchId ? { ...match, ...updated } : match,
                ),
          },
        };
      });
      return updated;
    },
    [client],
  );

  const workspaceLoaded = useRef(false);
  workspaceLoaded.current = Boolean(resource.data);

  const saveWatchlist = useCallback(
    async (entries) => {
      const asked = session.current;
      const loaded = workspaceLoaded.current;
      const saved = await client.updateWatchlist({ companies: entries });
      if (asked !== session.current) return saved;
      setResource((current) =>
        current.data
          ? { ...current, data: { ...current.data, watchlist: saved } }
          : current,
      );
      // The backend reconciles matches when the watchlist changes, so a
      // loaded Active list is stale until it is reloaded. Without a loaded
      // workspace (onboarding) there is nothing cached to refresh.
      if (!loaded) return saved;
      let matches;
      try {
        matches = await client.getMatches();
      } catch {
        throw new Error(
          "Your watchlist was saved, but your matches could not be refreshed. Reload the page to see your updated matches.",
        );
      }
      if (asked !== session.current) return saved;
      setResource((current) =>
        current.data
          ? { ...current, data: { ...current.data, matches } }
          : current,
      );
      return saved;
    },
    [client],
  );

  const data = resource.data;
  const newMatchCount = useMemo(
    () =>
      data?.matches.filter(
        (match) =>
          !hiddenAsRemoved(match) &&
          freshnessFor(match.detected_at).id !== "older",
      ).length || 0,
    [data?.matches],
  );

  if (path === "/") return <LandingPage navigate={navigate} />;
  if (path === "/privacy") return <PrivacyPage navigate={navigate} />;
  if (path === "/signup")
    return (
      <SignupPage
        navigate={navigate}
        client={client}
        onSignup={(email, result) => {
          forgetAccount();
          announceAccountChange();
          setVerificationEmail(email);
          setVerificationDeliveryAccepted(
            result.verification_email_sent ?? null,
          );
        }}
      />
    );
  if (path === "/signin")
    return (
      <SigninPage
        navigate={navigate}
        client={client}
        notice={accountNotice}
        onSignedIn={(result) => {
          forgetAccount();
          announceAccountChange();
          setAccountNotice("");
          // An unverified sign-in lands on /verify-email, which needs the
          // address to offer a resend.
          if (result?.user?.email) setVerificationEmail(result.user.email);
        }}
      />
    );
  if (path === "/forgot-password")
    return <ForgotPasswordPage navigate={navigate} client={client} />;
  if (path === "/reset-password")
    return (
      <ResetPasswordPage
        navigate={navigate}
        client={client}
        token={linkToken}
      />
    );
  if (path === "/verify-email")
    return (
      <VerificationPendingPage
        navigate={navigate}
        client={client}
        email={verificationEmail}
        token={linkToken}
        deliveryAccepted={verificationDeliveryAccepted}
      />
    );
  if (path === "/admin")
    return (
      <Suspense fallback={<div className="standalone-state">Loading…</div>}>
        <AdminPage client={client} navigate={navigate} onSignInAgain={logout} />
      </Suspense>
    );
  if (!KNOWN_ROUTES.has(path)) return <LandingPage navigate={navigate} />;

  if (path === "/onboarding") {
    const companies = resource.data?.companies || onboardingResource.companies;
    const status = resource.data?.companies
      ? "ready"
      : onboardingResource.status;
    if (status !== "ready")
      return (
        <div className="standalone-state">
          <AsyncPanel
            status={status}
            error={onboardingResource.error}
            onRetry={loadOnboardingCompanies}
            loadingLabel="Preparing your watchlist setup"
          />
          {status === "error" && <SupportFooter />}
        </div>
      );
    return (
      <Onboarding
        navigate={navigate}
        companies={companies}
        taxonomy={resource.data?.taxonomy || onboardingResource.taxonomy}
        savePreferences={savePreferences}
        saveWatchlist={saveWatchlist}
        suggestCompanies={client.getCompanyRecommendations}
        listCompanies={() => client.listCompanies()}
        storedPreferences={resource.data?.preferences || onboardingResource.preferences}
        watchlist={resource.data?.watchlist || onboardingResource.watchlist}
        userId={resource.data?.me.id || onboardingResource.userId}
      />
    );
  }

  // Public, onboarding, and unknown routes returned above, so only app routes
  // reach the authenticated shell.
  const appPath = path;
  return (
    <AppShell
      path={appPath}
      navigate={navigate}
      email={data?.me.email}
      matchCount={newMatchCount}
      onLogout={logout}
      sessionError={sessionError}
      demoData={client.mode === "mock"}
    >
      {resource.status !== "ready" ? (
        <AsyncPanel
          status={resource.status}
          error={resource.error}
          onRetry={loadWorkspace}
        />
      ) : (
        <>
          {appPath === "/app/dashboard" && (
            <DashboardPage
              navigate={navigate}
              data={data}
              updateMatch={updateMatch}
            />
          )}
          {appPath === "/app/matches" && (
            <MatchesPage
              matches={data.matches}
              taxonomy={data.taxonomy}
              updateMatch={updateMatch}
              loadMatchView={client.getMatchView}
              userId={data.me.id}
              companies={data.companies}
              watchlist={data.watchlist}
              preferences={data.preferences}
              explainMatches={client.explainMatches}
              navigate={navigate}
            />
          )}
          {appPath === "/app/watchlist" && (
            <WatchlistPage
              companies={data.companies}
              watchlist={data.watchlist}
              saveWatchlist={saveWatchlist}
              requestCompany={client.requestCompany}
              suggestCompanies={client.getCompanyRecommendations}
              taxonomy={data.taxonomy}
            />
          )}
          {appPath === "/app/settings" && (
            <SettingsPage
              me={data.me}
              taxonomy={data.taxonomy}
              preferences={data.preferences}
              savePreferences={savePreferences}
              deleteAccount={deleteAccount}
            />
          )}
        </>
      )}
    </AppShell>
  );
}
