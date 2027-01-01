import { useEffect, useRef } from "react";
import { applyClick, recordActivity } from "./activity.js";
import { FeedbackButton } from "./Feedback.jsx";
import { careerLevelLabel } from "./matchModel.js";
import { freshnessFor, relativeDetection } from "./ui.jsx";
import {
  appliedDateInfo,
  deadlineInfo,
  listingFreshnessInfo,
  postedDateInfo,
  locationLabel,
  locationNotConfirmed,
} from "./utils.js";

export default function MatchDrawer({ match, onClose }) {
  const closeRef = useRef(null);
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;
  const open = Boolean(match);
  // Focus moves into the drawer once when it opens (not on every re-render)
  // and returns to the element that opened it when it closes.
  useEffect(() => {
    if (!open) return undefined;
    const opener = document.activeElement;
    closeRef.current?.focus();
    const onKeyDown = (event) =>
      event.key === "Escape" && onCloseRef.current();
    window.addEventListener("keydown", onKeyDown);
    return () => {
      window.removeEventListener("keydown", onKeyDown);
      if (opener?.isConnected && opener !== document.body) opener.focus();
    };
  }, [open]);

  const viewed = match?.id;
  useEffect(() => {
    if (viewed) recordActivity({ type: "job_viewed", match_id: viewed });
  }, [viewed]);

  if (!match) return null;
  const freshness = freshnessFor(match.detected_at);
  const stage = careerLevelLabel(match.career_level);
  const deadline = deadlineInfo(match.deadline);
  const posted = postedDateInfo(match.posting_date);
  const applied = appliedDateInfo(match.applied_at);
  const listing = listingFreshnessInfo(match.listing_freshness, {
    removed: match.no_longer_listed,
  });
  return (
    <>
      <div className="drawer-scrim" onClick={onClose} />
      <aside
        className="drawer match-drawer"
        role="dialog"
        aria-modal="true"
        aria-labelledby="match-detail-title"
      >
        <div className="drawer-head">
          <button
            ref={closeRef}
            className="close"
            onClick={onClose}
            aria-label="Close match details"
          >
            ×
          </button>
          <span className={`freshness freshness-${freshness.id}`}>
            {freshness.label}
          </span>
          {stage && <span className="career-stage-tag">{stage}</span>}
          <h2 id="match-detail-title">{match.title}</h2>
          <p className="drawer-company">
            <strong>{match.company}</strong> · {locationLabel(match.location)}
            {match.remote ? " · Remote eligible" : ""}
          </p>
          {locationNotConfirmed(match.location) && (
            <p className="drawer-location-note">
              The employer’s listing does not say where. Check the posting before you apply.
            </p>
          )}
          <time dateTime={match.detected_at}>
            {relativeDetection(match.detected_at)}
          </time>
          {posted && (
            <time className="drawer-posted" dateTime={posted.dateTime}>{`Posted ${posted.date}`}</time>
          )}
          <p className={`drawer-deadline deadline-${deadline?.id || "none"}`}>
            {deadline ? (
              <>
                Deadline{" "}
                <time dateTime={deadline.dateTime}>{deadline.date}</time>
                <span> · </span>
                <span>{deadline.status}</span>
              </>
            ) : (
              "No deadline listed"
            )}
          </p>
          <p className={`drawer-applied ${applied ? "applied" : ""}`}>
            {applied ? (
              <time dateTime={applied.dateTime}>
                {`Applied ${applied.date}`}
              </time>
            ) : (
              "Not marked applied"
            )}
          </p>
          {match.source_url && (
            <a
              className="button-link primary-link drawer-apply"
              href={match.source_url}
              target="_blank"
              rel="noreferrer"
              {...applyClick(match, "drawer")}
            >
              Apply on {match.company}’s site ↗
            </a>
          )}
        </div>
        {listing && (
          <section aria-labelledby="listing-freshness-title">
            <h3 id="listing-freshness-title">Listing freshness</h3>
            <p className={`listing-seen listing-seen-${listing.tone}`}>
              {listing.summary}
            </p>
            <p>{listing.detail}</p>
            {listing.note && <p>{listing.note}</p>}
          </section>
        )}
        <section>
          <h3>Why this matched</h3>
          <ul className="reason-list">
            {match.why.map((reason) => (
              <li key={reason}>
                <span aria-hidden="true">✓</span>
                {reason}
              </li>
            ))}
          </ul>
        </section>
        {match.summary && (
          <section>
            <h3>About this role</h3>
            <p>{match.summary}</p>
          </section>
        )}
        {match.responsibilities?.length > 0 && (
          <section>
            <h3>What you’ll do</h3>
            <ul className="detail-list">
              {match.responsibilities.map((item) => (
                <li key={item}>{item}</li>
              ))}
            </ul>
          </section>
        )}
        {match.qualifications?.length > 0 && (
          <section>
            <h3>Available qualifications</h3>
            <ul className="detail-list">
              {match.qualifications.map((item) => (
                <li key={item}>{item}</li>
              ))}
            </ul>
          </section>
        )}
        {match.source_url && (
          <section className="source-section">
            <h3>Source</h3>
            <p>
              Review the employer’s source posting for the complete, current
              requirements and deadline.
            </p>
            <a
              href={match.source_url}
              target="_blank"
              rel="noreferrer"
              {...applyClick(match, "drawer_source")}
            >
              Open source posting ↗
            </a>
          </section>
        )}
        <FeedbackButton wrapperClassName="drawer-report" opening={match}>
          Report a problem with this opening
        </FeedbackButton>
        {match.source_url && (
          <div className="drawer-sticky-action">
            <a
              className="button-link primary-link large"
              href={match.source_url}
              target="_blank"
              rel="noreferrer"
              {...applyClick(match, "drawer_sticky")}
            >
              Apply now ↗
            </a>
          </div>
        )}
      </aside>
    </>
  );
}
