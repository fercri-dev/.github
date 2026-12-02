"""The GitHub and Dokploy operations used by the delivery controller."""
import json
import os
import re
import subprocess
from dataclasses import dataclass
from functools import cache
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from policy import Hold, RENOVATE, branch_pushers, renovate_signed


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None  # Never forward a credential to a redirect target.


def request(url, headers, *, method="GET", body=None, missing=False):
    data = None if body is None else json.dumps(body).encode()
    req = Request(url, data=data, method=method, headers=headers)
    try:
        with build_opener(NoRedirect).open(req, timeout=25) as response:
            payload = response.read()
            return json.loads(payload) if payload else None
    except HTTPError as exc:
        if missing and exc.code == 404:
            return None
        raise RuntimeError(f"{method} {req.host}{req.selector.split('?')[0]} returned HTTP {exc.code}") from None


def git(*args, cwd=None, check=True):
    return subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *args], cwd=cwd,
                          text=True, capture_output=True, check=check)


@dataclass(frozen=True)
class Contributions:
    actors: frozenset[str]
    pushers: frozenset[str]
    renovate_only: bool


def required_checks_pass(checks, own_status, expected):
    if not any(row["name"] == own_status for row in checks):
        raise Hold(f"Require {own_status} from the delivery app in branch protection")
    green = set()
    for check in checks:
        name = check["name"]
        if name == own_status:
            continue
        if name in expected:
            if check["workflow"] == expected[name] and check["state"] == "SUCCESS":
                green.add(name)
            else:
                raise Hold(f"Waiting for required PR check {name}")
        elif check["bucket"] not in {"pass", "skipping"}:
            raise Hold(f"Waiting for required PR check {name}")
    missing = expected.keys() - green
    if missing:
        raise Hold("Waiting for required PR checks: " + ", ".join(sorted(missing)))


THREADS_QUERY = """
query($owner: String!, $repo: String!, $number: Int!, $after: String) {
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $number) {
      headRefOid
      reviewThreads(first: 100, after: $after) {
        nodes { isResolved }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}
"""


