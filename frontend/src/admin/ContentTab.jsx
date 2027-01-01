import { number } from "./format.js";
import { Section, Table } from "./parts.jsx";

const COVERAGE = {
  delayed: "Delayed: nothing usable recently",
  partial: "Only read in part",
  feed_only: "Community list only",
};

const company = { key: "company", label: "Employer" };
const count = (key, label) => ({ key, label, numeric: true, render: (row) => number(row[key]) });
// Too few accounts behind a figure to show it.
const engaged = (key, label) => ({
  ...count(key, label),
  render: (row) => (row.withheld.includes(key) ? "<2" : number(row[key])),
});

const POSTINGS = [
  ["viewed", "Most viewed"],
  ["clicked", "Most clicked application links"],
  ["saved", "Most saved"],
  ["dismissed", "Most dismissed"],
];

function Postings({ title, ranking }) {
  return (
    <div className="admin-card">
      <h3>{title}</h3>
      {!ranking ? (
        <p className="admin-empty">Not recorded in this range.</p>
      ) : (
        <>
          <Table
            caption={title}
            empty="No posting has reached two accounts."
            columns={[
              {
                key: "title",
                label: "Posting",
                render: (row) => (
                  <span className="admin-wrap">
                    {row.title}
                    <span className="admin-muted">
                      {" "}
                      · {row.company}
                      {row.open ? "" : " · closed"}
                    </span>
                  </span>
                ),
              },
              count("accounts", "Accounts"),
            ]}
            rows={ranking.items}
          />
          {ranking.withheld > 0 && (
            <p className="admin-hint admin-after">
              {ranking.withheld} reached by only one account, not shown.
            </p>
          )}
        </>
      )}
    </div>
  );
}

export default function ContentTab({ data }) {
  return (
    <>
      <Section
        title="Where coverage work would help most"
        hint="Followed employers that are delayed, read only in part, or only on community lists."
      >
        <Table
          caption="Followed employers with weak coverage"
          empty="Every followed employer is being read in full."
          columns={[
            company,
            count("followers", "Followers"),
            { key: "coverage", label: "Coverage", render: (row) => COVERAGE[row.coverage] },
          ]}
          rows={data.weak_coverage}
        />
      </Section>

      <div className="admin-cards">
        <Section title="Most followed employers">
          <Table
            caption="Most followed employers"
            empty="No one follows an employer yet."
            columns={[company, count("followers", "Followers"), count("paused", "Paused")]}
            rows={data.followed}
          />
        </Section>
        <Section title="Followed but never matched" hint="Followers with no match from them yet.">
          <Table
            caption="Followed employers without matches"
            empty="Every follower has had a match."
            columns={[
              company,
              count("followers", "Followers"),
              count("without_match", "Without a match"),
            ]}
            rows={data.no_matches}
          />
        </Section>
        <Section title="Requested employers" hint="Asked for but not supported. All time.">
          <Table
            caption="Requested unsupported employers"
            empty="No requests."
            columns={[company, count("accounts", "Accounts")]}
            rows={data.requested}
          />
        </Section>
        <Section title="Popular role categories" hint="Saved preferences, now.">
          <Table
            caption="Role categories"
            empty="No category is shared by two accounts yet."
            columns={[{ key: "role", label: "Category" }, count("accounts", "Accounts")]}
            rows={data.roles.items}
          />
          {data.roles.withheld > 0 && (
            <p className="admin-hint admin-after">
              {data.roles.withheld} chosen by only one account, not shown.
            </p>
          )}
        </Section>
      </div>

      <Section
        title="Employers by matches and engagement"
        hint={
          "In the chosen range. Views, clicks, saves and applications show only when two or more accounts did them; <2 means one or none." +
          (data.recording.coverage === "partial"
            ? " Part of the range was not recorded, so views and clicks are minimums."
            : "")
        }
      >
        <Table
          caption="Employer activity"
          empty="No matches or activity in this range."
          columns={[
            company,
            count("matches", "Matches"),
            count("users_matched", "Users matched"),
            engaged("views", "Views"),
            engaged("clicks", "Apply clicks"),
            engaged("saved", "Saved"),
            engaged("applied", "Applied"),
          ]}
          rows={data.activity}
        />
      </Section>

      <Section
        title="Postings"
        hint="In the chosen range. A posting appears only once two accounts have reached it."
      >
        <div className="admin-cards">
          {POSTINGS.map(([key, title]) => (
            <Postings key={key} title={title} ranking={data.postings[key]} />
          ))}
        </div>
      </Section>
    </>
  );
}
