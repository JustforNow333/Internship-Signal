import { useEffect, useState } from "react";
import CompanyCatalog from "./CompanyCatalog.jsx";
import CompanyRecommendations from "./CompanyRecommendations.jsx";
import {
  ALERT_FREQUENCIES,
  CAREER_LEVEL_OPTIONS,
  DEFAULT_CAREER_LEVELS,
  EDUCATION_NOT_SPECIFIED,
  LOCATION_OPTIONS,
  ROLE_OPTIONS,
  SEASON_OPTIONS,
} from "./constants.js";
import EducationFields from "./EducationFields.jsx";
import { clearDraft, storedDraft, storeDraft } from "./onboardingDraft.js";
import RolePicker, { NO_TAXONOMY, selectedTrackIds } from "./RolePicker.jsx";
import { alertFrequencyLabel, Brand, Toggle } from "./ui.jsx";
import { recentOpeningsDescription, toggleSelection } from "./utils.js";

function Progress({ step }) {
  const labels = ["Career stages", "Roles", "Companies", "Alerts"];
  return (
    <div
      className="onboarding-progress"
      aria-label={`Onboarding step ${step} of ${labels.length}`}
    >
      <div className="progress-copy">
        <span>SET UP YOUR SIGNAL</span>
        <strong>
          Step {step} of {labels.length}
        </strong>
      </div>
      <ol>
        {labels.map((label, index) => {
          const number = index + 1;
          return (
            <li
              key={label}
              className={
                number === step ? "active" : number < step ? "complete" : ""
              }
            >
              <span>{number < step ? "✓" : number}</span>
              <small>{label}</small>
            </li>
          );
        })}
      </ol>
    </div>
  );
}

function CareerStagesStep({ careerLevels, setCareerLevels, onNext }) {
  const toggle = (id) => setCareerLevels(toggleSelection(careerLevels, id));
  return (
    <section className="onboarding-card" aria-labelledby="onboarding-title">
      <div className="onboarding-heading">
        <p className="eyebrow">Step 1 · Career stages</p>
        <h1 id="onboarding-title">
          What kind of opportunities are you looking for?
        </h1>
        <p>
          Select every career stage you want us to match. You can change these
          later.
        </p>
      </div>
      <div className="role-grid">
        {CAREER_LEVEL_OPTIONS.map((stage) => {
          const selected = careerLevels.includes(stage.id);
          return (
            <label
              className={`role-option ${selected ? "selected" : ""}`}
              key={stage.id}
            >
              <input
                type="checkbox"
                checked={selected}
                onChange={() => toggle(stage.id)}
              />
              <span className="role-check" aria-hidden="true">
                {selected ? "✓" : ""}
              </span>
              <span>
                <strong>{stage.name}</strong>
                <small>{stage.description}</small>
              </span>
            </label>
          );
        })}
      </div>
      <div className="onboarding-actions">
        <p>
          {careerLevels.length
            ? `${careerLevels.length} career ${careerLevels.length === 1 ? "stage" : "stages"} selected`
            : "Select at least one career stage"}
        </p>
        <button
          className="primary large"
          disabled={!careerLevels.length}
          onClick={onNext}
        >
          Continue to roles <span aria-hidden="true">→</span>
        </button>
      </div>
    </section>
  );
}

function RolesStep({ taxonomy, roles, setRoles, onBack, onNext }) {
  const roleIds = roles.role_ids;
  const toggle = (id) =>
    setRoles({ ...roles, role_ids: toggleSelection(roleIds, id) });
  const count = selectedTrackIds(roles).length;
  const noun = taxonomy.expanded ? "role" : "role category";
  const plural = taxonomy.expanded ? "roles" : "role categories";
  return (
    <section className="onboarding-card" aria-labelledby="onboarding-title">
      <div className="onboarding-heading">
        <p className="eyebrow">Step 2 · Role preferences</p>
        <h1 id="onboarding-title">
          {taxonomy.expanded
            ? "Which kinds of work should we match?"
            : "Which role categories should we match?"}
        </h1>
        <p>
          {taxonomy.expanded
            ? "Pick the work you want to do, whatever you study. A role can be in any industry, so you choose employers separately in the next step."
            : "Select every category you want us to match. You can change these later."}
        </p>
      </div>
      {taxonomy.expanded ? (
        <RolePicker taxonomy={taxonomy} value={roles} onChange={setRoles} />
      ) : (
        <div className="role-grid">
          {ROLE_OPTIONS.map((role) => {
            const selected = roleIds.includes(role.id);
            return (
              <label
                className={`role-option ${selected ? "selected" : ""}`}
                key={role.id}
              >
                <input
                  type="checkbox"
                  checked={selected}
                  onChange={() => toggle(role.id)}
                />
                <span className="role-check" aria-hidden="true">
                  {selected ? "✓" : ""}
                </span>
                <span>
                  <strong>{role.name}</strong>
                  <small>{role.description}</small>
                </span>
              </label>
            );
          })}
        </div>
      )}
      <div className="onboarding-actions">
        <button className="ghost-back" onClick={onBack}>
          ← Back
        </button>
        <p>
          {count
            ? `${count} ${count === 1 ? noun : plural} selected`
            : `Select at least one ${noun}`}
        </p>
        <button
          className="primary large"
          disabled={!count}
          onClick={onNext}
        >
          Continue to companies <span aria-hidden="true">→</span>
        </button>
      </div>
    </section>
  );
}

