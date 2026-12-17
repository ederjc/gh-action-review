import base64
import difflib
import json
import re
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener


ORG = "Infineon"
MAX_FILES = 80
MAX_DIFF_BYTES = 90_000
MAX_TEXT_FILE_BYTES = 5_000_000
SHA = re.compile(r"[a-f0-9]{40}")
HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


class ReviewError(Exception):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class GitHub:
    def __init__(self, token):
        self.token = token
        self.opener = build_opener(NoRedirect)

    def get(self, path, *, missing=False):
        return self._request("GET", path, missing=missing)

    def post(self, path, payload):
        return self._request("POST", path, payload)

    def _request(self, method, path, payload=None, *, missing=False):
        request = Request(
            "https://api.github.com" + path,
            method=method,
            data=None if payload is None else json.dumps(payload).encode(),
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
                "Content-Type": "application/json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "copilot-pr-review",
            },
        )
        try:
            with self.opener.open(request, timeout=30) as response:
                body = response.read(12_000_001)
        except HTTPError as exc:
            if missing and exc.code == 404:
                return None
            raise ReviewError(f"GitHub {method} failed (HTTP {exc.code}).") from None
        except (URLError, TimeoutError):
            raise ReviewError(f"GitHub {method} did not respond.") from None
        if len(body) > 12_000_000:
            raise ReviewError("GitHub response exceeds the review limit.")
        return json.loads(body) if body else True

    def pages(self, path):
        for page in range(1, 21):
            separator = "&" if "?" in path else "?"
            batch = self.get(f"{path}{separator}per_page=100&page={page}")
            yield from batch
            if len(batch) < 100:
                return
        raise ReviewError("GitHub pagination exceeds the review limit.")


def event_pr(kind, event, reviewer):
    if kind == "workflow_dispatch":
        if reviewer != "github-actions[bot]":
            return None
        number = event.get("inputs", {}).get("pr", "")
        if not isinstance(number, str) or not re.fullmatch(r"[1-9][0-9]{0,9}", number):
            raise ReviewError("Manual review requires a positive PR number.")
        return int(number)
    if kind != "pull_request_target":
        return None
    action = event.get("action")
    if action == "review_requested":
        requested = (event.get("requested_reviewer") or {}).get("login", "")
        if requested.casefold() != reviewer.casefold():
            return None
    elif action not in {"opened", "ready_for_review"}:
        return None
    return event["number"]


def eligible(pr, repository, membership_token=None):
    if pr["state"] != "open" or pr["draft"] or pr["user"]["type"] != "User":
        return False
    head = pr["head"].get("repo")
    base = pr["base"]["repo"]
    if not head or head["id"] != base["id"] or base["full_name"].casefold() != repository:
        return False
    author = pr["user"]["login"]
    if repository.split("/")[0] != ORG.casefold():
        return False
    if not membership_token:
        raise ReviewError("No credential is configured to verify organization membership.")
    member = GitHub(membership_token).get(f"/orgs/{ORG}/members/{quote(author, safe='')}", missing=True)
    return member is True


def baseline(pr):
    base, head = pr["base"]["sha"], pr["head"]["sha"]
    if not SHA.fullmatch(base) or not SHA.fullmatch(head):
        raise ReviewError("GitHub returned an invalid review baseline.")
    return base, head


