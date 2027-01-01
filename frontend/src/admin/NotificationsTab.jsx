import { Meter } from "./charts.jsx";
import { FREQUENCY_LABELS, number } from "./format.js";
import { Section, StatTile, Table } from "./parts.jsx";

function wait(seconds) {
  if (seconds < 3600) return `${Math.round(seconds / 60)} min`;
  if (seconds < 48 * 3600) return `${(seconds / 3600).toFixed(1)} hours`;
  return `${Math.round(seconds / 86400)} days`;
}

export const FAILURE_COLUMNS = [
  { key: "outcome", label: "Outcome", render: (row) => row.outcome.replaceAll("_", " ") },
  { key: "error_code", label: "Code", render: (row) => row.error_code || "—" },
  { key: "attempts", label: "Attempts", numeric: true },
];

export default function NotificationsTab({ data }) {
  const { emails, queue } = data;
  const most = Math.max(1, ...Object.values(data.frequencies));
  return (
    <>
      <Section
        title="Alert emails"
        hint="Accepted means the email provider took the message. It is not confirmed delivery."
      >
        <div className="admin-tiles">
          <StatTile label="Accepted by provider" value={emails.accepted} note="In this range" />
          <StatTile label="Failed" value={emails.failed} note="In this range" />
          <StatTile label="Uncertain" value={emails.uncertain} note="May or may not have been sent" />
          <StatTile label="Cancelled" value={emails.cancelled} note="In this range" />
          <StatTile label="Queued" value={emails.queued_now} note="Now" />
          <StatTile label="Jobs in accepted emails" value={data.jobs_in_accepted_emails} />
          <StatTile label="Unique recipients" value={data.recipients} />
          <StatTile label="New-opening alerts" value={data.accepted_by_kind.openings} />
          <StatTile label="Catch-up digests" value={data.accepted_by_kind.catch_up} />
          <StatTile
            label="Delayed location alerts released"
            value={data.location_alerts.released}
            note={`${data.location_alerts.held_now} held now`}
          />
        </div>
      </Section>

      <div className="admin-cards">
        <Section title="Alert frequency" hint="Accounts, now.">
          <ul className="admin-bars">
            {Object.entries(FREQUENCY_LABELS).map(([key, label]) => (
              <li key={key}>
                <span>{label}</span>
                <Meter value={data.frequencies[key] || 0} max={most} />
                <span className="admin-funnel-count">{number(data.frequencies[key] || 0)}</span>
              </li>
            ))}
          </ul>
        </Section>
        <Section title="Pauses and opt-outs">
          <div className="admin-tiles">
            <StatTile label="Paused now" value={data.paused_now.paused} note="Either way" />
            <StatTile label="Global pause on" value={data.paused_now.global_pause} />
            <StatTile label="Alerts set to off" value={data.paused_now.frequency_off} />
            <StatTile
              label="Paused in range"
              value={data.pauses_in_range}
              note={data.recording.coverage === "full" ? "Times" : "Recorded times; there may be more"}
            />
          </div>
        </Section>
        <Section title="Queue" hint="Unfinished emails, now.">
          <div className="admin-tiles">
            <StatTile label="Due to send" value={queue.due} />
            <StatTile label="Scheduled later" value={queue.waiting} />
            <StatTile
              label="Oldest due"
              value={queue.oldest_due_minutes}
              note="minutes"
              absent="Nothing due"
            />
          </div>
        </Section>
      </div>

      <Section
        title="Discovery to acceptance"
        hint="From first seeing a posting to the provider accepting the alert. Catch-up digests are left out."
      >
        <Table
          caption="Time from discovery to acceptance"
          empty="No new-opening alerts were accepted in this range."
          columns={[
            {
              key: "frequency",
              label: "Frequency",
              render: (row) => FREQUENCY_LABELS[row.frequency],
            },
            { key: "items", label: "Jobs", numeric: true },
            { key: "median", label: "Median", numeric: true, render: (r) => wait(r.median_seconds) },
            { key: "p90", label: "9 in 10 within", numeric: true, render: (r) => wait(r.p90_seconds) },
          ]}
          rows={data.latency}
        />
      </Section>

      <Section title="Send attempts that did not succeed" hint="In this range.">
        <Table
          caption="Failed send attempts"
          empty="No failed attempts."
          columns={FAILURE_COLUMNS}
          rows={data.failures}
        />
      </Section>

      <Section title="Not collected">
        <ul className="admin-unavailable">
          {data.unavailable.map((item) => (
            <li key={item}>{item}: unavailable</li>
          ))}
        </ul>
      </Section>
    </>
  );
}