function CompaniesStep({
  companies,
  companyIds,
  setCompanyIds,
  taxonomy,
  suggest,
  suggestKey,
  onBack,
  onNext,
}) {
  const toggle = (id) => setCompanyIds(toggleSelection(companyIds, id));
  const selectMany = (ids) =>
    setCompanyIds([...new Set([...companyIds, ...ids])]);
  return (
    <section
      className="onboarding-card wide"
      aria-labelledby="onboarding-title"
    >
      <div className="onboarding-heading">
        <p className="eyebrow">Step 3 · Your company watchlist</p>
        <h1 id="onboarding-title">Which companies should we watch for you?</h1>
        <p>
          Choose from the companies currently supported. This is your personal
          watchlist—add only the employers you care about.
        </p>
      </div>
      {suggest && (
        <CompanyRecommendations
          load={suggest}
          requestKey={suggestKey}
          selectedIds={companyIds}
          onToggle={toggle}
          onSelectMany={selectMany}
        />
      )}
      <CompanyCatalog
        companies={companies}
        selectedIds={companyIds}
        onToggle={toggle}
        onSelectMany={selectMany}
        taxonomy={taxonomy}
      />
      <div className="onboarding-actions">
        <button className="ghost-back" onClick={onBack}>
          ← Back
        </button>
        <button
          className="primary large"
          disabled={!companyIds.length}
          onClick={onNext}
        >
          Continue to alerts <span aria-hidden="true">→</span>
        </button>
      </div>
    </section>
  );
}

function AlertsStep({
  listedWindowDays,
  preferences,
  setPreferences,
  onBack,
  onFinish,
  saving,
  error,
}) {
  const toggleLocation = (location) =>
    setPreferences({
      ...preferences,
      preferred_locations: toggleSelection(
        preferences.preferred_locations,
        location,
      ),
    });
  // The season is kept (not cleared) while internships are deselected so it
  // returns intact if they are selected again.
  const internshipsSelected = preferences.career_levels.includes("internship");
  return (
    <section className="onboarding-card" aria-labelledby="onboarding-title">
      <div className="onboarding-heading">
        <p className="eyebrow">Step 4 · Alert preferences</p>
        <h1 id="onboarding-title">When and where should we look?</h1>
        <p>Fine-tune the openings that reach your inbox.</p>
      </div>
      {error && (
        <div className="error-banner" role="alert">
          {error}
        </div>
      )}
      <fieldset className="preference-section">
        <legend>Preferred locations</legend>
        <p>
          Select all that apply. City selections narrow matching without
          removing broader U.S. options.
        </p>
        <div className="choice-chips">
          {LOCATION_OPTIONS.map((location) => (
            <label
              key={location}
              className={
                preferences.preferred_locations.includes(location)
                  ? "selected"
                  : ""
              }
            >
              <input
                type="checkbox"
                checked={preferences.preferred_locations.includes(location)}
                onChange={() => toggleLocation(location)}
              />
              {location}
            </label>
          ))}
        </div>
      </fieldset>
      <div className="preference-section">
        <Toggle
          label="Include remote roles"
          description="Include postings explicitly listed as remote in the United States."
          checked={preferences.include_remote}
          onChange={(checked) =>
            setPreferences({ ...preferences, include_remote: checked })
          }
        />
      </div>
      <label className="field preference-section">
        <span className="field-legend">Internship season</span>
        <select
          disabled={!internshipsSelected}
          value={preferences.internship_season}
          onChange={(event) =>
            setPreferences({
              ...preferences,
              internship_season: event.target.value,
            })
          }
        >
          {SEASON_OPTIONS.map((season) => (
            <option key={season}>{season}</option>
          ))}
        </select>
        {!internshipsSelected && (
          <small>
            Applies only to internship matches. Select Internships in step 1
            to change it.
          </small>
        )}
      </label>
      <fieldset className="preference-section">
        <legend>Education</legend>
        <p>Skip internships that clearly require a different degree.</p>
        <EducationFields value={preferences} onChange={setPreferences} />
      </fieldset>
      <div className="preference-section">
        <Toggle
          label="Include recent openings"
          description={recentOpeningsDescription(listedWindowDays)}
          checked={preferences.include_recent_openings}
          onChange={(checked) =>
            setPreferences({
              ...preferences,
              include_recent_openings: checked,
            })
          }
        />
      </div>
      <fieldset className="preference-section">
        <legend>Alert frequency</legend>
        <p>
          “As soon as detected” sends after scheduled scans. FindSooner does
          not monitor career pages continuously in real time.
        </p>
        <div className="radio-stack">
          {ALERT_FREQUENCIES.map((frequency) => (
            <label
              key={frequency.id}
              className={
                preferences.alert_frequency === frequency.id ? "selected" : ""
              }
            >
              <input
                type="radio"
                name="alert-frequency"
                value={frequency.id}
                checked={preferences.alert_frequency === frequency.id}
                onChange={() =>
                  setPreferences({
                    ...preferences,
                    alert_frequency: frequency.id,
                  })
                }
              />
              <span>
                <strong>{frequency.label}</strong>
                <small>{frequency.description}</small>
              </span>
            </label>
          ))}
        </div>
      </fieldset>
      <div className="onboarding-actions">
        <button className="ghost-back" onClick={onBack}>
          ← Back
        </button>
        <button
          className="primary large"
          disabled={
            saving ||
            (!preferences.preferred_locations.length &&
              !preferences.include_remote)
          }
          onClick={onFinish}
        >
          {saving ? "Activating watchlist…" : "Activate my watchlist"}
        </button>
      </div>
    </section>
  );
}

