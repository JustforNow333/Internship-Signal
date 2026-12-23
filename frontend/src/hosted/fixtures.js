const minutesAgo = (minutes) =>
  new Date(Date.now() - minutes * 60_000).toISOString();

// Mirrors the API's `listing_freshness` for an open listing.
function listingSeen(state, seenVia, minutes, degraded = false) {
  const seenAt = new Date(Date.now() - minutes * 60_000).toISOString();
  return {
    state,
    seen_at: seenAt,
    seen_via: seenVia,
    employer_check_degraded: degraded,
  };
}

export function makeHostedFixtures() {
  const companies = [
    {
      id: "stripe",
      name: "Stripe",
      coverage: "direct",
    },
    {
      id: "figma",
      name: "Figma",
      coverage: "direct",
    },
    {
      id: "nvidia",
      name: "NVIDIA",
      coverage: "direct",
    },
    {
      id: "datadog",
      name: "Datadog",
      coverage: "direct",
    },
    {
      id: "capital-one",
      name: "Capital One",
      coverage: "direct",
    },
    {
      id: "notion",
      name: "Notion",
      coverage: "backstop",
    },
    {
      id: "cloudflare",
      name: "Cloudflare",
      coverage: "backstop",
    },
    {
      id: "spacex",
      name: "SpaceX",
      coverage: "backstop",
    },
    {
      id: "duolingo",
      name: "Duolingo",
      coverage: "direct",
    },
    {
      id: "disney",
      name: "Disney",
      coverage: "backstop",
    },
    {
      id: "roblox",
      name: "Roblox",
      coverage: "direct",
    },
    {
      id: "snowflake",
      name: "Snowflake",
      coverage: "backstop",
    },
  ].map((company) => ({ aliases: [], selectable: true, ...company }));

  const matches = [
    {
      id: "match-stripe-001",
      company_id: "stripe",
      company: "Stripe",
      title: "Software Engineering Intern, Payments",
      role_id: "software_engineering",
      role: "Software Engineering",
      career_level: "internship",
      location: "San Francisco, CA",
      remote: false,
      detected_at: minutesAgo(18),
      listing_freshness: listingSeen("recent", "employer", 18),
      why: [
        "Software Engineering is in your role preferences",
        "Stripe is on your watchlist",
      ],
      summary:
        "Build reliable payment infrastructure with product and platform engineering teams.",
      responsibilities: [
        "Ship production features with an engineering mentor",
        "Improve the reliability of payment services",
      ],
      qualifications: [
        "Currently pursuing a technical degree",
        "Experience programming in Java, Go, Ruby, or a similar language",
      ],
      source_url: "https://stripe.com/jobs/search",
    },
    {
      id: "match-nvidia-002",
      company_id: "nvidia",
      company: "NVIDIA",
      title: "Machine Learning Systems Intern",
      role_id: "machine_learning_ai",
      role: "Machine Learning / AI",
      career_level: "internship",
      location: "Santa Clara, CA",
      remote: false,
      detected_at: minutesAgo(52),
      listing_freshness: listingSeen("recent", "job_list", 52),
      why: [
        "Machine Learning / AI is in your role preferences",
        "NVIDIA is on your watchlist",
      ],
      summary:
        "Prototype and evaluate systems that make large-scale ML training more efficient.",
      responsibilities: [
        "Build performance experiments",
        "Collaborate with ML systems engineers",
      ],
      qualifications: [
        "Python and C++ experience",
        "Coursework in machine learning or distributed systems",
      ],
      source_url: "https://www.nvidia.com/en-us/about-nvidia/careers/",
    },
    {
      id: "match-figma-003",
      company_id: "figma",
      company: "Figma",
      title: "Data Science Intern, Product Analytics",
      role_id: "data_science",
      role: "Data Science",
      career_level: "internship",
      location: "New York, NY",
      remote: true,
      detected_at: minutesAgo(210),
      listing_freshness: listingSeen("stale", "employer", 7_300, true),
      why: [
        "Data Science is in your role preferences",
        "New York matches a preferred location",
      ],
      summary:
        "Use product data and experimentation to help teams understand collaborative design workflows.",
      responsibilities: [
        "Design product analyses",
        "Present findings to cross-functional partners",
      ],
      qualifications: [
        "SQL proficiency",
        "Statistics or experimentation experience",
      ],
      source_url: "https://www.figma.com/careers/",
    },
    {
      id: "match-datadog-004",
      company_id: "datadog",
      company: "Datadog",
      title: "Product Management Intern, Observability",
      role_id: "product_management",
      role: "Product Management",
      career_level: "internship",
      location: "Boston, MA",
      remote: false,
      detected_at: minutesAgo(470),
      why: [
        "Product Management is in your role preferences",
        "Datadog is on your watchlist",
      ],
      summary:
        "Partner with design and engineering to shape observability workflows for developers.",
      responsibilities: [
        "Research developer needs",
        "Define and evaluate a product improvement",
      ],
      qualifications: [
        "Strong written communication",
        "Interest in technical products",
      ],
      source_url: "https://careers.datadoghq.com/",
    },
    {
      id: "match-capital-one-005",
      company_id: "capital-one",
      company: "Capital One",
      title: "Data Engineering Intern",
      role_id: "data_engineering",
      role: "Data Engineering",
      career_level: "internship",
      location: "McLean, VA",
      remote: false,
      detected_at: minutesAgo(1_560),
      why: [
        "Data Engineering is in your role preferences",
        "Capital One is on your watchlist",
      ],
      summary:
        "Develop data pipelines that support analytics and customer-facing financial products.",
      responsibilities: [
        "Build tested data workflows",
        "Contribute to cloud data services",
      ],
      qualifications: [
        "Programming fundamentals",
        "Interest in distributed data systems",
      ],
      source_url: "https://www.capitalonecareers.com/",
    },
    {
      id: "match-notion-006",
      company_id: "notion",
      company: "Notion",
      title: "Software Engineer Intern, Core Product",
      role_id: "software_engineering",
      role: "Software Engineering",
      career_level: "internship",
      location: "New York, NY",
      remote: false,
      detected_at: minutesAgo(3_200),
      why: [
        "Software Engineering is in your role preferences",
        "Notion is on your watchlist",
      ],
      summary:
        "Work on collaborative product experiences used by teams around the world.",
      responsibilities: [
        "Implement full-stack product features",
        "Participate in design and code review",
      ],
      qualifications: [
        "Experience building software projects",
        "Product-minded problem solving",
      ],
      source_url: "https://www.notion.so/careers",
    },
    // Saved views keep closed and no-longer-matching saves; the active view
    // (and so the Dashboard) never shows this one.
    {
      id: "match-figma-007",
      company_id: "figma",
      company: "Figma",
      title: "Software Engineering Intern, Editor",
      role_id: "software_engineering",
      role: "Software Engineering",
      career_level: "internship",
      location: "San Francisco, CA",
      remote: false,
      detected_at: minutesAgo(8_600),
      no_longer_matches_at: minutesAgo(1_400),
      is_open: false,
      saved: true,
      saved_at: minutesAgo(7_000),
      why: [
        "Software Engineering is in your role preferences",
        "Figma is on your watchlist",
      ],
      summary:
        "Build collaborative editing features used by product teams every day.",
      responsibilities: ["Ship editor features with a mentor"],
      qualifications: ["Experience with TypeScript or C++"],
      source_url: "https://www.figma.com/careers/",
    },
    {
      id: "match-stripe-008",
      company_id: "stripe",
      company: "Stripe",
      title: "Data Science Intern, Risk",
      role_id: "data_science",
      role: "Data Science",
      career_level: "internship",
      location: "Seattle, WA",
      remote: false,
      detected_at: minutesAgo(5_100),
      dismissed: true,
      dismissed_at: minutesAgo(4_000),
      why: [
        "Data Science is in your role preferences",
        "Stripe is on your watchlist",
      ],
      summary: "Model and monitor payment risk with the risk science team.",
      responsibilities: ["Build and evaluate risk models"],
      qualifications: ["Statistics and SQL experience"],
      source_url: "https://stripe.com/jobs/search",
    },
  ].map((match) => ({
    saved: false,
    dismissed: false,
    applied: false,
    saved_at: null,
    dismissed_at: null,
    applied_at: null,
    no_longer_matches_at: null,
    is_open: true,
    ...match,
  }));

  return {
    companies,
    me: { id: "user-demo", email: "alex@example.com", email_verified: true },
    preferences: {
      role_ids: [
        "software_engineering",
        "machine_learning_ai",
        "data_science",
        "data_engineering",
        "product_management",
      ],
      career_levels: ["internship"],
      preferred_locations: ["United States", "New York, NY"],
      include_remote: true,
      internship_season: "Summer 2027",
      education_level: "not_specified",
      class_standing: "not_specified",
      alert_frequency: "as_detected",
      globally_paused: false,
      include_recent_openings: true,
    },
    watchlist: [
      { company_id: "stripe", paused: false },
      { company_id: "figma", paused: false },
      { company_id: "nvidia", paused: false },
      { company_id: "datadog", paused: false },
      { company_id: "capital-one", paused: false },
    ],
    matches,
    last_successful_scan_at: minutesAgo(12),
  };
}
