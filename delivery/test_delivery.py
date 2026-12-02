import json
import os
import subprocess
import tempfile
import unittest
from contextlib import chdir
from pathlib import Path
from unittest.mock import Mock, patch

from control import Controller, explicit_merge
from settings import Settings
from history import History, MARKER, release_record, sha, source_tree, sync_ref
from platform_api import Contributions, GitHub, deployed, git, required_checks_pass
from policy import Change, Hold, RENOVATE, branch_pushers, choose_main, dependency, highest, impact, next_tag, renovate_signed, review_state


def label(name):
    return {"name": name}


def vote(login, index, state="APPROVED", head="current"):
    return {"user": {"login": login}, "id": index, "state": state, "commit_id": head,
            "submitted_at": f"2026-01-01T10:00:{index:02}Z"}


class PolicyTests(unittest.TestCase):
    def test_version_uses_largest_product_change(self):
        for message in ["ci: run tests", "docs: fix table", "fix(deps): update library"]:
            self.assertEqual(impact(message), "patch")
        messages = ["fix: prepare", "feat: add form", "refactor!: remove field"]
        self.assertEqual(highest(map(impact, messages)), "major")
        self.assertEqual(impact("fix: change signature\n\nBREAKING CHANGE: new parameters"), "major")
        self.assertEqual(impact("refactor: rename\n\nBREAKING-CHANGE: rename properties"), "major")
        self.assertEqual([next_tag("v1.4.9", level) for level in ("patch", "minor", "major")],
                         ["v1.4.10", "v1.5.0", "v2.0.0"])
        with self.assertRaises(Hold):
            impact("Update package")

    def test_dependency_class_belongs_to_renovate_and_must_match_branch(self):
        pr = dict(user={"login": "renovate[bot]"}, head={"ref": "renovate/major-lib"}, labels=[label("dependency:patch")])
        with self.assertRaises(Hold):
            dependency(pr)
        pr["labels"] = [label("release:patch"), label("dependency:major")]
        self.assertEqual(dependency(pr), "major")
        pr["user"]["login"] = "contributor"
        self.assertIsNone(dependency(pr))

    def test_reviews_are_ordered_current_independent_and_repeatable(self):
        def review(kind, dep, clean, votes):
            return review_state(Change(kind, dep, "patch", dep == "patch" and clean), votes,
                                "current", {"author"}, {"helper", "author"}, {"person"})
        self.assertIsNone(review("dependency", "patch", True, []))
        self.assertEqual(review("dependency", "patch", False, []), "agent")
        self.assertIsNone(review("sync", "patch", True, []))
        self.assertEqual(review("sync", "patch", False, []), "agent")
        self.assertEqual(review("feature", None, False, [vote("author", 1)]), "agent")
        self.assertEqual(review("sync", "minor", True, [vote("helper", 1, head="old")]), "agent")
        self.assertIsNone(review("dependency", "minor", False, [vote("helper", 1)]))
        for kind in ("dependency", "sync"):
            early = [vote("person", 1), vote("helper", 2)]
            self.assertEqual(review(kind, "major", True, early), "human")
            self.assertIsNone(review(kind, "major", True, early + [vote("person", 3)]))
        self.assertEqual(review("promotion", None, False, [vote("helper", 2)]), "human")
        self.assertIsNone(review("promotion", None, False, [vote("person", 2)]))
        self.assertEqual(review("hotfix", None, False, [vote("helper", 1), vote("helper", 2, "DISMISSED")]), "agent")
        with self.assertRaises(Hold):
            review("feature", None, False, [vote("helper", 1), vote("helper", 2, "CHANGES_REQUESTED")])

    def test_deployment_reports_last_completed_sha(self):
        rows = [dict(status="running", createdAt="5"), dict(status="error", createdAt="4"),
                dict(status="done", finishedAt="3", description="Commit: " + "c"*40),
                dict(status="done", finishedAt="2", description="Commit: " + "a"*40)]
        with patch.dict(os.environ, {"DOKPLOY_URL": "https://example.invalid", "DOKPLOY_READ_KEY": "test"}), \
                patch("platform_api.request", return_value=rows):
            self.assertEqual(deployed("stage"), "c"*40)
            for description in ("manual deploy", "Hash: " + "c"*40):
                rows[2]["description"] = description
                with self.assertRaises(Hold):
                    deployed("stage")

    def test_the_current_production_permit_survives_a_second_ready_patch(self):
        self.assertEqual(choose_main({3, 5}, {5}), 5)
        self.assertEqual(choose_main({3, 5}, set()), 3)
        self.assertIsNone(choose_main(set(), {3}))

    def test_status_uses_the_most_recent_matching_app_receipt(self):
        gh = Mock(spec=GitHub)
        def status(author, state):
            return {"context": "delivery/main", "state": state, "creator": {"login": author}}
        gh.pages.return_value = [status("other", "success"), status("app[bot]", "pending"),
                                 status("app[bot]", "success")]
        result = GitHub.latest_status(gh, "head", "delivery/main", "app[bot]")
        self.assertEqual(result["state"], "pending")
        gh.pages.assert_called_once_with("commits/head/statuses")

    def test_explicit_merge_binds_the_agent_sha_base_and_method(self):
        head, base = "d"*40, "a"*40
        gh, history, controller = Mock(), Mock(), Mock()
        controller.agents, controller.bot = {"agent"}, "delivery[bot]"
        pr = dict(number=4, title="feat: change", head={"sha": head, "ref": "dev"}, base={"ref": "main"},
                  state="open", draft=False, labels=[label("release:minor")])
        status = {"context": "delivery/main", "state": "success", "creator": {"login": controller.bot},
                  "description": Change("promotion", None, "minor").receipt(4, base)}
        gh.latest_status.return_value = status
        writes = []
        def api(path, **kwargs):
            if path == "pulls/4":
                return pr
            if path == "git/ref/heads/main":
                return {"object": {"sha": base}}
            if path == "pulls/4/merge":
                writes.append(kwargs["body"])
                return {"merged": True, "sha": "merged"}
            self.fail(path)
        gh.api.side_effect = api
        with patch.dict(os.environ, {"GITHUB_ACTOR": "agent", "GITHUB_TRIGGERING_ACTOR": "agent"}):
            controller.classify.return_value = Change("promotion", None, "minor")
            explicit_merge(gh, history, controller, "4", head)
            self.assertEqual(writes[-1], {"sha": head, "merge_method": "merge"})
            pr["head"]["ref"] = "hotfix/form"
            controller.classify.return_value = Change("hotfix", None, "minor")
            explicit_merge(gh, history, controller, "4", head)
            self.assertEqual(writes[-1]["merge_method"], "squash")
            for wrong_sha in ("x", "b"*40):
                with self.assertRaises(Hold):
                    explicit_merge(gh, history, controller, "4", wrong_sha)
            status["description"] = Change("hotfix", None, "minor").receipt(4, "e"*40)
            with self.assertRaises(Hold):
                explicit_merge(gh, history, controller, "4", head)
            self.assertEqual(len(writes), 2)

    def test_a_new_production_merge_waits_for_previous_sync_even_after_ci(self):
        gh, history = Mock(), Mock()
        with patch.dict(os.environ, {"DELIVERY_BOT": "delivery[bot]"}):
            controller = Controller(gh, history)
        pr = {"draft": False, "title": "fix(deps): update library", "base": {"ref": "main"}, "number": 17}
        with patch.object(controller, "classify", return_value=Change("dependency", "patch", "patch", True)), \
                patch.object(controller, "candidate"), patch.object(controller, "review"):
            with self.assertRaisesRegex(Hold, "previous production"):
                controller.inspect(pr, synchronized=False)
            self.assertTrue(controller.inspect(pr, synchronized=True).automatic)


class ReviewRegressionTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"DELIVERY_BOT": "delivery[bot]", "DELIVERY_AI_REVIEWERS": "alice,bob",
                                                 "DELIVERY_HUMAN_REVIEWERS": "maintainer"}))
        self.gh = Mock(spec=GitHub)
        self.gh.repo = "owner/site"
        self.history = Mock(main="a"*40, dev="b"*40)
        self.ctrl = Controller(self.gh, self.history)

    def test_automatic_merge_is_bound_to_the_checked_patch_and_base(self):
        head, base = '1'*40, self.history.main
        pr = dict(number=4, head={'sha': head}, base={'ref': 'main'}, title='fix(deps): update library')
        self.gh.pulls.return_value = [pr]
        self.gh.latest_status.return_value = {}
        writes = []
        def api(path, **kwargs):
            if path == 'pulls/4':
                return pr
            if path == 'git/ref/heads/main':
                return {'object': {'sha': base}}
            if path == 'pulls/4/merge':
                writes.append(kwargs['body'])
                return {'merged': True}
            self.fail(path)
        self.gh.api.side_effect = api
        with patch.object(self.ctrl, 'inspect', return_value=Change('dependency', 'patch', 'patch', True)):
            self.ctrl.evaluate('main', True)
        self.assertEqual(writes, [{'sha': head, 'merge_method': 'squash', 'commit_title': 'fix(deps): update library (#4)'}])

    def test_verified_renovate_patch_accepts_github_web_signing_and_covers_all_commits(self):
        branch, head, first, ref = "renovate/patch-mailpit", "c"*40, "d"*40, "refs/heads/renovate/patch-mailpit"
        activity = dict(ref=ref, after=head, before="0"*40, actor={"login": RENOVATE})
        def signed(sha):
            return {"sha": sha, "author": {"login": RENOVATE}, "committer": {"login": "web-flow"},
                    "commit": {"verification": {"verified": True, "reason": "valid"}}}
        verified, second = signed(head), signed(first)
        self.gh.pages.return_value = [verified]
        self.gh.api.return_value = second  # An expected commit beyond the REST PR page cap.
        with patch("platform_api.subprocess.run", return_value=Mock(stdout=json.dumps(activity))),                 patch("platform_api.git", return_value=Mock(stdout=head+"\n"+first)):
            info = GitHub.contributions(self.gh, 3, branch, self.history.main, head)
            self.assertTrue(info.renovate_only)
            self.gh.api.assert_called_with("commits/" + first)
            second["commit"]["verification"]["verified"] = False
            self.assertFalse(GitHub.contributions(self.gh, 4, branch, self.history.main, head).renovate_only)
        verified["committer"]["login"] = "another-account"
        self.assertFalse(renovate_signed(verified))

    def test_exclude_authenticated_pushers_and_hold_on_incomplete_ref_history(self):
        ref = "refs/heads/feature/form"
        events = [dict(ref=ref, after="head", before="first", actor={"login": "alice"}),
                  dict(ref=ref, after="first", before="0"*40, actor={"login": "author"})]
        actors = branch_pushers(events, ref, "head")
        self.assertEqual(actors, {"alice", "author"})
        for rows in (events[:1], events[1:], [dict(events[0], actor=None)], [dict(events[0], ref="other")]):
            with self.assertRaises(Hold):
                branch_pushers(rows, ref, "head")
        pr = dict(number=9, user={"login": "author"}, requested_reviewers=[],
                  head={"ref": "feature/form", "sha": "head"}, base={"sha": "base"})
        self.gh.contributions.return_value = Contributions(frozenset(actors), frozenset(actors), False)
        self.gh.pages.return_value = [vote("alice", 1, head="head")]
        with self.assertRaisesRegex(Hold, "agent approval"):
            self.ctrl.review(pr, Change("feature", None, "minor"))
        self.gh.api.assert_called_with("pulls/9/requested_reviewers", method="POST", body={"reviewers": ["bob"]})
        self.gh.pages.return_value.append(vote("bob", 2, head="head"))
        self.ctrl.review(pr, Change("feature", None, "minor"))

    def test_modified_patch_cannot_keep_native_automerge_or_skip_review(self):
        pr = {"number": 7, "title": "fix: update image", "draft": False, "labels": [label("dependency:patch")],
              "head": {"ref": "renovate/patch-image", "sha": "head", "repo": {"full_name": self.gh.repo}},
              "base": {"ref": "main", "sha": "base"}, "user": {"login": RENOVATE}, "requested_reviewers": [],
              "auto_merge": {"merge_method": "squash"}}
        self.history.product.return_value = "patch"
        self.gh.contributions.return_value = Contributions(frozenset({"alice", RENOVATE}), frozenset({"alice", RENOVATE}), False)
        self.gh.pages.return_value = []
        with patch("control.git", return_value=Mock(returncode=0)), patch.object(self.ctrl, "candidate"):
            with self.assertRaisesRegex(Hold, "auto-merge"):
                self.ctrl.inspect(pr, True)
            self.gh.automerge.assert_called_with(pr, False)
            pr["auto_merge"] = None
            with self.assertRaisesRegex(Hold, "agent approval"):
                self.ctrl.inspect(pr, True)
            self.gh.pages.return_value = [vote("bob", 2, head="head")]
            self.assertEqual(self.ctrl.inspect(pr, True), Change("dependency", "patch", "patch"))

    def test_release_record_reads_the_trailing_metadata_and_validates_the_sha(self):
        record = dict(number=4, sha="a"*40, impact="minor", dependency=None, promotion=True)
        other = dict(record, impact="major")
        body = f"{MARKER}{json.dumps(other)} -->\n\n{MARKER}{json.dumps(record)} -->"
        release = dict(draft=False, prerelease=False, body=body)
        self.assertEqual(release_record(release, "a"*40), record)
        with self.assertRaises(Hold):
            release_record(release, "b"*40)

    def test_squash_title_matches_impact_including_breaking_changes(self):
        for kind in ("feature", "hotfix", "dependency", "sync"):
            with self.assertRaisesRegex(Hold, "release:patch"):
                Change(kind, None, "patch").validate_title("feat!: change interface")
            with self.assertRaisesRegex(Hold, "release:major"):
                Change(kind, None, "major").validate_title("fix: maintenance")
        Change("sync", "minor", "major").validate_title("chore(sync)!: port change")
        Change("promotion", None, "major").validate_title("chore(release): promote dev")

    @staticmethod
    def green_checks():
        return [dict(name=name, state="SUCCESS", bucket="pass", workflow=workflow) for name, workflow in
                (("build", "CI"), ("docker", "CI"), ("conventional-commits", "PR title"))]

    def test_production_requires_all_pr_checks_and_reads_every_review_thread_page(self):
        pr = {"number": 12, "base": {"ref": "main"}, "head": {"sha": "head"}}
        checks = self.green_checks()
        own = dict(name="delivery/main", state="PENDING", bucket="pending", workflow="")
        expected = {row["name"]: row["workflow"] for row in checks}
        required_checks_pass(checks+[own], "delivery/main", expected)
        with self.assertRaisesRegex(Hold, "branch protection"):
            required_checks_pass(checks, "delivery/main", expected)
        for invalid in (checks[:-1], [dict(checks[0], state="FAILURE")]+checks[1:],
                        [dict(checks[0], workflow="elsewhere")]+checks[1:]):
            with self.assertRaises(Hold):
                required_checks_pass(invalid+[own], "delivery/main", expected)
        def page(resolved, more):
            return {"data": {"repository": {"pullRequest": {"headRefOid": "head", "reviewThreads": {
                "nodes": [{"isResolved": resolved}], "pageInfo": {"hasNextPage": more, "endCursor": "next"}}}}}}
        self.gh.owner, self.gh.headers = "owner", {}
        self.gh.expected_checks = expected
        with patch("platform_api.subprocess.run", return_value=Mock(returncode=8, stdout=json.dumps(checks+[own]))),                 patch("platform_api.request", side_effect=[page(True, True), page(False, False)]) as query:
            with self.assertRaisesRegex(Hold, "conversations"):
                GitHub.main_requirements(self.gh, pr)
            self.assertEqual(query.call_args.kwargs["body"]["variables"]["after"], "next")

    def test_blocked_holder_releases_permit_before_another_grant(self):
        prs = [dict(number=n, head={"sha": str(n)*40}) for n in (1, 2)]
        self.gh.pulls.return_value = prs
        self.gh.api.side_effect = lambda path: {"pulls/1": prs[0], "pulls/2": prs[1],
                                                "git/ref/heads/main": {"object": {"sha": self.history.main}}}[path]
        self.gh.latest_status.side_effect = lambda head, *args: {"state": "success" if head == "1"*40 else "pending"}
        for reason in (Hold("Unresolved discussion"), Hold("Required build failed"),
                       subprocess.CalledProcessError(1, ["git", "merge-base"])):
            self.gh.status.reset_mock()
            with patch.object(self.ctrl, "inspect", side_effect=[reason, Change("hotfix", None, "patch")]):
                self.ctrl.evaluate("main", True)
            self.assertEqual([(c.args[0], c.args[2]) for c in self.gh.status.call_args_list],
                             [("1"*40, "pending"), ("2"*40, "success")])

    def test_separate_operating_identities_before_activation(self):
        self.ctrl.validate_identities()
        for users in (set(), {"alice"}, {"delivery[bot]"}, {RENOVATE}, {"service[bot]"}):
            self.ctrl.humans = users
            with self.assertRaises(Hold):
                self.ctrl.validate_identities()


