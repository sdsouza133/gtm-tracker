from datetime import date
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Connection, select
from sqlalchemy.orm import Session, sessionmaker

from app.api.radar import Runtime
from app.config import get_settings
from app.models import Company, Move, MoveType, RadarItem, Setting, Stage
from app.radar import run as radar
from tests import factories as f
from tests.conftest import TODAY
from tests.radar_fakes import FakeWeb, ashby, ashby_job
from tests.treg_fakes import FakeTreg

UUID = "cccccccc-cccc-cccc-cccc-cccccccccccc"


@pytest.fixture
def web() -> FakeWeb:
    return FakeWeb()


@pytest.fixture
def radar_client(signed_in: TestClient, connection: Connection, web: FakeWeb) -> TestClient:
    """Radar work runs inline, on the test's transaction, with a fake network."""
    factory = sessionmaker(bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False)
    signed_in.app.state.radar_runtime = Runtime(  # type: ignore[attr-defined]
        settings=get_settings(),
        tools=lambda: radar.Tools(web=web, treg=FakeTreg()),
        spawn=lambda work: work(),
        factory=factory,
    )
    return signed_in


def item(db: Session, item_id: str = "li-1", **data: Any) -> RadarItem:
    row = RadarItem(
        id=item_id,
        company=data.pop("company", "Delta Example"),
        title=data.pop("title", "GTM Engineer"),
        url=data.pop("url", "https://www.linkedin.com/jobs/view/1"),
        posted=date(2026, 10, 25),
        fit=3,
        data={"location": "Remote", "salary": "$150K", "flags": ["remote"], "website": "https://delta.example", **data},
    )
    db.add(row)
    db.flush()
    return row


def test_state_and_config(radar_client: TestClient, db: Session) -> None:
    item(db)
    item(db, "li-2", title="GTM Ops")
    db.add(
        Setting(
            key="radar_posts",
            value=[
                {
                    "id": "p1",
                    "url": "u",
                    "posted": "",
                    "author": "Pat",
                    "author_url": "",
                    "headline": "",
                    "recruiter": False,
                    "text": "We're hiring",
                }
            ],
        )
    )
    db.flush()
    body = radar_client.get("/api/radar").json()
    assert [i["id"] for i in body["items"]] == ["li-1", "li-2"]
    assert (body["treg"], body["config"]["hour"], body["posts"][0]["author"]) == (False, 7, "Pat")
    assert body["status"]["schedule_on"] is False  # the tests run with RADAR_SCHEDULE off, so the page can say so
    r = radar_client.patch("/api/radar/config", json={"hour": 9, "keywords": ["GTM Engineer"]})
    assert (r.json()["hour"], r.json()["keywords"], r.json()["min_usd"]) == (9, ["GTM Engineer"], 100000)
    r = radar_client.patch("/api/radar/config", json={"min_fit": 3})
    assert (r.json()["hour"], r.json()["min_fit"]) == (9, 3)  # other keys survive a partial change
    assert radar_client.patch("/api/radar/config", json={"hour": 25}).status_code == 422


def test_adding_a_role_at_a_new_company(radar_client: TestClient, db: Session, web: FakeWeb) -> None:
    item(db)
    web.json_by_url.update(ashby("delta", ashby_job("GTM Engineer", UUID, descriptionPlain="We are delta.example")))
    r = radar_client.post("/api/radar/items/li-1/add")
    assert r.status_code == 200
    company = db.get(Company, r.json()["company_id"])
    assert company is not None
    assert (company.name, company.domain, company.wave, company.stage) == (
        "Delta Example",
        "delta.example",
        "radar",
        Stage.NOT_STARTED,
    )
    moves = {m.type: m for m in db.scalars(select(Move).where(Move.company_id == company.id))}
    assert set(moves) == {MoveType.APPLY, MoveType.EMAIL}
    assert moves[MoveType.APPLY].due == TODAY
    # the board search ran afterwards and found the direct posting
    db.refresh(moves[MoveType.APPLY])
    assert moves[MoveType.APPLY].url == f"https://jobs.ashbyhq.com/acme/{UUID}"
    assert moves[MoveType.APPLY].notes.startswith("Direct link on their Ashby board.")
    db.refresh(company)
    first_seen = {p["url"]: p["first_seen"] for p in company.research["jobs"]["postings"]}
    assert first_seen["https://www.linkedin.com/jobs/view/1"] == TODAY.isoformat()  # kept through the board search
    assert radar_client.post("/api/radar/items/li-1/add").status_code == 409


