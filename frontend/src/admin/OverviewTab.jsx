import { useState } from "react";
import { DailyBars, Meter } from "./charts.jsx";
import { day, number, share } from "./format.js";
import { Section, StatTile, Table } from "./parts.jsx";

const TRENDS = [
  ["active_users", "Active users", "active"],
  ["new_signups", "New signups", "signups"],
  ["matches", "Matches generated", "matches"],
  ["job_views", "Job detail views", "views"],
  ["apply_clicks", "Application link clicks", "clicks"],
];

export default function OverviewTab({ data, days }) {
  const [asTable, setAsTable] = useState(false);
  const { totals, measures, active, trend, funnel } = data;
  const tile = (label, key, note) => (
    <StatTile label={label} days={days} note={note} {...measures[key]} />
  );
  const rolling = (label, key) => (
    <StatTile
      label={label}
      value={active[key].value}
      note={active[key].recorded === "partial" ? "Partly recorded" : "Ending on the last day"}
    />
  );
  const registered = funnel[0]?.count || 0;

  return (
    <>
      <Section title="Accounts" hint="As of now.">
        <div className="admin-tiles">
          <StatTile label="Registered" value={totals.registered} />
          <StatTile label="Verified" value={totals.verified} />
          <StatTile label="Completed setup" value={totals.onboarded} />
          <StatTile label="Notifications paused" value={totals.notifications_paused} />
        </div>
      </Section>

      <Section title="Active users" hint="Accounts that did something in the app.">
        <div className="admin-tiles">
          {rolling("Daily active", "day")}
          {rolling("Weekly active", "week")}
          {rolling("Monthly active", "month")}
          {tile("Returning users", "returning_users", "Came back after signup day")}
        </div>
      </Section>

      <Section title="In this range">
        <div className="admin-tiles">
          {tile("New signups", "new_signups")}
          {tile("Active users", "active_users")}
          {tile("Matches generated", "matches")}
          {tile("Users who got a match", "users_matched")}
          {tile("Job detail views", "job_views")}
          {tile("Application link clicks", "apply_clicks", "A click is not an application")}
          {tile("Jobs saved", "saved", "Still saved")}
          {tile("Marked applied", "applied", "Marked by the student")}
          {tile("Alert emails accepted", "emails_accepted", "Accepted, not confirmed delivered")}
        </div>
      </Section>

      <Section
        title="Trends"
        hint={
          days > 1
            ? "One bar per day. A shaded day was not fully recorded and has no count; a bar on a partly recorded day is a minimum."
            : "Choose a longer range to see a trend."
        }
      >
        {days > 1 && (
          <>
            <button type="button" className="ghost" onClick={() => setAsTable(!asTable)}>
              {asTable ? "Show charts" : "Show as a table"}
            </button>
            {asTable ? (
              <Table
                caption="Daily figures"
                empty="No days in this range."
                columns={[
                  { key: "date", label: "Day", render: (row) => day(row.date, true) },
                  ...TRENDS.map(([key, label]) => ({
                    key,
                    label,
                    numeric: true,
                    render: (row) => number(row[key]),
                  })),
                ]}
                rows={trend.map((row) => ({ ...row, key: row.date }))}
              />
            ) : (
              <div className="admin-charts">
                {TRENDS.map(([key, title, noun]) => (
                  <DailyBars
                    key={key}
                    title={title}
                    noun={noun}
                    points={trend.map((row) => ({ date: row.date, value: row[key] }))}
                  />
                ))}
              </div>
            )}
          </>
        )}
      </Section>

      <Section
        title="Signup funnel"
        hint={
          "Accounts that registered in this range. Each step also needs every step above it." +
          (data.recording.since
            ? ` Views and clicks are counted from ${day(data.recording.since, true)}.`
            : " Views and clicks have not been recorded yet.")
        }
      >
        {registered === 0 ? (
          <p className="admin-empty">No accounts registered in this range.</p>
        ) : (
          <ol className="admin-funnel">
            {funnel.map((stage) => (
              <li key={stage.stage}>
                <span className="admin-funnel-label">{stage.label}</span>
                <Meter value={stage.count} max={registered} />
                <span className="admin-funnel-count">
                  {stage.at_least && "at least "}
                  {number(stage.count)}
                  {!stage.at_least && share(stage.count, registered) && (
                    <span className="admin-muted"> · {share(stage.count, registered)}</span>
                  )}
                </span>
              </li>
            ))}
          </ol>
        )}
      </Section>
    </>
  );
}
