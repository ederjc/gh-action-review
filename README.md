# Copilot PR reviewer

This Python reviewer runs on GitHub-hosted Actions. It uses the GitHub Copilot SDK and a pinned [Matt Pocock review skill](https://github.com/mattpocock/skills/tree/0cf239c83ccd814b53e8d526dd7bef0e9a49aca3/skills/engineering/code-review). It reviews the proposed diff for material design mismatches, bugs, and blockers. It posts short reviews in GitHub Markdown and ASD-STE100, with code findings on changed lines. It never runs PR code or uses hardware.

## Set up the workflow

1. Publish this reviewer to a trusted distribution repository. Copy [the caller workflow](examples/copilot-review.yml) into the target repository's `.github/workflows/` directory. Replace `OWNER/REVIEWER` and pin `REVIEWER_SHA` to a full commit SHA. The caller job owns the `copilot-review` environment, because a reusable workflow cannot read the caller's environment secrets. If the distribution repository is private, allow Actions access from the opted-in repositories in its settings.
2. Protect the target repository's default branch. Create a `copilot-review` environment and restrict it to that branch. The caller sets `deployment: false`, so its runs do not create deployments. Only opt in if repository policy permits sending its review inputs to Copilot. Inputs can include PR descriptions, diffs, review threads, linked local issue descriptions, and target-branch standards. Do not opt in if these can contain sensitive data that cannot be sent.
   GitHub blocks `pull_request_target` in public repositories by default, and the run then ends with **Startup failure**. In a public repository, add an Actions policy that applies only to the caller workflow:

   ```sh
   gh api -X POST repos/OWNER/REPO/actions/policies --input - <<'EOF'
   {"name":"Allow Copilot PR review","enforcement":"active",
    "conditions":{"workflow_path":{"include":[".github/workflows/copilot-review.yml"],"exclude":[]}},
    "rules":[{"type":"restrict_action_events","parameters":{"allowed_events":["pull_request_target","workflow_dispatch"]}}]}
   EOF
   ```

3. Configure these as organization Actions secrets with **Selected repositories** access. Grant each opted-in repository access to both secrets. Organization secrets are not restricted by the `copilot-review` environment's branch rules. Keep the two credentials separate.

   | Secret | Purpose |
   | --- | --- |
   | `DES_EPE_CP_TOKEN` | Fine-grained PAT with **Copilot Requests** access and a Copilot-enabled owner. The reviewer does not fall back to a logged-in user. |
   | `DES_EPE_BOT_TOKEN` | PAT from `ifx-makers-bot`. It posts reviews as `ifx-makers-bot` and verifies Infineon membership even in the Actions bot fallback. For a classic PAT on private Infineon repositories, use `repo` and `read:org`, and authorize SAML SSO if required. To post reviews, the bot needs write access to the target repository. To verify private membership, it must be an organization member. |

   When updating an existing caller, change the secret references and remove `members_token` when you update the action pin.

4. Configure repository variables:

   | Variable | Value |
   | --- | --- |
   | `REVIEWER_LOGIN` | `ifx-makers-bot` (recommended), or `github-actions[bot]` if repository policy permits. |
   | `REVIEW_MODEL` | Optional Copilot model ID, for example `claude-sonnet-4.6`. If unset or blank, the review sessions use Copilot Fusion Standard (`fusion`). Other models use their default effort. |
   | `REVIEW_REQUIRED_CHECKS` | Explicit JSON array of required **CI check or commit status names**. Keep it in sync with GitHub, for example `["unit-tests"]`. Use `[]` only if no CI check is required. Do not include this reviewer. |

The caller passes `REVIEW_MODEL` as an environment variable. The run log shows the configured model ID, not the underlying model selected by Fusion.

### Usage records

Each run that calls a model uploads the single-file artifact `copilot-review-usage.json` without ZIP packaging. The artifact is scoped to its workflow run; the JSON includes the run ID and attempt for later aggregation. Failed runs also upload one, because model calls cost money even when the review is not posted. Runs that skip the PR upload nothing. Set the action input `usage_retention_days` to change the retention (default 90 days).

```json
{
  "schema": 2,
  "configured_model": "fusion",
  "repository": "owner/repo", "pr": 4, "run_id": "123", "run_attempt": "1",
  "base": "<sha>", "head": "<sha>", "review_kind": "full",
  "started_at": "...", "finished_at": "...", "outcome": "APPROVE",
  "calls": [{"axis": "Standards", "model": "<actual model>", "input_tokens": 0, "output_tokens": 0,
             "cache_read_tokens": 0, "cache_write_tokens": 0, "reasoning_tokens": 0,
             "nano_aiu": 0, "sdk_cost": null, "duration_ms": 0, "fusion_phase": null, "fusion_source_model": null}],
  "totals": {"calls": 1, "input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0,
             "cache_write_tokens": 0, "reasoning_tokens": 0, "nano_aiu": 0,
             "ai_credits": 0, "estimated_cost_usd": 0, "sdk_cost": null}
}
```

`outcome` is `APPROVE`, `COMMENT`, or `failed`. Each entry in `calls` is one model API call. `axis` identifies `Standards`, `Spec`, or `Similarity`. The final similarity pass runs only when new findings share a file; it groups findings only when one fix resolves the same underlying issue. It keeps one finding and preserves blocker severity. If the pass fails, the reviewer keeps all findings. `model` is the model that ran. With `fusion`, this is the model Fusion selected. `fusion_phase` and `fusion_source_model` are set only for multi-phase Fusion calls. `nano_aiu` and `sdk_cost` come from experimental SDK fields and can be empty. `sdk_cost` is **not** a dollar amount. The totals convert nano AIU to AI credits (divide by 1,000,000,000) and estimated USD (1 AI credit = $0.01). When any call lacks AI units, all three AI-unit totals are `null` rather than a misleading partial sum; the `sdk_cost` total is also `null` if any call lacks it. Use the estimate for tracking, not as the billed amount; compare it with the GitHub billing report. Schema 2 renames `cost` to `sdk_cost` and adds `ai_credits` and `estimated_cost_usd`. To collect the records, list the artifacts with `gh api repos/<owner>/<repo>/actions/artifacts --paginate` and select those named `copilot-review-usage.json`. Earlier artifacts named `copilot-review-usage` or beginning with `copilot-review-usage-` remain ZIPs.

The workflow uses trusted default-branch code on `pull_request_target`. Do not add a checkout of the PR head, execute PR code, or pass the review token to a model process. The model receives bounded data in an empty SDK session with no tools or repository settings. If GitHub omits a patch for a text file, the reviewer compares its base and head blobs and builds a bounded unified diff. Binary files, oversized text diffs, and other files that cannot be reconstructed are reported as unreviewed; the reviewer posts a comment instead of approving.

## What contributors see

- The agent reviews open, non-draft PRs from active Infineon organization members with a branch in the target repository. Infineon repositories that are themselves forks are eligible. PRs from outside forks are not.
- A new eligible PR triggers on **Open** or **Ready for review**. Pushes do not trigger another review. Re-request `ifx-makers-bot` in **Reviewers** after changing the PR or after CI passes. The reviewer checks the delta since its last review and follows up in its existing threads. A target revision change, force-push, or unavailable delta can require a review of the full current PR diff.
- The agent reads recent inline review comments on files it is reviewing. If it independently confirms the same issue, it adds a 👍 reaction instead of posting another inline comment. An agreed blocker prevents approval and is reassessed against the full PR diff on the next review.
- Before posting, a final similarity pass checks new findings in the same file. It merges only clear duplicates that need the same fix; it keeps separate findings when uncertain and preserves blocker severity.
- The agent uses **Approve** when no blockers remain and the configured required checks pass. Otherwise it uses **Comment** for review results. It never requests changes or changes merge rules. Keep required human approvals in place.
- The Actions bot fallback cannot use this re-request flow. Use **Actions → Copilot PR review → Run workflow** on the default branch and enter the PR number. This mode needs `pull-requests: write` in the caller and GitHub's **Allow GitHub Actions to create and approve pull requests** setting. Do not enable that setting if repository policy forbids it.

## Verify the reviewer

Adding the workflow is the repository's opt-in to sending review inputs to Copilot. GitHub loads `pull_request_target` from the default branch, so a PR that first adds the workflow cannot trigger its own review. After merge and configuration, request a review on an eligible PR and check the review identity and usage artifact. Do not change merge rules for this test.

Local regression tests do not need credentials:

```sh
python -m venv .venv
.venv/bin/python -m pip install --no-deps -r requirements.txt
.venv/bin/python -m unittest discover -s tests -v
```
