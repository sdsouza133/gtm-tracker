"""The paid searches, with treg faked."""

from datetime import UTC, date, datetime, timedelta

import pytest

from app.radar.boards import SMARTRECRUITERS_PAGE
from app.radar.fit import RadarConfig
from app.radar.sources import (
    ATS_SITES,
    GOOGLE_SEARCH,
    JOB_DETAILS,
    LINKEDIN_JOBS,
    OTHER_SITES,
    POST_PAGES,
    POST_QUERIES,
    POST_SEARCH,
    POSTS_CAP_USD,
    POSTS_PAGE,
    parse_job,
    search_ats,
    search_linkedin,
    search_params,
    search_posts,
    window_seconds,
)
from app.treg import TregError
from tests.radar_fakes import FakeReader, FakeWeb, ashby, ashby_job, job_details, linkedin_item
from tests.treg_fakes import FakeTreg, pages

UUID_FIT = "dddddddd-dddd-dddd-dddd-dddddddddddd"
UUID_OLD = "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"


def test_job_boards_found_through_google_are_read_from_the_board() -> None:
    def google(_query: object, body: dict[str, str] | None) -> dict[str, object]:
        assert body is not None
        if body["q"] != 'site:jobs.ashbyhq.com "GTM Engineer"':
            return {"organic": []}
        assert body["tbs"] == "qdr:d2"  # the last two days
        return {
            "organic": [
                {"link": f"https://jobs.ashbyhq.com/acme/{UUID_FIT}"},
                {"link": "https://example.com/nothing"},
                {"link": f"https://jobs.ashbyhq.com/acme/{UUID_OLD}"},
            ]
        }

    web = FakeWeb(
        json_by_url=ashby(
            "acme",
            ashby_job(
                "GTM Engineer", UUID_FIT, posted="2026-10-24", compensation={"compensationTierSummary": "$150K – $170K"}
            ),
            ashby_job("GTM Engineer", UUID_OLD, posted="2026-09-01"),
            ashby_job("GTM Engineer", "not-in-the-search", posted="2026-10-24"),
        )
    )
    treg = FakeTreg({GOOGLE_SEARCH: google})
    found = search_ats(treg, web, RadarConfig(keywords=["GTM Engineer"]), days=2, today=date(2026, 10, 26))
    assert [j["job_id"] for j in found.jobs] == [UUID_FIT]  # only searched postings, only recent ones
    job = found.jobs[0]
    assert (job["company"], job["source"], job["board"], job["salary"]) == (
        "Acme",
        "ashby board",
        {"ats": "ashby", "slug": "acme"},
        "$150K – $170K",
    )
    assert (found.meta["boards"], found.meta["read"], found.meta["kept"]) == (1, 2, 1)
    assert len(treg.calls) == len(ATS_SITES)  # one Google search per board site; none for the sites Claude reads
    assert found.meta["charged_usd"] == pytest.approx(0.001 * len(ATS_SITES))


def test_a_failed_google_search_still_reads_the_boards_already_found() -> None:
    def google(_query: object, body: dict[str, str] | None) -> dict[str, object]:
        assert body is not None
        if "ashbyhq" not in body["q"]:
            raise TregError("serper is down")
        return {"organic": [{"link": f"https://jobs.ashbyhq.com/acme/{UUID_FIT}"}]}

    web = FakeWeb(json_by_url=ashby("acme", ashby_job("GTM Engineer", UUID_FIT, posted="2026-10-24")))
    found = search_ats(
        FakeTreg({GOOGLE_SEARCH: google}), web, RadarConfig(keywords=["GTM Engineer"]), 2, date(2026, 10, 26)
    )
    assert found.error == "serper is down"
    assert [j["job_id"] for j in found.jobs] == [UUID_FIT]
    assert found.meta["charged_usd"] == pytest.approx(0.001)


