// The owner dashboard. The server decides who may see it: nothing here is shown
// until /api/admin has answered, and everyone else gets the ordinary page.
import { useState } from "react";
import LandingPage from "../hosted/LandingPage.jsx";
import ContentTab from "./ContentTab.jsx";
import NotificationsTab from "./NotificationsTab.jsx";
import OverviewTab from "./OverviewTab.jsx";
import RetentionTab from "./RetentionTab.jsx";
import SystemTab from "./SystemTab.jsx";
import UsersTab, { FIRST_LIST } from "./UsersTab.jsx";
import { day } from "./format.js";
import { useAdmin } from "./useAdmin.js";
import "./admin.css";

const TABS = [
  ["overview", "Overview"],
  ["users", "Users"],
  ["retention", "Retention"],
  ["content", "Employers & jobs"],
  ["notifications", "Notifications"],
  ["system", "System health"],
];

const RANGES = [
  ["today", "Today"],
  ["7d", "Last 7 days"],
  ["30d", "Last 30 days"],
  ["90d", "Last 90 days"],
  ["custom", "Custom"],
];

const lengthOf = ({ start, end }) =>
  Math.round((Date.parse(end) - Date.parse(start)) / 86_400_000) + 1;

const GAPS = {
  partial: " Part of this range was not recorded.",
  none: " This range was not recorded.",
};

function recordingNote({ recording }) {
  const { enabled, since, until, coverage, interrupted, retention_days: kept } = recording;
  if (!since)
    return enabled
      ? "Recording is on. Nothing has been recorded yet."
      : "Recording is off. Activity figures are unavailable; account figures come from existing records.";
  const held = enabled
    ? `Recording since ${day(since, true)}. Activity records are kept ${kept} days.`
    : `Recording is off. The records held run from ${day(since, true)} to ${day(until, true)} and are kept ${kept} days.`;
  const off = interrupted ? " Recording was switched off for part of the time." : "";
  return held + off + (GAPS[coverage] || "");
}

export default function AdminPage({ client, navigate, onSignInAgain }) {
  const [tab, setTab] = useState("overview");
  const [selected, setSelected] = useState(null);
  const [preset, setPreset] = useState("30d");
  const [custom, setCustom] = useState({ start: "", end: "" });
  const [applied, setApplied] = useState(null);
  const [includeTest, setIncludeTest] = useState(false);
  const [list, setList] = useState(FIRST_LIST);
  const query = {
    ...(preset === "custom" && applied ? { range: "custom", ...applied } : {}),
    ...(preset !== "custom" ? { range: preset } : {}),
    ...(includeTest ? { include_test: true } : {}),
  };
  // Only the open section is asked for; its answer also says who may be here.
  const section = useAdmin(client, tab, tab === "users" ? { ...query, ...list } : query);
  const { data, latestAnswer, status, error, reload } = section;

  if (error?.status === 404) return <LandingPage navigate={navigate} />;
  if (error?.status === 403)
    return (
      <main className="admin admin-gate">
        <h1>Sign in again</h1>
        <p>The dashboard needs a recent sign-in.</p>
        <button type="button" className="primary" onClick={onSignInAgain}>
          Sign out and sign in again
        </button>
      </main>
    );
  if (!latestAnswer)
    return (
      <main className="admin admin-gate">
        {status === "error" ? (
          <>
            <p role="alert">{error.message}</p>
            <button type="button" onClick={reload}>
              Try again
            </button>
          </>
        ) : (
          <p role="status">Loading…</p>
        )}
      </main>
    );

  const envelope = data || latestAnswer;
  return (
    <main className="admin">
      <header className="admin-header">
        <div>
          <p className="admin-eyebrow">FindSooner</p>
          <h1>Owner dashboard</h1>
        </div>
        <button type="button" className="ghost" onClick={() => navigate("/app/dashboard")}>
          Back to FindSooner
        </button>
      </header>

      <nav className="admin-tabs" aria-label="Dashboard sections">
        {TABS.map(([id, label]) => (
          <button
            key={id}
            type="button"
            aria-current={tab === id ? "page" : undefined}
            onClick={() => {
              setTab(id);
              setSelected(null);
            }}
          >
            {label}
          </button>
        ))}
      </nav>

      <div className="admin-controls">
        <div className="admin-ranges" role="group" aria-label="Date range">
          {RANGES.map(([id, label]) => (
            <button key={id} type="button" aria-pressed={preset === id} onClick={() => setPreset(id)}>
              {label}
            </button>
          ))}
        </div>
        {preset === "custom" && (
          <form
            className="admin-custom"
            onSubmit={(event) => {
              event.preventDefault();
              if (custom.start && custom.end) setApplied(custom);
            }}
          >
            {["start", "end"].map((key) => (
              <label key={key}>
                {key === "start" ? "From" : "To"}
                <input
                  type="date"
                  required
                  value={custom[key]}
                  onChange={(event) => setCustom({ ...custom, [key]: event.target.value })}
                />
              </label>
            ))}
            <button type="submit">Show</button>
          </form>
        )}
        <label className="admin-check">
          <input
            type="checkbox"
            checked={includeTest}
            onChange={(event) => setIncludeTest(event.target.checked)}
          />
          Include test accounts ({envelope.accounts.test_accounts})
        </label>
      </div>

      <p className="admin-status">
        {day(envelope.range.start, true)} – {day(envelope.range.end, true)} (
        {envelope.range.timezone}) · {envelope.accounts.counted} accounts counted.{" "}
        {recordingNote(envelope)}
      </p>
      {status === "error" && (
        <p className="admin-empty" role="alert">
          {error.message}{" "}
          <button type="button" onClick={reload}>
            Try again
          </button>
        </p>
      )}

      <div className={status === "loading" ? "is-stale" : undefined} aria-busy={status === "loading"}>
        {!data && status === "loading" && (
          <p className="admin-empty" role="status">
            Loading…
          </p>
        )}
        {tab === "overview" && data && <OverviewTab data={data} days={lengthOf(data.range)} />}
        {tab === "retention" && data && <RetentionTab data={data} />}
        {tab === "content" && data && <ContentTab data={data} />}
        {tab === "notifications" && data && <NotificationsTab data={data} />}
        {tab === "system" && data && <SystemTab data={data} days={lengthOf(data.range)} />}
        {tab === "users" && (
          <UsersTab
            client={client}
            data={data}
            query={query}
            list={list}
            setList={setList}
            selected={selected}
            select={setSelected}
          />
        )}
      </div>
    </main>
  );
}
