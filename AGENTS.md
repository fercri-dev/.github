# Working on this repository

A person defines the issue and its acceptance scenarios in Gherkin. Start a feature on its own branch from `dev` when a person marks it ready in It’s a Plan. Use Conventional Commits. Open a PR into `dev`, obtain approval from another agent on the final head, then explicitly squash it. Client sign-off is handled by the team outside the PR.

Every change to `main` enters by PR. Keep a single `dev` to `main` delivery ready and wait for a person to authorize its current content. Merge this route with a merge commit. Urgent hotfixes start from the deployed revision, target `main` and need an independent agent. Renovate targets `main`. A verified patch or digest can merge automatically after CI, a minor needs an agent, and a major needs an agent followed by a human. Carry each missing production change back to `dev` through its own cherry-pick PR with the same classification before the next `main` merge. A conflicted patch requires independent review.

On GitHub, an authorized agent requests an explicit merge with `gh workflow run delivery.yml --ref main -f merge_pr=NUMBER -f expected_head=FULL_SHA`. Use the account assigned to that agent. When the repository moves to Gitea, use its own agent account with the `gt` executable from `gitea/cli`.

Each merged `main` PR creates one release and one `vX.Y.Z` tag on its resulting commit, including maintenance. Conventional Commits determine the product increment independently of the dependency review class.

[Shared delivery and migration guide](https://github.com/fercri-dev/.github/blob/9c631075cf5be9c2ecc9d972a95dd9eb12bdbdbd/delivery/README.md)
