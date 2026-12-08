"""Stand-ins for the network in radar tests (treg itself is faked in treg_fakes). Every board, company and job here is
made up."""

from datetime import UTC, datetime, timedelta
from typing import Any

from app.radar.posts import PostVerdict, ReadError


class FakeWeb:
    """Answers board API URLs from a dict; anything else is a 404."""

    def __init__(self, json_by_url: dict[str, Any] | None = None, text_by_url: dict[str, str] | None = None) -> None:
        self.json_by_url = json_by_url or {}
        self.text_by_url = text_by_url or {}
        self.asked: list[str] = []

    def json(self, url: str) -> Any:
        self.asked.append(url)
        if url not in self.json_by_url:
            raise LookupError(f"404 {url}")
        return self.json_by_url[url]

    def text(self, url: str) -> str:
        self.asked.append(url)
        if url not in self.text_by_url:
            raise LookupError(f"404 {url}")
        return self.text_by_url[url]


def ashby(slug: str, *jobs: dict[str, Any]) -> dict[str, Any]:
    return {f"https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=true": {"jobs": list(jobs)}}


def ashby_job(
    title: str, job_id: str, location: str = "Remote", posted: str = "2026-10-25", **extra: Any
) -> dict[str, Any]:
    return {
        "title": title,
        "jobUrl": f"https://jobs.ashbyhq.com/acme/{job_id}",
        "location": location,
        "publishedAt": f"{posted}T00:00:00Z",
        "descriptionPlain": "Join acme.example to build our GTM systems.",
        **extra,
    }


def linkedin_item(
    job_id: str, title: str, company: str, location: str = "United States (Remote)", **extra: Any
) -> dict[str, Any]:
    """A job as LinkedIn's search lists it, posted an hour ago."""
    slug = company.lower().replace(" ", "-")
    return {
        "id": job_id,
        "url": f"https://www.linkedin.com/jobs/view/{job_id}",
        "title": title,
        "postedDate": (datetime.now(UTC) - timedelta(hours=1)).isoformat(),
        "company": {"name": company, "universalName": slug, "linkedinUrl": f"https://www.linkedin.com/company/{slug}"},
        "location": {"linkedinText": location},
        **extra,
    }


def job_details(**by_id: dict[str, Any]) -> Any:
    """Full postings by job ID; any other job gets a plain remote posting."""

    def reply(query: dict[str, Any], _body: Any) -> dict[str, Any]:
        job_id = str(query.get("jobId"))
        element = {
            "id": job_id,
            "descriptionText": "Remote role building GTM automation.",
            "applicants": 12,
            "salary": {"text": None, "min": None, "max": None},
            "applyMethod": {"companyApplyUrl": f"https://jobs.example/{job_id}"},
        }
        return {"element": {**element, **by_id.get(job_id, {})}}

    return reply


def verdict(**kw: Any) -> dict[str, Any]:
    """Claude's verdict on a hiring post: an opening at the author's own company unless `kw` says otherwise."""
    return {
        "opening": True,
        "own_company": True,
        "company": "",
        "title": "GTM Engineer",
        "location": "Remote (North America)",
        "pay": "",
        "job_url": "",
        "author_role": "hiring manager",
        "reason": "hiring for their team",
        **kw,
    }


class FakeReader:
    """Claude, faked: a verdict for each hiring post by its id, and for each job-site search result by its link. A
    post or result it has no verdict for is skipped, as Claude may skip one."""

    def __init__(
        self,
        posts: dict[str, dict[str, Any]] | None = None,
        hits: dict[str, dict[str, Any]] | None = None,
        *,
        fail: bool = False,
    ) -> None:
        self.posts = posts or {}
        self.hits = hits or {}
        self.fail = fail
        self.read_calls: list[list[str]] = []
        self.hit_calls: list[list[str]] = []

    def read(self, posts: list[dict[str, Any]]) -> dict[int, PostVerdict]:
        self.read_calls.append([p["id"] for p in posts])
        if self.fail:
            raise ReadError("Claude couldn't read the hiring posts: APIConnectionError")
        return {n: PostVerdict(i=n, **self.posts[p["id"]]) for n, p in enumerate(posts) if p["id"] in self.posts}

    def read_hits(self, hits: list[dict[str, str]]) -> dict[int, dict[str, Any]]:
        self.hit_calls.append([h["url"] for h in hits])
        if self.fail:
            raise ReadError("Claude couldn't read the job search results: APIConnectionError")
        return {n: self.hits[h["url"]] for n, h in enumerate(hits) if h["url"] in self.hits}


def linkedin_post(
    post_id: str,
    author: str,
    *,
    headline: str = "Head of Growth",
    author_url: str = "",
    text: str = "We're hiring a GTM engineer to build our outbound engine. DM me.",
) -> dict[str, Any]:
    """A post as LinkedIn's post search lists it, posted today."""
    slug = author.lower().replace(" ", "-")
    return {
        "id": post_id,
        "linkedinUrl": f"https://www.linkedin.com/posts/{slug}_activity-{post_id}",
        "content": text,
        "postedAt": {"date": datetime.now(UTC).isoformat()},
        "author": {
            "name": author,
            "info": headline,
            "linkedinUrl": author_url or f"https://www.linkedin.com/in/{slug}",
        },
    }


def profile(name: str, company: str, title: str = "Head of Growth") -> dict[str, Any]:
    """A LinkedIn profile as treg's profile reader returns it."""
    first, _, last = name.partition(" ")
    slug = company.lower().replace(" ", "-")
    position = {
        "position": title,
        "companyName": company,
        "companyLinkedinUrl": f"https://www.linkedin.com/company/{slug}",
    }
    return {
        "element": {
            "id": f"ACoAA{name.replace(' ', '')}",
            "publicIdentifier": name.lower().replace(" ", "-"),
            "firstName": first,
            "lastName": last,
            "headline": f"{title} at {company}",
            "location": {"countryCode": "US"},
            "currentPosition": [position] if company else [],
        }
    }
