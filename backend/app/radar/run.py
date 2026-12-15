"""One radar pass, and the morning schedule.

A pass reads the network first (job boards, then the paid searches) with no database transaction open, then applies
everything in one transaction:

- a new fitting posting on a tracked company's board becomes an Apply move for today, and brings the company back if
  it was parked for a stale or misfit role;
- a posting gone from the board puts a warning on its open Apply move;
- a LinkedIn or board-search role at a tracked company becomes an Apply move; any other role lands in the inbox;
- untouched companies (not started or bench, nothing done) are parked `ttl_days` after their role was posted, or after
  they were added when they have no role; one whose role is fresh again comes back. This also runs on its own once a
  day (`start_ttl_scheduler`), so it keeps rolling when the radar's schedule is off;
- hiring posts are kept for two weeks.

Then each new hiring post is read (see `qualify_posts`): an opening at the poster's own company becomes a role like
any other, at a tracked company or in the inbox, with the poster as someone to write to.

Then, unless `auto_add` is off, the strongest new inbox roles go straight on the board, each with the few people to
write to, found on LinkedIn (see `auto_add`).

A Postgres advisory lock makes sure only one pass runs at a time, across every copy of the app.
"""

import logging
import re
import threading
import urllib.parse
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, tzinfo
from typing import Any

from sqlalchemy import Connection, Engine, and_, func, or_, select, text
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings, get_settings
from app.magnet.linkedin import PROFILES
from app.models import (
    Company,
    Move,
    MoveStatus,
    MoveType,
    ParkedWhy,
    Person,
    RadarItem,
    RoleInHire,
    Setting,
    Stage,
    Sureness,
)
from app.radar import boards, people, sources
from app.radar import posts as hiring
from app.radar.fit import (
    DM_ONLY,
    RadarConfig,
    company_domain,
    domain_of,
    fits,
    is_overseas,
    judge,
    linkedin_slug,
    norm,
    web_url,
)
from app.services.history import record
from app.services.outreach import NewPerson, RuleError, add_person
from app.treg import Caller, Treg, TregError

log = logging.getLogger("gtm_tracker.radar")

LOCK_KEY = 7_204_311  # any constant; identifies "the radar" among advisory locks
SKIP_STAGES = frozenset({Stage.BENCH, Stage.REJECTED, Stage.PARKED, Stage.OFFER})  # not re-checked each morning
FULL_SEARCH_DAYS = 7  # a company with no known board gets a full board search this often
BOARD_WORKERS = 8
INBOX_DAYS = 45
POSTS_DAYS = 14
POSTS_KEEP = 300
MAX_ATTEMPTS = 3
STARTING_GRACE = timedelta(minutes=2)  # a pass asked for this recently counts as running before it takes the lock
CHECK_EVERY_S = 300
HELD_STAGES = frozenset({Stage.BENCH, Stage.PARKED, Stage.REJECTED})  # a refresh never adds to these
AUTO_ADD_SCAN = 300  # the newest inbox roles a pass looks at for adding (this pass's are among them)
APPLY_SCAN = 200  # a company's Apply moves read for a same-title match: far more than any company has had
APPLY_WHY_BOARD = (
    "New posting on their job board, found by the job radar on {day}. "
    "Apply today, then email the hiring manager and say you've applied."
)
APPLY_WHY_LINKEDIN = (
    "Posted {posted}, found by the job radar. Apply today, then email the hiring manager and say you've applied."
)
APPLY_WHY_POST = (
    "{who} posted {posted} on LinkedIn that they're hiring for it, found by the job radar. Apply today, then write to "
    "them and say you've applied.{link}"
)
NO_LOCATION_WARN = " The post doesn't say where the role is: check it's open to you in Toronto before applying."
DM_TITLE = "DM the hiring manager about {title} at {company}: ask if they'd take you remote from Canada"
DM_NOTE = "DM only: {title}{where}. Don't apply; ask if they'd take you working remotely from Canada."
DM_WHY = (
    "{found}{where} It's on-site or hybrid in the US, or asks for US work authorization, so don't apply. Find the "
    "hiring manager (the people added here, or whoever posted it) and DM them on LinkedIn: ask if they'd take "
    "someone working remotely from Canada.{poster}"
)
POST_TRIES = 2  # a poster's profile that treg fails to read this many times is given up on
POST_BOARD_WORKERS = 4
PostRole = tuple[dict[str, Any], dict[str, Any]]  # a hiring post, and the role it's about
CONTACT_ROLE = {
    "hiring manager": RoleInHire.HIRING_MANAGER,
    "founder": RoleInHire.FOUNDER,
    "recruiter": RoleInHire.RECRUITER,
}
FIND_THEM_NOTES = (
    "Their likely boss: Head of RevOps, VP Sales or Marketing, or the founder at a small company. Two lines: ask if "
    "you can send your 2-minute video on why you should be their GTM Engineer, then the one revenue idea you'd build "
    "first for them. Add them in People and they get a reach-out of their own."
)


def _day(value: Any) -> date | None:
    try:
        return date.fromisoformat(value[:10]) if isinstance(value, str) and value else None
    except ValueError:
        return None


def is_running(session: Session, status: dict[str, Any]) -> bool:
    """A pass holds the lock, or one was asked for moments ago and is still starting. A flag left behind by a crash
    or a deploy mid-pass doesn't count, so it can't block "Check now" until the next morning."""
    if not status.get("running"):
        return False
    held = session.scalar(
        text(
            "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory' AND granted AND classid = 0 "
            "AND objid = :k AND objsubid = 1 AND database = (SELECT oid FROM pg_database "
            "WHERE datname = current_database()))"
        ),
        {"k": LOCK_KEY},
    )
    if held:
        return True
    try:
        since = datetime.now(UTC) - datetime.fromisoformat(status.get("started_at") or "")
    except ValueError:
        return False
    return since < STARTING_GRACE


def get_setting(session: Session, key: str, default: Any) -> Any:
    row = session.get(Setting, key)
    return row.value if row is not None and row.value is not None else default


def put_setting(session: Session, key: str, value: Any) -> None:
    row = session.get(Setting, key)
    if row is None:
        session.add(Setting(key=key, value=value))
    else:
        row.value = value


def config(session: Session) -> RadarConfig:
    return RadarConfig.from_setting(get_setting(session, "radar_config", {}))


def _days_since(iso: str | None, now: datetime) -> float | None:
    if not iso:
        return None
    try:
        at = datetime.fromisoformat(iso)
    except ValueError:
        return None
    return (now - (at if at.tzinfo else at.replace(tzinfo=UTC))).total_seconds() / 86400


# ----------------------------------------------------------------------------- roles and their age


def job_date(c: Company) -> str:
    """When the company's best current role was posted ("" when there's no role)."""
    postings = [
        p
        for p in ((c.research.get("jobs") or {}).get("postings") or [])
        if p.get("fit", 0) >= 2 and not is_overseas({"location": p.get("location"), "flags": []})  # noqa: PLR2004
    ]
    best = ""
    if postings:
        top = max(p.get("fit", 0) for p in postings)
        best = max((p.get("posted") or "" for p in postings if p.get("fit", 0) == top), default="")
    fallback = c.posted.isoformat() if c.posted else ""
    return max(best or fallback, c.research.get("relisted") or "")


def role_age(c: Company, today: date) -> int | None:
    day = job_date(c)[:10]
    try:
        return (today - date.fromisoformat(day)).days if day else None
    except ValueError:
        return None


