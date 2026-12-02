"""Publish merged PRs in first-parent order and reconcile their individual backports."""
import json
import os
import re
import tempfile
from functools import cache

from platform_api import deployed, git
from policy import Change, review_state, Hold, LEVELS, RENOVATE, SYNC, VERSION, highest, impact, next_tag, receipt_levels

from settings import Settings

MARKER = "<!-- repository-delivery "


def release_record(release, commit):
    # Notes can include PR titles. Only the controller's trailing record is metadata.
    last_line = (release.get("body") or "").rstrip().split("\n")[-1]
    match = re.fullmatch(re.escape(MARKER) + r"(\{.*\}) -->", last_line)
    if not match or release["draft"] or release["prerelease"]:
        raise Hold(f"Inspect the release record for {commit[:12]}")
    try:
        record = json.loads(match[1])
    except ValueError as exc:
        raise Hold(f"Invalid release record for {commit[:12]}") from exc
    if (record.get("sha") != commit or record.get("impact") not in LEVELS
            or "dependency" not in record or record["dependency"] not in (None, *LEVELS)
            or not isinstance(record.get("promotion"), bool)
            or not isinstance(record.get("number"), int)):
        raise Hold(f"Invalid release record for {commit[:12]}")
    return record


def sha(ref):
    return git("rev-parse", "--verify", ref).stdout.strip()


def ancestors(base, tip):
    return git("rev-list", "--first-parent", "--reverse", tip, "^" + base).stdout.split()


def source_tree(source, onto):
    # This three-way merge uses only the source commit's single-parent delta.
    test = git("merge-tree", "--write-tree", "--merge-base=" + source + "^", onto, source, check=False)
    if test.returncode not in (0, 1):
        raise RuntimeError("git merge-tree failed: " + test.stderr)
    return test.stdout.splitlines()[0] if test.returncode == 0 else None


def sync_ref(number, commit):
    return f"sync/main-{number}-{commit}"


def version_on(commit):
    tags = [t for t in git("tag", "--points-at", commit).stdout.split() if VERSION.fullmatch(t)]
    if len(tags) > 1:
        raise Hold(f"Multiple version tags point at {commit}")
    return tags[0] if tags else None