def test_linkedin_search_params() -> None:
    cfg = RadarConfig(keywords=["GTM Engineer"], locations=["United States", "Toronto"])
    us, toronto = search_params(cfg, 86400)
    assert us == {
        "search": '"GTM Engineer"',
        "location": "United States",
        "postedLimit": "24h",
        "sortBy": "date",
    }  # US: on-site roles too, kept to DM the hiring manager
    assert "workplaceType" not in toronto  # Canada: on-site is fine
    us, toronto = search_params(
        RadarConfig(keywords=["GTM Engineer"], locations=["US", "Toronto"], us_onsite_dm=False), 86400
    )
    assert us["workplaceType"] == "remote"  # without the DMs, US roles are remote only
    assert "workplaceType" not in toronto
    assert search_params(cfg, 3 * 86400)[0]["postedLimit"] == "week"  # longer than a day: a week, then trimmed


def test_linkedin_search_reads_only_likely_postings() -> None:
    cfg = RadarConfig(keywords=["GTM Engineer"], locations=["United States", "Toronto"])
    listed = [
        linkedin_item("7", "GTM Engineer", "Zeta"),
        linkedin_item("8", "Account Executive", "Eta"),  # not a GTM title: its posting isn't read
        linkedin_item("9", "GTM Engineer", "TalentCo Staffing"),  # an agency: not read either
    ]
    treg = FakeTreg(
        {
            LINKEDIN_JOBS: pages(listed, 25),
            JOB_DETAILS: job_details(
                **{"7": {"salary": {"text": "$140K/yr - $160K/yr"}, "experienceLevel": "Mid-Senior level"}}
            ),
        }
    )
    found = search_linkedin(treg, cfg, 86400)
    assert [j["id"] for j in found.jobs] == ["li-7"]  # the same job from both searches, once
    job = found.jobs[0]
    assert job["location"] == "United States (Remote)"
    assert (job["company"], job["salary"], job["seniority"], job["apply_url"], job["applicants"]) == (
        "Zeta",
        "$140K/yr - $160K/yr",
        "Mid-Senior level",
        "https://jobs.example/7",
        "12",
    )
    assert treg.tools().count(JOB_DETAILS) == 1
    assert found.meta == {"searches": 2, "scanned": 6, "kept": 1, "spent_usd": 0.003}
    assert all(cap == pytest.approx(0.001) for *_, cap in treg.calls)  # each call capped at its list price


def test_a_full_posting_fills_in_the_job() -> None:
    listed = linkedin_item("7", "GTM Engineer", "Zeta", location="Toronto, ON")
    details = {
        "industries": [{"id": None, "name": "Software Development"}, {"name": "IT Services"}],
        "workplaceType": "hybrid",
        "location": {"linkedinText": "Toronto"},
        "salary": {"text": None, "min": 150000, "max": 170000, "currency": "CAD"},
    }
    job = parse_job(listed, details)
    assert job["industry"] == "Software Development, IT Services"
    assert job["location"] == "Toronto, ON (Hybrid)"  # the search's wording, with how it's worked
    assert job["salary"] == "CAD 150,000–170,000"
    assert parse_job(linkedin_item("8", "GTM Engineer", "Eta", location="Canada (Remote)"))["location"] == (
        "Canada (Remote)"
    )


def test_linkedin_search_keeps_the_window_and_the_cap() -> None:
    now = datetime(2026, 10, 26, 16, 0, tzinfo=UTC)
    old = (now - timedelta(days=2)).isoformat()
    listed = [linkedin_item("1", "GTM Engineer", "Recent", postedDate=(now - timedelta(hours=3)).isoformat())]
    listed += [linkedin_item("2", "GTM Engineer", "Old", postedDate=old)]
    listed += [linkedin_item(str(n), "GTM Engineer", f"Co {n}", postedDate=now.isoformat()) for n in range(10, 15)]
    cfg = RadarConfig(keywords=["GTM Engineer"], locations=["United States"], daily_usd=0.004)
    treg = FakeTreg({LINKEDIN_JOBS: pages(listed, 25), JOB_DETAILS: job_details()})
    found = search_linkedin(treg, cfg, 86400, now)
    assert "li-2" not in {j["id"] for j in found.jobs}  # older than the window
    assert treg.tools() == [LINKEDIN_JOBS] + [JOB_DETAILS] * 3  # the cap covers the search and three postings
    assert found.meta["unread"] == 3  # the rest are judged on the search result alone
    assert len(found.jobs) == 6


