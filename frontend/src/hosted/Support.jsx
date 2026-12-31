import { useState } from "react";

// The support address in plain sight, for a student whose device has no email
// program set up. Without a configured address nothing is shown.

export function SupportAddress({ address }) {
  const [result, setResult] = useState("");
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(address);
      setResult("Email address copied.");
    } catch {
      setResult("Couldn’t copy. Select the address and copy it.");
    }
  };
  return (
    <p className="support-address">
      <a href={`mailto:${address}`}>{address}</a>
      <button type="button" className="text-button" onClick={copy}>
        Copy email address
      </button>
      <span className="support-result" aria-live="polite">
        {result}
      </span>
    </p>
  );
}

export function SupportFooter() {
  const contact = import.meta.env.VITE_CONTACT_EMAIL;
  if (!contact) return null;
  return (
    <div className="support-footer">
      <p>Need help or have feedback?</p>
      <SupportAddress address={contact} />
    </div>
  );
}
