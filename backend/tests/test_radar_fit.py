"""Which roles fit: titles, places and pay."""

from typing import Any

import pytest

from app.radar.fit import (
    DM_ONLY,
    RadarConfig,
    company_domain,
    core_role,
    domain_of,
    fits,
    flags_for,
    is_overseas,
    pay_ok,
    salary_in,
    title_score,
    web_url,
    workable_from_toronto,
)

CFG = RadarConfig()


@pytest.mark.parametrize(
    ("title", "score"),
    [
        ("GTM Engineer", 3),
        ("Senior Go-To-Market Engineer", 3),
        ("Revenue Operations Manager", 2),
        ("Salesforce Administrator", 1),
        ("GTM Recruiter", 0),
        ("Account Executive", 0),
        ("Senior AI Engineer (GTM)", 3),  # the GTM tag in brackets after the title (Paddle, Toronto)
        ("GTM AI Builder", 3),
        ("Senior Engineering Manager - GTM", 3),
        ("Senior Software Engineer (Remote)", 0),
    ],
)
def test_title_score(title: str, score: int) -> None:
    assert title_score(title) == score


def test_core_roles() -> None:
    assert core_role("Founding GTM Engineer")
    assert not core_role("GTM Systems Analyst")
    assert not core_role("RevOps Manager")
    assert core_role("Senior AI Engineer (GTM)")
    assert core_role("Go-to-Market Engineer (AI & Sales Automation)")
    assert not core_role("Software Engineer (Remote)")
    assert not core_role("GTM Systems & AI Specialist")


@pytest.mark.parametrize(
    ("location", "text", "ok"),
    [
        ("Remote", "", True),
        ("Remote - US", "", False),  # US-only remote: needs US residency
        ("Remote US", "", False),
        ("Remote - US or Canada", "", True),
        ("Toronto, ON", "", True),
        ("New York, NY (On-site)", "", False),
        ("United States", "", True),
        ("Remote", "You must be authorized to work in the United States without sponsorship", False),
        ("Remote (Hybrid)", "", False),
        # anywhere in Canada, on-site or hybrid, by province code or name (OneRiver, Hamilton)
        ("Hamilton, ON (Hybrid)", "", True),
        ("Kitchener, ON (On-site)", "", True),
        ("Burlington, ON", "", True),
        ("Edmonton, AB (Hybrid)", "", True),
        ("Halifax, Nova Scotia, Canada", "", True),
        ("Greater Toronto Area (Hybrid)", "", True),
        # US towns that share a Canadian city's name stay in the US, and "on site" isn't Ontario
        ("Hamilton, OH (On-site)", "", False),
        ("Burlington, VT (Hybrid)", "", False),
        ("Austin, TX, on site", "", False),
    ],
)
def test_workable_from_toronto(location: str, text: str, ok: bool) -> None:
    assert workable_from_toronto(location, text) is ok


@pytest.mark.parametrize(
    ("salary", "canadian", "ok"),
    [
        ("$90K-$120K", False, True),
        ("$70,000 - $95,000", False, False),
        ("CA$110,000-130,000", False, False),
        ("CA$120,000-150,000", False, True),  # the top of the range counts even without its own sign
        ("$90,000 - 140,000", False, True),
        ("$85000 - $95000", False, False),  # no thousands separator: still 95,000, not 950,000
        ("$120000-$140000", False, True),
        ("$140,000 - $150,000", True, True),  # a plain "$" in Canada is CAD: 150K CAD clears the CAD floor
        ("$120,000 - $130,000", True, False),
        ("$60/hr", False, True),
        ("", False, True),
        ("Competitive", False, True),
    ],
)
def test_pay_floor(salary: str, canadian: bool, ok: bool) -> None:
    assert pay_ok(salary, CFG, canadian) is ok


def test_fits_explains_why_not() -> None:
    assert fits({"title": "GTM Engineer", "location": "Remote", "salary": "$150K-$180K"}, CFG) == (True, "")
    assert fits({"title": "RevOps Analyst", "location": "Remote"}, CFG)[1] == "not a GTM engineering role"
    no_dm = RadarConfig(us_onsite_dm=False)
    assert fits({"title": "GTM Engineer", "location": "Austin, TX"}, no_dm)[1] == "on-site in the US, or US-only"
    us_only = {"title": "GTM Engineer", "location": "Remote", "flags": ["us_only"]}
    assert fits(us_only, no_dm)[1] == "on-site in the US, or US-only"
    assert fits({"title": "GTM Engineer", "location": "Remote", "salary": "$60K-$80K"}, CFG)[1] == "pay under the floor"
    # the two Canadian roles the radar used to drop
    onsite_in_hamilton = {"title": "Go-to-Market Engineer (AI & Sales Automation)", "location": "Hamilton, ON (Hybrid)"}
    assert fits(onsite_in_hamilton, CFG) == (True, "")
    assert fits({"title": "Senior AI Engineer (GTM)", "location": "Toronto, ON (Remote)"}, CFG) == (True, "")
    loose = RadarConfig(core_only=False, toronto_ok=False)
    assert fits({"title": "RevOps Analyst", "location": "Austin, TX"}, loose) == (True, "")