def started(session: Session, company_id: str) -> bool:
    """Anything done there: a move finished or skipped, or a reach-out with a step ticked (n/a included)."""
    for kind, status, seq in session.execute(
        select(Move.type, Move.status, Move.sequence).where(Move.company_id == company_id)
    ):
        if status is not MoveStatus.OPEN or (kind is MoveType.REACH and any((seq or {}).get("steps", {}).values())):
            return True
    return False


UNTOUCHED = (Stage.NOT_STARTED, Stage.BENCH)
TTL_BATCH = 200


def company_age(c: Company, today: date, tz: tzinfo) -> tuple[int | None, str]:
    """Days since the company's role was posted, or since it was added (a local date, like `today`) when it has no
    role; and which it was."""
    age = role_age(c, today)
    if age is not None:
        return age, f"Role posted {job_date(c)[:10]} ({age} days ago)"
    added = c.created_at.astimezone(tz).date()
    return (today - added).days, f"Added {added.isoformat()} with no role ({(today - added).days} days ago)"


def _companies(session: Session, where: Any, size: int = TTL_BATCH) -> Iterator[Company]:
    """Every company matching `where`, read a batch at a time (keyset on id), so no pass loads the whole table."""
    last = ""
    while batch := session.scalars(
        select(Company).where(where, Company.id > last).order_by(Company.id).limit(size)
    ).all():
        yield from batch
        last = batch[-1].id


def park_untouched(session: Session, today: date, ttl_days: int, tz: tzinfo | None = None) -> list[str]:
    """Rolling TTL: park every not-started or bench company where nothing has been done once it's older than
    `ttl_days`, and bring back one parked for its age whose role is fresh again (re-posted, say)."""
    tz = tz or get_settings().tz
    parked = []
    for c in _companies(session, Company.stage.in_(UNTOUCHED)):
        age, since = company_age(c, today, tz)
        if age is None or age <= ttl_days or started(session, c.id):
            continue
        c.stage = Stage.PARKED
        c.parked_why = ParkedWhy.STALE_ROLE
        c.parked_reason = (
            f"{since}. Companies nobody has touched are parked after {ttl_days} days; it comes back if they post a "
            "new role."
        )
        parked.append(f"{c.name} ({age}d)")
    parked.sort()
    for c in _companies(session, (Company.stage == Stage.PARKED) & (Company.parked_why == ParkedWhy.STALE_ROLE)):
        age = role_age(c, today)
        if age is not None and age <= ttl_days:
            _unpark(session, c, f"its role is {age} days old")
    if parked:
        record(
            session,
            "stage",
            f"Parked {len(parked)} untouched companies older than {ttl_days} days: {', '.join(parked)}",
        )
    return parked


def _unpark(session: Session, c: Company, why: str) -> None:
    c.stage = Stage.NOT_STARTED
    c.parked_why = None
    c.parked_reason = None
    record(session, "stage", f"{c.name}: back from parked, {why}", company_id=c.id)


def matching_apply(session: Session, c: Company, title: str, url: str) -> Move | None:
    """The company's open Apply move, or one for this role from before (same link, or the same title: reposts get new
    links). The open and same-link checks are one query; the title, compared as `norm` sees it, is checked against the
    company's most recent `APPLY_SCAN` Apply moves."""
    t, url = norm(title), web_url(url)
    applies = select(Move).where(Move.company_id == c.id, Move.type == MoveType.APPLY)
    hit = session.scalars(applies.where(or_(Move.status == MoveStatus.OPEN, Move.url == url)).limit(1)).first()
    if hit is not None:
        return hit
    recent = session.scalars(applies.order_by(Move.due.desc()).limit(APPLY_SCAN))
    return next((m for m in recent if norm(m.title.removeprefix("Apply: ")) == t), None)


def matching_dm(session: Session, c: Company, title: str, url: str) -> Move | None:
    """The company's open DM-the-hiring-manager move with nobody on it yet, or a DM move for this role from before
    (same link, or the role's title in its title)."""
    t, url = norm(title), web_url(url)
    dms = select(Move).where(Move.company_id == c.id, Move.type == MoveType.LINKEDIN_DM)
    open_or_same = or_(and_(Move.status == MoveStatus.OPEN, Move.person_id.is_(None)), Move.url == url)
    hit = session.scalars(dms.where(open_or_same).limit(1)).first()
    if hit is not None:
        return hit
    recent = session.scalars(dms.order_by(Move.due.desc()).limit(APPLY_SCAN))
    return next((m for m in recent if t and t in norm(m.title)), None)


def dm_move(company: Company, job: dict[str, Any], today: date, found: str) -> Move:
    """A move to DM the hiring manager about a role you can't do from Toronto, instead of applying."""
    location = str(job.get("location") or "").strip()
    return Move(
        company_id=company.id,
        type=MoveType.LINKEDIN_DM,
        title=DM_TITLE.format(title=job.get("title") or "the role", company=company.name)[:500],
        due=today,
        notes=DM_WHY.format(found=found, where=f" Listed as: {location}." if location else "", poster=_posted_by(job)),
        url=web_url(job.get("post_url")) or web_url(job.get("url")) or None,
    )


def mark_dm(session: Session, company: Company, job: dict[str, Any]) -> None:
    """Say on the company, and on each open reach-out there, that this role is DM-only: whoever you write to there,
    the ask is whether they'd take you remote from Canada, not an application."""
    location = str(job.get("location") or "").strip()
    note = DM_NOTE.format(title=job.get("title") or "a role", where=f", listed as {location}" if location else "")
    if note not in (company.notes or ""):
        company.notes = f"{note}\n{company.notes or ''}".strip()
    session.flush()
    for move in session.scalars(
        select(Move).where(Move.company_id == company.id, Move.type == MoveType.REACH, Move.status == MoveStatus.OPEN)
    ):
        if note not in (move.notes or ""):
            move.notes = f"{note} {move.notes or ''}".strip()


def dm_if_new(session: Session, c: Company, job: dict[str, Any], today: date, found: str) -> bool:
    """A DM move for today, unless the company has one open with nobody on it yet or this role had one before."""
    if matching_dm(session, c, job.get("title") or "", job.get("url") or ""):
        return False
    session.add(dm_move(c, job, today, found))
    return True


def apply_if_new(session: Session, c: Company, title: str, url: str, today: date, why: str) -> bool:
    """An Apply move for today, unless one is open for the company or this role was handled before."""
    url = web_url(url)
    if matching_apply(session, c, title, url):
        return False
    session.add(
        Move(company_id=c.id, type=MoveType.APPLY, title=f"Apply: {title}"[:500], due=today, notes=why, url=url or None)
    )
    return True


# ----------------------------------------------------------------------------- boards of tracked companies


@dataclass
class BoardCheck:
    jobs: dict[str, Any]
    new: list[dict[str, Any]]
    closed: list[dict[str, Any]]


