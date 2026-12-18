import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from github_api import (
    SHA, GitHub, ReviewError, baseline, delta_anchors, delta_patches, eligible, event_pr,
    pr_patches, required_checks_pass, spec_context, target_context,
)


ROOT = Path(__file__).resolve().parent
REVIEW_MARKER = re.compile(r"\n\n<!-- copilot-pr-review: (\{[^\n]*\}) -->$")
FINDING_MARKER = "\n\n<!-- copilot-pr-finding -->"
FINDING_PREFIX = re.compile(r"^\*\*(?:Standards|Spec)\*\* · (Blocker|Finding): ")
UNSAFE_MARKDOWN = re.compile(r"</?[a-z!]|https?://|!\[|\]\(|\]\[|(?<!\w)@[\w-]", re.I)
CODE_SPAN = re.compile(r"(?<![\\`])(`+)(?!`)(.+?)(?<!`)(\1)(?!`)", re.S)
MAX_PEER_COMMENTS = 24
USAGE_TOTALS = (
    "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
    "reasoning_tokens",
)
# One usage record per run that calls the model; written to REVIEW_USAGE_FILE.
usage = {}


def write_usage(outcome):
    path = os.environ.get("REVIEW_USAGE_FILE")
    if not path or "calls" not in usage:
        return
    calls = usage["calls"]
    totals = {
        key: sum(call[key] for call in calls if call.get(key) is not None) for key in USAGE_TOTALS
    }
    totals["sdk_cost"] = (
        sum(call["sdk_cost"] for call in calls)
        if calls and all(call.get("sdk_cost") is not None for call in calls) else None
    )
    nano_aiu = (
        sum(call["nano_aiu"] for call in calls)
        if calls and all(call.get("nano_aiu") is not None for call in calls) else None
    )
    totals.update(
        nano_aiu=nano_aiu,
        ai_credits=nano_aiu / 1_000_000_000 if nano_aiu is not None else None,
        estimated_cost_usd=nano_aiu / 100_000_000_000 if nano_aiu is not None else None,
    )
    record = {
        "schema": 2,
        **usage,
        "outcome": outcome,
        "finished_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "totals": {"calls": len(calls), **totals},
    }
    Path(path).write_text(json.dumps(record, indent=2) + "\n")


def env(name):
    value = os.environ.get(name)
    if not value:
        raise ReviewError(f"{name} is not configured.")
    return value


def review_state(reviews, reviewer):
    states = []
    for review in reviews:
        if (review.get("user") or {}).get("login", "").casefold() != reviewer:
            continue
        marker = REVIEW_MARKER.search(review.get("body") or "")
        if not marker or review.get("state") not in {"APPROVED", "COMMENTED", "DISMISSED"}:
            continue
        state = json.loads(marker[1])
        if (
            not SHA.fullmatch(state["base"]) or not SHA.fullmatch(state["head"])
            or state["head"] != review["commit_id"]
            or not isinstance(state["resolved"], list)
            or any(type(comment) is not int for comment in state["resolved"])
            or not isinstance(state["run"], str)
            or type(state.get("agreed_blocker", False)) is not bool
        ):
            raise ReviewError("The previous review contains invalid state.")
        states.append(state)
    return states


def threads_for(comments, reviewer, resolved):
    threads = {}
    for comment in comments:
        body = comment.get("body", "")
        if (
            (comment.get("user") or {}).get("login", "").casefold() == reviewer
            and body.endswith(FINDING_MARKER)
            and not comment.get("in_reply_to_id")
            and comment["id"] not in resolved
        ):
            finding = body.removesuffix(FINDING_MARKER)
            prefix = FINDING_PREFIX.match(finding)
            if not prefix:
                raise ReviewError("A previous finding has an invalid format.")
            threads[comment["id"]] = {
                "id": comment["id"],
                "path": comment["path"],
                "line": comment.get("line"),
                "side": comment.get("side"),
                "body": finding,
                "blocking": prefix[1] == "Blocker",
                "replies": [],
            }
    for comment in comments:
        thread = threads.get(comment.get("in_reply_to_id"))
        user = (comment.get("user") or {}).get("login", "")
        if thread:
            thread["replies"].append({
                "reviewer": user.casefold() == reviewer,
                "body": comment["body"].split("\n\n<!-- copilot-pr-reply: ", 1)[0][:800],
            })
    if len(threads) > 24:
        raise ReviewError("Too many unresolved review threads.")
    for thread in threads.values():
        thread["replies"] = thread["replies"][-5:]
    return threads


