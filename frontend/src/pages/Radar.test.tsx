import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import type { HiringPost, RadarItem, RadarState } from "@/api/hooks";
import { App } from "@/App";
import { SIGNED_IN } from "@/test/fixtures";
import { mockApi, renderApp } from "@/test/render";

const delta: RadarItem = {
  id: "li-1",
  company: "Delta Example",
  title: "GTM Engineer",
  url: "https://www.linkedin.com/jobs/view/1",
  posted: "2026-10-25",
  fit: 3,
  state: "new",
  company_id: null,
  location: "Remote",
  salary: "$150K",
  flags: ["remote", "us_only", "dm_only"],
  source: "LinkedIn",
  snippet: "Build our GTM systems",
  on_bench: false,
};

const pat: HiringPost = {
  id: "p1",
  url: "https://x.example/p1",
  posted: "",
  author: "Pat Example",
  author_url: "",
  headline: "VP Sales",
  recruiter: false,
  text: "We're hiring a GTM engineer",
};

const state: RadarState = {
  status: {
    last_run_at: "2026-10-26T11:05:00Z",
    summary: { tracked_new: 2, linkedin_tracked: 1, inbox_new: 1, boards_checked: 40 },
  },
  config: {
    keywords: ["GTM Engineer"],
    locations: ["United States", "Canada"],
    per_search: 25,
    daily_usd: 0.3,
    hour: 7,
    min_fit: 2,
    recent_days: 7,
    ttl_days: 15,
    ats_search: true,
    post_search: true,
    core_only: true,
    toronto_ok: true,
    us_onsite_dm: true,
    min_usd: 100000,
    min_cad: 137000,
    auto_add: true,
    auto_add_fit: 3,
    auto_add_max: 10,
    people_per_company: 4,
    people_usd: 0.3,
    posts_usd: 0.2,
  },
  items: [delta],
  posts: [pat],
  treg: false,
};

describe("Radar", () => {
  it("shows the last run, the inbox and hiring posts", async () => {
    mockApi({ ...SIGNED_IN, "GET /api/radar": { body: state } });
    renderApp(<App />, { path: "/radar" });
    expect(
      await screen.findByText(/3 new at your companies · 1 new in the inbox · 40 job boards checked/),
    ).toBeInTheDocument();
    expect(screen.getByText("US work authorization")).toBeInTheDocument();
    expect(screen.getByText("DM only: on-site")).toBeInTheDocument();
    expect(screen.getByText("Pat Example")).toBeInTheDocument();
    expect(screen.getByText(/need a treg token/)).toBeInTheDocument();
    expect(screen.getByText("Not checked yet")).toBeInTheDocument();
  });

  it("shows who posted a role and what became of each hiring post", async () => {
    const withPosts: RadarState = {
      ...state,
      status: {
        last_run_at: "2026-10-26T11:05:00Z",
        summary: { inbox_new: 1, boards_checked: 40, posts_checked: 4, posts_roles: 2, posts_unread: 3 },
      },
      items: [
        {
          ...delta,
          id: "post-1",
          flags: ["no_location"],
          source: "hiring post",
          contact: "Nia Example · Head of Growth",
          post_url: "https://www.linkedin.com/posts/nia_1",
        },
      ],
      posts: [
        { ...pat, id: "1", outcome: "added", company: "Kappa", company_id: "c1", title: "Founding GTM Engineer" },
        { ...pat, id: "2", outcome: "tracked", company: "Acme", company_id: "c2", title: "GTM Engineer" },
        { ...pat, id: "3", outcome: "skipped", why: "works at Eta, not Zeta" },
      ],
    };
    mockApi({ ...SIGNED_IN, "GET /api/radar": { body: withPosts } });
    renderApp(<App />, { path: "/radar" });
    expect(await screen.findByText(/2 of 4 hiring posts were roles/)).toBeInTheDocument();
    expect(screen.getByText(/3 hiring posts wait to be read/)).toBeInTheDocument();
    expect(screen.getByText("Location not stated")).toBeInTheDocument();
    expect(screen.getByText(/Posted by Nia Example · Head of Growth/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "the post" })).toHaveAttribute(
      "href",
      "https://www.linkedin.com/posts/nia_1",
    );
    expect(screen.getByRole("link", { name: "Kappa" })).toHaveAttribute("href", "/companies/c1");
    expect(screen.getByRole("link", { name: "Acme" })).toHaveAttribute("href", "/companies/c2");
    expect(screen.getByText("works at Eta, not Zeta")).toBeInTheDocument();
  });

  it("adds a role, dismisses one, runs now and saves settings", async () => {
    const calls = mockApi({
      ...SIGNED_IN,
      "GET /api/radar": { body: state },
      "POST /api/radar/items/li-1/add": { body: { company_id: "c9", move_id: "m9" } },
      "POST /api/radar/items/li-1/dismiss": { body: state.items[0] },
      "POST /api/radar/run": { status: 202, body: { status: "started" } },
      "PATCH /api/radar/config": { body: state.config },
      "GET /api/companies/c9": { status: 404, body: { detail: "x" } },
    });
    renderApp(<App />, { path: "/radar" });
    await userEvent.click(await screen.findByRole("button", { name: "Dismiss GTM Engineer at Delta Example" }));
    await waitFor(() => expect(calls.some((c) => c.path === "/api/radar/items/li-1/dismiss")).toBe(true));
    await userEvent.click(screen.getByRole("button", { name: "Check now" }));
    await waitFor(() => expect(calls.some((c) => c.path === "/api/radar/run")).toBe(true));
    await userEvent.click(screen.getByRole("button", { name: "Settings" }));
    const hour = screen.getByLabelText(/Morning run at/);
    await userEvent.clear(hour);
    await userEvent.type(hour, "8");
    await userEvent.click(screen.getByRole("button", { name: "Save settings" }));
    await waitFor(() =>
      expect(calls.find((c) => c.path === "/api/radar/config")?.body).toMatchObject({
        hour: 8,
        keywords: ["GTM Engineer"],
      }),
    );
    const usd = screen.getByLabelText(/Lowest pay, USD/);
    await userEvent.clear(usd);
    expect(usd).toHaveValue(null); // stays empty, so `required` blocks the save instead of sending 0
    expect(usd).toBeInvalid();
    await userEvent.click(screen.getByRole("button", { name: /Add/ }));
    await waitFor(() => expect(calls.some((c) => c.path === "/api/radar/items/li-1/add")).toBe(true));
  });
});