@pytest.mark.parametrize(("retryable", "tries"), [(False, 1), (True, 2)])
def test_a_posting_that_cant_be_read_is_judged_on_the_search_result(retryable: bool, tries: int) -> None:
    cfg = RadarConfig(keywords=["GTM Engineer"], locations=["United States"])
    listed = pages([linkedin_item("7", "GTM Engineer", "Zeta")], 25)
    treg = FakeTreg({LINKEDIN_JOBS: listed}, fail={JOB_DETAILS}, retryable=retryable)
    found = search_linkedin(treg, cfg, 86400)
    assert [j["id"] for j in found.jobs] == ["li-7"]
    assert found.meta["unread"] == 1
    assert treg.tools().count(JOB_DETAILS) == tries  # a busy treg gets one more try; a refusal doesn't


def test_a_failed_linkedin_search_keeps_what_the_calls_before_it_found() -> None:
    def listed(query: dict[str, str], _body: object) -> dict[str, object]:
        if query["location"] == "Canada":
            raise TregError("treg is busy", retryable=True)
        return {"elements": [linkedin_item("7", "GTM Engineer", "Zeta")]}

    cfg = RadarConfig(keywords=["GTM Engineer"], locations=["United States", "Canada"])
    found = search_linkedin(FakeTreg({LINKEDIN_JOBS: listed, JOB_DETAILS: job_details()}), cfg, 86400)
    assert found.error == "treg is busy"
    assert [j["id"] for j in found.jobs] == ["li-7"]  # the first search's job, paid for and kept
    assert found.meta["spent_usd"] == pytest.approx(0.002)  # the first search and its posting

    found = search_linkedin(FakeTreg(fail={LINKEDIN_JOBS}), cfg, 86400)
    assert (found.jobs, found.error) == ([], f"{LINKEDIN_JOBS} is down")


@pytest.mark.parametrize(("per_search", "pages_read", "taken"), [(1, 1, 1), (26, 2, 26), (50, 2, 50)])
def test_each_linkedin_search_takes_at_most_per_search_jobs(per_search: int, pages_read: int, taken: int) -> None:
    listed = [linkedin_item(str(n), "Account Executive", f"Co {n}") for n in range(60)]
    cfg = RadarConfig(keywords=["GTM Engineer"], locations=["United States"], per_search=per_search)
    treg = FakeTreg({LINKEDIN_JOBS: pages(listed, 25)})
    found = search_linkedin(treg, cfg, 86400)
    assert treg.tools().count(LINKEDIN_JOBS) == pages_read
    assert found.meta["scanned"] == taken


def test_hiring_posts() -> None:
    posts = [
        {"id": "p1", "content": "We're hiring a GTM engineer! DM me.", "author": {"name": "Pat"}},
        {"id": "p2", "content": "Open to work as a GTM engineer", "author": {"name": "Sam"}},
    ]
    treg = FakeTreg({POST_SEARCH: {"elements": posts}}, price=0.004)
    found = search_posts(treg, "24h")
    assert [p["id"] for p in found.jobs] == ["p1"]  # the same post from every query, once; no job seekers
    assert {q["postedLimit"] for _, q, _, _ in treg.calls} == {"24h"}
    n = len(POST_QUERIES)  # a short page means no second page
    assert found.meta == {"scanned": 2 * n, "kept": 1, "window": "24h", "charged_usd": pytest.approx(0.004 * n)}


