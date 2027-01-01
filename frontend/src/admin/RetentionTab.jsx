import { Meter } from "./charts.jsx";
import { day, number, share } from "./format.js";
import { Section, StatTile, Table } from "./parts.jsx";

// Shade a cohort cell only when the group is big enough for a share to mean much.
function heat({ active, eligible }) {
  if (share(active, eligible) === null) return undefined;
  return `heat-${Math.min(4, Math.floor((5 * active) / eligible))}`;
}

function duration(seconds) {
  if (seconds === null || seconds === undefined) return "—";
  if (seconds < 3600) return `${Math.round(seconds / 60)} min`;
  if (seconds < 48 * 3600) return `${Math.round(seconds / 3600)} hours`;
  return `${Math.round(seconds / 86400)} days`;
}

function Waits({ title, waits, note }) {
  const max = Math.max(1, ...waits.buckets.map((bucket) => bucket.count));
  return (
    <div className="admin-card">
      <h3>{title}</h3>
      <p className="admin-hint">
        Median {duration(waits.median_seconds)} · {waits.accounts} accounts. {note}
      </p>
      <ul className="admin-bars">
        {waits.buckets.map((bucket) => (
          <li key={bucket.label}>
            <span>{bucket.label}</span>
            <Meter value={bucket.count} max={max} />
            <span className="admin-funnel-count">{number(bucket.count)}</span>
          </li>
        ))}
      </ul>
    </div>
  );
}

function Fraction({ label, value, total, note }) {
  return (
    <div className="admin-tile">
      <p className="admin-tile-label">{label}</p>
      <p className="admin-tile-value">
        {total ? share(value, total) || `${value} of ${total}` : "—"}
      </p>
      <p className="admin-tile-note">
        {total
          ? `${share(value, total) ? `${value} of ${total}. ` : ""}${note}`
          : total === null
            ? "Not recorded"
            : "No one yet"}
      </p>
    </div>
  );
}

export default function RetentionTab({ data }) {
  const { conversion, cohorts } = data;
  const weeks = cohorts[0]?.weeks.map((cell) => cell.week) || [];
  return (
    <>
      <Section
        title="Retention"
        hint={
          "All accounts; the date range does not apply. An account counts once the day in question is over and was recorded." +
          (!data.recording.enabled && data.recording.until
            ? ` Recording is off: these figures are as of ${day(data.recording.until, true)}; what happened since is not known.`
            : "")
        }
      >
        <div className="admin-tiles">
          {data.days.map((row) => (
            <Fraction
              key={row.day}
              label={`Day ${row.day} retention`}
              value={row.returned}
              total={row.eligible}
              note={`Active on day ${row.day} after signup`}
            />
          ))}
          <Fraction
            label="Came back after signup day"
            value={data.returned_after_signup_day.count}
            total={data.returned_after_signup_day.eligible}
            note="Recorded since signup"
          />
          <Fraction
            label="Got matches, never engaged"
            value={data.matched_never_engaged.count}
            total={data.matched_never_engaged.eligible}
            note="First match over a day ago"
          />
          <Fraction
            label="Active one day only"
            value={data.once_never_returned.count}
            total={data.once_never_returned.eligible}
            note="That day a week or more ago"
          />
        </div>
      </Section>

      <Section
        title="Signup week cohorts"
        hint="Accounts active in each week after signup. Week 1 is days 1 to 7. A dash means that week is not over, or was not recorded."
      >
        {cohorts.length === 0 ? (
          <p className="admin-empty">No accounts yet.</p>
        ) : (
          <div className="admin-table-scroll">
            <table className="admin-table admin-cohorts">
              <caption className="sr-only">Retention by signup week</caption>
              <thead>
                <tr>
                  <th scope="col">Signed up week of</th>
                  <th scope="col" className="is-number">
                    Accounts
                  </th>
                  {weeks.map((week) => (
                    <th key={week} scope="col" className="is-number">
                      Week {week}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {cohorts.map((cohort) => (
                  <tr key={cohort.starting}>
                    <th scope="row">{day(cohort.starting, true)}</th>
                    <td className="is-number">{cohort.accounts}</td>
                    {cohort.weeks.map((cell) => (
                      <td key={cell.week} className={`is-number ${heat(cell) || ""}`.trim()}>
                        {cell.eligible === 0 ? (
                          "—"
                        ) : (
                          <>
                            {cell.active}/{cell.eligible}
                            {share(cell.active, cell.eligible) && (
                              <span className="admin-cell-share">
                                {" "}
                                {share(cell.active, cell.eligible)}
                              </span>
                            )}
                          </>
                        )}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Section>

      <Section title="Time to value">
        <div className="admin-cards">
          <Waits title="Time to first match" waits={data.time_to_first_match} note="All accounts." />
          <Waits
            title="Time to first interaction"
            waits={data.time_to_first_interaction}
            note="Accounts recorded since they signed up."
          />
        </div>
      </Section>

      <Section title="Conversion in the chosen range">
        {!conversion.recorded ? (
          <p className="admin-empty">Nothing was recorded in this range.</p>
        ) : (
          <>
            <div className="admin-tiles">
              <StatTile label="Postings viewed" value={conversion.viewed} note="Per account" />
              <Fraction
                label="View to application click"
                value={conversion.viewed_then_clicked}
                total={conversion.viewed}
                note="Viewed postings clicked afterwards"
              />
              <StatTile
                label="Clicked without an earlier view"
                value={conversion.clicked_without_view}
                note="No view before it in this range"
              />
              <Fraction
                label="Active users who saved or applied"
                value={conversion.saved_or_applied}
                total={conversion.active_users}
                note="Saved or marked applied"
              />
            </div>
            <p className="admin-hint admin-after">
              A click counts for a posting only when it comes after the account opened it. A click
              is not a confirmed application.
              {data.recording.coverage !== "full" &&
                " Part of this range was not recorded, so the share reflects recorded activity only and may be incomplete: missing views or clicks could move it either way."}
            </p>
          </>
        )}
      </Section>
    </>
  );
}
