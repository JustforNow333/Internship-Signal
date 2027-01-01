import { Brand, RouteLink } from "./ui.jsx";

// Keep this page true: change it in the same release that changes what is
// stored, who processes it or how long it is kept, and move LAST_UPDATED.
const LAST_UPDATED = { iso: "2026-12-31", text: "December 31, 2026" };

export default function PrivacyPage({ navigate }) {
  const contact = import.meta.env.VITE_CONTACT_EMAIL;
  return (
    <div className="auth-page">
      <header className="auth-header">
        <Brand navigate={navigate} />
      </header>
      <main className="auth-main">
        <article className="auth-card privacy-card">
          <p className="eyebrow">Privacy</p>
          <h1>How FindSooner handles your data</h1>
          <p>
            Last updated{" "}
            <time dateTime={LAST_UPDATED.iso}>{LAST_UPDATED.text}</time>
          </p>

          <h2>What we store</h2>
          <ul>
            <li>
              Your email address, and a one-way hash of your password. We never
              store the password itself.
            </li>
            <li>
              Your choices: roles, career stages, locations, season, alert
              frequency and, if you give them, your education level and class
              standing.
            </li>
            <li>
              The companies you follow and any company you ask us to add.
            </li>
            <li>
              Your matches and what you do with them: saved, applied (with the
              date) and dismissed.
            </li>
            <li>A record of the alert emails sent to you.</li>
            <li>A limited record of how you use FindSooner, described below.</li>
            <li>
              Sign-in records, and short-lived counters that limit repeated
              sign-in and email attempts.
            </li>
          </ul>

          <h2>Cookies and tracking</h2>
          <p>
            We set a sign-in cookie and a cookie that remembers this browser, so
            that someone else’s failed attempts do not lock you out. Your
            browser also remembers your filters. We use no advertising or
            third-party analytics cookies.
          </p>

          <h2>How we measure use</h2>
          <p>
            To see whether FindSooner is useful and where it falls short, it
            can record when you open the app, start and finish setup, follow,
            unfollow or pause companies, ask for an employer, change settings,
            open a job, click an employer’s application link, and save, dismiss
            or mark a job applied. This is our own record, on our own database.
            No outside analytics or advertising service receives it.
          </p>
          <p>
            We review it under a random code for each account, not your name or
            email address. It is not anonymous: someone with access to the
            database could connect a code to an account. This record does not
            include what you type or search, your location, your device, what
            you do on other sites, or whether you open our emails.
          </p>

          <h2>Who else handles it</h2>
          <p>
            Railway hosts the service and database, Cloudflare carries web
            traffic and Resend delivers email. They keep technical logs, such as
            IP addresses and request times, under their own retention rules. We
            do not sell your data or send it to employers. An application link
            takes you to the employer’s own site, where its policy applies.
          </p>
          <p>
            The person who runs FindSooner can access the database to operate
            and repair the service, and to measure its use as described above.
          </p>

          <h2>Keeping and deleting it</h2>
          <p>
            We keep your data while your account exists, except that usage
            records are deleted after 90 days. The random code and the dates you
            first did something, such as finishing setup, stay with the account.
            Delete account, in
            Settings, removes your account, choices, watchlist, matches and
            alert history and usage records from the live database at once.
            Backup copies made
            before something was deleted may still hold it until those backups
            are removed.
          </p>
          {contact && (
            <p>
              You can contact us to ask for access to your personal
              information, or to have it corrected or deleted, and with any
              other question: <a href={`mailto:${contact}`}>{contact}</a>
            </p>
          )}
          <p>
            <RouteLink navigate={navigate} to="/">
              Back to FindSooner
            </RouteLink>
          </p>
        </article>
      </main>
    </div>
  );
}