def test_adding_a_role_at_a_bench_company_brings_it_in(radar_client: TestClient, db: Session) -> None:
    c = f.company(
        db, name="Delta Example", stage=Stage.BENCH, research={"jobs": {"board": {"ats": "ashby", "slug": "delta"}}}
    )
    item(db, company_id=None)
    radar_client.post("/api/radar/items/li-1/add", json={})
    db.refresh(c)
    assert c.stage is Stage.NOT_STARTED
    assert c.research["jobs"]["postings"][0]["title"] == "GTM Engineer"
    us_only = item(db, "li-9", flags=["us_only"])
    radar_client.post(f"/api/radar/items/{us_only.id}/add")
    notes = db.scalars(select(Move.notes).where(Move.company_id == c.id, Move.type == MoveType.APPLY)).all()
    assert any("US work authorization" in n for n in notes)


def test_dismiss_and_run(radar_client: TestClient, db: Session) -> None:
    item(db)
    r = radar_client.post("/api/radar/items/li-1/dismiss")
    assert r.json()["state"] == "dismissed"
    assert radar_client.get("/api/radar").json()["items"] == []
    assert radar_client.post("/api/radar/items/nope/dismiss").status_code == 404
    assert radar_client.post("/api/radar/run?days=8").status_code == 422  # a week back at most
    assert radar_client.post("/api/radar/run?days=7").status_code == 202
    status = db.get(Setting, "radar_status")
    assert status is not None
    assert status.value["trigger"] == "manual"
    status.value = {**status.value, "running": True}
    db.flush()
    assert radar_client.post("/api/radar/run").status_code == 409


def test_a_run_shows_as_running_at_once_and_a_stale_flag_does_not_block(radar_client: TestClient, db: Session) -> None:
    started: list[Any] = []
    radar_client.app.state.radar_runtime.spawn = started.append  # type: ignore[attr-defined]
    assert radar_client.post("/api/radar/run").status_code == 202
    assert len(started) == 1  # the thread hasn't run yet ...
    assert radar_client.get("/api/radar").json()["status"]["running"] is True  # ... but the page already polls
    status = db.get(Setting, "radar_status")
    assert status is not None
    status.value = {**status.value, "running": True, "started_at": "2026-10-25T07:00:00+00:00"}  # left by a crash
    db.flush()
    assert radar_client.get("/api/radar").json()["status"]["running"] is False
    assert radar_client.post("/api/radar/run").status_code == 202


def test_a_role_matches_a_tracked_company_without_reading_them_all(db: Session) -> None:
    by_page = f.company(db, name="Page Co", linkedin="https://www.linkedin.com/company/page-co/")
    by_site = f.company(db, name="Site Co", website="https://www.site.example/about")
    by_name = f.company(db, name="Name & Co, Inc.")
    by_board = f.company(db, name="Board Co", research={"jobs": {"board": {"ats": "lever", "slug": "BoardCo"}}})
    find = radar.find_company
    assert find(db, {"company_linkedin": "https://linkedin.com/company/page-co?x=1"}) is by_page
    assert find(db, {"website": "http://site.example"}) is by_site
    assert find(db, {"company": "name & co inc"}) is by_name
    assert find(db, {"board": {"slug": "boardco"}}) is by_board
    assert find(db, {"company": "Nobody"}) is None
    assert radar.company_with_domain(db, "site.example") is by_site


def test_a_linkedin_page_is_matched_whole_however_many_pages_start_the_same(db: Session) -> None:
    for n in ("one", "two", "three", "four", "five", "six"):
        f.company(db, name=f"Acme {n}", linkedin=f"https://www.linkedin.com/company/acme-{n}/")
    acme = f.company(db, name="Acme Holdings", linkedin="https://www.linkedin.com/company/ACME/")
    job = {"company": "Acme Robotics Inc.", "company_linkedin": "https://www.linkedin.com/company/acme"}
    assert radar.find_company(db, job) is acme
    assert radar.find_company(db, {"company_linkedin": "https://linkedin.com/company/acme_x"}) is None
    assert radar.Index(db).match(job) is acme


@pytest.mark.parametrize(
    ("saved", "asked"),
    [
        (
            "https://www.linkedin.com/company/soci%C3%A9t%C3%A9-exemple/",
            "https://www.linkedin.com/company/société-exemple",
        ),
        (
            "https://www.linkedin.com/company/société-exemple/",
            "https://www.linkedin.com/company/soci%C3%A9t%C3%A9-exemple",
        ),
    ],
)
def test_a_linkedin_page_saved_as_a_browser_copies_it_is_the_same_page(db: Session, saved: str, asked: str) -> None:
    page = f.company(db, name="Exemple Holding", linkedin=saved)
    job = {"company": "Another Name Ltd", "company_linkedin": asked}
    assert radar.find_company(db, job) is page
    assert radar.Index(db).match(job) is page