def test_a_failed_post_search_keeps_the_posts_already_read() -> None:
    hiring = {"id": "p1", "content": "We're hiring a GTM engineer! DM me.", "author": {"name": "Pat"}}

    def search(query: dict[str, str], _body: object) -> dict[str, object]:
        if query["search"] != POST_QUERIES[0]:
            raise TregError("treg is busy", retryable=True)
        return {"elements": [hiring]}

    found = search_posts(FakeTreg({POST_SEARCH: search}, price=0.004), "24h")
    assert ([p["id"] for p in found.jobs], found.error) == (["p1"], "treg is busy")
    assert found.meta["charged_usd"] == pytest.approx(0.004)


def test_search_window() -> None:
    assert window_seconds(None) == 86400
    assert window_seconds(0.2) == 86400  # at least a day
    assert window_seconds(30) == 7 * 86400  # at most a week


def test_full_pages_of_posts_lead_to_the_next_page_within_the_cap() -> None:
    hiring = [
        {"id": f"p{i}", "content": "We're hiring a GTM engineer! DM me.", "author": {"name": "Pat"}}
        for i in range(POSTS_PAGE * POST_PAGES + 10)
    ]
    treg = FakeTreg({POST_SEARCH: pages(hiring, POSTS_PAGE)}, price=0.004)
    found = search_posts(treg, "week")
    first = [q["page"] for _, q, _, _ in treg.calls if q["search"] == POST_QUERIES[0]]
    assert first == [str(n) for n in range(1, POST_PAGES + 1)]  # full pages lead on, up to the limit
    assert len(found.jobs) == POSTS_PAGE * POST_PAGES
    assert len(treg.calls) == round(POSTS_CAP_USD / 0.004)  # then the cap stops it
    assert found.meta["charged_usd"] <= POSTS_CAP_USD + 1e-9


WELLFOUND = "https://wellfound.com/jobs/3049128-gtm-engineer"
YC = "https://www.workatastartup.com/jobs/71234"
LISTING = "https://wellfound.com/role/r/gtm-engineer"
ONSITE = "https://ats.rippling.com/orbit/jobs/aaaaaaaa-0000-0000-0000-000000000000"


def _job_sites(_query: object, body: dict[str, str] | None) -> dict[str, object]:
    assert body is not None
    found = {
        "site:wellfound.com": [
            {"link": WELLFOUND, "title": "GTM Engineer at Kappa", "snippet": "Remote · $150k – $180k"},
            {"link": LISTING, "title": "GTM Engineer jobs", "snippet": "120 open roles"},
        ],
        "site:workatastartup.com": [{"link": YC, "title": "Founding GTM Engineer at Lambda", "snippet": "Lambda"}],
        "site:ats.rippling.com": [{"link": ONSITE, "title": "GTM Engineer - Orbit", "snippet": "San Francisco"}],
    }
    return {"organic": next((hits for site, hits in found.items() if body["q"].startswith(site)), [])}