def test_a_us_role_you_cant_do_from_toronto_is_kept_to_dm_the_hiring_manager() -> None:
    austin: dict[str, Any] = {"title": "GTM Engineer", "location": "Austin, TX (Hybrid)"}
    assert fits(austin, CFG) == (True, "")
    assert austin["flags"] == [DM_ONLY]
    us_only = {"title": "GTM Engineer", "location": "Remote", "flags": ["us_only"]}
    assert fits(us_only, CFG) == (True, "")
    assert us_only["flags"] == ["us_only", DM_ONLY]  # the DM asks about that too
    # what a hiring manager can't waive, a role that isn't GTM engineering, and pay under the floor stay out
    cleared = {
        "title": "GTM Engineer",
        "location": "Arlington, VA",
        "snippet": "Requires an active security clearance.",
    }
    assert fits(cleared, CFG)[1] == "on-site in the US, or US-only"
    citizen = {"title": "GTM Engineer", "location": "Remote", "flags": ["us_only"], "text": "Must be a US citizen."}
    assert fits(citizen, CFG)[1] == "on-site in the US, or US-only"
    revops = {"title": "RevOps Manager", "location": "Austin, TX"}
    assert fits(revops, RadarConfig(core_only=False))[1] == "on-site in the US, or US-only"
    assert fits({"title": "GTM Engineer", "location": "Austin, TX", "salary": "$60K-$80K"}, CFG)[1] == (
        "pay under the floor"
    )
    # a role you can do from Toronto is a plain one: no DM flag, and an old one is dropped
    toronto = {"title": "GTM Engineer", "location": "Toronto, ON (On-site)"}
    assert fits(toronto, CFG) == (True, "")
    assert DM_ONLY not in toronto.get("flags", [])
    remote = {"title": "GTM Engineer", "location": "United States (Remote)", "flags": ["remote", DM_ONLY]}
    assert fits(remote, CFG) == (True, "")
    assert remote["flags"] == ["remote"]


def test_config_from_setting_ignores_unknown_and_empty_values() -> None:
    cfg = RadarConfig.from_setting({"hour": 9, "keywords": [], "nonsense": 1})
    assert (cfg.hour, cfg.keywords[0]) == (9, "GTM Engineer")
    assert RadarConfig.from_setting(None) == RadarConfig()


def test_flags() -> None:
    assert flags_for("Toronto, ON", "") == ["canada"]
    assert flags_for("Hamilton, ON (Hybrid)", "") == ["canada"]


def test_london_ontario_is_not_overseas() -> None:
    assert not is_overseas({"location": "London, ON", "flags": []})
    assert is_overseas({"location": "London, England, United Kingdom", "flags": []})


def test_company_domain_skips_shared_hosts() -> None:
    assert company_domain("https://www.paddle.com/") == "paddle.com"
    assert company_domain("https://linktr.ee/paddlehq") == ""
    assert company_domain("https://www.linkedin.com/company/paddle") == ""
    assert company_domain("") == ""
    assert flags_for("New York", "We're a remote-first team. Must be a US citizen.") == ["remote", "us_only"]


def test_salary_in_text() -> None:
    assert salary_in("Base pay: $85000 - $95000 a year") == "$85000 - $95000"
    assert salary_in("Pay is $120K to $140K plus equity") == "$120K to $140K"


def test_web_url_keeps_only_http_links() -> None:
    assert web_url(" https://jobs.example/1 ") == "https://jobs.example/1"
    assert web_url("HTTP://jobs.example") == "HTTP://jobs.example"
    assert web_url("javascript:alert(1)") == ""
    assert web_url(None) == ""


@pytest.mark.parametrize(
    "url",
    [
        "rival.example",
        "https://www.Rival.example/",
        "rival.example/pricing",
        "rival.example?ref=x",
        "https://rival.example#about",
    ],
)
def test_domain_of_keeps_the_host_only(url: str) -> None:
    assert domain_of(url) == "rival.example"