def change_lines(file):
    patch = file.get("patch")
    additions, deletions = file["additions"], file["deletions"]
    if not patch:
        if additions or deletions or file["status"] not in {"renamed", "copied"}:
            raise ReviewError("A changed file has no reviewable patch.")
        return set()
    changes = set()
    seen_add = seen_del = remaining_old = remaining_new = 0
    old = new = 0
    started = False
    for row in patch.split("\n"):
        match = HUNK.match(row)
        if match:
            if remaining_old or remaining_new:
                raise ReviewError("GitHub returned an incomplete diff hunk.")
            old, old_count, new, new_count = match.groups()
            old, new = int(old), int(new)
            remaining_old = int(old_count if old_count is not None else "1")
            remaining_new = int(new_count if new_count is not None else "1")
            started = True
        elif started and row.startswith("+"):
            changes.add(("RIGHT", new))
            seen_add += 1
            new += 1
            remaining_new -= 1
        elif started and row.startswith("-"):
            changes.add(("LEFT", old))
            seen_del += 1
            old += 1
            remaining_old -= 1
        elif started and row.startswith(" "):
            old += 1
            new += 1
            remaining_old -= 1
            remaining_new -= 1
        elif row not in {"", "\\ No newline at end of file"}:
            raise ReviewError("GitHub returned an invalid diff hunk.")
        if remaining_old < 0 or remaining_new < 0:
            raise ReviewError("GitHub returned an invalid diff hunk.")
    if remaining_old or remaining_new or not started or (seen_add, seen_del) != (additions, deletions):
        raise ReviewError("GitHub returned a partial patch.")
    return changes


def file_text(api, repo, path, ref):
    document = api.get(
        f"{repo}/contents/{quote(path)}?ref={quote(ref, safe='')}", missing=True
    )
    if not isinstance(document, dict) or document.get("type") != "file":
        return None
    sha = document.get("sha", "")
    if not isinstance(sha, str) or not SHA.fullmatch(sha):
        return None
    blob = api.get(f"{repo}/git/blobs/{sha}", missing=True)
    if (
        not isinstance(blob, dict)
        or blob.get("encoding") != "base64"
        or not isinstance(blob.get("content"), str)
    ):
        return None
    try:
        content = base64.b64decode(blob.get("content", ""))
        if len(content) > MAX_TEXT_FILE_BYTES or b"\0" in content:
            return None
        return content.decode("utf-8")
    except (TypeError, ValueError, UnicodeDecodeError):
        return None


def reconstructed_patch(api, repo, file, base, head):
    old_path = file.get("previous_filename", file["filename"])
    old = file_text(api, repo, old_path, base)
    new = file_text(api, repo, file["filename"], head)
    if old is None and file["status"] == "added":
        old = ""
    if new is None and file["status"] == "removed":
        new = ""
    if old is None or new is None:
        return None
    diff = list(difflib.unified_diff(
        old.splitlines(), new.splitlines(), fromfile="", tofile="", n=3, lineterm=""
    ))
    if len(diff) < 3:
        return None
    patch = "\n".join(diff[2:])
    if not patch or len(patch.encode()) > MAX_DIFF_BYTES:
        return None
    return patch


def patches(files, *, api=None, repo=None, base=None, head=None):
    if len(files) > MAX_FILES:
        raise ReviewError("The PR exceeds the changed-file limit.")
    data = {}
    anchors = set()
    unreviewable = []
    seen = set()
    for file in files:
        path = file["filename"]
        if path in seen:
            raise ReviewError("GitHub returned a duplicate changed path.")
        seen.add(path)
        if not file.get("patch"):
            patch = (
                reconstructed_patch(api, repo, file, base, head)
                if api and repo and base and head else None
            )
            if patch is None:
                unreviewable.append(path)
                continue
            file = {**file, "patch": patch}
        data[path] = file["patch"]
        anchors.update((path, side, line) for side, line in change_lines(file))
    if len(json.dumps(data).encode()) > MAX_DIFF_BYTES:
        raise ReviewError("The diff exceeds the review size limit.")
    return data, anchors, unreviewable


def pr_patches(api, path, count, base, head):
    if count > MAX_FILES:
        raise ReviewError("The PR exceeds the changed-file limit.")
    files = api.get(f"{path}/files?per_page=100")
    if len(files) != count:
        raise ReviewError("GitHub did not return every changed file.")
    repo = path.rsplit("/pulls/", 1)[0]
    return patches(files, api=api, repo=repo, base=base, head=head)