def peer_comments_for(comments, reviewer, author, paths):
    peers = {}
    excluded = {reviewer, author}
    for comment in reversed(comments):
        login = ((comment.get("user") or {}).get("login") or "").casefold()
        body = comment.get("body") or ""
        if (
            not comment.get("in_reply_to_id")
            and comment["path"] in paths
            and login and login not in excluded
            and body.strip()
        ):
            peers[comment["id"]] = {
                "id": comment["id"], "path": comment["path"],
                "line": comment.get("line"), "side": comment.get("side"),
                "body": body[:800], "replies": [],
            }
            if len(peers) == MAX_PEER_COMMENTS:
                break
    for comment in reversed(comments):
        peer = peers.get(comment.get("in_reply_to_id"))
        body = comment.get("body") or ""
        if peer is not None and len(peer["replies"]) < 3 and body.strip():
            peer["replies"].insert(0, body[:400])
    return peers


def quote_unsafe(part):
    # Outside code spans, drop stray backticks and render unsafe tokens as inline code.
    return re.sub(
        r"\S+",
        lambda m: f"`{m[0]}`" if UNSAFE_MARKDOWN.search(m[0]) else m[0],
        part.replace("`", ""),
    )


def safe_markdown(value):
    parts = CODE_SPAN.split(value)
    # split() yields text, opener, content, closer, text, ...
    for i in range(0, len(parts), 4):
        part = quote_unsafe(parts[i])
        # Keep added backticks from merging with a neighbouring code span delimiter.
        if i and part.startswith("`"):
            part = " " + part
        if i + 1 < len(parts) and part.endswith("`"):
            part += " "
        parts[i] = part
    return "".join(parts)


def text(value, limit, *, optional=False):
    if not isinstance(value, str):
        raise ReviewError("The model returned invalid GitHub Markdown.")
    if len(value) > limit:
        value = value[:limit - 1].rstrip() + "…"
    value = safe_markdown(value)
    if not optional and not value.strip():
        raise ReviewError("The model returned an empty finding.")
    return value.strip()


def apply_similarity_groups(findings, groups):
    def unchanged():
        retained = [finding.copy() for finding in findings]
        counts = {
            axis: sum(finding["axis"] == axis for finding in retained)
            for axis in ("Standards", "Spec")
        }
        for finding in retained:
            finding.pop("axis", None)
            finding.pop("similarity_id", None)
        return retained, counts

    if not groups:
        return unchanged()
    by_id = {finding["similarity_id"]: finding for finding in findings}
    claimed, dropped, replacements = set(), set(), {}
    for group in groups:
        if not isinstance(group, dict):
            print("Similarity results were invalid; keeping all findings.", file=sys.stderr)
            return unchanged()
        ids = group.get("ids")
        keep_id = group.get("keep_id")
        if (
            not isinstance(ids, list) or not 2 <= len(ids) <= 8
            or any(not isinstance(ident, str) for ident in ids)
            or len(ids) != len(set(ids)) or keep_id not in ids
            or any(ident not in by_id for ident in ids)
            or claimed.intersection(ids)
        ):
            print("Similarity results were invalid; keeping all findings.", file=sys.stderr)
            return unchanged()
        members = [by_id[ident] for ident in ids]
        if len({member["path"] for member in members}) != 1:
            print("Similarity results crossed file boundaries; keeping all findings.", file=sys.stderr)
            return unchanged()
        claimed.update(ids)
        preferred = by_id[keep_id]
        blockers = [
            member for member in members
            if FINDING_PREFIX.match(member["body"])[1] == "Blocker"
        ]
        selected = preferred if not blockers or preferred in blockers else blockers[0]
        replacements[selected["similarity_id"]] = selected
        dropped.update(ident for ident in ids if ident != selected["similarity_id"])

    merged = []
    for finding in findings:
        if finding["similarity_id"] in dropped:
            continue
        selected = replacements.get(finding["similarity_id"], finding).copy()
        merged.append(selected)
    counts = {
        axis: sum(finding["axis"] == axis for finding in merged)
        for axis in ("Standards", "Spec")
    }
    for finding in merged:
        finding.pop("axis", None)
        finding.pop("similarity_id", None)
    return merged, counts