class TestGitHistory(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        remote = Path(self.tmp.name) / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
        local = Path(self.tmp.name) / "work"
        local.mkdir()
        self.enterContext(chdir(local))
        git("init", "-qb", "main")
        git("config", "user.name", "Delivery tests")
        git("config", "user.email", "tests@example.invalid")
        git("remote", "add", "origin", str(remote))
        self.commit("README", "start", "docs: baseline")
        self.base = sha("HEAD")
        git("tag", "v1.3.7")
        git("branch", "dev")
        git("push", "-q", "origin", "main", "dev")
        self.enterContext(patch.dict(os.environ, {"DELIVERY_BASE_SHA": self.base, "DELIVERY_BOT": "delivery[bot]"}))
        self.gh = Mock()
        self.gh.repo = "owner/site"
        self.prs, self.releases, self.receipts = {}, {}, {}
        def pages(path):
            _, oid, resource = path.split("/")
            return self.receipts.get(oid, []) if resource == "statuses" else [self.prs[oid]]
        self.gh.pages.side_effect = pages
        self.gh.api.side_effect = self.api
        self.gh.pulls.return_value = []
        self.gh.open_pr.return_value = {"number": 2, "labels": []}

    def commit(self, file, contents, title):
        Path(file).write_text(contents)
        git("add", file)
        git("commit", "-qm", title)
        return sha("HEAD")

    def api(self, path, **kwargs):
        body = kwargs.get("body")
        if path.startswith("releases/tags/"):
            return self.releases.get(path.split("/")[-1])
        if path.startswith("git/ref/"):
            return None
        if path == "git/refs":
            git("tag", body["ref"].removeprefix("refs/tags/"), body["sha"])
        elif path == "releases":
            self.releases[body["tag_name"]] = body
        else:
            raise AssertionError(path)

    def update_main(self, dep="major"):
        commit = self.commit("README", "production", "fix(deps): update library")
        git("push", "-q", "origin", "main")
        self.prs[commit] = {"number": 11, "title": "fix(deps): update library", "merged_at": "today",
                            "merge_commit_sha": commit, "user": {"login": "renovate[bot]"},
                            "base": {"ref": "main", "repo": {"full_name": "owner/site"}},
                            "head": {"sha": commit, "ref": f"renovate/{dep}-lib", "repo": {"full_name": "owner/site"}},
                            "labels": [label("release:patch"), label("dependency:" + dep)]}
        self.receipts[commit] = [dict(creator={"login": "delivery[bot]"}, context="delivery/main",
                                      state="success", created_at="earlier",
                                      description=Change("dependency", dep, "patch").receipt(11, self.base))]
        return commit

    def test_release_recovers_between_tag_and_release_and_is_idempotent(self):
        source = self.update_main()
        git("tag", "v1.3.8", source)  # Previous run stopped after pushing the tag.
        for _ in range(2):
            history = History(self.gh)
            history.publish()
            self.assertEqual(history.version, "v1.3.8")
            self.assertEqual(history.published[source]["dependency"], "major")
        self.assertEqual(len(self.releases), 1)
        self.assertEqual(sha("v1.3.8"), source)

    def test_compose_records_backport_class_without_a_tag_or_release(self):
        source = self.update_main('major')
        history = History(self.gh, Settings(profile='compose'))
        tags = git('tag').stdout
        history.publish()
        self.assertEqual(history.published[source]['dependency'], 'major')
        self.assertIsNone(history.version)
        self.assertEqual(self.releases, {})
        self.assertEqual(git('tag').stdout, tags)
        self.assertFalse(history.sync(history.published[source]))
        self.gh.labels.assert_called_with(self.gh.open_pr.return_value, 'dependency:', 'major')

    def test_first_versioned_repository_without_existing_tags(self):
        for tag in git('tag').stdout.split():
            git('tag', '-d', tag)
        self.update_main('patch')
        history = History(self.gh)
        history.publish()
        self.assertEqual(history.version, 'v0.0.1')

    def test_published_version_and_dependency_class_survive_later_label_edits(self):
        source = self.update_main("major")
        self.prs[source]["labels"] = [label("release:major"), label("dependency:minor")]
        history = History(self.gh)
        history.publish()
        self.assertEqual(history.version, "v1.3.8")
        self.assertEqual(history.published[source]["dependency"], "major")

    def test_revoked_wrong_base_or_wrong_issuer_receipts_cannot_publish(self):
        source = self.update_main()
        good = self.receipts[source][0]
        for rows in ([dict(good, state="pending"), good], [dict(good, creator={"login": "other"})],
                     [dict(good, description=Change("dependency","major","patch").receipt(11, "f"*40))],
                     [dict(good, created_at="tomorrow")], []):
            self.receipts[source] = rows
            with self.assertRaises(Hold):
                History(self.gh).publish()
            self.assertEqual(self.releases, {})

    def test_dev_members_use_the_approved_level_from_their_original_head(self):
        git("switch", "dev")
        commit = self.commit("page", "home", "feat: home page")
        head = "c"*40
        self.prs[commit] = dict(number=8, title="feat: home page", merged_at="today", merge_commit_sha=commit,
                                user={"login": "agent"}, head={"ref": "feature/home", "sha": head},
                                base={"ref": "dev", "repo": {"full_name": self.gh.repo}}, labels=[label("release:major")])
        self.receipts[head] = [dict(creator={"login":"delivery[bot]"}, context="delivery/dev", state="success",
                                    created_at="earlier", description=Change("feature",None,"minor").receipt(8,self.base))]
        self.assertEqual(History(self.gh).members(self.base, commit)[0][1], "minor")

    def test_backport_contains_only_source_and_unblocks_after_integration(self):
        source = self.update_main()
        git("switch", "dev")
        self.commit("planned", "unreleased", "feat: add planned work")
        git("push", "-q", "origin", "dev")
        history = History(self.gh)
        history.publish()
        self.assertFalse(history.sync(history.published[source]))
        branch = sync_ref(11, source)
        git("fetch", "origin", branch)
        sync_head = sha("FETCH_HEAD")
        self.assertEqual(sha(sync_head + "^"), history.dev)
        self.assertEqual(sha(sync_head + "^{tree}"), source_tree(source, history.dev))
        self.gh.labels.assert_called_with(self.gh.open_pr.return_value, "dependency:", "major")
        git("merge", "--squash", sync_head)
        git("commit", "-qm", "chore(sync): apply patch")
        git("push", "-q", "origin", "dev")
        after = History(self.gh)
        self.assertTrue(after.sync(history.published[source]))
        self.assertNotEqual(source, sha("origin/dev"))
        self.assertEqual(Path("planned").read_text(), "unreleased")

    def test_conflict_opens_individual_pr_and_empty_placeholder_cannot_pass(self):
        source = self.update_main("patch")
        git("switch", "dev")
        self.commit("README", "conflict", "feat: planned edit")
        git("push", "-q", "origin", "dev")
        history = History(self.gh)
        history.publish()
        self.assertFalse(history.sync(history.published[source]))
        branch = sync_ref(11, source)
        git("fetch", "origin", branch)
        head = sha("FETCH_HEAD")
        self.assertEqual(sha(head + "^{tree}"), sha("origin/dev^{tree}"))
        self.assertIn("reserve conflict resolution", git("show", "-s", "--format=%s", head).stdout)
        pr = {"user": {"login": "delivery[bot]"}, "head": {"ref": branch, "sha": head, "repo": {"full_name": "owner/site"}},
              "base": {"ref": "dev"}, "number": 22, "labels": []}
        with self.assertRaisesRegex(Hold, "resolved change"):
            Controller(self.gh, history).classify(pr)

    def test_promotion_keeps_changes_skips_backports_and_has_no_sync(self):
        git("switch", "dev")
        first = self.commit("page", "home", "feat: home page")
        second = self.commit("README", "hotfix", "chore(sync): apply production fix")
        git("push", "-q", "origin", "dev")
        git("switch", "main")
        git("merge", "--no-ff", "-m", "chore(release): promote dev", "dev")
        merge = sha("HEAD")
        git("push", "-q", "origin", "main")
        def pr(number, commit, base, head, author, level):
            return dict(number=number, title=head, merged_at="today", merge_commit_sha=commit,
                        user={"login": author}, head={"ref": head, "sha": second, "repo": {"full_name": "owner/site"}},
                        base={"ref": base, "repo": {"full_name": "owner/site"}}, labels=[label("release:" + level)])
        self.prs[first] = pr(1, first, "dev", "feature/home", "developer", "major")
        self.prs[second] = pr(2, second, "dev", sync_ref(99, "a"*40), "delivery[bot]", "major")
        self.prs[merge] = pr(3, merge, "main", "dev", "delivery[bot]", "minor")
        history = History(self.gh)
        original_pages = self.gh.pages.side_effect
        reviews = []
        self.gh.pages.side_effect = lambda path: reviews if path == 'pulls/3/reviews' else original_pages(path)
        with patch.dict(os.environ, {'DELIVERY_HUMAN_REVIEWERS': 'maintainer'}):
            with self.assertRaisesRegex(Hold, 'human approval'):
                history.publish()
            reviews.append(vote('maintainer', 1, head=second))
            history.publish()
        self.assertEqual(history.version, "v1.4.0")
        self.assertEqual(sha("v1.4.0"), merge)
        self.assertTrue(history.sync(history.published[merge]))
        self.assertNotIn("#2 ", self.releases["v1.4.0"]["body"])
        self.assertEqual(history.members(history.main, history.dev), [])
