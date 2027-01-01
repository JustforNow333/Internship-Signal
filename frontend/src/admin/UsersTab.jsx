import { DailyBars } from "./charts.jsx";
import {
  EMAIL_STATUS_LABELS,
  EVENT_LABELS,
  FREQUENCY_LABELS,
  ONBOARDING_LABELS,
  day,
  number,
} from "./format.js";
import { Section, StatTile, Table } from "./parts.jsx";
import { useAdmin } from "./useAdmin.js";

const COLUMNS = [
  ["code", "User"],
  ["registered", "Registered"],
  [null, "Verified"],
  [null, "Setup"],
  ["last_activity", "Last active"],
  ["active_days", "Active days", true],
  ["sessions", "Sessions", true],
  ["companies_followed", "Companies", true],
  ["matches", "Matches", true],
  ["job_views", "Views", true],
  ["apply_clicks", "Apply clicks", true],
  ["saved", "Saved", true],
  ["dismissed", "Dismissed", true],
  ["applied", "Applied", true],
  [null, "Alerts"],
  ["emails_sent", "Emails", true],
];

const FILTERS = [
  ["verified", "Verification", [["true", "Verified"], ["false", "Not verified"]]],
  ["onboarding", "Setup", Object.entries(ONBOARDING_LABELS)],
  ["activity", "Activity in range", [["active", "Active"], ["inactive", "Not active"]]],
  ["paused", "Notifications", [["false", "On"], ["true", "Paused"]]],
];

function change(row) {
  if (row.active_days === null || row.previous_active_days === null) return null;
  const difference = row.active_days - row.previous_active_days;
  if (!difference) return null;
  return (
    <span className="admin-muted" title="Compared with the previous period">
      {" "}
      {difference > 0 ? "▲" : "▼"}
      {Math.abs(difference)}
    </span>
  );
}

function cells(row, open) {
  return [
    <th key="code" scope="row">
      <button type="button" className="admin-link" onClick={() => open(row.code)}>
        {row.code}
      </button>
      {row.test && <span className="admin-badge">Test</span>}
    </th>,
    day(row.registered),
    row.verified ? "Yes" : "No",
    ONBOARDING_LABELS[row.onboarding],
    day(row.last_activity),
    <>
      {number(row.active_days)}
      {change(row)}
    </>,
    number(row.sessions),
    number(row.companies_followed),
    number(row.matches),
    number(row.job_views),
    number(row.apply_clicks),
    number(row.saved),
    number(row.dismissed),
    number(row.applied),
    row.notifications_paused ? "Paused" : FREQUENCY_LABELS[row.alert_frequency],
    number(row.emails_sent),
  ];
}

const days = (count) => `${count} ${count === 1 ? "day" : "days"}`;

function comingBack(returning) {
  const age = returning.days_since_registration;
  if (age === 0) return "Registered today.";
  const count = returning.returned_days;
  let came = "some days since were not recorded";
  if (count !== null)
    came = returning.complete
      ? `active on ${days(count)} since signup day`
      : `active on at least ${days(count)} since signup day; some days were not recorded`;
  return `Registered ${days(age)} ago; ${came}.`;
}

