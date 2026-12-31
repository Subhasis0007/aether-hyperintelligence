"""Read-only GitHub PR health reporting, without managing credentials."""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from datetime import date
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener


LOGIN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}$")
REPO = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+$")
SHA = re.compile(r"^[a-f0-9]{40}$", re.IGNORECASE)


def decode_pages(stream: str) -> list:
    """Decode consecutive JSON objects/arrays emitted by gh api --paginate."""
    decoder = json.JSONDecoder()
    pages = []
    index = 0
    while index < len(stream):
        while index < len(stream) and stream[index].isspace():
            index += 1
        if index == len(stream):
            break
        page, index = decoder.raw_decode(stream, index)
        if not isinstance(page, (dict, list)):
            raise ValueError("Expected JSON object or array page")
        pages.append(page)
    if not pages:
        raise ValueError("GitHub returned no JSON pages")
    return pages


def gh_pages(endpoint: str, **params) -> list:
    """Use gh's existing authentication; explicitly issue GET requests only."""
    if not shutil.which("gh"):
        raise RuntimeError("GitHub CLI (gh) is not installed")
    query = urlencode({"per_page": 100, **params})
    result = subprocess.run(
        ["gh", "api", "--hostname", "github.com", "--method", "GET",
         "--paginate", f"{endpoint}?{query}"],
        capture_output=True, text=True, check=False, timeout=120,
    )
    if result.returncode:
        # Avoid emitting raw CLI errors that might contain sensitive details.
        raise RuntimeError(f"GitHub GET failed for {endpoint}; check gh auth, access or rate limits")
    return decode_pages(result.stdout)