def two_cities(db: Session, web: FakeWeb, link: str) -> Move:
    """A new company with the same role open in two cities on its board, and an Apply move linking to `link`."""
    web.json_by_url.update(
        ashby(
            "delta",
            ashby_job("GTM Engineer", "nyc", "New York, NY", "2026-10-26", descriptionPlain="We are delta.example"),
            ashby_job("GTM Engineer", "yyz", "Toronto, ON", "2026-10-20"),
        )
    )
    c = f.company(db, name="Delta Example", domain="delta.example")
    return f.move(db, c, type=MoveType.APPLY, due=TODAY, url=link, notes="Apply today.")


@pytest.mark.parametrize(
    ("link", "after"),
    [
        ("https://jobs.ashbyhq.com/acme/yyz/application", "https://jobs.ashbyhq.com/acme/yyz"),
        ("https://www.linkedin.com/posts/pat_hiring-123", "https://www.linkedin.com/posts/pat_hiring-123"),
    ],
)
def test_the_board_search_never_swaps_the_apply_link_for_a_guess(
    db: Session, connection: Connection, web: FakeWeb, link: str, after: str
) -> None:
    """New York is listed first. A move linking to the Toronto posting keeps it; a move whose link names neither keeps
    its own link."""
    move = two_cities(db, web, link)
    factory = sessionmaker(bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False)
    radar.find_board_for(factory, web, move.company_id or "", "GTM Engineer", move.id, TODAY)
    db.refresh(move)
    assert "nyc" not in (move.url or "")
    assert move.url == after
    company = db.get(Company, move.company_id)
    assert company is not None
    assert [p["location"] for p in company.research["jobs"]["postings"]] == ["New York, NY", "Toronto, ON"]


def test_a_link_in_bio_site_never_names_a_company(db: Session) -> None:
    """A company page whose "website" is a link-in-bio page (linktr.ee) shares that host with many companies."""
    f.company(db, name="Bio Co", domain="linktr.ee", website="https://linktr.ee/bioco")
    job = {"company": "Someone Else", "website": "https://linktr.ee/someone"}
    assert radar.find_company(db, job) is None
    assert radar.Index(db).match(job) is None


def test_a_role_added_from_a_link_in_bio_site_gets_no_domain(radar_client: TestClient, db: Session) -> None:
    item(db, website="https://linktr.ee/deltahq")
    company = db.get(Company, radar_client.post("/api/radar/items/li-1/add").json()["company_id"])
    assert company is not None
    assert company.domain is None


def test_hiring_posts_show_what_became_of_them(radar_client: TestClient, db: Session) -> None:
    acme = f.company(db, name="Acme")
    contact = {"name": "Nia Example", "title": "Head of Growth", "linkedin": "https://www.linkedin.com/in/nia"}
    item(db, "post-1", source="hiring post", contact=contact, post_url="https://www.linkedin.com/posts/nia_1")
    added = item(db, "post-2", company="Kappa")
    added.state, added.company_id = "added", acme.id
    base = {"url": "u", "posted": "", "author_url": "", "headline": "", "recruiter": False, "text": "We're hiring"}
    db.add(
        Setting(
            key="radar_posts",
            value=[
                {**base, "id": "1", "author": "Nia", "outcome": "inbox", "item_id": "post-1", "company": "Delta"},
                {
                    **base,
                    "id": "2",
                    "author": "Kai",
                    "outcome": "inbox",
                    "item_id": "post-2",
                    "read": {"opening": True},
                },
                {**base, "id": "3", "author": "Lou", "outcome": "tracked", "company_id": acme.id, "title": "GTM Eng"},
                {**base, "id": "4", "author": "Max", "outcome": "skipped", "why": "not an open role: advice post"},
                {**base, "id": "5", "author": "Ned", "tries": 1},
            ],
        )
    )
    db.flush()
    body = radar_client.get("/api/radar").json()
    shown = {p["id"]: (p["outcome"], p["company_id"], p["why"]) for p in body["posts"]}
    assert shown == {
        "1": ("inbox", None, ""),
        "2": ("added", acme.id, ""),  # added from the inbox since: it says so, with the company
        "3": ("tracked", acme.id, ""),
        "4": ("skipped", None, "not an open role: advice post"),
        "5": ("", None, ""),  # not checked yet
    }
    first = next(i for i in body["items"] if i["id"] == "post-1")
    assert (first["source"], first["contact"], first["post_url"]) == (
        "hiring post",
        "Nia Example · Head of Growth",
        "https://www.linkedin.com/posts/nia_1",
    )