def check_board(web: boards.Http, c: dict[str, Any], today: date, min_fit: int, now: datetime) -> BoardCheck | None:
    """Re-check one company's board; None when it isn't due for a check."""
    prev = c["jobs"]
    board = prev.get("board")
    finder = boards.find_jobs
    if board:
        res = finder(web, c["name"], c["domain"], c["job_url"], c["open_role"], board=board)
        if not res.board:  # the board moved or is down: search again from scratch
            res = finder(web, c["name"], c["domain"], c["job_url"], c["open_role"])
    elif (_days_since(prev.get("checked_at"), now) or 1e9) >= FULL_SEARCH_DAYS:
        res = finder(web, c["name"], c["domain"], c["job_url"], c["open_role"])
    else:
        return None
    prev_posts = prev.get("postings") or []
    seen = list(prev.get("seen") or [p["url"] for p in prev_posts])
    first_seen = {p["url"]: p.get("first_seen", "") for p in prev_posts}
    current = {p["url"] for p in res.postings}
    new = [p for p in res.postings if p["url"] not in set(seen) and p["fit"] >= min_fit and prev]
    same_board = bool(board and res.board) and (board["ats"], board["slug"].lower()) == (
        res.board["ats"],  # type: ignore[index]
        res.board["slug"].lower(),  # type: ignore[index]
    )
    # only the board's own postings can close; a LinkedIn posting added from the radar was never on it
    closed = [p for p in prev_posts if same_board and p["url"] not in current and "linkedin.com/" not in p["url"]]
    return BoardCheck(res.as_jobs(seen, first_seen, today), new, closed)


def check_boards(web: boards.Http, companies: list[dict[str, Any]], today: date, min_fit: int) -> dict[str, BoardCheck]:
    now = datetime.now(UTC)
    out: dict[str, BoardCheck] = {}
    with ThreadPoolExecutor(max_workers=BOARD_WORKERS) as pool:
        futures = {c["id"]: pool.submit(check_board, web, c, today, min_fit, now) for c in companies}
        for cid, future in futures.items():
            try:
                result = future.result()
            except Exception:  # one bad board never stops the run
                log.warning("board check failed", extra={"company_id": cid}, exc_info=True)
                continue
            if result:
                out[cid] = result
    return out


# ----------------------------------------------------------------------------- one pass


@dataclass
class Searches:
    linkedin: sources.Found = field(default_factory=sources.Found)
    ats: sources.Found = field(default_factory=sources.Found)
    posts: sources.Found = field(default_factory=sources.Found)
    errors: list[str] = field(default_factory=list)


def search_all(
    treg: Caller,
    web: boards.Http,
    cfg: RadarConfig,
    status: dict[str, Any],
    today: date,
    reader: sources.HitReader | None = None,
) -> Searches:
    now = datetime.now(UTC)
    out = Searches()
    window = sources.window_seconds(_days_since(status.get("last_linkedin_at"), now))
    try:
        out.linkedin = sources.search_linkedin(treg, cfg, window, now)
    except Exception as e:
        out.linkedin = sources.Found(error=str(e))
    if cfg.ats_search:
        try:
            out.ats = sources.search_ats(treg, web, cfg, max(1, round(window / 86400)), today, reader)
        except Exception as e:
            out.ats = sources.Found(error=str(e))
    if cfg.post_search:
        last_posts = _days_since(status.get("last_posts_at"), now)
        try:
            out.posts = sources.search_posts(treg, "24h" if last_posts is not None and last_posts <= 1.25 else "week")  # noqa: PLR2004
        except Exception as e:
            out.posts = sources.Found(error=str(e))
    # A search that stopped early keeps what it found and spent, and its error holds the search window open.
    for what, found in (("LinkedIn", out.linkedin), ("Job-board", out.ats), ("Hiring-post", out.posts)):
        if found.error:
            out.errors.append(f"{what} search failed: {found.error}"[:300])
    return out


def _company_snapshot(c: Company) -> dict[str, Any]:
    return {
        "id": c.id,
        "name": c.name,
        "domain": company_domain(c.domain or c.website or ""),
        "job_url": c.job_url or "",
        "open_role": c.open_role or "",
        "jobs": c.research.get("jobs") or {},
    }


BOARD_SLUG = Company.research["jobs"]["board"]["slug"].as_string()


def _job_keys(job: dict[str, Any]) -> list[tuple[str, str]]:
    return [
        ("l", linkedin_slug(job.get("company_linkedin") or "")),
        ("d", company_domain(job.get("website") or "")),
        ("n", norm(job.get("company") or "")),
        ("b", ((job.get("board") or {}).get("slug") or "").lower()),
    ]


class Index:
    """Finds the tracked company behind a job: by LinkedIn page, domain, name, or job-board slug. Built once per pass
    from the few columns it needs, not whole rows."""

    def __init__(self, session: Session) -> None:
        self.session = session
        self.keys: dict[tuple[str, str], str] = {}
        rows = session.execute(
            select(Company.id, Company.linkedin, Company.domain, Company.website, Company.name, BOARD_SLUG)
        )
        for cid, linkedin, domain, website, name, slug in rows:
            for key in (
                ("l", linkedin_slug(linkedin or "")),
                ("d", company_domain(domain or website or "")),
                ("n", norm(name)),
                ("b", (slug or "").lower()),
            ):
                if key[1]:
                    self.keys.setdefault(key, cid)

    def match(self, job: dict[str, Any]) -> Company | None:
        cid = next((self.keys[k] for k in _job_keys(job) if k[1] and k in self.keys), None)
        return self.session.get(Company, cid) if cid else None


def find_company(session: Session, job: dict[str, Any]) -> Company | None:
    """The same match as `Index`, for one job, with a few indexed lookups instead of reading every company."""
    for kind, value in _job_keys(job):
        if not value:
            continue
        if kind == "l":
            hit = company_with_page(session, value)
        elif kind == "d":
            hit = company_with_domain(session, value)
        elif kind == "n":
            squashed = func.regexp_replace(func.lower(Company.name), "[^a-z0-9]", "", "g")
            hit = session.scalars(select(Company).where(squashed == value).limit(1)).first()
        else:
            hit = session.scalars(select(Company).where(func.lower(BOARD_SLUG) == value).limit(1)).first()
        if hit is not None:
            return hit
    return None