class GitHub:
    def __init__(self, checks):
        self.expected_checks = checks
        self.repo = os.environ["GITHUB_REPOSITORY"]
        self.headers = {"Authorization": "Bearer " + os.environ["GH_TOKEN"],
                        "Accept": "application/vnd.github+json", "Content-Type": "application/json"}
        self.base = f"https://api.github.com/repos/{self.repo}/"
        self.owner = self.repo.split("/")[0]

    def api(self, path, **kwargs):
        return request(self.base + path, self.headers, **kwargs)

    def pages(self, path, **params):
        rows = []
        for page in range(1, 10001):
            query = urlencode(dict(params, per_page=100, page=page))
            batch = self.api(f"{path}?{query}")
            rows.extend(batch)
            if len(batch) < 100:
                return rows
        raise RuntimeError("Pagination did not finish")

    @cache
    def contributions(self, number, branch, base, head):
        ref = "refs/heads/" + branch
        path = f"repos/{self.repo}/activity?" + urlencode(dict(ref=ref, direction="desc", time_period="year", per_page=100))
        # This endpoint uses Link cursors. gh follows them and emits one JSON object per line.
        result = subprocess.run(["gh", "api", "--paginate", path, "--jq", ".[] | @json"],
                                text=True, capture_output=True, check=True)
        pushers = branch_pushers((json.loads(line) for line in result.stdout.splitlines()), ref, head)
        actors = set(pushers)
        expected = git("rev-list", head, "^" + base).stdout.split()
        if not expected:
            raise Hold("The PR has no change commits")
        returned = {c["sha"]: c for c in self.pages(f"pulls/{number}/commits")}
        renovate_only = pushers == {RENOVATE}
        for oid in expected:
            # GitHub caps the PR commits endpoint at 250; cover the entire pinned git range.
            commit = returned.get(oid) or self.api("commits/" + oid)
            if commit["sha"] != oid:
                raise Hold("Could not verify the PR commit list")
            for key in ("author", "committer"):
                login = (commit.get(key) or {}).get("login")
                if login:
                    actors.add(login.lower())
            renovate_only = renovate_only and renovate_signed(commit)
        return Contributions(frozenset(actors), frozenset(pushers), renovate_only)

    def main_requirements(self, pr):
        n = pr["number"]
        args = ["gh", "pr", "checks", str(n), "--repo", self.repo, "--required", "--json", "name,state,bucket,workflow"]
        checks = subprocess.run(args, text=True, capture_output=True)
        if checks.returncode not in (0, 1, 8) or not checks.stdout.strip():
            raise Hold('Unable to verify required checks on this branch')
        required_checks_pass(json.loads(checks.stdout), 'delivery/' + pr['base']['ref'], self.expected_checks)
        variables = dict(owner=self.owner, repo=self.repo.split("/", 1)[1], number=n, after=None)
        while True:
            result = request("https://api.github.com/graphql", self.headers, method="POST",
                             body={"query": THREADS_QUERY, "variables": variables})
            if result.get("errors"):
                raise Hold("GitHub could not verify the review threads")
            current = ((result.get("data") or {}).get("repository") or {}).get("pullRequest")
            if not current or current["headRefOid"] != pr["head"]["sha"]:
                raise Hold("The PR head changed during verification")
            threads = current["reviewThreads"]
            if any(not t["isResolved"] for t in threads["nodes"]):
                raise Hold("Resolve the outstanding review conversations")
            if not threads["pageInfo"]["hasNextPage"]:
                return
            variables["after"] = threads["pageInfo"]["endCursor"]

    def labels(self, pr, prefix, wanted, *, replace=False):
        names = {x["name"] for x in pr["labels"] if x["name"].startswith(prefix)}
        label = prefix + wanted
        if names == {label}:
            return
        if names and not replace:
            raise Hold(f"Resolve the label mismatch. Expected {label}")
        path = f'issues/{pr["number"]}/labels'
        for old in names - {label}:
            self.api(f"{path}/{quote(old, safe='')}", method="DELETE")
        self.api(path, method="POST", body={"labels": [label]})
        pr["labels"] = [x for x in pr["labels"] if not x["name"].startswith(prefix)] + [{"name": label}]

    def pulls(self, base, head=None, state="open"):
        params = dict(base=base, state=state)
        if head:
            params["head"] = self.owner + ":" + head
        return self.pages("pulls", **params)

    def open_pr(self, base, head, title, body):
        return self.api("pulls", method="POST", body=dict(base=base, head=head, title=title, body=body))

    def latest_status(self, sha, context, actor):
        # The individual statuses include the creator. GitHub lists newest first.
        for status in self.pages(f"commits/{sha}/statuses"):
            if status["context"] == context and (status.get("creator") or {}).get("login") == actor:
                return status
        return {}

    def status(self, sha, context, state, description, existing):
        description = " ".join(description.split())[:140]
        old = existing
        if (old.get("state"), old.get("description")) == (state, description):
            return
        self.api("statuses/" + sha, method="POST", body={
            "context": context, "state": state, "description": description,
            "target_url": f'https://github.com/{self.repo}/actions/runs/{os.environ["GITHUB_RUN_ID"]}'})

    def automerge(self, pr, enable):
        args = ["gh", "pr", "merge", str(pr["number"]), "--repo", self.repo]
        if enable:
            args += ["--auto", "--squash", "--match-head-commit", pr["head"]["sha"]]
        else:
            args += ["--disable-auto"]
        subprocess.run(args, check=True)


def deployed(compose_id):
    root, key = os.getenv("DOKPLOY_URL", "").rstrip("/"), os.getenv("DOKPLOY_READ_KEY")
    if not root.startswith("https://") or not key or not compose_id:
        raise Hold("Dokploy deployment data is not configured")
    try:
        rows = request(root + "/api/deployment.allByType?" + urlencode({"type": "compose", "id": compose_id}),
                       {"x-api-key": key})
    except (RuntimeError, URLError, TimeoutError) as exc:
        raise Hold("Dokploy deployment data is unavailable") from exc
    done = [row for row in rows if row["status"] == "done"]
    if not done:
        raise Hold("Dokploy has no successful deployment")
    last = max(done, key=lambda r: r.get("finishedAt") or r["createdAt"])
    match = re.search(r"\bCommit:\s*([0-9a-f]{40})\b", last.get("description") or "")
    if not match:
        raise Hold("The latest successful Dokploy deployment has no recorded commit")
    return match[1]
