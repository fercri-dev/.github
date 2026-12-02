"""Pure rules for the two branches. Dependency class and product impact are independent."""
import re
from dataclasses import dataclass

LEVELS = ("patch", "minor", "major")
CONVENTIONAL = re.compile(r"^(feat|fix|content|style|refactor|perf|docs|test|build|ci|chore|revert)(?:\([^)\n]+\))?(!)?: .+")
VERSION = re.compile(r"^v(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
SYNC = re.compile(r"^sync/main-(\d+)-([0-9a-f]{40})$")


class Hold(Exception):
    """An observable condition that must be resolved before merging."""


RENOVATE = "renovate[bot]"


@dataclass(frozen=True)
class Change:
    kind: str
    dependency: str | None
    level: str
    automatic: bool = False

    def validate_title(self, title):
        title_level = impact(title)
        if self.kind != "promotion" and title_level != self.level:
            raise Hold(f"Squash title declares {title_level}. Expected release:{self.level}")

    def receipt(self, number, base):
        return f"PR #{number} base {base} release:{self.level} dependency:{self.dependency or 'none'}"


def release_label(pr):
    labels = [x["name"].removeprefix("release:") for x in pr["labels"] if x["name"].startswith("release:")]
    if len(labels) != 1 or labels[0] not in LEVELS:
        raise Hold(f"Resolve the product release label on PR #{pr['number']}")
    return labels[0]


def receipt_levels(description, number, base=None):
    match = re.fullmatch(r"PR #(\d+) base ([a-f0-9]{40}) release:(patch|minor|major) dependency:(none|patch|minor|major)", description)
    if not match or int(match[1]) != int(number) or (base is not None and match[2] != base):
        raise Hold(f"No matching delivery approval for PR #{number}")
    return match[3], None if match[4] == "none" else match[4]


def branch_pushers(rows, reference, head):
    """Walk server-side ref updates backwards, stopping at this branch's creation."""
    actors = set()
    for row in rows:
        actor = (row.get("actor") or row.get("pusher") or {}).get("login")
        if row.get("ref") != reference or row.get("after") != head or not actor:
            break
        actors.add(actor.lower())
        head = row.get("before")
        if head == "0" * 40 or row.get("activity_type") == "branch_creation":
            return actors
    raise Hold("Waiting for GitHub to attest the push history of this branch")


def renovate_signed(commit):
    verification = commit["commit"].get("verification") or {}
    return (verification.get("verified") is True and verification.get("reason") == "valid"
            and (commit.get("author") or {}).get("login") == RENOVATE
            and (commit.get("committer") or {}).get("login") in {RENOVATE, "web-flow"})


def highest(levels):
    return max(levels, key=LEVELS.index)


def impact(message):
    title, _, body = message.partition("\n")
    header = CONVENTIONAL.fullmatch(title)
    if not header:
        raise Hold(f"Use a Conventional Commit for {title[:75]!r}")
    if header[2] or re.search(r"^BREAKING[ -]CHANGE: \S", body, re.M):
        return "major"
    return "minor" if header[1] == "feat" else "patch"


def next_tag(tag, level):
    match = VERSION.fullmatch(tag)
    if not match:
        raise ValueError(f"Invalid release tag {tag}")
    parts = list(map(int, match.groups()))
    index = 2 - LEVELS.index(level)
    parts[index] += 1
    parts[index + 1:] = [0] * (2 - index)
    return "v" + ".".join(map(str, parts))


def dependency(pr):
    if pr["user"]["login"] != RENOVATE:
        return None
    # Renovate sets both the branch prefix and label when it creates the PR.
    match = re.match(r"^renovate/(patch|minor|major)-", pr["head"]["ref"])
    classes = {label["name"] for label in pr["labels"] if label["name"].startswith("dependency:")}
    if not match or classes != {"dependency:" + match[1]}:
        raise Hold("Refresh this PR with the shared Renovate configuration")
    return match[1]


def review_state(change, reviews, head, authors, agents, humans):
    if agents & humans:
        raise Hold("The configured agent and human reviewer lists overlap")
    latest = {}
    for review in sorted(reviews, key=lambda r: (r.get("submitted_at") or "", r["id"])):
        user = review["user"]["login"].lower()
        if review["state"] in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}:
            latest[user] = review
    if any(r["state"] == "CHANGES_REQUESTED" for r in latest.values()):
        raise Hold("Resolve the outstanding review and request a new review")
    if change.automatic:
        return None
    approved = {u: (r["submitted_at"], r["id"]) for u, r in latest.items()
                if r["state"] == "APPROVED" and r["commit_id"] == head and u not in authors}
    agent_votes = [time for u, time in approved.items() if u in agents]
    if change.kind != "promotion" and not agent_votes:
        return "agent"
    if change.kind == "promotion" or change.dependency == "major":
        if not any(u in humans and (change.kind == "promotion" or time > min(agent_votes))
                   for u, time in approved.items()):
            return "human"
    return None


def choose_main(ready, previous):
    # Revoke the old permit before granting a different one. Two simultaneous green
    # patches could otherwise both enter main before the first one is backported.
    return next((number for number in sorted(ready) if number in previous), min(ready, default=None))
