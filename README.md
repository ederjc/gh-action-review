# Copilot PR reviewer

This Python reviewer runs on GitHub-hosted Actions. It uses the GitHub Copilot SDK and a pinned [Matt Pocock review skill](https://github.com/mattpocock/skills/tree/0cf239c83ccd814b53e8d526dd7bef0e9a49aca3/skills/engineering/code-review). It reviews the proposed diff for material design mismatches, bugs, and blockers. It posts short reviews in GitHub Markdown and ASD-STE100, with code findings on changed lines. It never runs PR code or uses hardware.

## Set up the workflow

1. Publish this reviewer to a trusted distribution repository. Permit opted-in repositories to call its reusable workflow. Copy [the caller workflow](examples/copilot-review.yml) into the target repository's `.github/workflows/` directory. Replace the owner, repository, and both revision placeholders. Pin both revisions to the **same full commit SHA**.
2. Protect the target repository's default branch. Create a `copilot-review` environment and restrict it to that branch. The reviewer uses the environment only to store secrets (`deployment: false`), so its runs do not create deployments. Only opt in if repository policy permits sending its review inputs to Copilot. Inputs can include PR descriptions, diffs, review threads, linked local issue descriptions, and target-branch standards. Do not opt in if these can contain sensitive data that cannot be sent.
   GitHub blocks `pull_request_target` in public repositories by default, and the run then ends with **Startup failure**. In a public repository, add an Actions policy that applies only to the caller workflow:

   ```sh
   gh api -X POST repos/OWNER/REPO/actions/policies --input - <<'EOF'
   {"name":"Allow Copilot PR review","enforcement":"active",
    "conditions":{"workflow_path":{"include":[".github/workflows/copilot-review.yml"],"exclude":[]}},
    "rules":[{"type":"restrict_action_events","parameters":{"allowed_events":["pull_request_target","workflow_dispatch","workflow_call"]}}]}
   EOF
   ```

3. Configure the following environment secrets. Do not put an existing personal login token in the workflow or use the same token for two roles.

   | Secret | Purpose |
   | --- | --- |
   | `COPILOT_GITHUB_TOKEN` | Required fine-grained PAT with **Copilot Requests** access and a Copilot-enabled owner. The reviewer does not fall back to a logged-in user. |
   | `REVIEW_TOKEN` | Separate `ifx-makers-bot` credential, authorized by its owner and scoped to the target repository with **Pull requests: write**. Not used in the Actions bot mode. |
   | `REVIEW_MEMBERS_TOKEN` | For Infineon repositories. An authorized Infineon credential with **Members: read**, able to verify private membership. Not needed in the personal pilot. |
   | `REVIEW_DISTRIBUTION_TOKEN` | Optional read-only Contents credential when the distribution repository is private. |

4. Configure repository variables:

   | Variable | Value |
   | --- | --- |
   | `REVIEW_DATA_APPROVED` | `true` to opt in after the data review. |
   | `REVIEWER_LOGIN` | `ifx-makers-bot` (recommended), or `github-actions[bot]` if repository policy permits. |
   | `REVIEW_REQUIRED_CHECKS` | Explicit JSON array of required **CI check or commit status names**. Keep it in sync with GitHub, for example `["unit-tests"]`. Use `[]` only if no CI check is required. Do not include this reviewer. |

The workflow uses trusted default-branch code on `pull_request_target`. Do not add a checkout of the PR head, execute PR code, or pass the review token to a model process. The model receives bounded data in an empty SDK session with no tools or repository settings. Unsupported or incomplete diffs fail visibly instead of producing an approval.

## What contributors see

- The agent reviews open, non-draft PRs from active Infineon organization members with a branch in the target repository. Infineon repositories that are themselves forks are eligible. PRs from outside forks are not.
- A new eligible PR triggers on **Open** or **Ready for review**. Pushes do not trigger another review. Re-request `ifx-makers-bot` in **Reviewers** after changing the PR or after CI passes. The reviewer checks the delta since its last review and follows up in its existing threads. A target revision change, force-push, or unavailable delta can require a review of the full current PR diff.
- The agent uses **Approve** when no blockers remain and the configured required checks pass. Otherwise it uses **Comment** for review results. It never requests changes or changes merge rules. Keep required human approvals in place.
- The Actions bot fallback cannot use this re-request flow. Use **Actions → Copilot PR review → Run workflow** on the default branch and enter the PR number. This mode needs `pull-requests: write` in the caller and GitHub's **Allow GitHub Actions to create and approve pull requests** setting. Do not enable that setting if repository policy forbids it.

## Verify the pilot

The `ederjc/micropython-psoc-edge` pilot accepts only PRs by `ederjc` from a branch in that same repository. This exception is not available in other repositories. Start with a PR that contains only non-sensitive test changes. Confirm that GitHub accepts the review identity, an inline finding, a re-request (or manual fallback), a reply when the finding is fixed, and an approval after required checks pass. Do not change human merge rules to run this test.

Local regression tests do not need credentials:

```sh
python -m venv .venv
.venv/bin/python -m pip install --no-deps -r requirements.txt
.venv/bin/python -m unittest discover -s tests -v
```
