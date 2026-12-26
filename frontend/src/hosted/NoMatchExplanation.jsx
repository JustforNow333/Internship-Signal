// Why a chosen company or role has no match, from the server's own rules.

const are = (count) => (count === 1 ? "is" : "are");
const were = (count) => (count === 1 ? "was" : "were");

// In the order the rules are applied.
const REASONS = [
  ["role", (n) => `${n} ${are(n)} for roles you haven’t chosen`],
  ["career_level", (n) => `${n} ${are(n)} for a career stage you haven’t chosen`],
  ["location", (n) => `${n} ${are(n)} outside your locations`],
  ["season", (n) => `${n} ${are(n)} for another season`],
  ["education", (n) => `${n} ${n === 1 ? "has" : "have"} education requirements you don’t meet`],
  [
    "not_recent",
    (n, explanation) =>
      explanation.recent_openings_enabled
        ? explanation.listed_window_days
          ? `${n} ${were(n)} posted more than 90 days ago and ${n === 1 ? "isn’t" : "aren’t"} shown: older openings appear only if posted within ${explanation.listed_window_days} days and listed by the employer’s own site in the last 48 hours`
          : `${n} ${were(n)} posted more than 90 days ago`
        : `${n} ${were(n)} posted before you watched the company. Settings can include recent openings`,
  ],
  ["paused", (n) => `${n} ${are(n)} at companies you’ve paused`],
  ["pending", (n) => `${n} will appear after the next update`],
];

function reasonLines(explanation) {
  const lines = REASONS.filter(([key]) => explanation.blocked?.[key] > 0).map(
    ([key, text]) => text(explanation.blocked[key], explanation),
  );
  if (explanation.dismissed > 0)
    lines.push(`${explanation.dismissed} you dismissed. See Dismissed`);
  return lines;
}

function elsewhereLine({ postings, companies }) {
  const names =
    companies.length > 1
      ? `${companies.slice(0, -1).join(", ")} and ${companies.at(-1)}`
      : companies[0];
  return postings === 1
    ? `1 recent opening is at a company you don’t watch: ${names}.`
    : `${postings} recent openings are at companies you don’t watch, including ${names}.`;
}

function summary(kind, label, explanation) {
  if (kind === "company" && explanation.paused)
    return `Alerts for ${label} are paused, so nothing from it matches. Resume it on your watchlist.`;
  if (kind === "company" && explanation.watched === false)
    return `${label} isn’t on your watchlist.`;
  // The server is ahead of the list this page loaded.
  if (explanation.matched > 0) {
    const arrived =
      explanation.matched === 1 ? "1 match" : `${explanation.matched} matches`;
    const has = explanation.matched === 1 ? "has" : "have";
    const from = kind === "company" ? `from ${label}` : "for this role";
    return `${arrived} ${from} ${has} arrived since this page loaded. Reload to see them.`;
  }
  const count = explanation.open_postings;
  if (count === 0)
    return kind === "company"
      ? `No open posting from ${label} is stored yet. New ones appear here after a collection run.`
      : "No open posting for this role is stored from the companies you watch.";
  const subject =
    kind === "company"
      ? `${count} open ${count === 1 ? "posting" : "postings"} from ${label} ${are(count)} stored`
      : `${count} open ${count === 1 ? "posting" : "postings"} for this role ${are(count)} stored from your companies`;
  return `${subject}, and none match:`;
}

export default function NoMatchExplanation({
  kind,
  label,
  status,
  explanation,
  onOpenWatchlist,
}) {
  const lines =
    explanation && !explanation.matched ? reasonLines(explanation) : [];
  const paused = kind === "company" && explanation?.paused;
  return (
    <div className="empty no-match-explanation" aria-live="polite">
      <div className="glyph">⌕</div>
      <h3>No matches for {label}</h3>
      {status === "loading" && <p>Checking why…</p>}
      {status === "error" && (
        <p>Nothing from this choice meets your preferences yet.</p>
      )}
      {explanation && (
        <>
          <p>{summary(kind, label, explanation)}</p>
          {!paused && lines.length > 0 && (
            <ul>
              {lines.map((line) => (
                <li key={line}>{line}</li>
              ))}
            </ul>
          )}
          {explanation.elsewhere && <p>{elsewhereLine(explanation.elsewhere)}</p>}
          {(paused || explanation.elsewhere) && onOpenWatchlist && (
            <button className="text-button" onClick={onOpenWatchlist}>
              Open watchlist
            </button>
          )}
        </>
      )}
    </div>
  );
}
