import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import AppShell from "../hosted/AppShell.jsx";
import {
  FeedbackButton,
  FeedbackDialog,
  feedbackDraft,
  mailtoHref,
} from "../hosted/Feedback.jsx";
import MatchDrawer from "../hosted/MatchDrawer.jsx";

const CONTACT = "help@example.com";
const match = {
  id: "m1",
  company: "Acme",
  title: "Data Intern",
  location: "Austin, TX",
  source_url: "https://jobs.example.com/1?a=b&c=d",
  detected_at: new Date().toISOString(),
  why: ["Acme is on your watchlist"],
};

afterEach(() => {
  cleanup();
  vi.unstubAllEnvs();
});

const choose = (value) =>
  fireEvent.change(screen.getByLabelText("What is it about?"), { target: { value } });
const type = (value) =>
  fireEvent.change(screen.getByPlaceholderText(/What did you expect/), { target: { value } });
const openDraft = () => fireEvent.click(screen.getByRole("button", { name: "Open email draft" }));

describe("feedback", () => {
  it("is not offered without a contact address", () => {
    vi.stubEnv("VITE_CONTACT_EMAIL", "");
    render(<FeedbackButton>Send feedback</FeedbackButton>);
    expect(screen.queryByRole("button", { name: "Send feedback" })).toBeNull();
  });

  it("is offered on every signed-in page", () => {
    vi.stubEnv("VITE_CONTACT_EMAIL", CONTACT);
    render(
      <AppShell path="/app/dashboard" navigate={() => {}} email="a@example.com" onLogout={() => {}}>
        <p>page</p>
      </AppShell>,
    );
    fireEvent.click(screen.getByRole("button", { name: "Send feedback" }));
    expect(screen.getByRole("dialog").textContent).toMatch(/does not send or store this/);
  });

  it("asks for a category and some words before preparing anything", () => {
    const openMail = vi.fn();
    render(<FeedbackDialog contact={CONTACT} onClose={() => {}} openMail={openMail} />);
    openDraft();
    expect(screen.getByRole("alert").textContent).toBe("Choose what this is about.");
    choose("missing_employer");
    openDraft();
    expect(screen.getByRole("alert").textContent).toBe("Tell us what happened.");
    expect(openMail).not.toHaveBeenCalled();
  });

  it("prepares a draft for the student's own mail program and sends nothing", () => {
    const fetchSpy = vi.spyOn(globalThis, "fetch");
    const openMail = vi.fn();
    render(<FeedbackDialog contact={CONTACT} onClose={() => {}} openMail={openMail} />);
    choose("feature_suggestion");
    type("  Sort by deadline  ");
    openDraft();
    expect(openMail).toHaveBeenCalledWith(
      mailtoHref(CONTACT, {
        subject: "[FindSooner feedback] Feature suggestion",
        body: "Sort by deadline",
      }),
    );
    expect(fetchSpy).not.toHaveBeenCalled();
    fetchSpy.mockRestore();
  });

  it("includes an opening only while the student leaves it ticked", () => {
    const openMail = vi.fn();
    render(<FeedbackDialog contact={CONTACT} opening={match} onClose={() => {}} openMail={openMail} />);
    choose("broken_link");
    openDraft();
    expect(decodeURIComponent(openMail.mock.calls[0][0])).toContain(match.source_url);
    fireEvent.click(screen.getByRole("checkbox"));
    type("The page is gone");
    openDraft();
    expect(decodeURIComponent(openMail.mock.calls[1][0])).not.toContain("Acme");
  });

  it("keeps the whole link inside the message", () => {
    const href = mailtoHref(CONTACT, feedbackDraft("broken_link", "", match));
    expect(href.split("&")).toHaveLength(2);
    expect(decodeURIComponent(href)).toContain("?a=b&c=d");
  });

  it("closes on Escape without closing the opening behind it", () => {
    vi.stubEnv("VITE_CONTACT_EMAIL", CONTACT);
    const closeDrawer = vi.fn();
    render(<MatchDrawer match={match} onClose={closeDrawer} />);
    fireEvent.click(screen.getByRole("button", { name: "Report a problem with this opening" }));
    fireEvent.keyDown(screen.getByLabelText("What is it about?"), { key: "Escape" });
    expect(screen.queryByLabelText("What is it about?")).toBeNull();
    expect(closeDrawer).not.toHaveBeenCalled();
  });
});
