import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import RolePicker from "../hosted/RolePicker.jsx";

const track = (id, label, legacy) => ({ id, label, legacy, description: "d" });
const taxonomy = (trackEmails) => ({
  expanded: true,
  track_emails: trackEmails,
  families: [
    {
      id: "technology",
      label: "Technology",
      tracks: [
        track("software_engineering", "Software engineering", true),
        track("product_marketing", "Product marketing", false),
      ],
    },
  ],
});
const picker = (value) =>
  render(<RolePicker taxonomy={value} value={{}} onChange={() => {}} />);

describe("new role tracks", () => {
  it("are labelled Beta, and today's categories are not", () => {
    picker(taxonomy(false));

    expect(screen.getByRole("checkbox", { name: /Product marketing.*Beta/ })).toBeTruthy();
    expect(screen.queryByRole("checkbox", { name: /Software engineering.*Beta/ })).toBeNull();
    expect(screen.getByText(/without email alerts/)).toBeTruthy();
  });

  it("do not claim to be silent once their emails are on", () => {
    picker(taxonomy(true));

    expect(screen.getByText(/marked Beta/)).toBeTruthy();
    expect(screen.queryByText(/without email alerts/)).toBeNull();
  });
});
