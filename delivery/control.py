"""Reconcile current repository state. Event payloads only wake the controller."""
import os
import sys
import re
import subprocess
from urllib.error import URLError
from collections import Counter

from history import History, ancestors, sha, source_tree
from settings import Settings
from platform_api import GitHub, git
from policy import Change, Hold, LEVELS, RENOVATE, SYNC, choose_main, dependency, highest, release_label, review_state


def people(variable):
    return {name.strip().lower() for name in os.getenv(variable, "").split(",") if name.strip()}


class Controller:
    def __init__(self, gh, history):
        self.gh, self.history = gh, history
        self.bot = os.environ["DELIVERY_BOT"]
        self.agents = people("DELIVERY_AI_REVIEWERS")
        self.humans = people("DELIVERY_HUMAN_REVIEWERS")
        self.runs = None

    def validate_identities(self):
        if not self.agents or not self.humans or self.agents & self.humans:
            raise Hold("Configure distinct, nonempty lists of agent and human reviewers")
        if {self.bot.lower(), RENOVATE} & (self.agents | self.humans) or any(u.endswith("[bot]") for u in self.humans):
            raise Hold("Use separate identities for delivery, Renovate, reviewers and humans")

    def contributions(self, pr):
        return self.gh.contributions(pr["number"], pr["head"]["ref"], pr["base"]["sha"], pr["head"]["sha"])

    def ensure_labels(self):
        existing = {row["name"] for row in self.gh.pages("labels")}
        prefixes = {"dependency:": "5319E7"}
        if self.history.versioned:
            prefixes["release:"] = "1D76DB"
        for prefix, color in prefixes.items():
            for level in LEVELS:
                name = prefix + level
                if name not in existing:
                    self.gh.api("labels", method="POST", body=dict(name=name, color=color))

    def classify(self, pr):
        head = pr["head"]
        if (head.get("repo") or {}).get("full_name") != self.gh.repo:
            raise Hold("Use a topic branch in this repository")
        branch = head["ref"]
        if git("cat-file", "-e", head["sha"] + "^{commit}", check=False).returncode:
            git("fetch", "--no-tags", "origin", f"refs/pull/{pr['number']}/head")
        if pr["base"]["ref"] == "main":
            if branch == "dev":
                if self.history.dev != head["sha"]:
                    raise Hold("The development head changed during this run")
                members = self.history.members(self.history.main, head["sha"])
                if not members:
                    raise Hold("There are no unpublished changes")
                return Change("promotion", None, highest(x[1] for x in members))
            dep = dependency(pr)
            if dep:
                return Change("dependency", dep, self.history.product(pr),
                              dep == "patch" and self.contributions(pr).renovate_only)
            if branch.startswith("hotfix/"):
                live = self.history.production_base()
                if git("merge-base", self.history.main, head["sha"]).stdout.strip() != live:
                    raise Hold("Start the hotfix from the commit deployed in production")
                return Change("hotfix", None, self.history.product(pr))
            raise Hold("Use dev, a production hotfix branch or a Renovate PR for main")
        if branch.startswith("sync/"):
            match = SYNC.fullmatch(branch)
            if not match or pr["user"]["login"] != self.bot:
                raise Hold("Use the individual sync PR created by the delivery app")
            record = self.history.published.get(match[2])
            if not record or record["number"] != int(match[1]) or record["promotion"]:
                raise Hold("The source release for this sync cannot be verified")
            dep = record["dependency"]
            if dep:
                self.gh.labels(pr, "dependency:", dep)
            commits = ancestors(self.history.dev, head["sha"])
            if not commits or git("diff", "--quiet", self.history.dev + "..." + head["sha"], check=False).returncode == 0:
                raise Hold("The backport needs a resolved change on this branch")
            parent = sha(head["sha"] + "^")
            clean = (len(commits) == 1 and len(git("show", "-s", "--format=%P", head["sha"]).stdout.split()) == 1
                     and source_tree(match[2], parent) == sha(head["sha"] + "^{tree}")
                     and f"(cherry picked from commit {match[2]})" in git("show", "-s", "--format=%B", head["sha"]).stdout)
            return Change("sync", dep, record["impact"],
                          dep == "patch" and clean and self.contributions(pr).pushers == {self.bot.lower()})
        if pr["user"]["login"] == RENOVATE or branch in {"main", "dev"}:
            raise Hold("Use a feature branch from dev. Renovate targets main")
        return Change("feature", None, self.history.product(pr))

    def review(self, pr, change):
        number, head = pr["number"], pr["head"]["sha"]
        reviews = self.gh.pages(f"pulls/{number}/reviews")
        authors = {pr["user"]["login"].lower(), self.bot.lower()}
        if change.kind != "promotion":
            authors.update(self.contributions(pr).actors)
        needed = review_state(change, reviews, head, authors, self.agents, self.humans)
        if needed:
            candidates = (self.agents if needed == "agent" else self.humans) - authors
            if not candidates:
                raise Hold(f"Configure an independent {needed} reviewer for this PR")
            assigned = {u["login"].lower() for u in pr["requested_reviewers"]}
            if not candidates & assigned:
                reviewer = sorted(candidates)[0]
                self.gh.api(f"pulls/{number}/requested_reviewers", method="POST", body={"reviewers": [reviewer]})
            raise Hold(f"Waiting for {needed} approval of {head[:12]}")

    def candidate(self, pr):
        # A dispatch runs the trusted CI definition from main on the exact GitHub test
        # merge. Both parents are checked, so a result for an older base cannot pass.
        number, head = pr["number"], pr["head"]["sha"]
        if not pr["mergeable"]:
            raise Hold("Waiting for a conflict-free GitHub merge candidate")
        fetched = git("fetch", "--no-tags", "origin", f"refs/pull/{number}/merge", check=False)
        if fetched.returncode:
            raise Hold("GitHub is rebuilding the merge candidate")
        candidate = sha("FETCH_HEAD")
        parents = git("show", "-s", "--format=%P", candidate).stdout.split()
        if parents != [self.history.main, head] or candidate != pr["merge_commit_sha"]:
            raise Hold("The base or head of the merge candidate has changed")
        if self.runs is None:
            data = self.gh.api("actions/workflows/ci.yml/runs?event=workflow_dispatch&branch=main&per_page=100")
            self.runs = {r["display_title"]: r for r in reversed(data["workflow_runs"])
                         if (r.get("actor") or {}).get("login") == self.bot}
        title = f"candidate {number} {candidate}"
        run = self.runs.get(title)
        if not run:
            self.gh.api("actions/workflows/ci.yml/dispatches", method="POST",
                        body=dict(ref="main", inputs=dict(pr=str(number), merge_sha=candidate)))
            self.runs[title] = {"conclusion": None}
        if not run or run.get("conclusion") != "success":
            raise Hold(f"Candidate {candidate[:12]} CI: {(run or {}).get('conclusion') or 'in progress'}")

    def inspect(self, pr, synchronized):
        if pr["draft"]:
            raise Hold("Draft PR")
        change = self.classify(pr)
        auto = pr.get("auto_merge")
        if auto:
            self.gh.automerge(pr, False)
            raise Hold("Removed incompatible auto-merge settings")
        change.validate_title(pr["title"])
        if self.history.versioned:
            self.gh.labels(pr, "release:", change.level, replace=(change.kind == "promotion"))
        waiting = []
        if pr["base"]["ref"] == "main":
            try:
                self.candidate(pr)
            except Hold as exc:
                waiting.append(str(exc))
            if not synchronized:
                waiting.append("Waiting for previous production changes to reach dev")
        try:
            self.review(pr, change)
        except Hold as exc:
            waiting.append(str(exc))
        try:
            self.gh.main_requirements(pr)
        except Hold as exc:
            waiting.append(str(exc))
        if waiting:
            raise Hold(". ".join(waiting))
        return change

    def evaluate(self, branch, synchronized):
        context = "delivery/" + branch
        opened = self.gh.pulls(branch)
        counts = Counter(pr["head"]["sha"] for pr in opened)
        rows, ready, previous = [], set(), set()
        for item in opened:
            number, head = item["number"], item["head"]["sha"]
            old, change, reason = {}, None, ""
            try:
                pr = self.gh.api(f"pulls/{number}")
                if pr["head"]["sha"] != head:
                    raise Hold("The PR head changed during reconciliation")
                old = self.gh.latest_status(head, context, self.bot)
                if old.get("state") == "success":
                    previous.add(number)
                if counts[head] != 1:
                    raise Hold("Use a distinct head commit for each PR to this branch")
                change = self.inspect(pr, synchronized)
                ready.add(number)
            except subprocess.CalledProcessError as exc:
                reason = f"{exc.cmd[0]} returned exit code {exc.returncode} while checking this PR"
            except (Hold, RuntimeError, URLError, TimeoutError) as exc:
                reason = str(exc)
            if reason:
                print(f"PR #{number}: {reason}", file=sys.stderr)
            rows.append((number, head, old, reason, change))
        permitted = choose_main(ready, previous) if branch == "main" else None
        grants = []
        for number, head, old, reason, change in rows:
            if branch == "main" and number != permitted and not reason:
                reason = "Waiting for the previous production PR to finish"
            if reason:
                self.gh.status(head, context, "pending", f"PR #{number} {reason}", old)
            else:
                grants.append((number, head, old, change))
        # Never grant a new main permit with an outdated view after revoking the old one.
        if branch == "main" and grants:
            current = self.gh.api("git/ref/heads/main")["object"]["sha"]
            if current != self.history.main:
                raise Hold("Main moved during reconciliation. Retry against its new head")
        for number, head, old, change in grants:
            base = getattr(self.history, branch)
            self.gh.status(head, context, "success", change.receipt(number, base), old)
            if change.automatic:
                # GitHub enforces branch protections on this API merge as it does for an agent.
                pr = self.gh.api(f'pulls/{number}')
                current = self.gh.api('git/ref/heads/' + branch)['object']['sha']
                if current != base or pr['head']['sha'] != head or pr['base']['ref'] != branch:
                    raise Hold('The base or patch head changed. Reconcile again')
                self.gh.main_requirements(pr)
                result = self.gh.api(f'pulls/{number}/merge', method='PUT', body={
                    'sha': head, 'merge_method': 'squash', 'commit_title': f"{pr['title']} (#{number})"})
                if not result.get('merged'):
                    raise Hold('The automatic squash is waiting for branch protection')