def delta_patches(api, repo, previous, current):
    if not previous or previous["base"] != current[0]:
        return None
    old, new = previous["head"], current[1]
    if old == new:
        return {}, set(), []
    comparison = api.get(f"{repo}/compare/{old}...{new}?per_page=1", missing=True)
    if not comparison or comparison["status"] != "ahead":
        return None
    files = comparison.get("files")
    if files is None or len(files) > MAX_FILES:
        return None
    try:
        data, lines, unreviewable = patches(
            files, api=api, repo=repo, base=current[0], head=current[1]
        )
    except ReviewError as exc:
        print(f"Using the full PR diff: {exc}")
        return None
    return data, lines, unreviewable


def delta_anchors(api, repo, previous, current_anchors, delta, delta_lines):
    right = current_anchors & {anchor for anchor in delta_lines if anchor[1] == "RIGHT"}
    if not any(anchor[1] == "LEFT" for anchor in delta_lines):
        return right
    # A delta's LEFT lines refer to the old head. Compare removed lines in both
    # PR snapshots instead, where LEFT coordinates refer to the same merge base.
    comparison = api.get(f"{repo}/compare/{previous['base']}...{previous['head']}?per_page=1", missing=True)
    if not comparison or comparison.get("files") is None:
        return None
    try:
        _, old_anchors, _ = patches(
            comparison["files"], api=api, repo=repo, base=previous["base"], head=previous["head"]
        )
    except ReviewError as exc:
        print(f"Using the full PR diff: {exc}")
        return None
    new_left = {
        anchor for anchor in current_anchors - old_anchors if anchor[1] == "LEFT" and anchor[0] in delta
    }
    return right | new_left


def target_context(api, repo, base, paths):
    standards = {}
    directories = {""}
    for path in paths:
        parts = path.split("/")[:-1]
        directories.update("/".join(parts[:index]) + "/" for index in range(1, len(parts) + 1))
    for directory in sorted(directories)[:12]:
        names = ("AGENTS.md", "CONTRIBUTING.md", "CODING_STANDARDS.md") if not directory else ("AGENTS.md",)
        for name in names:
            path = directory + name
            document = api.get(f"{repo}/contents/{quote(path)}?ref={base}", missing=True)
            if isinstance(document, dict) and document.get("encoding") == "base64":
                content = base64.b64decode(document["content"]).decode(errors="replace")
                standards[path] = content[:4000]
    return standards


def spec_context(api, repo, pr):
    description = (pr.get("body") or "")[:12_000]
    refs = dict.fromkeys(re.findall(r"(?im)\b(?:closes?|fix(?:e[sd])?|resolves?)\s+#([1-9]\d{0,9})\b", description))
    specs = {}
    for number in list(refs)[:3]:
        issue = api.get(f"{repo}/issues/{number}", missing=True)
        if issue and "pull_request" not in issue:
            specs[f"#{number}"] = {"title": issue["title"], "body": (issue.get("body") or "")[:4000]}
    return description, specs


def required_checks_pass(api, repo, head, required):
    if not required:
        return True
    results = {name: [] for name in required}
    check_runs = api.get(f"{repo}/commits/{head}/check-runs?filter=latest&per_page=100")
    if check_runs["total_count"] > len(check_runs["check_runs"]):
        raise ReviewError("GitHub did not return all check runs.")
    for check in check_runs["check_runs"]:
        if check["name"] in results:
            results[check["name"]].append(
                check["status"] == "completed" and check["conclusion"] in {"success", "neutral", "skipped"}
            )
    statuses = api.get(f"{repo}/commits/{head}/status?per_page=100")
    if statuses["total_count"] > len(statuses["statuses"]):
        raise ReviewError("GitHub did not return all commit statuses.")
    for status in statuses["statuses"]:
        if status["context"] in results:
            results[status["context"]].append(status["state"] == "success")
    return all(values and all(values) for values in results.values())
