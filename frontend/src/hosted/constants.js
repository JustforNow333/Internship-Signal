// IDs match the backend's selectable career levels exactly; mid_level and
// unknown are internal backend states and are never offered to users.
export const CAREER_LEVEL_OPTIONS = [
  {
    id: "internship",
    name: "Internships",
    // Singular label for one job's stage on match surfaces and in emails.
    label: "Internship",
    description: "Internship and co-op opportunities.",
  },
  {
    id: "new_grad_junior",
    name: "New grad / junior",
    label: "New grad / junior",
    description: "New graduate, entry-level, and junior roles.",
  },
  {
    id: "senior_plus",
    name: "Senior+",
    label: "Senior+",
    description:
      "Senior, staff, principal, lead, and other experienced individual-contributor roles.",
  },
];

export const DEFAULT_CAREER_LEVELS = ["internship"];

// IDs match the backend's hosted education preferences exactly. They are only
// ever chosen by the user; nothing is inferred from other profile data.
export const EDUCATION_LEVEL_OPTIONS = [
  { id: "not_specified", label: "Not specified" },
  { id: "undergraduate", label: "Undergraduate" },
  { id: "masters", label: "Master's" },
  { id: "doctoral", label: "Doctoral/PhD" },
];

// Class standing applies only to the undergraduate education level.
export const CLASS_STANDING_OPTIONS = [
  { id: "not_specified", label: "Not specified" },
  { id: "first_year", label: "First-year" },
  { id: "sophomore", label: "Sophomore" },
  { id: "junior", label: "Junior" },
  { id: "senior", label: "Senior" },
];

export const EDUCATION_NOT_SPECIFIED = "not_specified";

export const ROLE_OPTIONS = [
  {
    id: "software_engineering",
    name: "Software Engineering",
    description:
      "Backend, frontend, mobile, platform, and full-stack roles.",
  },
  {
    id: "machine_learning_ai",
    name: "Machine Learning / AI",
    description:
      "Applied AI, ML engineering, research engineering, and model infrastructure.",
  },
  {
    id: "data_science",
    name: "Data Science",
    description:
      "Analytics, experimentation, modeling, and decision science roles.",
  },
  {
    id: "data_engineering",
    name: "Data Engineering",
    description:
      "Data platforms, pipelines, infrastructure, and analytics engineering.",
  },
  {
    id: "quantitative_development",
    name: "Quantitative Development",
    description:
      "Quant software engineering, trading infrastructure, and developer roles.",
  },
  {
    id: "quantitative_trading_research",
    name: "Quantitative Trading & Research",
    description:
      "Quant trading, quant research, strategist, and systematic trading roles.",
  },
  {
    id: "product_management",
    name: "Product Management",
    description:
      "Technical product, product strategy, and program roles.",
  },
  {
    id: "hardware_embedded",
    name: "Hardware / Embedded",
    description:
      "Firmware, embedded systems, silicon, robotics, and computer hardware.",
  },
  {
    id: "other_engineering",
    name: "Other Engineering",
    description:
      "Security, cloud, developer tools, and other technical engineering roles.",
  },
];

export const ALERT_FREQUENCIES = [
  {
    id: "as_detected",
    label: "As soon as detected",
    description: "Send an alert after the scheduled scan that finds a match.",
  },
  {
    id: "three_hour",
    label: "Every 3 hours",
    description: "Bundle recent matches into a short update every three hours.",
  },
  {
    id: "daily",
    label: "Daily summary",
    description: "Receive one daily roundup of new matches.",
  },
  {
    id: "paused",
    label: "Paused",
    description: "Keep your watchlist but stop alert emails.",
  },
];

export const COVERAGE_LABELS = {
  direct: "Directly monitored",
  direct_practical_partial: "Practical direct coverage",
  backstop: "Backstop coverage",
  delayed: "Temporarily delayed",
};

// Said only where an employer's own board cannot be fully checked right now.
export const COVERAGE_NOTES = {
  delayed: "We can’t fully check this employer right now.",
  partial: "We may be missing some openings or details here. Check the employer’s site too.",
};

export const LOCATION_OPTIONS = [
  "United States",
  "New York, NY",
  "San Francisco Bay Area",
  "Seattle, WA",
  "Boston, MA",
];

export const SEASON_OPTIONS = [
  "Summer 2027",
  "Fall 2026",
  "Spring 2027",
  "Any season",
];