class History:
    def __init__(self, gh, settings=None):
        self.gh = gh
        self.settings = settings or Settings()
        self.versioned = self.settings.profile != "compose"
        self.main, self.dev = sha("origin/main"), sha("origin/dev")
        self.base = os.environ.get("DELIVERY_BASE_SHA", "")
        if not self.base:
            activation = git('log', '--first-parent', '--reverse', '--diff-filter=A', '--format=%H',
                             self.main, '--', '.github/delivery.json').stdout.split()
            if activation:
                self.base = sha(activation[0] + '^1')
        if not re.fullmatch(r"[a-f0-9]{40}", self.base) or self.base not in git(
                "rev-list", "--first-parent", self.main).stdout.split():
            raise Hold("Could not identify policy activation on main. Set DELIVERY_BASE_SHA to the last pre-policy main commit")
        self.version = None
        if self.versioned:
            tags = [t for t in git("tag", "--merged", self.base).stdout.split() if VERSION.fullmatch(t)]
            self.version = max(tags, key=lambda t: tuple(map(int, VERSION.fullmatch(t).groups())), default="v0.0.0")
        self.published = {}

    @cache
    def merged_pr(self, commit, base):
        rows = self.gh.pages(f"commits/{commit}/pulls")
        match = [p for p in rows if p.get("merged_at") and p["base"]["ref"] == base
                 and p.get("merge_commit_sha") == commit and p["base"]["repo"]["full_name"] == self.gh.repo]
        if len(match) != 1:
            raise Hold(f"Expected one merged PR to {base} for {commit[:12]}")
        return match[0]

    def product(self, pr):
        # The git range has no REST endpoint's 250-commit cap. Ignore merge commits
        # that only update the topic from its base, as the PR title also has its own check.
        base, head = pr["base"]["sha"], pr["head"]["sha"]
        commits = git("rev-list", "--no-merges", head, "^" + base).stdout.split()
        if not commits:
            raise Hold("The PR has no change commits")
        return highest(impact(git("show", "-s", "--format=%B", commit).stdout.strip()) for commit in commits)

    @cache
    def merge_approval(self, number, branch, head, merged_at, parent):
        bot = os.environ["DELIVERY_BOT"]
        for status in self.gh.pages(f"commits/{head}/statuses"):
            if (status["context"] == "delivery/" + branch and (status.get("creator") or {}).get("login") == bot
                    and status["created_at"] <= merged_at and (status.get("description") or "").startswith(f"PR #{number} ")):
                if status["state"] == "success":
                    return receipt_levels(status["description"], number, parent if branch == "main" else None)
                break
        raise Hold(f"Missing effective delivery approval for merged PR #{number}")

    def members(self, base, head, *, bootstrap=False):
        result = []
        for commit in ancestors(base, head):
            pr = self.merged_pr(commit, "dev")
            if SYNC.fullmatch(pr["head"]["ref"]) and pr["user"]["login"] == os.environ["DELIVERY_BOT"]:
                continue
            if bootstrap:
                # The controller did not yet exist when these already-squashed PRs entered dev.
                level = impact(git("show", "-s", "--format=%B", commit).stdout.strip())
            else:
                level, _ = self.merge_approval(pr["number"], "dev", pr["head"]["sha"], pr["merged_at"], None)
            result.append((pr, level))
        return result

    @staticmethod
    def notes(members):
        return "\n".join(f"- #{p['number']} {p['title']} ({level})" for p, level in members)

    def production_record(self, commit):
        pr = self.merged_pr(commit, "main")
        parents = git("show", "-s", "--format=%P", commit).stdout.split()
        head = pr["head"]["ref"]
        promotion = head == "dev" and pr["head"]["repo"]["full_name"] == self.gh.repo
        if promotion:
            if len(parents) != 2 or parents[1] != pr["head"]["sha"]:
                raise Hold(f"Promotion #{pr['number']} must use a merge commit")
            bootstrap = parents[0] == self.base
            members = self.members(parents[0], parents[1], bootstrap=bootstrap)
            if not members:
                raise Hold("A release promotion has no unpublished PRs")
            level, dep = highest(x[1] for x in members), None
            if bootstrap:
                humans = {login.strip().lower() for login in os.getenv('DELIVERY_HUMAN_REVIEWERS', '').split(',') if login.strip()}
                reviews = [row for row in self.gh.pages(f"pulls/{pr['number']}/reviews")
                           if row.get('submitted_at') and row['submitted_at'] <= pr['merged_at']]
                if review_state(Change('promotion', None, level), reviews, parents[1],
                                {pr['user']['login'].lower()}, set(), humans):
                    raise Hold('The first promotion requires a human approval of its actual head before merge')
            else:
                approved = self.merge_approval(pr["number"], "main", parents[1], pr["merged_at"], parents[0])
                if approved != (level, None):
                    raise Hold(f"Promotion #{pr['number']} differs from its approval")
            notes = self.notes(members)
        else:
            if len(parents) != 1:
                raise Hold(f"PR #{pr['number']} must use squash")
            level, dep = self.merge_approval(pr["number"], "main", pr["head"]["sha"], pr["merged_at"], parents[0])
            if dep:
                if pr["user"]["login"] != RENOVATE or not head.startswith(f"renovate/{dep}-"):
                    raise Hold(f"Dependency route differs from the approval for PR #{pr['number']}")
            elif not head.startswith("hotfix/"):
                raise Hold(f"Unexpected production PR #{pr['number']}")
            notes = self.notes([(pr, level)])
        record = dict(number=pr["number"], sha=commit, impact=level, dependency=dep, promotion=promotion)
        return record, notes

    def production_base(self):
        if self.settings.retired:
            raise Hold('This deployment is retired')
        service = os.getenv('DOKPLOY_PROD_ID') or self.settings.production_service
        if service or self.settings.profile in {'web', 'compose'}:
            return deployed(service)
        if version_on(self.main):
            return self.main
        raise Hold('The current production commit has no published version')

    def publish(self):
        for commit in ancestors(self.base, self.main):
            if not self.versioned:
                self.published[commit], _ = self.production_record(commit)
                continue
            tag = version_on(commit)
            release = self.gh.api('releases/tags/' + tag, missing=True) if tag else None
            if release:
                record = release_record(release, commit)
            else:
                record, notes = self.production_record(commit)
                level = record['impact']
                expected = next_tag(self.version, level)
                if tag and tag != expected:
                    raise Hold(f"{commit[:12]} already has a different version")
                if not tag:
                    existing = self.gh.api("git/ref/tags/" + expected, missing=True)
                    if existing:
                        raise Hold(f"Inspect the existing ref for {expected} before retrying")
                    self.gh.api("git/refs", method="POST", body={"ref": "refs/tags/" + expected, "sha": commit})
                tag = expected
                body = f"Production PR #{record['number']} at `{commit}`.\n\n{notes}\n\n{MARKER}{json.dumps(record)} -->"
                self.gh.api("releases", method="POST", body=dict(tag_name=tag, target_commitish=commit,
                                                               name=tag, body=body, draft=False, prerelease=False))
            if record["sha"] != commit or next_tag(self.version, record["impact"]) != tag:
                raise Hold(f"Release history disagrees with {commit[:12]}")
            self.published[commit] = record
            self.version = tag

    def sync(self, record):
        if record["promotion"]:
            return True
        source, number = record["sha"], record["number"]
        branch = sync_ref(number, source)
        prs = self.gh.pulls("dev", branch, state="all")
        if any(p.get("merged_at") and p["user"]["login"] == os.environ["DELIVERY_BOT"] for p in prs):
            return True
        if source_tree(source, self.dev) == sha(self.dev + "^{tree}"):
            return True
        if any(p["state"] == "open" for p in prs):
            return False
        reference = self.gh.api("git/ref/heads/" + branch, missing=True)
        if not reference:
            with tempfile.TemporaryDirectory() as worktree:
                git("worktree", "add", "--detach", worktree, self.dev)
                try:
                    pick = git("cherry-pick", "-x", source, cwd=worktree, check=False)
                    if pick.returncode:
                        if not git("ls-files", "-u", cwd=worktree).stdout:
                            raise RuntimeError("Cherry-pick failed without merge conflicts: " + pick.stderr)
                        git("cherry-pick", "--abort", cwd=worktree)
                        git("commit", "--allow-empty", "-m", f"chore(sync): reserve conflict resolution for #{number}",
                            cwd=worktree)
                    git("push", "origin", "HEAD:refs/heads/" + branch, cwd=worktree)
                finally:
                    git("worktree", "remove", "--force", worktree)
        body = (f"Production PR #{number}, commit `{source}`. Dependency class: `{record['dependency'] or 'hotfix'}`.\n\n"
                f"If the cherry-pick conflicted, apply `git cherry-pick -x {source}` on this branch, resolve the "
                "conflicts, then request an independent review on this PR. An empty placeholder cannot merge.")
        prefix = {"patch": "chore(sync)", "minor": "feat(sync)", "major": "chore(sync)!"}[record["impact"]]
        pr = self.gh.open_pr("dev", branch, f"{prefix}: apply production PR #{number} to dev", body)
        if record["dependency"]:
            self.gh.labels(pr, "dependency:", record["dependency"])
        return False

    def promotion(self):
        members = self.members(self.main, self.dev)
        prs = self.gh.pulls("main", "dev")
        if not members:
            if prs:
                self.gh.api(f"pulls/{prs[0]['number']}", method="PATCH", body={"state": "closed"})
            return
        level = highest(x[1] for x in members)
        if self.versioned:
            heading = f'Release preview **{next_tag(self.version, level)}**'
        else:
            heading = 'Configuration delivery'
        preview = ''
        if self.settings.staging_url:
            try:
                live = deployed(os.getenv('DOKPLOY_DEV_ID') or self.settings.staging_service)
                stage = f'`{live}`'
            except Hold as exc:
                stage = f'unverified ({exc})'
            preview = f'Staging: {self.settings.staging_url} · last successful deployment: {stage}.\n\n'
        body = (f'{heading} from `{self.dev}`.\n\n{preview}{self.notes(members)}'
                '\n\nA human approves the current head. Merge this PR with a merge commit.')
        if not prs:
            pr = self.gh.open_pr("main", "dev", "chore(release): promote dev to main", body)
        else:
            pr = prs[0]
            if pr.get("body") != body:
                self.gh.api(f"pulls/{pr['number']}", method="PATCH", body={"body": body})
        if self.versioned:
            self.gh.labels(pr, "release:", level, replace=True)
