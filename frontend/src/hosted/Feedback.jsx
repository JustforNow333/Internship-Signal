import { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { SupportAddress } from "./Support.jsx";

// Feedback is an email the student sends from their own mail program.
// FindSooner stores nothing and sends nothing. Without a contact address the
// controls are not shown.

export const FEEDBACK_CATEGORIES = [
  ["missing_employer", "Missing employer"],
  ["wrong_classification", "Incorrect job classification"],
  ["duplicate_posting", "Duplicate posting"],
  ["broken_link", "Broken application link"],
  ["missing_notification", "Missing notification"],
  ["feature_suggestion", "Feature suggestion"],
  ["general", "General feedback"],
];

export const MESSAGE_LIMIT = 1000;

export function feedbackDraft(category, message, opening) {
  const label = FEEDBACK_CATEGORIES.find(([id]) => id === category)?.[1];
  const lines = [message.trim()];
  if (opening)
    lines.push(
      "",
      "Opening:",
      `${opening.company} - ${opening.title}`,
      opening.location || "",
      opening.source_url || "",
    );
  return {
    subject: `[FindSooner feedback] ${label || "General feedback"}`,
    body: lines.join("\n").trim(),
  };
}

export function mailtoHref(to, { subject, body }) {
  const encoded = (text) => encodeURIComponent(text.replace(/\n/g, "\r\n"));
  return `mailto:${to}?subject=${encoded(subject)}&body=${encoded(body)}`;
}

const openInMailProgram = (href) => window.location.assign(href);

export function FeedbackDialog({
  contact,
  opening,
  onClose,
  openMail = openInMailProgram,
}) {
  const [category, setCategory] = useState("");
  const [message, setMessage] = useState("");
  const [include, setInclude] = useState(true);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const firstRef = useRef(null);
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;

  useEffect(() => {
    const opener = document.activeElement;
    firstRef.current?.focus();
    // Capture phase, so Escape closes this dialog and not the drawer under it.
    const onKeyDown = (event) => {
      if (event.key !== "Escape") return;
      event.stopPropagation();
      onCloseRef.current();
    };
    window.addEventListener("keydown", onKeyDown, true);
    return () => {
      window.removeEventListener("keydown", onKeyDown, true);
      if (opener?.isConnected && opener !== document.body) opener.focus();
    };
  }, []);

  const attached = opening && include ? opening : null;
  const draft = () => {
    let problem = "";
    if (!category) problem = "Choose what this is about.";
    else if (!message.trim() && !attached) problem = "Tell us what happened.";
    setError(problem);
    setNotice("");
    return problem ? null : feedbackDraft(category, message, attached);
  };
  const submit = (event) => {
    event.preventDefault();
    const ready = draft();
    if (!ready) return;
    openMail(mailtoHref(contact, ready));
    setNotice(
      `If no email window opened, copy the message and send it to ${contact}.`,
    );
  };
  const copy = async () => {
    const ready = draft();
    if (!ready) return;
    try {
      await navigator.clipboard.writeText(
        `To: ${contact}\nSubject: ${ready.subject}\n\n${ready.body}`,
      );
      setNotice(`Copied. Paste it into an email to ${contact}.`);
    } catch {
      setNotice(`Copying failed. Email ${contact} instead.`);
    }
  };

  return createPortal(
    <div
      className="modal-layer"
      role="presentation"
      onMouseDown={(event) => event.target === event.currentTarget && onClose()}
    >
      <section
        className="modal feedback-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="feedback-title"
      >
        <form onSubmit={submit} noValidate>
          <div className="modal-heading">
            <h2 id="feedback-title">Send feedback</h2>
            <button
              type="button"
              className="icon-button"
              aria-label="Close feedback"
              onClick={onClose}
            >
              ×
            </button>
          </div>
          <p>
            FindSooner does not send or store this. It opens a draft in your own
            email app, which you can read and edit before sending. We get your
            email address and whatever the message contains.
          </p>
          <div className="feedback-direct">
            <p>Or write to us yourself:</p>
            <SupportAddress address={contact} />
          </div>
          <label className="field">
            <span>What is it about?</span>
            <select
              ref={firstRef}
              value={category}
              onChange={(event) => setCategory(event.target.value)}
            >
              <option value="">Choose one</option>
              {FEEDBACK_CATEGORIES.map(([id, label]) => (
                <option key={id} value={id}>
                  {label}
                </option>
              ))}
            </select>
          </label>
          <label className="field">
            <span>{opening ? "Details (optional)" : "Details"}</span>
            <textarea
              rows={5}
              maxLength={MESSAGE_LIMIT}
              value={message}
              placeholder="What did you expect, and what happened?"
              onChange={(event) => setMessage(event.target.value)}
            />
            <small>Please leave out passwords and anything private.</small>
          </label>
          {opening && (
            <label className="feedback-attach">
              <input
                type="checkbox"
                checked={include}
                onChange={(event) => setInclude(event.target.checked)}
              />
              <span>
                Include this opening: {opening.company} - {opening.title}, its
                location and its link
              </span>
            </label>
          )}
          {error && (
            <p className="field-error" role="alert">
              {error}
            </p>
          )}
          {notice && (
            <p className="scan-note" role="status">
              {notice}
            </p>
          )}
          <div className="modal-actions">
            <button type="button" className="text-button" onClick={copy}>
              Copy message
            </button>
            <button type="submit" className="primary">
              Open email draft
            </button>
          </div>
        </form>
      </section>
    </div>,
    document.body,
  );
}

export function FeedbackButton({ opening, wrapperClassName, children }) {
  const contact = import.meta.env.VITE_CONTACT_EMAIL;
  const [open, setOpen] = useState(false);
  if (!contact) return null;
  return (
    <div className={wrapperClassName}>
      <button type="button" className="text-button" onClick={() => setOpen(true)}>
        {children}
      </button>
      {open && (
        <FeedbackDialog
          contact={contact}
          opening={opening}
          onClose={() => setOpen(false)}
        />
      )}
    </div>
  );
}