def validate_result(result, anchors, threads, peer_comments, *, similarity_groups=()):
    findings, replies, resolved, seen = [], {}, set(), set()
    agreements = {}
    by_anchor = {}
    counts = {}
    blocked = False
    for thread in result["Standards"]["threads"]:
        ident = thread["id"]
        if ident not in threads or ident in replies:
            raise ReviewError("The model cited an unexpected review thread.")
        reply = text(thread["reply"], 350, optional=True)
        if thread["state"] == "fixed":
            if not reply:
                raise ReviewError("A fixed thread requires a reason.")
            resolved.add(ident)
        elif thread["state"] != "open":
            raise ReviewError("The model returned an invalid thread state.")
        replies[ident] = reply
    if set(replies) != set(threads) or result["Spec"]["threads"]:
        raise ReviewError("The model returned an invalid prior-thread assessment.")
    existing = {
        (threads[ident]["path"], threads[ident]["blocking"], FINDING_PREFIX.sub("", threads[ident]["body"]).casefold())
        for ident in threads.keys() - resolved
    }
    for axis in ("Standards", "Spec"):
        counts[axis] = 0
        report = result[axis]
        if len(report["findings"]) > 4:
            raise ReviewError("The model exceeded the finding limit.")
        for finding_index, finding in enumerate(report["findings"]):
            similarity_id = f"{axis}:{finding_index}"
            anchor = finding["path"], finding["side"], finding["line"]
            body = text(finding["body"], 500)
            if anchor not in anchors:
                raise ReviewError("The model cited a line outside the current review scope.")
            peer_id = finding["existing_comment_id"]
            if peer_id is not None:
                peer = peer_comments.get(peer_id) if type(peer_id) is int else None
                if peer is None or peer["path"] != anchor[0]:
                    raise ReviewError("The model cited an unexpected peer review comment.")
                agreements[peer_id] = agreements.get(peer_id, False) or finding["blocking"]
                continue
            key = (*anchor, finding["blocking"], body.casefold())
            if key in seen or (anchor[0], finding["blocking"], body.casefold()) in existing:
                continue
            seen.add(key)
            entry = {
                "path": anchor[0], "side": anchor[1], "line": anchor[2],
                "body": f"**{axis}** · {'Blocker' if finding['blocking'] else 'Finding'}: {body}" + FINDING_MARKER,
                "axis": axis, "similarity_id": similarity_id,
            }
            # One comment per line: keep the first finding unless a later one is a blocker.
            earlier = by_anchor.get(anchor)
            if earlier:
                if not finding["blocking"] or earlier["blocking"]:
                    continue
                findings.remove(earlier["entry"])
                counts[earlier["axis"]] -= 1
            by_anchor[anchor] = {"entry": entry, "axis": axis, "blocking": finding["blocking"]}
            blocked |= finding["blocking"]
            counts[axis] += 1
            findings.append(entry)
    findings, counts = apply_similarity_groups(findings, similarity_groups)
    blocked |= any(FINDING_PREFIX.match(finding["body"])[1] == "Blocker" for finding in findings)
    blocked |= any(threads[ident]["blocking"] for ident in threads.keys() - resolved)
    return findings, replies, resolved, blocked or any(agreements.values()), counts, agreements


def assess(data, skill, token):
    if not token.startswith("github_pat_") or len(token) <= len("github_pat_"):
        raise ReviewError("COPILOT_GITHUB_TOKEN must be a fine-grained PAT.")
    model = os.environ.get("REVIEW_MODEL", "").strip() or "fusion"
    print(f"Configured review model: {model!r}.")
    usage.update(configured_model=model, calls=[])
    with tempfile.TemporaryDirectory(prefix="copilot-review-") as directory:
        usage_path = Path(directory) / "usage.json"
        process_env = {
            "PATH": os.defpath,
            "HOME": directory,
            "TMPDIR": directory,
            "XDG_CONFIG_HOME": directory,
            "XDG_CACHE_HOME": directory,
            "COPILOT_GITHUB_TOKEN": token,
            "REVIEW_MODEL": model,
            "REVIEW_USAGE_PATH": str(usage_path),
        }
        try:
            output = subprocess.run(
                [sys.executable, "-I", ROOT / "model_worker.py", skill],
                input=json.dumps(data), text=True, capture_output=True, check=True,
                timeout=300, cwd=directory, env=process_env,
            ).stdout
        except subprocess.TimeoutExpired:
            raise ReviewError("The Copilot SDK review timed out.") from None
        except subprocess.CalledProcessError:
            raise ReviewError(
                "The Copilot SDK did not return a valid review. Check PAT access, model availability, and skill configuration."
            ) from None
        finally:
            try:
                usage["calls"] = json.loads(usage_path.read_text())
            except (OSError, ValueError):
                pass
    return json.loads(output)


