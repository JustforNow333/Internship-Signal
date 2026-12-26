import { useCallback, useEffect, useMemo, useRef, useState } from "react";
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
import MatchesPage from "./hosted/MatchesPage.jsx";
import Onboarding from "./hosted/Onboarding.jsx";
import { NO_TAXONOMY } from "./hosted/RolePicker.jsx";
import SettingsPage from "./hosted/SettingsPage.jsx";
import WatchlistPage from "./hosted/WatchlistPage.jsx";
import { AsyncPanel, freshnessFor } from "./hosted/ui.jsx";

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
]);
const KNOWN_ROUTES = new Set([...PUBLIC_ROUTES, ...APP_ROUTES, "/onboarding"]);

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
  const [resource, setResource] = useState({
    status: "idle",
    data: null,
    error: "",
  });
  const [onboardingResource, setOnboardingResource] = useState({
    status: "idle",
    companies: [],
    taxonomy: NO_TAXONOMY,
    error: "",
  });

  const navigate = useCallback(
    (nextPath) => {
      if (!initialPath && window.location.pathname !== nextPath)
        window.history.pushState({}, "", nextPath);
      setPath(nextPath);
      window.scrollTo?.(0, 0);
    },
    [initialPath],
  );

  useEffect(() => {
    if (initialPath) return undefined;
    const onPopState = () => setPath(currentPath());
    window.addEventListener("popstate", onPopState);
    return () => window.removeEventListener("popstate", onPopState);
  }, [initialPath]);

  useEffect(() => {
    const onUnauthorized = () => {
      setSessionError("");
      setResource({ status: "idle", data: null, error: "" });
      navigate("/signin");
    };
    window.addEventListener("hosted-api-unauthorized", onUnauthorized);
    return () =>
      window.removeEventListener("hosted-api-unauthorized", onUnauthorized);
  }, [navigate]);

  const loadWorkspace = useCallback(async () => {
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
      setResource({
        status: "ready",
        error: "",
        data: { companies, me, preferences, watchlist, matches, taxonomy },
      });
    } catch (error) {
      if (error.status === 401) {
        setResource({ status: "idle", data: null, error: "" });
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
    setOnboardingResource((current) => ({
      ...current,
      status: "loading",
      error: "",
    }));
    try {
      const [companies, , taxonomy] = await Promise.all([
        client.listCompanies(),
        client.getMe(),
        loadTaxonomy(client),
      ]);
      setOnboardingResource({
        status: "ready",
        companies,
        taxonomy,
        error: "",
      });
    } catch (error) {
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
    setResource({ status: "idle", data: null, error: "" });
    navigate("/signin");
  }, [client, navigate]);

  // Deletion removes every session server-side and clears the cookie, so no
  // logout request follows. Account data is cleared only after the server
  // confirms; a failure rejects here and leaves everything in place.
  const deleteAccount = useCallback(
    async ({ password }) => {
      await client.deleteAccount({ password });
      setSessionError("");
      setResource({ status: "idle", data: null, error: "" });
      setOnboardingResource({
        status: "idle",
        companies: [],
        taxonomy: NO_TAXONOMY,
        error: "",
      });
      setVerificationEmail("");
      setVerificationDeliveryAccepted(null);
      setAccountNotice("Your FindSooner account has been deleted.");
      navigate("/signin");
    },
    [client, navigate],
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

  const storedPreferences = useRef(null);
  storedPreferences.current = resource.data?.preferences ?? null;

  const savePreferences = useCallback(
    async (preferences) => {
      const previous = storedPreferences.current;
      const saved = await client.updatePreferences(preferences);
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
      const updated = await client.updateMatch(matchId, changes);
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
      const loaded = workspaceLoaded.current;
      const saved = await client.updateWatchlist({ companies: entries });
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
  if (path === "/signup")
    return (
      <SignupPage
        navigate={navigate}
        client={client}
        onSignup={(email, result) => {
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
          setSessionError("");
          setAccountNotice("");
          setResource({ status: "idle", data: null, error: "" });
          // An unverified sign-in lands on /verify-email, which needs the
          // address to offer a resend.
          if (result?.user?.email) setVerificationEmail(result.user.email);
          setVerificationDeliveryAccepted(null);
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
        token={locationToken(initialPath)}
      />
    );
  if (path === "/verify-email")
    return (
      <VerificationPendingPage
        navigate={navigate}
        client={client}
        email={verificationEmail}
        token={locationToken(initialPath)}
        deliveryAccepted={verificationDeliveryAccepted}
      />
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