def explicit_merge(gh, history, controller, number, expected):
    if not number.isdecimal() or not re.fullmatch(r"[a-f0-9]{40}", expected):
        raise Hold("Provide the PR number and its full reviewed head SHA")
    if any(os.getenv(key, "").lower() not in controller.agents for key in ("GITHUB_ACTOR", "GITHUB_TRIGGERING_ACTOR")):
        raise Hold("An authorized agent must request this explicit merge")
    pr = gh.api("pulls/" + number)
    branch, head = pr["base"]["ref"], pr["head"]["sha"]
    if pr["state"] != "open" or pr["draft"] or head != expected or branch not in {"main", "dev"}:
        raise Hold("This PR is not open and ready at the requested SHA")
    base = gh.api("git/ref/heads/" + branch)["object"]["sha"]
    status = gh.latest_status(head, "delivery/" + branch, controller.bot)
    if status.get("state") != "success":
        raise Hold("Wait for the delivery app to pass this PR against its current base")
    change = controller.classify(pr)
    change.validate_title(pr["title"])
    if status.get("description") != change.receipt(number, base):
        raise Hold("Wait for a delivery approval for this PR, base and product level")
    if history.versioned and release_label(pr) != change.level:
        raise Hold("The current release label must match the classified change")
    controller.review(pr, change)
    gh.main_requirements(pr)
    method = "merge" if change.kind == "promotion" else "squash"
    payload = {"sha": expected, "merge_method": method}
    if method == "squash":
        payload["commit_title"] = f"{pr['title']} (#{number})"
    result = gh.api(f"pulls/{number}/merge", method="PUT", body=payload)
    if not result["merged"]:
        raise Hold("GitHub did not accept the requested merge")
    print(f"Merged PR #{number} at {result['sha']}")


def main():
    settings = Settings.load()
    gh = GitHub(settings.checks)
    history = History(gh, settings)
    controller = Controller(gh, history)
    controller.validate_identities()
    controller.ensure_labels()
    history.publish()
    sync_results = [history.sync(record) for record in history.published.values()]
    synchronized = all(sync_results)
    if os.getenv('EXPLICIT_PR') or os.getenv('EXPECTED_HEAD'):
        number = os.getenv('EXPLICIT_PR', '')
        if not number.isdecimal():
            raise Hold('Provide a numeric PR number')
        if not synchronized and gh.api('pulls/' + number)['base']['ref'] == 'main':
            raise Hold('Complete all pending production backports first')
        explicit_merge(gh, history, controller, number, os.getenv('EXPECTED_HEAD', ''))
        return
    try:
        history.promotion()
    except Hold as exc:
        # A dev change missing its release label can be fixed independently of a hotfix.
        print(f"Promotion preview: {exc}", file=sys.stderr)
    controller.evaluate("dev", synchronized)
    controller.evaluate("main", synchronized)


if __name__ == "__main__":
    main()