def test_job_sites_without_a_board_reader_are_read_by_claude() -> None:
    reader = FakeReader(
        hits={
            WELLFOUND: {
                "posting": True,
                "company": "Kappa",
                "title": "GTM Engineer",
                "location": "Remote (North America)",
                "pay": "",
            },
            YC: {"posting": True, "company": "Lambda", "title": "Founding GTM Engineer", "location": "", "pay": ""},
            LISTING: {"posting": False, "company": "", "title": "", "location": "", "pay": ""},
            ONSITE: {
                "posting": True,
                "company": "Orbit",
                "title": "GTM Engineer",
                "location": "San Francisco, CA (On-site)",
                "pay": "",
            },
        }
    )
    treg = FakeTreg({GOOGLE_SEARCH: _job_sites})
    cfg = RadarConfig(keywords=["GTM Engineer", "GTM Automation"])
    found = search_ats(treg, FakeWeb(), cfg, days=1, today=date(2026, 10, 26), reader=reader)

    queries = [b["q"] for _, _, b, _ in treg.calls if b]
    assert queries[: len(OTHER_SITES)] == [f'site:{site} ("GTM Engineer" OR "GTM Automation")' for site in OTHER_SITES]
    assert len(queries) == len(OTHER_SITES) + 2 * len(ATS_SITES)
    jobs = {j["company"]: j for j in found.jobs}
    assert set(jobs) == {"Kappa", "Lambda", "Orbit"}  # not the list of jobs
    assert "dm_only" in jobs["Orbit"]["flags"]  # on-site in the US: a DM to the hiring manager, not an application
    assert "dm_only" not in jobs["Kappa"]["flags"]
    kappa = jobs["Kappa"]
    assert (kappa["source"], kappa["url"], kappa["salary"]) == ("Wellfound (Google)", WELLFOUND, "$150k – $180k")
    assert kappa["id"].startswith("web-")
    assert "no_location" in jobs["Lambda"]["flags"]  # kept for you to decide, never added by a refresh
    assert (found.meta["sites"], found.error) == (4, "")
    assert sorted(reader.hit_calls[0]) == sorted([WELLFOUND, LISTING, YC, ONSITE])


def test_without_claude_the_job_sites_are_not_searched() -> None:
    treg = FakeTreg({GOOGLE_SEARCH: _job_sites})
    found = search_ats(treg, FakeWeb(), RadarConfig(keywords=["GTM Engineer"]), days=1, today=date(2026, 10, 26))
    assert not any("wellfound" in b["q"] for _, _, b, _ in treg.calls if b)
    assert found.jobs == []


def test_claude_failing_keeps_the_board_roles_and_says_why() -> None:
    def google(_query: object, body: dict[str, str] | None) -> dict[str, object]:
        assert body is not None
        if body["q"] == 'site:jobs.ashbyhq.com "GTM Engineer"':
            return {"organic": [{"link": f"https://jobs.ashbyhq.com/acme/{UUID_FIT}"}]}
        return _job_sites(None, body)

    web = FakeWeb(json_by_url=ashby("acme", ashby_job("GTM Engineer", UUID_FIT, posted="2026-10-25")))
    reader = FakeReader(fail=True)
    cfg = RadarConfig(keywords=["GTM Engineer"])
    found = search_ats(FakeTreg({GOOGLE_SEARCH: google}), web, cfg, days=1, today=date(2026, 10, 26), reader=reader)
    assert [j["job_id"] for j in found.jobs] == [UUID_FIT]
    assert "Claude couldn't read the job search results" in found.error


def test_a_smartrecruiters_link_is_read_from_its_board() -> None:
    def google(_query: object, body: dict[str, str] | None) -> dict[str, object]:
        assert body is not None
        if body["q"].startswith("site:jobs.smartrecruiters.com"):
            return {"organic": [{"link": "https://jobs.smartrecruiters.com/Mu/744000012345678-gtm-engineer"}]}
        return {"organic": []}

    api = f"https://api.smartrecruiters.com/v1/companies/Mu/postings?limit={SMARTRECRUITERS_PAGE}&offset=0"
    posting = {
        "id": "744000012345678",
        "name": "GTM Engineer",
        "company": {"name": "Mu"},
        "location": {"city": "Toronto", "region": "ON", "country": "ca"},
        "releasedDate": "2026-10-25T00:00:00Z",
    }
    web = FakeWeb(json_by_url={api: {"content": [posting], "totalFound": 1}})
    found = search_ats(FakeTreg({GOOGLE_SEARCH: google}), web, RadarConfig(), days=1, today=date(2026, 10, 26))
    assert [(j["company"], j["source"], j["location"]) for j in found.jobs] == [
        ("Mu", "smartrecruiters board", "Toronto, ON, ca")
    ]