def verified_checks():
    required = json.loads(env("REVIEW_REQUIRED_CHECKS"))
    if not isinstance(required, list) or not all(isinstance(name, str) and name for name in required):
        raise ReviewError("REVIEW_REQUIRED_CHECKS must be a JSON list of non-empty check names.")
    return required


def run():
    event = json.loads(Path(env("GITHUB_EVENT_PATH")).read_text())
    reviewer = env("REVIEWER_LOGIN").casefold()
    if reviewer not in {"ifx-makers-bot", "github-actions[bot]"}:
        raise ReviewError("Unsupported GitHub review identity.")
    kind = env("GITHUB_EVENT_NAME")
    number = event_pr(kind, event, reviewer)
    if number is None:
        print("Skipped: event does not request this reviewer.")
        return
    repository = env("GITHUB_REPOSITORY").casefold()
    if not re.fullmatch(r"[a-z0-9-]+/[a-z0-9_.-]+", repository):
        raise ReviewError("Invalid repository identifier.")
    default_branch = event["repository"]["default_branch"]
    if env("GITHUB_REF") != f"refs/heads/{default_branch}":
        raise ReviewError("The reviewer must run from the default branch.")
    repo = f"/repos/{repository}"
    path = f"{repo}/pulls/{number}"
    api = GitHub(env("GITHUB_TOKEN"))
    pr = api.get(path)
    bot_token = os.environ.get("REVIEW_TOKEN")
    author = pr["user"]["login"].casefold()
    if author == reviewer or not eligible(pr, repository, bot_token):
        print("Skipped: PR eligibility was not verified.")
        return
    run_id = env("GITHUB_RUN_ID")
    if not run_id.isascii() or not run_id.isdecimal():
        raise ReviewError("Invalid workflow run ID.")
    current = baseline(pr)
    states = review_state(api.pages(f"{path}/reviews"), reviewer)
    if any(state["run"] == run_id for state in states):
        print("Skipped: this workflow run has already submitted a review.")
        return
    previous = states[-1] if states else None
    if previous and (previous["base"], previous["head"]) == current and event.get("action") in {
        "opened", "ready_for_review"
    }:
        print("Skipped: this ready revision has already been reviewed.")
        return

    required = verified_checks()
    copilot_token = env("COPILOT_GITHUB_TOKEN")
    review_token = env("REVIEW_TOKEN") if reviewer == "ifx-makers-bot" else env("GITHUB_TOKEN")
    if copilot_token in (bot_token, review_token):
        raise ReviewError("Copilot and GitHub review operations must use different credentials.")
    writer = GitHub(review_token)
    if reviewer == "ifx-makers-bot" and writer.get("/user")["login"].casefold() != reviewer:
        raise ReviewError("The posting credential does not belong to ifx-makers-bot.")
    resolved = set(previous["resolved"]) if previous else set()
    comments = list(api.pages(f"{path}/comments"))
    threads = threads_for(comments, reviewer, resolved)
    full, anchors, unreviewable = pr_patches(api, path, pr["changed_files"], *current)
    if not anchors and not threads and not unreviewable:
        raise ReviewError("The PR has no reviewable diff.")
    # A reaction is not one of our inline threads, so recheck agreed blockers against the full diff.
    incremental = None if previous and previous.get("agreed_blocker") else delta_patches(
        api, repo, previous, current
    )
    delta, review_lines = full, anchors
    if incremental is not None:
        delta, delta_lines, _ = incremental
        review_lines = delta_anchors(api, repo, previous, anchors, delta, delta_lines)
        if review_lines is None:
            print("Using the full PR diff: the prior removal anchors could not be verified.")
            delta, review_lines = full, anchors
    if delta or threads:
        peer_comments = peer_comments_for(
            comments, reviewer, author, {file_path for file_path, _, _ in review_lines}
        )
        description, specs = spec_context(api, repo, pr)
        data = {
            "title": pr["title"],
            "description": description,
            "related_specs": specs,
            "diff": delta,
            "anchors": sorted(review_lines),
            "target_standards": target_context(api, repo, current[0], delta),
            "earlier_context": {thread["path"]: full.get(thread["path"]) for thread in threads.values()},
            "threads": list(threads.values()),
            "peer_comments": list(peer_comments.values()),
        }
        skill = Path(env("REVIEW_SKILL_FILE")).resolve(strict=True)
        usage.update(
            repository=repository, pr=number, run_id=run_id,
            run_attempt=os.environ.get("GITHUB_RUN_ATTEMPT"), base=current[0], head=current[1],
            review_kind="full" if delta is full else "delta",
            started_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )
        result = assess(data, skill, copilot_token)
        similarity = result.get("similarity", {})
        similarity_groups = similarity.get("groups", []) if isinstance(similarity, dict) else []
        findings, replies, newly_resolved, blocked, counts, agreements = validate_result(
            result, review_lines, threads, peer_comments, similarity_groups=similarity_groups
        )
        resolved.update(newly_resolved)
    else:
        findings, replies, blocked, counts, agreements = [], {}, False, {"Standards": 0, "Spec": 0}, {}
    assert_current(api, path, repository, bot_token, current)
    for ident, reply in replies.items():
        marker = f"\n\n<!-- copilot-pr-reply: {run_id}:{ident} -->"
        already_sent = any(
            (comment.get("user") or {}).get("login", "").casefold() == reviewer
            and comment.get("in_reply_to_id") == ident
            and comment["body"].endswith(marker)
            for comment in comments
        )
        if reply and not already_sent:
            assert_current(api, path, repository, bot_token, current)
            writer.post(f"{path}/comments/{ident}/replies", {"body": reply + marker})
    checks_pass = required_checks_pass(api, repo, current[1], required)
    for ident in agreements:
        assert_current(api, path, repository, bot_token, current)
        writer.post(f"{repo}/pulls/comments/{ident}/reactions", {"content": "+1"})
    assert_current(api, path, repository, bot_token, current)
    summary = f"Standards findings: {counts['Standards']}. Spec findings: {counts['Spec']}."
    if not checks_pass:
        summary = "Required checks have not passed. See the review comments for any findings."
    elif blocked:
        summary = "This revision has open blockers. See the review comments."
    elif not findings:
        summary = "No new blockers found."
    if unreviewable:
        summary += (
            f" Review incomplete: GitHub did not provide a patch for "
            f"{len(unreviewable)} changed file(s). No automatic approval."
        )
    state = {"base": current[0], "head": current[1], "resolved": sorted(resolved), "run": run_id}
    if any(agreements.values()):
        state["agreed_blocker"] = True
    verdict = "APPROVE" if checks_pass and not blocked and not unreviewable else "COMMENT"
    payload = {
        "event": verdict,
        "commit_id": current[1],
        "body": f"{summary}\n\n<!-- copilot-pr-review: {json.dumps(state, separators=(',', ':'))} -->",
    }
    if findings:
        payload["comments"] = findings
    writer.post(f"{path}/reviews", payload)
    print(f"Submitted {verdict} after reviewing the current PR revision.")
    return verdict


def assert_current(api, path, repository, membership, current):
    fresh = api.get(path)
    if baseline(fresh) != current or not eligible(fresh, repository, membership):
        raise ReviewError("The PR changed during review. Request a review of the current revision.")


if __name__ == "__main__":
    outcome = "failed"
    try:
        outcome = run() or "skipped"
    except (ReviewError, KeyError, TypeError, ValueError, OSError) as exc:
        message = str(exc) if isinstance(exc, ReviewError) else "Invalid or unavailable reviewer input."
        sys.exit(f"Review failed: {message}")
    finally:
        try:
            write_usage(outcome)
        except OSError as exc:
            print(f"Could not write the usage record: {exc}", file=sys.stderr)
