import { useMemo, useState } from "react";
import EmailPreview from "./EmailPreview.jsx";
import MatchCard from "./MatchCard.jsx";
import MatchDrawer from "./MatchDrawer.jsx";
import { selectedRoles } from "./RolePicker.jsx";
import { alertFrequencyLabel, formatScanTime } from "./ui.jsx";
import { hiddenAsRemoved, newestFirst } from "./utils.js";

function greeting(now) {
  const hour = now.getHours();
  if (hour < 12) return "Good morning.";
  return hour < 18 ? "Good afternoon." : "Good evening.";
}

export default function DashboardPage({ navigate, data, updateMatch }) {
  const [selectedMatch, setSelectedMatch] = useState(null);
  const [actionError, setActionError] = useState("");
  const matches = useMemo(
    () =>
      newestFirst(
        data.matches.filter(
          (match) => !match.dismissed && !hiddenAsRemoved(match),
        ),
      ),
    [data.matches],
  );
  const roles = selectedRoles(data.preferences);
  const alertsPaused =
    data.preferences.globally_paused ||
    data.preferences.alert_frequency === "paused";
  const toggleSaved = async (id) => {
    const match = data.matches.find((item) => item.id === id);
    setActionError("");
    try {
      await updateMatch(id, { saved: !match?.saved });
    } catch (error) {
      setActionError(error.message || "That change could not be saved.");
    }
  };

  return (
    <>
      <div className="page-heading dashboard-heading">
        <div>
          <p className="eyebrow">Your FindSooner dashboard</p>
          <h1>{greeting(new Date())}</h1>
          <p>
            Your watchlist is active. New matches are ordered by detection time
            so the freshest openings stay first.
          </p>
        </div>
        <button
          className="primary large"
          onClick={() => navigate("/app/watchlist")}
        >
          Edit watchlist
        </button>
      </div>
      <section className="dashboard-stats" aria-label="Watchlist summary">
        <article>
          <span className="stat-icon" aria-hidden="true">
            ◎
          </span>
          <div>
            <strong>{data.watchlist.length}</strong>
            <span>Companies watched</span>
          </div>
          <button onClick={() => navigate("/app/watchlist")}>Manage</button>
        </article>
        <article>
          <span className="stat-icon" aria-hidden="true">
            ⌁
          </span>
          <div>
            <strong>{roles.length}</strong>
            <span>{data.taxonomy?.expanded ? "Roles" : "Role categories"}</span>
          </div>
          <button onClick={() => navigate("/app/settings")}>Edit</button>
        </article>
        <article>
          <span
            className={`stat-icon ${alertsPaused ? "paused" : "active"}`}
            aria-hidden="true"
          >
            ◉
          </span>
          <div>
            <strong>{alertsPaused ? "Paused" : "Active"}</strong>
            <span>{alertFrequencyLabel(data.preferences.alert_frequency)}</span>
          </div>
          <button onClick={() => navigate("/app/settings")}>Settings</button>
        </article>
        <article>
          <span className="stat-icon" aria-hidden="true">
            ↻
          </span>
          <div>
            <strong>{formatScanTime(data.me.last_successful_scan_at)}</strong>
            <span>Last successful scan</span>
          </div>
          <small>Scheduled scans</small>
        </article>
      </section>

      <section className="dashboard-grid">
        <div className="dashboard-primary">
          <div className="section-title-row">
            <div>
              <p className="eyebrow">Newest first</p>
              <h2>Recent matches</h2>
            </div>
            <button
              className="text-button"
              onClick={() => navigate("/app/matches")}
            >
              View all matches →
            </button>
          </div>
          {actionError && (
            <div className="error-banner" role="alert">
              {actionError}
            </div>
          )}
          {matches.length ? (
            matches
              .slice(0, 3)
              .map((match) => (
                <MatchCard
                  key={match.id}
                  match={match}
                  onOpen={setSelectedMatch}
                  saved={Boolean(match.saved)}
                  onToggleSaved={toggleSaved}
                  compact
                />
              ))
          ) : (
            <div className="empty-card">
              <span aria-hidden="true">◎</span>
              <h3>No matches yet</h3>
              <p>
                We’ll show new matches here after a scheduled scan finds one
                that matches your watchlist.
              </p>
            </div>
          )}
        </div>
        <aside className="dashboard-sidebar">
          <section className="side-card">
            <div className="side-card-head">
              <p className="eyebrow">Your role signal</p>
              <button onClick={() => navigate("/app/settings")}>Edit</button>
            </div>
            <h2>Selected roles</h2>
            <div className="role-chip-list">
              {roles.map((role) => (
                <span key={role.id}>{role.name}</span>
              ))}
            </div>
          </section>
          <section className="side-card">
            <p className="eyebrow">Alert preview</p>
            <h2>What lands in your inbox</h2>
            <p className="side-description">
              Application links stay prominent so you can move quickly.
            </p>
            <EmailPreview match={matches[0]} />
          </section>
        </aside>
      </section>
      <MatchDrawer
        match={selectedMatch}
        onClose={() => setSelectedMatch(null)}
      />
    </>
  );
}