class NoRedirect(HTTPRedirectHandler):
    """Do not follow redirects, including redirects outside GitHub."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class PublicTransport:
    """Bounded, unauthenticated REST GET access to public GitHub metadata."""

    def __init__(self, budget: int = 30):
        self.remaining = budget
        self.opener = build_opener(NoRedirect())

    @staticmethod
    def validate_url(url: str) -> None:
        parts = urlsplit(url)
        if (parts.scheme != "https" or parts.netloc != "api.github.com"
                or parts.fragment or not parts.path.startswith(("/repos/", "/repositories/", "/search/"))):
            raise ValueError("Unexpected GitHub API pagination URL")

    def pages(self, endpoint: str, **params) -> list:
        query = urlencode({"per_page": 100, **params})
        url = f"https://api.github.com/{endpoint}?{query}"
        pages = []
        seen = set()
        while url:
            self.validate_url(url)
            if url in seen or self.remaining <= 0:
                raise RuntimeError("Public API page budget exhausted or pagination repeated; narrow the report")
            seen.add(url)
            self.remaining -= 1
            request = Request(url, headers={
                "User-Agent": "aether-oss-pr-health/1",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            }, method="GET")
            try:
                with self.opener.open(request, timeout=20) as response:
                    page = json.load(response)
                    link = response.headers.get("Link", "")
                    quota = response.headers.get("X-RateLimit-Remaining")
            except HTTPError as exc:
                raise RuntimeError(f"Public GitHub GET failed (HTTP {exc.code}); stop and check rate/access limits") from exc
            except URLError as exc:
                raise RuntimeError("Public GitHub GET failed; check network access") from exc
            if not isinstance(page, (dict, list)):
                raise ValueError("Expected GitHub JSON object or array")
            pages.append(page)
            if quota == "0":
                self.remaining = 0
            next_links = re.findall(r'<([^>]+)>\s*;\s*rel="next"', link)
            if len(next_links) > 1:
                raise ValueError("Ambiguous GitHub next-page links")
            url = next_links[0] if next_links else ""
        return pages


def flatten(pages: list, key: str | None = None) -> list:
    return [item for page in pages for item in (page[key] if key else page)]


def valid_repo(repo: str) -> bool:
    return bool(REPO.fullmatch(repo)) and repo.split("/")[-1] not in {".", ".."}


def iso_date(value: str) -> str:
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ValueError("Date must use YYYY-MM-DD")
    return date.fromisoformat(value).isoformat()


def created_query(start: str | None, end: str | None) -> str:
    if start:
        start = iso_date(start)
    if end:
        end = iso_date(end)
    if start and end:
        if start > end:
            raise ValueError("Created date start must be on or before end")
        return f" created:{start}..{end}"
    if start:
        return f" created:>={start}"
    if end:
        return f" created:<={end}"
    return ""


def fetch(author: str, created_from: str | None = None, created_to: str | None = None,
          repo_filter: str | None = None, public: bool = False) -> dict:
    window = created_query(created_from, created_to)
    if repo_filter and not valid_repo(repo_filter):
        raise ValueError("Invalid repository filter; use owner/name")
    if public and not repo_filter:
        if not (created_from and created_to and
                (date.fromisoformat(created_to) - date.fromisoformat(created_from)).days <= 30):
            raise ValueError("Public mode requires --repo or an inclusive creation window of at most 31 days")
    read_pages = PublicTransport().pages if public else gh_pages
    repo_query = f" repo:{repo_filter}" if repo_filter else ""
    pages = read_pages("search/issues", q=f"is:pr is:public author:{author} -user:{author}{window}{repo_query}")
    hits = flatten(pages, "items")
    count = pages[0]["total_count"] if pages else 0
    if count > 1000 or any(p.get("incomplete_results") for p in pages) or len(hits) != count:
        raise RuntimeError("GitHub search incomplete (search is capped at 1000); use --created-from/--created-to or a complete fixture")
    records = []
    for hit in hits:
        prefix = "https://api.github.com/repos/"
        repo = hit["repository_url"].removeprefix(prefix)
        if not hit["repository_url"].startswith(prefix) or not valid_repo(repo):
            raise ValueError("Invalid repository in search result")
        if repo_filter and repo.casefold() != repo_filter.casefold():
            raise ValueError("Search result outside requested repository")
        number = hit["number"]
        if type(number) is not int or number < 1:
            raise ValueError("Invalid PR number")
        path = f"repos/{repo}/pulls/{number}"
        detail = read_pages(path)
        if len(detail) != 1 or not isinstance(detail[0], dict):
            raise ValueError("Expected one PR detail object")
        pr = detail[0]
        record = {"pr": pr, "check_runs": [], "statuses": [], "reviews": []}
        if pr["state"] == "open":
            head = pr["head"]["sha"]
            if not SHA.fullmatch(head):
                raise ValueError("Invalid PR head SHA")
            commit = f"repos/{repo}/commits/{head}"
            record["check_runs"] = flatten(read_pages(f"{commit}/check-runs", filter="latest"), "check_runs")
            record["statuses"] = flatten(read_pages(f"{commit}/statuses"))
            record["reviews"] = flatten(read_pages(f"{path}/reviews"))
            # A push during inspection makes the snapshot stale instead of green.
            latest = read_pages(path)[0]
            if latest["head"]["sha"] != head or latest["state"] != "open":
                raise RuntimeError(f"{repo}#{number} changed during inspection; rerun for a coherent snapshot")
        records.append(record)
    return {"author": author, "complete": True, "records": records,
            "created_from": created_from, "created_to": created_to, "repository": repo_filter,
            "transport": "public-rest" if public else "gh"}


def health(record: dict) -> dict:
    pr = record["pr"]
    head = pr["head"]["sha"]
    checks = [c for c in record["check_runs"] if c["head_sha"] == head]
    # GitHub commit status responses are newest-first; retain one per context.
    statuses = {}
    for status in record["statuses"]:
        statuses.setdefault(status["context"], status["state"])
    checks = [(c["name"], c.get("conclusion") if c["status"] == "completed" else "pending")
              for c in checks]
    checks += list(statuses.items())
    changes = []
    authorization = []
    pending = []
    unknown = []
    for name, result in checks:
        if result in {"failure", "error", "timed_out", "startup_failure", "stale"}:
            changes.append(name)
        elif result == "action_required":
            authorization.append(name)
        elif result in {"pending", "queued", "in_progress"}:
            pending.append(name)
        elif result not in {"success", "neutral", "skipped"}:
            unknown.append(name)
    reviews = {}
    # Only submitted decisive review states replace a reviewer's decision.
    for review in sorted(record["reviews"], key=lambda x: (x.get("submitted_at") or "", x["id"])):
        if review.get("state") in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}:
            reviews[review["user"]["login"]] = review
    current_reviews = {"approved": [], "changes_requested": [], "older_head": []}
    for reviewer, review in reviews.items():
        if review["state"] == "DISMISSED":
            continue
        if review.get("commit_id") != head:
            current_reviews["older_head"].append(reviewer)
        elif review["state"] == "APPROVED":
            current_reviews["approved"].append(reviewer)
        else:
            current_reviews["changes_requested"].append(reviewer)
    return {
        "head": head, "check_count": len(checks),
        "failures_needing_investigation": changes,
        "authorization_or_attention_required": authorization,
        "pending_checks": pending, "unknown_checks": unknown,
        "reviews": current_reviews,
        "requested_reviewers": [x["login"] for x in pr.get("requested_reviewers", [])],
        "requested_teams": [x["slug"] for x in pr.get("requested_teams", [])],
        "mergeable": pr.get("mergeable"), "draft": pr.get("draft", False),
    }


def summarize(snapshot: dict, excluded: list[str]) -> dict:
    author = snapshot["author"]
    excluded_owners = {author.casefold(), *(x.casefold() for x in excluded)}
    rows = []
    counts = {"merged": 0, "closed_unmerged": 0, "open": 0}
    seen = set()
    excluded_count = 0
    for record in snapshot["records"]:
        pr = record["pr"]
        repo = pr["base"]["repo"]
        identity = (repo["full_name"].casefold(), pr["number"])
        if identity in seen:
            raise ValueError("Duplicate PR record")
        seen.add(identity)
        if pr["user"]["login"].casefold() != author.casefold():
            raise ValueError("Snapshot contains a PR by a different author")
        if repo["owner"]["login"].casefold() in excluded_owners or repo["fork"] or repo["private"]:
            excluded_count += 1
            continue
        if pr["state"] == "open" and not pr.get("merged_at"):
            state = "open"
        elif pr["state"] == "closed":
            state = "merged" if pr.get("merged_at") else "closed_unmerged"
        else:
            raise ValueError("Inconsistent PR state")
        counts[state] += 1
        row = {"url": pr["html_url"], "title": pr["title"], "state": state}
        if state == "open":
            row["health"] = health(record)
        rows.append(row)
    return {"author": author, "complete": snapshot["complete"] is True,
            "scope": "public external non-fork base repositories; not proof of independent ownership",
            "created_from": snapshot.get("created_from"), "created_to": snapshot.get("created_to"),
            "repository": snapshot.get("repository"), "transport": snapshot.get("transport", "fixture"),
            "excluded_count": excluded_count, "counts": counts, "pull_requests": rows}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--author", help="Read GitHub public PR metadata using authenticated gh CLI")
    source.add_argument("--fixture", type=Path, help="Local snapshot JSON (no network)")
    parser.add_argument("--public", action="store_true", help="Use bounded unauthenticated public REST GET instead of gh")
    parser.add_argument("--repo", help="Restrict search to owner/name")
    parser.add_argument("--created-from", help="Inclusive PR creation start date (YYYY-MM-DD, UTC)")
    parser.add_argument("--created-to", help="Inclusive PR creation end date (YYYY-MM-DD, UTC)")
    parser.add_argument("--exclude-owner", action="append", default=[], help="Exclude another owner (e.g. your organization)")
    args = parser.parse_args(argv)
    try:
        if args.author and not LOGIN.fullmatch(args.author):
            raise ValueError("Invalid GitHub login")
        if args.fixture and (args.created_from or args.created_to or args.public or args.repo):
            raise ValueError("Date bounds apply only to --author; --public and --repo also require --author")
        snapshot = (fetch(args.author, args.created_from, args.created_to, args.repo, args.public) if args.author
                    else json.loads(args.fixture.read_text()))
        report = summarize(snapshot, args.exclude_owner)
        print(json.dumps(report, indent=2))
        return 0 if report["complete"] else 2
    except (ValueError, KeyError, TypeError, OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        print(f"Could not produce a complete report: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