const CATCH_UP_TIMING = {
  as_detected: "shortly",
  three_hour: "within about three hours",
  daily: "within about a day",
};

// Nothing has been emailed yet when setup finishes: the catch-up is queued
// only for a verified address and only when matching openings exist.
function catchUpEmailNotice(alertFrequency, listedWindowDays) {
  const timing = CATCH_UP_TIMING[alertFrequency];
  if (!timing)
    return "Email alerts are paused, so no catch-up email will be sent.";
  const which = listedWindowDays ? "any from the last 90 days match" : "any match";
  return `If ${which}, we’ll email you one catch-up summary ${timing} once your email address is verified. After that, alerts cover only newly detected openings.`;
}

function CompleteStep({
  navigate,
  companyCount,
  roleCount,
  alertFrequency,
  includeRecentOpenings,
  listedWindowDays,
  // Roles that send no email: "all" of the choice, "some" of it, or "".
  silentRoles,
}) {
  return (
    <section
      className="onboarding-card confirmation-card"
      aria-labelledby="onboarding-title"
    >
      <span className="confirmation-mark" aria-hidden="true">
        ✓
      </span>
      <p className="eyebrow">Your signal is live</p>
      <h1 id="onboarding-title">Your watchlist is active.</h1>
      <p>
        We’ll monitor your {companyCount} selected{" "}
        {companyCount === 1 ? "company" : "companies"} for {roleCount} role{" "}
        {roleCount === 1 ? "category" : "categories"}.{" "}
        {silentRoles === "all"
          ? "New matches appear in your dashboard. Beta roles do not send email alerts yet."
          : "You’ll get notified shortly after a scheduled scan detects a new opening that matches."}
        {silentRoles === "some" &&
          " Matches that only a Beta role finds appear in the app, without email alerts."}
      </p>
      {includeRecentOpenings && (
        <p>
          Your dashboard may also include matching openings from the last 90
          days
          {listedWindowDays
            ? `, and older ones (up to ${listedWindowDays} days) that the employer’s own site still lists`
            : ""}
          .{" "}
          {silentRoles !== "all" &&
            catchUpEmailNotice(alertFrequency, listedWindowDays)}
        </p>
      )}
      <div className="confirmation-summary">
        <span>
          <strong>{companyCount}</strong>{" "}
          {companyCount === 1 ? "company" : "companies"} watched
        </span>
        <span>
          <strong>{alertFrequencyLabel(alertFrequency)}</strong> alert frequency
        </span>
      </div>
      <button
        className="primary large"
        onClick={() => navigate("/app/dashboard")}
      >
        Go to my dashboard <span aria-hidden="true">→</span>
      </button>
      <small>
        Coverage is limited to supported companies and may vary by source.
      </small>
    </section>
  );
}