def company_with_page(session: Session, slug: str) -> Company | None:
    """The company whose LinkedIn page is /company/<slug>, read so the slug ends there: "acme" is never "acme-one",
    however many of those there are. A page saved as a browser copies it ("soci%C3%A9t%C3%A9") is the same page."""
    forms = {slug, urllib.parse.quote(slug, safe="")}
    likes = [s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") for s in forms]
    ends = [
        p
        for like in likes
        for p in (f"%/company/{like}", f"%/company/{like}/%", f"%/company/{like}?%", f"%/company/{like}#%")
    ]
    rows = session.scalars(select(Company).where(or_(*(Company.linkedin.ilike(p, escape="\\") for p in ends))).limit(5))
    return next((c for c in rows if linkedin_slug(c.linkedin or "") == slug), None)


def company_with_domain(session: Session, domain: str) -> Company | None:
    by_column = session.scalars(select(Company).where(func.lower(Company.domain) == domain).limit(1)).first()
    if by_column is not None:
        return by_column
    rows = session.scalars(
        select(Company).where(Company.domain.is_(None), Company.website.ilike(f"%{domain}%")).limit(20)
    )
    return next((c for c in rows if domain_of(c.website or "") == domain), None)


@dataclass
class Added:
    company: Company
    move: Move  # the Apply move, or for a role you can't do from Toronto, the move to DM the hiring manager
    new_company: bool


def add_to_board(
    session: Session, item: RadarItem, today: date, *, by: str = "the job radar", one_apply: bool = False
) -> Added:
    """Put a radar role into the tracker: the company (if it's new), an Apply move, and a move to find the hiring
    manager, both for today. A role you can't do from Toronto (`dm_only`) gets one move instead: DM the hiring
    manager and ask if they'd take you remote from Canada. With `one_apply` (a refresh's own adds), a company that
    already has an open move of that kind, or one for this role, keeps it instead of getting another; a person adding
    a role always gets the move they asked for. The caller commits."""
    j: dict[str, Any] = {**item.data, "company": item.company, "title": item.title, "url": item.url}
    posting = {
        "title": item.title,
        "url": item.url,
        "location": j.get("location", ""),
        "posted": item.posted.isoformat() if item.posted else "",
        "salary": j.get("salary", ""),
        "fit": item.fit,
        "first_seen": today.isoformat(),
    }
    company = session.get(Company, item.company_id) if item.company_id else None
    if company is None:  # the company may have been added since the radar found this role
        company = find_company(session, j)
    new_company = company is None
    if company is not None:
        if company.stage is Stage.BENCH:
            company.stage = Stage.NOT_STARTED
        jobs = dict(company.research.get("jobs") or {})
        jobs["postings"] = [posting, *[p for p in jobs.get("postings") or [] if p.get("url") != item.url]]
        company.research = {**company.research, "jobs": jobs}
        dm = DM_ONLY in (j.get("flags") or [])
        match = matching_dm if dm else matching_apply
        if one_apply and (open_move := match(session, company, item.title, item.url)) is not None:
            save_contact(session, company, j, today)
            if dm:
                mark_dm(session, company, j)
            _mark_added(session, item, company, by)  # one Apply (or DM) move per company: the open one stands
            return Added(company, open_move, False)
    else:
        board = j.get("board")
        domain = company_domain(j.get("website") or "") or None
        signals = [f"Open role: {item.title} (posted {posting['posted'] or 'recently'})"]
        if poster := _poster(j):
            signals.append(f"{poster} posted on LinkedIn that they're hiring for it: {j.get('post_url')}")
        found_on = str(j.get("source") or "") or "LinkedIn"  # e.g. "wellfound.com (Google)" for a job-site result
        source = "a LinkedIn hiring post" if found_on == hiring.SOURCE else found_on
        company = Company(
            name=item.company or "Unknown company",
            domain=domain if domain and company_with_domain(session, domain) is None else None,
            website=web_url(j.get("website")) or None,
            linkedin=web_url(j.get("company_linkedin")) or None,
            employees=str(j.get("employees") or "") or None,
            open_role=item.title[:300],
            job_url=web_url(item.url) or None,
            posted=item.posted,
            wave="radar",
            stage=Stage.NOT_STARTED,
            research={
                "industry": j.get("industry", ""),
                "salary_verdict": j.get("salary", ""),
                "description": j.get("snippet", ""),
                "signals": signals,
                "wave_label": "Found by the daily job radar",
                "jobs": {
                    "board": {
                        **board,
                        "url": boards.BOARD_URL[board["ats"]].format(board["slug"]),
                        "found_via": "job radar",
                    }
                    if board
                    else None,
                    "postings": [posting],
                    "seen": [item.url],
                    "checked_at": datetime.now(UTC).isoformat(),
                    "note": "From their own job board."
                    if board
                    else f"From {source}. Looking for their own job board.",
                },
            },
        )
        session.add(company)
        session.flush()
    if DM_ONLY in (j.get("flags") or []):
        move = dm_move(company, j, today, f"Found by {by}.")
        session.add(move)
        save_contact(session, company, j, today)  # the poster, if any, is the one to DM: the move closes for them
        mark_dm(session, company, j)
        _mark_added(session, item, company, by)
        return Added(company, move, new_company)
    warn = (
        " The post asks for US work authorization or no sponsorship: check you qualify before applying."
        if "us_only" in (j.get("flags") or [])
        else ""
    )
    apply_move = Move(
        company_id=company.id,
        type=MoveType.APPLY,
        title=f"Apply: {item.title}"[:500],
        due=today,
        notes=f"Found by {by}. Apply early: the first applicants get read.{warn}{_posted_by(j)}",
        url=web_url(j.get("apply_url")) or web_url(item.url) or None,
    )
    session.add(apply_move)
    session.add(
        Move(
            company_id=company.id,
            type=MoveType.EMAIL,
            title=f"Email the hiring manager for {item.title} at {company.name} (find them first)"[:500],
            due=today,
            notes=FIND_THEM_NOTES,
        )
    )
    save_contact(session, company, j, today)
    _mark_added(session, item, company, by)
    return Added(company, apply_move, new_company)


def _poster(job: dict[str, Any]) -> str:
    contact = job.get("contact") or {}
    return " ".join(str(contact.get("name") or "").split())


def _posted_by(job: dict[str, Any]) -> str:
    poster = _poster(job)
    return f" {poster} posted about it on LinkedIn: {job['post_url']}" if poster and job.get("post_url") else ""


def save_contact(session: Session, company: Company, job: dict[str, Any], today: date) -> bool:
    """The person who posted the role, saved at the company with their part in the hire and a reach-out of their own.
    Someone already there (same LinkedIn profile or name) is left as they are."""
    contact = job.get("contact") or {}
    name = _poster(job)
    if not name:
        return False
    linkedin = web_url(contact.get("linkedin")).split("?")[0] or None
    if linkedin and session.scalar(
        select(Person.id).where(Person.company_id == company.id, Person.linkedin == linkedin).limit(1)
    ):
        return False
    new = NewPerson(
        company_id=company.id,
        name=name[:200],
        title=" ".join(str(contact.get("title") or "").split())[:300],
        linkedin=linkedin[:500] if linkedin else None,
        role_in_hire=CONTACT_ROLE.get(str(contact.get("role") or ""), RoleInHire.POSTER),
        sureness=Sureness.LIKELY,
        why=f"Posted on LinkedIn that they're hiring for {job.get('title') or 'a GTM engineer'}: {job.get('post_url')}",
    )
    try:
        add_person(session, new, today)
    except RuleError:
        return False
    return True


def _mark_added(session: Session, item: RadarItem, company: Company, by: str) -> None:
    item.state = "added"
    item.company_id = company.id
    item.data = {**item.data, "added_at": datetime.now(UTC).isoformat()}
    session.flush()
    record(session, "radar", f"{company.name}: added by {by} ({item.title})", company_id=company.id)


@dataclass(frozen=True)
class _OnBoard:
    company_id: str
    name: str
    linkedin: str
    employees: int | None
    move_id: str
    title: str
    new: bool
    job: dict[str, Any] | None = None  # a DM-only role: the people found there get its note


def _headcount(value: str | None) -> int | None:
    digits = re.match(r"\s*(\d[\d,]*)", value or "")
    return int(digits.group(1).replace(",", "")) if digits else None


def _held_back(flags: set[str]) -> bool:
    """A role a refresh leaves in the inbox for you: one asking for US work authorization (unless it's a DM-only
    role, where the DM asks about that), or a hiring post that doesn't say where the role is."""
    return "no_location" in flags or ("us_only" in flags and DM_ONLY not in flags)


def auto_add(
    factory: sessionmaker[Session], cfg: RadarConfig, tools: "Tools", today: date, since: str
) -> dict[str, Any]:
    """This pass's strongest new inbox roles go straight on the board: the role itself (`auto_add_fit`), not at a
    benched company and not `_held_back`, at most `auto_add_max`. A DM-only role goes on with a DM move, not an Apply
    move. Each new company gets up to
    `people_per_company` people to write to from LinkedIn (all of them within `people_usd`) and a look for its own job
    board. The rest stay in the inbox."""
    out: dict[str, Any] = {"auto_added": 0, "people_added": 0, "people_usd": 0.0}
    with factory() as session:
        fresh = [
            item
            for item in session.scalars(
                select(RadarItem)
                .where(RadarItem.state == "new", RadarItem.fit >= cfg.auto_add_fit)
                .order_by(RadarItem.created_at.desc())
                .limit(AUTO_ADD_SCAN)
            )
            if str((item.data or {}).get("found_at") or "") >= since
            and not (item.data or {}).get("on_bench")
            and not _held_back(set((item.data or {}).get("flags") or []))
        ]
        # roles you can apply to first, then the DM-only ones, so they can't take the slots and the people budget
        fresh.sort(
            key=lambda i: (DM_ONLY not in ((i.data or {}).get("flags") or []), i.posted or date.min, i.id), reverse=True
        )
        added: list[_OnBoard] = []
        for item in fresh:
            if len(added) >= cfg.auto_add_max:
                break
            j = {**item.data, "company": item.company, "title": item.title, "url": item.url}
            current = session.get(Company, item.company_id) if item.company_id else find_company(session, j)
            if current is not None and current.stage in HELD_STAGES:
                continue  # benched, parked or rejected since the role was found: that's your call, not a refresh's
            a = add_to_board(session, item, today, by="a refresh", one_apply=True)
            c = a.company
            added.append(
                _OnBoard(
                    c.id,
                    c.name,
                    c.linkedin or "",
                    _headcount(c.employees),
                    a.move.id,
                    item.title,
                    a.new_company,
                    j if DM_ONLY in (j.get("flags") or []) else None,
                )
            )
        session.commit()
    out["auto_added"] = len(added)
    budget = cfg.people_usd
    for n in (n for n in added if n.new):
        if tools.treg and n.linkedin and budget >= people.CALL_USD - 1e-9:
            try:
                leads, cost = people.find(tools.treg, n.linkedin, n.name, n.employees, cfg.people_per_company, budget)
            except Exception:
                log.exception("people lookup failed for %s", n.name)
                leads, cost = [], 0.0
            budget -= cost
            out["people_usd"] += cost
            with factory() as session:
                for lead in leads:
                    new = NewPerson(
                        company_id=n.company_id,
                        name=lead.name,
                        title=lead.title,
                        linkedin=lead.linkedin,
                        location=lead.location,
                        role_in_hire=lead.role,
                        sureness=lead.sureness,
                        why=lead.why,
                    )
                    try:
                        add_person(session, new, today)
                    except RuleError:
                        continue
                    out["people_added"] += 1
                if n.job is not None and (company := session.get(Company, n.company_id)) is not None:
                    mark_dm(session, company, n.job)
                session.commit()
        try:
            find_board_for(factory, tools.web, n.company_id, n.title, n.move_id, today)
        except Exception:
            log.exception("job board lookup failed for %s", n.name)
    out["people_usd"] = round(out["people_usd"], 3)
    return out


def _apply_board_checks(
    session: Session, cfg: RadarConfig, checks: dict[str, BoardCheck], today: date, summary: dict[str, Any]
) -> None:
    for cid, check in checks.items():
        c = session.get(Company, cid)
        if c is None:
            continue
        c.research = {**c.research, "jobs": check.jobs}
        fitting = [p for p in check.new if fits(p, cfg)[0]]
        if fitting and c.stage is Stage.PARKED and c.parked_why in (ParkedWhy.STALE_ROLE, ParkedWhy.NOT_A_FIT):
            _unpark(session, c, "they posted a new role")
        for p in check.new:
            summary["tracked_new"] += 1
            ok, why_not = fits(p, cfg)
            dm = DM_ONLY in (p.get("flags") or [])
            why = APPLY_WHY_BOARD.format(day=today.isoformat())
            found = f"New posting on their job board, found by the job radar on {today.isoformat()}."
            moved = (
                ok
                and c.stage not in (Stage.PARKED, Stage.REJECTED)
                and (
                    dm_if_new(session, c, p, today, found)
                    if dm
                    else apply_if_new(session, c, p["title"], p["url"], today, why)
                )
            )
            summary["moves_added"] += int(moved)
            if moved and dm:
                mark_dm(session, c, p)
            added = " (DM move added for today: on-site, don't apply)" if dm else " (Apply move added for today)"
            tail = added if moved else (f" (skipped: {why_not})" if not ok else "")
            record(session, "radar", f"{c.name}: new role on their job board: {p['title']}{tail}", company_id=c.id)
        for p in check.closed:
            summary["closed"] += 1
            record(session, "radar", f"{c.name}: posting closed: {p['title']}", company_id=c.id)
            for move in session.scalars(
                select(Move).where(Move.company_id == c.id, Move.type == MoveType.APPLY, Move.status == MoveStatus.OPEN)
            ):
                if move.url == p["url"] and "was gone from their job board" not in move.notes:
                    warning = f"This posting was gone from their job board on {today}. Check it's still open."
                    move.notes = f"{warning} {move.notes}".strip()


def _relisted(c: Company, job: dict[str, Any], today: date) -> None:
    """Record a role found for the company, keeping the latest date seen."""
    day = (job.get("posted") or today.isoformat())[:10]
    c.research = {**c.research, "relisted": max(c.research.get("relisted") or "", day)}


@dataclass(frozen=True)
class Placed:
    """Where `_apply_jobs` put a role: "moved" (a new Apply move at a tracked company), "tracked" (the company has
    one for it already), "held" (the company is parked or rejected), "inbox", or "seen" (in the radar already)."""

    job: dict[str, Any]
    what: str
    company_id: str | None


def _apply_jobs(
    session: Session,
    jobs: list[dict[str, Any]],
    today: date,
    match: Callable[[dict[str, Any]], Company | None] | None = None,
) -> list[Placed]:
    """Each role where it belongs: an Apply move at a tracked company (with the person who posted it, when a hiring
    post found it), otherwise the inbox. `match` finds a role's tracked company; by default an `Index` built for the
    pass, which suits many roles (a few roles do better with `find_company`)."""
    if not jobs:
        return []
    match = match or Index(session).match
    ids = list({j["id"][:80] for j in jobs})
    have = set(session.scalars(select(RadarItem.id).where(RadarItem.id.in_(ids))))
    placed = []
    for j in jobs:
        c = match(j)
        if c and c.stage is Stage.PARKED and c.parked_why in (ParkedWhy.STALE_ROLE, ParkedWhy.NOT_A_FIT):
            _relisted(c, j, today)
            _unpark(session, c, f"they re-listed a role: {j['title']}")
        if c and c.stage in (Stage.REJECTED, Stage.PARKED):
            placed.append(Placed(j, "held", c.id))
            continue
        if c:  # a fresh role keeps the company in play: the TTL counts from it, so this pass won't park it
            _relisted(c, j, today)
        if c and c.stage is not Stage.BENCH:
            post = j.get("source") == hiring.SOURCE
            when = f"on {j['posted']}" if j.get("posted") else "recently"
            why = (
                APPLY_WHY_POST.format(
                    who=_poster(j) or "Someone there",
                    posted=when,
                    link=f" The post: {j['post_url']}" if j.get("post_url") else "",
                )
                if post
                else APPLY_WHY_LINKEDIN.format(posted=when)
            )
            if "no_location" in (j.get("flags") or []):
                why += NO_LOCATION_WARN
            if DM_ONLY in (j.get("flags") or []):
                found = f"Posted {when}, found by the job radar" + (" in a LinkedIn hiring post." if post else ".")
                moved = dm_if_new(session, c, j, today, found)
            else:
                moved = apply_if_new(session, c, j["title"], j["url"], today, why)
            if moved:
                where = "in a LinkedIn hiring post" if post else "on LinkedIn"
                dm_note = " (on-site: DM the hiring manager, don't apply)" if DM_ONLY in (j.get("flags") or []) else ""
                record(session, "radar", f"{c.name}: new role {where}: {j['title']}{dm_note}", company_id=c.id)
            save_contact(session, c, j, today)
            if DM_ONLY in (j.get("flags") or []):
                mark_dm(session, c, j)
            placed.append(Placed(j, "moved" if moved else "tracked", c.id))
            continue
        item_id = j["id"][:80]
        if item_id in have:
            placed.append(Placed(j, "seen", c.id if c else None))
            continue
        have.add(item_id)
        session.add(
            RadarItem(
                id=item_id,
                company=(j["company"] or "")[:200],
                title=(j["title"] or "")[:300],
                url=web_url(j["url"]),
                posted=_day(j.get("posted")),
                fit=j["fit"],
                state="new",
                company_id=c.id if c else None,
                data={k: v for k, v in j.items() if k not in ("id", "company", "title", "url", "posted", "fit")}
                | {"found_at": datetime.now(UTC).isoformat(), "on_bench": bool(c)},
            )
        )
        placed.append(Placed(j, "inbox", c.id if c else None))
    return placed


def _apply_found_jobs(session: Session, found: Searches, today: date, summary: dict[str, Any]) -> None:
    linkedin_urls = {x["url"] for x in found.linkedin.jobs}
    jobs = found.linkedin.jobs + [j for j in found.ats.jobs if j["url"] not in linkedin_urls]
    for p in _apply_jobs(session, jobs, today):
        summary["linkedin_tracked"] += p.what == "moved"
        summary["moves_added"] += p.what == "moved"
        summary["inbox_new"] += p.what == "inbox"


def _keep_posts(session: Session, found: Searches, summary: dict[str, Any]) -> None:
    """New hiring posts join the kept ones, and each is kept `POSTS_DAYS`, whether or not the post search ran, so a
    post never outlives the inbox row it led to (`INBOX_DAYS`) and says it's still there."""
    now = datetime.now(UTC)
    stored = get_setting(session, "radar_posts", [])
    kept = {p["id"]: p for p in stored if (_days_since(p.get("found_at"), now) or 0) <= POSTS_DAYS}
    if not found.posts.meta:
        if len(kept) != len(stored):
            put_setting(session, "radar_posts", list(kept.values()))
        return
    fresh = [dict(p, found_at=now.isoformat()) for p in found.posts.jobs if p["id"] not in kept]
    put_setting(session, "radar_posts", (fresh + list(kept.values()))[:POSTS_KEEP])
    summary.update(posts_scanned=found.posts.meta["scanned"], posts_new=len(fresh))


# ----------------------------------------------------------------------------- hiring posts into roles


def _skip(post: dict[str, Any], why: str) -> None:
    post.update(outcome="skipped", why=why.strip().rstrip(":").strip()[:300])


def _read_posts(reader: hiring.Reader, posts: list[dict[str, Any]]) -> str:
    """Claude's verdict on each post it hasn't read, kept on the post. Returns why it stopped early, or ""."""
    unread = [p for p in posts if "read" not in p]
    for start in range(0, len(unread), hiring.BATCH):
        batch = unread[start : start + hiring.BATCH]
        try:
            verdicts = reader.read(batch)
        except hiring.ReadError as e:  # the batches read before it keep their verdicts
            return str(e)
        for n, post in enumerate(batch):
            if (v := verdicts.get(n)) is not None:
                post["read"] = v.model_dump(exclude={"i"})
    return ""


def _why_not(verdict: dict[str, Any]) -> str:
    """Why Claude's verdict rules a post out, or "" when it's an opening at the author's own company."""
    if not verdict.get("opening"):
        return f"not an open role: {verdict.get('reason') or ''}"
    if not verdict.get("own_company"):
        return f"not hiring for their own company: {verdict.get('reason') or ''}"
    return ""


def _post_role(post: dict[str, Any], spend: sources.Spend | None) -> tuple[dict[str, Any] | None, str]:
    """The role a post Claude read is about, with who posted it, and treg's error if reading the author failed. No
    role and no outcome on the post means it waits for the next pass: no budget left, or treg failed."""
    v = post["read"]
    why = _why_not(v)
    page = hiring.company_page(post)
    company = " ".join(str(v.get("company") or post.get("author") or "").split()) if page else ""
    url = web_url(post.get("author_url"))
    if page and company and not why:  # the company's own page: the company itself, and no one to save
        return hiring.role_from(post, v, company, page, None), ""
    if why or page or not url:
        _skip(post, why or ("no company name" if page else "no link to who posted it"))
        return None, ""
    if spend is None or not spend.affords(PROFILES):
        return None, ""
    try:
        profile = hiring.read_author(spend, url)
    except TregError as e:
        post["tries"] = int(post.get("tries") or 0) + 1
        if post["tries"] >= POST_TRIES:
            _skip(post, "couldn't read their LinkedIn profile")
        return None, f"Couldn't read who wrote a hiring post: {e}"[:300]
    named = " ".join(str(v.get("company") or "").split())
    if profile is None or not profile.company:
        _skip(post, "their LinkedIn profile shows no current job")
    elif named and not hiring.same_company(named, profile.company):
        _skip(post, f"works at {profile.company}, not {named}")
    else:
        contact = hiring.contact_from(post, profile, str(v.get("author_role") or "other"))
        return hiring.role_from(post, v, profile.company, profile.company_linkedin, contact), ""
    return None, ""


def _with_boards(web: boards.Http, jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each role with the company's own posting for it, when their job board has one."""

    def one(job: dict[str, Any]) -> dict[str, Any]:
        try:
            return hiring.use_board(job, boards.find_jobs(web, job["company"], "", job["url"], job["title"]))
        except Exception:
            log.exception("job board lookup failed for %s", job["company"])
            return job

    with ThreadPoolExecutor(max_workers=POST_BOARD_WORKERS) as pool:
        return list(pool.map(one, jobs))


def _roles_in(todo: list[dict[str, Any]], spend: sources.Spend | None) -> tuple[list[PostRole], list[str]]:
    """The role behind each post Claude has read, as far as the budget for reading authors goes."""
    found: list[PostRole] = []
    errors: list[str] = []
    for post in todo:
        if "read" not in post:
            continue
        job, error = _post_role(post, None if errors else spend)
        if error:  # treg failed: the other authors wait for the next pass
            errors.append(error)
        if job is not None:
            found.append((post, job))
    return found, errors


def _place(
    factory: sessionmaker[Session], found: list[PostRole], todo: list[dict[str, Any]], today: date
) -> list[Placed]:
    """Each role where a LinkedIn role would go, what became of each post kept on it, in one transaction. Returns
    where each role went."""
    with factory() as session:
        placed = _apply_jobs(session, [job for _, job in found], today, lambda j: find_company(session, j))
        for (post, _), p in zip(found, placed, strict=True):
            post["company_id"] = p.company_id
            if p.what == "held":
                _skip(post, "the company is parked or rejected")
            elif p.what in ("moved", "tracked"):
                post["outcome"] = "tracked"
            else:
                post.update(outcome="inbox", item_id=p.job["id"][:80])
        by_id = {p["id"]: p for p in todo}
        latest = get_setting(session, "radar_posts", [])
        put_setting(session, "radar_posts", [by_id.get(p.get("id"), p) if isinstance(p, dict) else p for p in latest])
        session.commit()
    return placed


def qualify_posts(
    factory: sessionmaker[Session], cfg: RadarConfig, tools: "Tools", today: date
) -> tuple[dict[str, Any], list[str]]:
    """The hiring posts not checked yet become roles (see `app.radar.posts`): Claude reads the posts it hasn't read,
    treg reads their authors' profiles within `posts_usd`, the company's own job board is checked for the posting, and
    each role that fits goes where a LinkedIn role would. Each post keeps what became of it; one that waits (no budget
    left, or treg failed) is tried again on the next pass. Returns counts for the summary, and errors."""
    out: dict[str, Any] = {"posts_checked": 0, "posts_roles": 0, "posts_usd": 0.0}
    with factory() as session:
        stored = [dict(p) for p in get_setting(session, "radar_posts", []) if isinstance(p, dict) and p.get("id")]
    todo = [p for p in stored if not p.get("outcome")]
    if not todo:
        return out, []
    if tools.reader is None:
        out["posts_unread"] = len(todo)
        return out, []
    read_error = _read_posts(tools.reader, todo)
    spend = sources.Spend(tools.treg, cfg.posts_usd) if tools.treg else None
    found, errors = _roles_in(todo, spend)
    with factory() as session:  # a few roles: an indexed lookup each, not every company read
        untracked = [n for n, (_, job) in enumerate(found) if find_company(session, job) is None]
    for n, job in zip(untracked, _with_boards(tools.web, [found[n][1] for n in untracked]), strict=True):
        found[n] = (found[n][0], job)
    fitting = []
    for post, job in found:
        post.update(company=job["company"], title=job["title"])
        ok, why = judge(job, cfg)
        if ok and job["fit"] < cfg.min_fit:
            ok, why = False, f"not close enough to GTM engineering: {job['title']}"
        if ok:
            fitting.append((post, job))
        else:
            _skip(post, why)
    placed = _place(factory, fitting, todo, today)
    done = [p for p in todo if p.get("outcome")]
    out.update(
        posts_checked=len(done),
        posts_roles=sum(p["outcome"] in ("tracked", "inbox") for p in done),
        posts_usd=round(spend.spent, 3) if spend else 0.0,
        posts_moved=sum(p.what == "moved" for p in placed),
        posts_inbox=sum(p.what == "inbox" for p in placed),
    )
    if waiting := len(todo) - len(done):
        out["posts_waiting"] = waiting
    return out, [e for e in (read_error, *errors) if e]


def _add_posts(summary: dict[str, Any], got: dict[str, Any]) -> None:
    """What the hiring posts came to, in the pass's summary: their roles count with the searches' (new at your
    companies, new in the inbox), and what reading their authors cost with the rest."""
    summary.update(got)
    summary["linkedin_tracked"] += got.get("posts_moved", 0)
    summary["moves_added"] += got.get("posts_moved", 0)
    summary["inbox_new"] += got.get("posts_inbox", 0)
    summary["spent_usd"] = round(summary["spent_usd"] + got["posts_usd"], 2)


def apply_results(
    session: Session, cfg: RadarConfig, checks: dict[str, BoardCheck], found: Searches, today: date
) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "boards_checked": len(checks),
        "tracked_new": 0,
        "moves_added": 0,
        "closed": 0,
        "inbox_new": 0,
        "linkedin_tracked": 0,
    }
    _apply_board_checks(session, cfg, checks, today, summary)
    session.flush()
    _apply_found_jobs(session, found, today, summary)
    park_untouched(session, today, cfg.ttl_days)
    cutoff = datetime.now(UTC) - timedelta(days=INBOX_DAYS)
    for item in session.scalars(select(RadarItem).where(RadarItem.created_at < cutoff)):
        session.delete(item)
    _keep_posts(session, found, summary)
    if meta := found.linkedin.meta:
        summary.update(linkedin_searches=meta["searches"], linkedin_scanned=meta["scanned"], linkedin_kept=meta["kept"])
    if meta := found.ats.meta:
        summary.update(ats_boards=meta["boards"], ats_kept=meta["kept"], ats_sites=meta.get("sites", 0))
    summary["spent_usd"] = round(
        float(found.linkedin.meta.get("spent_usd", 0))
        + float(found.ats.meta.get("charged_usd", 0))
        + float(found.posts.meta.get("charged_usd", 0)),
        2,
    )
    return summary


def describe(summary: dict[str, Any], errors: list[str]) -> str:
    bits = [
        f"{summary['tracked_new'] + summary['linkedin_tracked']} new role(s) at your companies",
        f"{summary['inbox_new']} new in the inbox",
    ]
    if "linkedin_scanned" in summary:
        bits.append(f"LinkedIn: {summary['linkedin_kept']} GTM roles out of {summary['linkedin_scanned']} scanned")
    if "ats_boards" in summary:
        sites = f" and {summary['ats_sites']} job-site results" if summary.get("ats_sites") else ""
        bits.append(f"company job boards: {summary['ats_kept']} GTM roles on {summary['ats_boards']} boards{sites}")
    if "posts_scanned" in summary:
        bits.append(f"hiring posts: {summary['posts_new']} new out of {summary['posts_scanned']} scanned")
    if summary.get("posts_checked"):
        bits.append(f"{summary['posts_roles']} of {summary['posts_checked']} hiring posts checked are open roles")
    if summary.get("posts_unread"):
        bits.append(f"{summary['posts_unread']} hiring posts wait for ANTHROPIC_API_KEY to be read")
    if summary.get("auto_added"):
        bits.insert(1, f"{summary['auto_added']} added to the board with {summary['people_added']} people to write to")
    return "Job radar: " + ", ".join(bits) + (f". {' '.join(errors)}" if errors else "")


@dataclass
class Tools:
    """What a pass talks to; tests swap in fakes."""

    web: boards.Http
    treg: Caller | None
    reader: hiring.Reader | None = None  # Claude, reading hiring posts


@contextmanager
def pass_lock(factory: sessionmaker[Session]) -> Iterator[bool]:
    """Take the advisory lock for one pass; yields whether it was free. The lock belongs to a database connection, so
    one connection holds it for the whole pass and unlocks it: a session would hand its connection back to the pool
    at each commit. That connection autocommits, so no transaction stays open while the pass runs."""
    bind = factory.kw.get("bind")
    if isinstance(bind, Connection):  # tests: every session shares one connection already
        held: AbstractContextManager[Connection] = nullcontext(bind)
    elif isinstance(bind, Engine):
        held = bind.connect().execution_options(isolation_level="AUTOCOMMIT")
    else:
        raise TypeError("the radar needs a session factory bound to an engine")
    with held as conn:
        got = bool(conn.scalar(text("SELECT pg_try_advisory_lock(:k)"), {"k": LOCK_KEY}))
        try:
            yield got
        finally:
            if got:
                conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": LOCK_KEY})


def run_once(
    factory: sessionmaker[Session], settings: Settings, tools: Tools, trigger: str, lookback_days: int | None = None
) -> bool:
    """One full pass. Returns False when another pass holds the lock. `lookback_days` searches LinkedIn and the
    hiring posts that far back this once (a week at most), instead of back to the last good run."""
    with pass_lock(factory) as got:
        if got:
            _run(factory, settings, tools, trigger, lookback_days)
    return got


def _step(factory: sessionmaker[Session], step: str) -> None:
    """Say what the pass is doing, for the Refresh button and the Radar page."""
    with factory() as session:
        status = dict(get_setting(session, "radar_status", {}))
        status["step"] = step
        put_setting(session, "radar_status", status)
        session.commit()


def _looking_back(status: dict[str, Any], days: int | None) -> dict[str, Any]:
    """The status the searches read their window from: as it is, or as if the last good run were `days` ago."""
    if not days:
        return status
    back = (datetime.now(UTC) - timedelta(days=days)).isoformat()
    return {**status, "last_linkedin_at": back, "last_posts_at": back}


def _run(
    factory: sessionmaker[Session], settings: Settings, tools: Tools, trigger: str, lookback_days: int | None = None
) -> None:
    today = datetime.now(settings.tz).date()
    started_at = datetime.now(UTC).isoformat()
    with factory() as session:
        status = dict(get_setting(session, "radar_status", {}))
        attempts = dict(status.get("attempts") or {})
        attempts = {today.isoformat(): attempts.get(today.isoformat(), 0) + 1}
        status.update(
            running=True,
            started_at=started_at,
            trigger=trigger,
            step="checking job boards",
            error="",
            attempts=attempts,
        )
        put_setting(session, "radar_status", status)
        session.commit()
    try:
        with factory() as session:
            cfg = config(session)
            tracked = [
                _company_snapshot(c)
                for c in session.scalars(
                    select(Company).where(
                        Company.stage.not_in(SKIP_STAGES) | (Company.parked_why == ParkedWhy.STALE_ROLE)
                    )
                )
            ]
        checks = check_boards(tools.web, tracked, today, cfg.min_fit)
        if tools.treg:
            _step(factory, "searching LinkedIn and job boards")
        window = _looking_back(status, lookback_days)
        found = search_all(tools.treg, tools.web, cfg, window, today, tools.reader) if tools.treg else Searches()
        with factory() as session:
            summary = apply_results(session, cfg, checks, found, today)
            session.commit()
        errors = list(found.errors)
        if cfg.post_search:
            _step(factory, "reading hiring posts")
            got, post_errors = qualify_posts(factory, cfg, tools, today)
            _add_posts(summary, got)
            errors += post_errors
        if cfg.auto_add:
            _step(factory, "adding new companies and finding people")
            summary.update(auto_add(factory, cfg, tools, today, started_at))
            summary["spent_usd"] = round(summary["spent_usd"] + summary["people_usd"], 2)
        with factory() as session:
            status = dict(get_setting(session, "radar_status", {}))
            status.update(
                running=False,
                step="",
                last_run_at=datetime.now(UTC).isoformat(),
                last_run_date=today.isoformat(),
                summary=summary,
                error=" ".join(errors),
            )
            if tools.treg and not found.errors:
                status["last_linkedin_at"] = started_at
            if found.posts.meta and not found.posts.error:
                status["last_posts_at"] = started_at
            put_setting(session, "radar_status", status)
            record(session, "radar", describe(summary, errors))
            session.commit()
    except Exception as e:
        log.exception("radar pass failed")
        with factory() as session:
            status = dict(get_setting(session, "radar_status", {}))
            status.update(
                running=False,
                step="",
                error=f"{type(e).__name__}: {e}"[:400],
                last_run_at=datetime.now(UTC).isoformat(),
            )
            if attempts.get(today.isoformat(), 0) >= MAX_ATTEMPTS:
                status["last_run_date"] = today.isoformat()  # stop retrying until tomorrow
            put_setting(session, "radar_status", status)
            session.commit()


# ----------------------------------------------------------------------------- the morning schedule


def due(session: Session, settings: Settings) -> bool:
    now = datetime.now(settings.tz)
    status = get_setting(session, "radar_status", {})
    return now.hour >= config(session).hour and status.get("last_run_date") != now.date().isoformat()


def start_scheduler(
    factory: sessionmaker[Session], settings: Settings, make_tools: Callable[[], Tools]
) -> threading.Event:
    """Checks every five minutes; runs once a day after the configured hour. Returns an event that stops it."""
    stop = threading.Event()

    def loop() -> None:
        while not stop.wait(CHECK_EVERY_S):
            try:
                with factory() as session:
                    is_due = due(session, settings)
                if is_due:
                    run_once(factory, settings, make_tools(), "schedule")
            except Exception:
                log.exception("radar scheduler check failed")

    threading.Thread(target=loop, name="job-radar", daemon=True).start()
    return stop


TTL_LAST_RUN = "company_ttl_last_run"


def expire_untouched(factory: sessionmaker[Session], settings: Settings) -> list[str] | None:
    """Run the rolling TTL now, under the radar's lock so it never overlaps a pass. None when a pass holds the lock."""
    with pass_lock(factory) as got:
        if not got:
            return None
        today = datetime.now(settings.tz).date()
        with factory() as session:
            parked = park_untouched(session, today, config(session).ttl_days, settings.tz)
            put_setting(session, TTL_LAST_RUN, today.isoformat())
            session.commit()
        return parked


def start_ttl_scheduler(factory: sessionmaker[Session], settings: Settings) -> threading.Event:
    """Checks now and then every five minutes; runs the TTL once a (local) day. Returns an event that stops it."""
    stop = threading.Event()

    def loop() -> None:
        while True:
            try:
                with factory() as session:
                    ran = get_setting(session, TTL_LAST_RUN, "") == datetime.now(settings.tz).date().isoformat()
                if not ran:
                    expire_untouched(factory, settings)
            except Exception:
                log.exception("company TTL check failed")
            if stop.wait(CHECK_EVERY_S):
                return

    threading.Thread(target=loop, name="company-ttl", daemon=True).start()
    return stop


def default_tools(settings: Settings) -> Tools:
    token = settings.treg_token.get_secret_value().strip() if settings.treg_token else ""
    key = settings.anthropic_api_key.get_secret_value().strip() if settings.anthropic_api_key else ""
    return Tools(
        web=boards.Web(),
        treg=Treg(token) if token else None,
        reader=hiring.PostReader(key, settings.radar_post_model) if key else None,
    )


def direct_posting(postings: list[boards.Posting], title: str, link: str) -> boards.Posting | None:
    """The board posting an Apply move is for: the one its link already points to, or else the board's only posting
    with this title. With several (the same role in two cities) and nothing to tell them apart, the move keeps its
    link rather than point at a guess."""
    t = norm(title)
    named = [
        p for p in postings if "linkedin.com" not in p["url"] and t and (norm(p["title"]) in t or t in norm(p["title"]))
    ]
    linked = next((p for p in named if hiring.same_posting(p["url"], link)), None)
    return linked or (named[0] if len(named) == 1 else None)


def find_board_for(
    factory: sessionmaker[Session], web: boards.Http, company_id: str, title: str, move_id: str, today: date
) -> None:
    """After a radar role is added for a new company: find its own job board, so the Apply move can point at the
    direct posting instead of LinkedIn."""
    with factory() as session:
        c = session.get(Company, company_id)
        if c is None:
            return
        name, domain, job_url = c.name, company_domain(c.domain or c.website or ""), c.job_url or ""
    found = boards.find_jobs(web, name, domain, job_url, title)
    if not found.board:
        return
    with factory() as session:
        c = session.get(Company, company_id)
        if c is None:
            return
        earlier = (c.research.get("jobs") or {}).get("postings") or []
        known = {p["url"] for p in found.postings}
        found.postings += [p for p in earlier if p["url"] not in known]
        first_seen = {p["url"]: p.get("first_seen", "") for p in earlier}
        c.research = {**c.research, "jobs": found.as_jobs([p["url"] for p in earlier], first_seen, today)}
        move = session.get(Move, move_id)
        direct = direct_posting(found.postings, title, (move.url or "") if move is not None else "")
        if direct and move is not None and move.status is MoveStatus.OPEN:
            move.url = web_url(direct["url"]) or move.url
            move.notes = f"Direct link on their {found.board['ats'].title()} board. {move.notes}".strip()
        record(session, "research", f"{c.name}: job board found ({found.board['ats']})", company_id=c.id)
        session.commit()