function UserDetail({ client, code, query, back }) {
  const { status, data, error, reload } = useAdmin(client, `users/${code}`, query);
  const header = (
    <button type="button" className="ghost" onClick={back}>
      ← All users
    </button>
  );
  if (!data)
    return (
      <>
        {header}
        <p className="admin-empty" role="status">
          {status === "error" ? error.message : "Loading…"}{" "}
          {status === "error" && (
            <button type="button" onClick={reload}>
              Try again
            </button>
          )}
        </p>
      </>
    );
  const { user, returning, notifications } = data;
  return (
    <div className={status === "loading" ? "is-stale" : undefined}>
      {header}
      <h2 className="admin-user-title">
        {user.code}
        {user.test && <span className="admin-badge">Test</span>}
      </h2>
      <p className="admin-hint">
        Registered {day(user.registered, true)} · {user.verified ? "Verified" : "Not verified"} ·
        Setup {ONBOARDING_LABELS[user.onboarding].toLowerCase()} · Alerts{" "}
        {user.notifications_paused ? "paused" : FREQUENCY_LABELS[user.alert_frequency].toLowerCase()}
      </p>
      <div className="admin-tiles">
        <StatTile label="Active days" value={user.active_days} note="In this range" />
        <StatTile label="Sessions" value={user.sessions} note="In this range" />
        <StatTile label="Job views" value={user.job_views} note="In this range" />
        <StatTile label="Apply clicks" value={user.apply_clicks} note="In this range" />
        <StatTile label="Matches" value={user.matches} note="All time" />
        <StatTile label="Saved" value={user.saved} note="Now" />
        <StatTile label="Dismissed" value={user.dismissed} note="Now" />
        <StatTile label="Marked applied" value={user.applied} note="Now" />
      </div>

      <Section title="Activity">
        <DailyBars
          title="Actions per day"
          noun="actions"
          points={data.daily.map((row) => ({ date: row.date, value: row.events }))}
        />
      </Section>

      <Section title="Coming back" hint={comingBack(returning)}>
        <Table
          empty="No week after signup has started yet."
          columns={[
            { key: "week", label: "Week after signup", render: (row) => `Week ${row.week}` },
            {
              key: "active",
              label: "Came back",
              render: (row) => {
                if (row.active !== null) return row.active ? "Yes" : "No";
                return row.over ? "Not recorded" : "Not known yet";
              },
            },
          ]}
          rows={returning.weeks}
        />
      </Section>

      <Section title="Timeline" hint="Kinds of action by day. Which jobs or employers is not shown.">
        <Table
          empty="Nothing recorded in this range."
          columns={[
            { key: "date", label: "Day", render: (row) => day(row.date, true) },
            { key: "event", label: "Action", render: (row) => EVENT_LABELS[row.event] },
            { key: "count", label: "Times", numeric: true },
          ]}
          rows={data.timeline}
        />
      </Section>

      <Section title="Alert emails" hint="All time. Accepted means the provider took it.">
        {Object.keys(notifications.by_status).length > 0 && (
          <p className="admin-hint">
            {Object.entries(notifications.by_status)
              .map(([name, count]) => `${EMAIL_STATUS_LABELS[name]}: ${count}`)
              .join(" · ")}
          </p>
        )}
        <Table
          empty="No alert emails yet."
          columns={[
            { key: "date", label: "Day", render: (row) => day(row.date, true) },
            { key: "status", label: "Status", render: (row) => EMAIL_STATUS_LABELS[row.status] },
            {
              key: "kind",
              label: "Type",
              render: (row) => (row.kind === "catch_up" ? "Catch-up" : "New openings"),
            },
            { key: "items", label: "Jobs", numeric: true },
          ]}
          rows={notifications.recent}
        />
      </Section>
    </div>
  );
}

export const FIRST_LIST = { sort: "registered", order: "desc", page: 1 };

export default function UsersTab({ client, data, query, list, setList, selected, select }) {
  if (selected)
    return (
      <UserDetail client={client} code={selected} query={query} back={() => select(null)} />
    );
  if (!data) return null;

  const sortBy = (key) =>
    setList((current) => ({
      ...current,
      page: 1,
      sort: key,
      order: current.sort === key && current.order === "desc" ? "asc" : "desc",
    }));
  const filterBy = (key, value) =>
    setList((current) => {
      const next = { ...current, [key]: value, page: 1 };
      if (!value) delete next[key];
      return next;
    });
  const pages = Math.max(1, Math.ceil(data.total / data.page_size));

  return (
    <Section
      title="Users"
      hint={
        "Each account is a random code. Active days, sessions, views and clicks count the chosen range; the rest are current totals." +
        (data.recording.coverage === "full"
          ? ""
          : " Where the range was not fully recorded they are minimums, and a dash means unknown.")
      }
    >
      <div className="admin-filter-row">
        {FILTERS.map(([key, label, options]) => (
          <label key={key}>
            {label}
            <select value={list[key] || ""} onChange={(e) => filterBy(key, e.target.value)}>
              <option value="">All</option>
              {options.map(([value, text]) => (
                <option key={value} value={value}>
                  {text}
                </option>
              ))}
            </select>
          </label>
        ))}
      </div>
      {data.total === 0 ? (
        <p className="admin-empty">No accounts match.</p>
      ) : (
        <div>
          <div className="admin-table-scroll">
            <table className="admin-table admin-users">
              <caption className="sr-only">Accounts by code</caption>
              <thead>
                <tr>
                  {COLUMNS.map(([key, label, numeric]) => (
                    <th
                      key={label}
                      scope="col"
                      className={numeric ? "is-number" : undefined}
                      aria-sort={
                        key === list.sort
                          ? list.order === "asc"
                            ? "ascending"
                            : "descending"
                          : undefined
                      }
                    >
                      {key ? (
                        <button type="button" className="admin-sort" onClick={() => sortBy(key)}>
                          {label}
                          {key === list.sort && (list.order === "asc" ? " ↑" : " ↓")}
                        </button>
                      ) : (
                        label
                      )}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {data.items.map((row) => (
                  <tr key={row.code}>
                    {cells(row, select).map((cell, index) =>
                      index === 0 ? (
                        cell
                      ) : (
                        <td key={index} className={COLUMNS[index][2] ? "is-number" : undefined}>
                          {cell}
                        </td>
                      ),
                    )}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <nav className="admin-pages" aria-label="User pages">
            <button
              type="button"
              disabled={list.page <= 1}
              onClick={() => setList({ ...list, page: list.page - 1 })}
            >
              Previous
            </button>
            <span>
              Page {data.page} of {pages} · {data.total} accounts
            </span>
            <button
              type="button"
              disabled={list.page >= pages}
              onClick={() => setList({ ...list, page: list.page + 1 })}
            >
              Next
            </button>
          </nav>
        </div>
      )}
    </Section>
  );
}