// Matches that only a new track makes are not emailed until the server says so.
function silentRoles(taxonomy, roles) {
  if (!taxonomy.expanded || taxonomy.track_emails || !roles.role_tracks.length)
    return "";
  return roles.role_ids.length ? "some" : "all";
}

export default function Onboarding({
  navigate,
  companies,
  taxonomy = NO_TAXONOMY,
  savePreferences,
  saveWatchlist,
  suggestCompanies,
  userId,
}) {
  const [draft] = useState(() => storedDraft(userId));
  const [step, setStep] = useState(draft?.step || 1);
  const [roles, setRoles] = useState(draft?.roles || { role_ids: [], role_tracks: [] });
  // Only what is still offered: an employer can be withdrawn between visits.
  const [companyIds, setCompanyIds] = useState(() =>
    (draft?.companyIds || []).filter((id) => companies.some((item) => item.id === id)),
  );
  const [preferences, setPreferences] = useState({
    career_levels: [...DEFAULT_CAREER_LEVELS],
    preferred_locations: ["United States"],
    include_remote: true,
    internship_season: "Summer 2027",
    education_level: EDUCATION_NOT_SPECIFIED,
    class_standing: EDUCATION_NOT_SPECIFIED,
    alert_frequency: "as_detected",
    globally_paused: false,
    include_recent_openings: true,
    ...draft?.preferences,
  });
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  useEffect(() => {
    if (step > 4) clearDraft(userId);
    else storeDraft(userId, { step, roles, companyIds, preferences });
  }, [userId, step, roles, companyIds, preferences]);
  // The choices so far; locations and season can still change on step 4.
  const choices = {
    roles: [
      ...roles.role_ids,
      ...(taxonomy.expanded ? roles.role_tracks : []),
    ],
    career_levels: preferences.career_levels,
    preferred_locations: preferences.preferred_locations,
    include_remote: preferences.include_remote,
    internship_season: preferences.internship_season,
  };

  const finish = async () => {
    setSaving(true);
    setError("");
    try {
      // Ordered, not concurrent: watchlist reconciliation reads the stored
      // matching preferences, so they have to be committed first.
      await savePreferences({
        ...preferences,
        role_ids: roles.role_ids,
        // Sent only when offered, so the request is otherwise unchanged.
        ...(taxonomy.expanded ? { role_tracks: roles.role_tracks } : {}),
      });
      await saveWatchlist(
        companyIds.map((companyId) => ({
          company_id: companyId,
          paused: false,
        })),
      );
      setStep(5);
    } catch (saveError) {
      setError(saveError.message || "We couldn’t activate your watchlist.");
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="onboarding-page">
      <header className="onboarding-header">
        <Brand navigate={navigate} />
        <button className="text-button" onClick={() => navigate("/signin")}>
          Exit setup
        </button>
      </header>
      <main className="onboarding-main">
        {step <= 4 && <Progress step={step} />}
        {step === 1 && (
          <CareerStagesStep
            careerLevels={preferences.career_levels}
            setCareerLevels={(careerLevels) =>
              setPreferences({ ...preferences, career_levels: careerLevels })
            }
            onNext={() => setStep(2)}
          />
        )}
        {step === 2 && (
          <RolesStep
            taxonomy={taxonomy}
            roles={roles}
            setRoles={setRoles}
            onBack={() => setStep(1)}
            onNext={() => setStep(3)}
          />
        )}
        {step === 3 && (
          <CompaniesStep
            companies={companies}
            taxonomy={taxonomy}
            companyIds={companyIds}
            setCompanyIds={setCompanyIds}
            suggest={suggestCompanies && (() => suggestCompanies(choices))}
            suggestKey={JSON.stringify(choices)}
            onBack={() => setStep(2)}
            onNext={() => setStep(4)}
          />
        )}
        {step === 4 && (
          <AlertsStep
            preferences={preferences}
            setPreferences={setPreferences}
            onBack={() => setStep(3)}
            onFinish={finish}
            saving={saving}
            error={error}
            listedWindowDays={taxonomy.listed_window_days}
          />
        )}
        {step === 5 && (
          <CompleteStep
            navigate={navigate}
            companyCount={companyIds.length}
            roleCount={selectedTrackIds(roles).length}
            alertFrequency={preferences.alert_frequency}
            includeRecentOpenings={preferences.include_recent_openings}
            listedWindowDays={taxonomy.listed_window_days}
            silentRoles={silentRoles(taxonomy, roles)}
          />
        )}
      </main>
    </div>
  );
}
