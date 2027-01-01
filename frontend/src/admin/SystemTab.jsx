import { DailyBars } from "./charts.jsx";
import { number } from "./format.js";
import { FAILURE_COLUMNS } from "./NotificationsTab.jsx";
import { Section, StatTile, Table } from "./parts.jsx";

const STATES = {
  suspect_empty: "Suddenly empty",
  suspect_collapse: "Far fewer postings",
  partial: "Read in part",
  failing: "Failing",
  unattempted: "Not attempted",
};

const when = (value) =>
  value ? new Date(value).toLocaleString("en-US", { dateStyle: "medium", timeStyle: "short" }) : "—";

const OUTCOMES = [
  ["complete", "Complete"],
  ["partial", "Partial"],
  ["failed", "Failed"],
  ["not_attempted", "Not attempted"],
];

export default function SystemTab({ data, days }) {
  const { collections, sources, problems, queue } = data;
  return (
    <>
      <p className="admin-hint">
        Read from what the services record. This does not replace the production monitor or its
        alerts.
      </p>
      <Section title="Collection">
        <div className="admin-tiles">
          <div className="admin-tile">
            <p className="admin-tile-label">Last successful collection</p>
            <p className="admin-tile-value admin-tile-value-small">
              {when(collections.last_success)}
            </p>
            <p className="admin-tile-note">Your local time</p>
          </div>
          {OUTCOMES.map(([key, label]) => (
            <StatTile
              key={key}
              label={`${label} sources`}
              value={sources.totals[key]}
              note="Latest run"
            />
          ))}
          <StatTile label="Notification queue due" value={queue.due} note="All accounts" />
          <StatTile
            label="Oldest due email"
            value={queue.oldest_due_minutes}
            note="minutes"
            absent="Nothing due"
          />
        </div>
        {days > 1 && (
          <div className="admin-charts">
            <DailyBars
              title="Slot to finished import, median"
              noun="minutes"
              peakText={(minutes) => `Slowest day: ${number(minutes)} minutes`}
              points={collections.daily.map((row) => ({ date: row.date, value: row.minutes }))}
            />
            <DailyBars
              title="Failed imports"
              noun="failed"
              points={collections.daily.map((row) => ({ date: row.date, value: row.failed }))}
            />
          </div>
        )}
      </Section>

      <Section title="Latest collection runs">
        <Table
          caption="Latest collection runs"
          empty="No collection has been recorded."
          columns={[
            { key: "started_at", label: "Started", render: (row) => when(row.started_at) },
            { key: "status", label: "Status" },
            { key: "minutes_after_slot", label: "Min after slot", numeric: true },
            { key: "import_minutes", label: "Import min", numeric: true },
            { key: "jobs_received", label: "Jobs", numeric: true },
            { key: "jobs_inserted", label: "New", numeric: true },
            { key: "matches_created", label: "Matches", numeric: true },
          ]}
          rows={collections.recent}
        />
      </Section>

      <Section
        title="Coverage problems"
        hint={`${number(problems.total)} sources not delivering in full, as of ${when(problems.as_of)}.`}
      >
        <Table
          caption="Outstanding coverage problems"
          empty="No outstanding coverage problems recorded."
          columns={[
            { key: "source", label: "Source" },
            { key: "adapter", label: "System" },
            { key: "state", label: "Problem", render: (row) => STATES[row.state] || row.state },
            {
              key: "last_full",
              label: "Last read in full",
              render: (row) => (row.last_full ? when(row.last_full) : "Not in the last 30 days"),
            },
          ]}
          rows={problems.items}
        />
      </Section>

      <Section title="Coverage by hiring system" hint="Sources in the latest run.">
        <Table
          caption="Coverage by hiring system"
          empty="No sources recorded."
          columns={[
            { key: "adapter", label: "System" },
            ...OUTCOMES.map(([key, label]) => ({ key, label, numeric: true })),
          ]}
          rows={sources.by_adapter}
        />
      </Section>

      <Section title="Delivery failures, last 7 days">
        <Table
          caption="Recent delivery failures"
          empty="No failed attempts in the last 7 days."
          columns={FAILURE_COLUMNS}
          rows={data.failures}
        />
      </Section>

      <Section title="Not available here">
        <ul className="admin-unavailable">
          {data.unavailable.map((item) => (
            <li key={item}>{item}</li>
          ))}
        </ul>
      </Section>
    </>
  );
}
