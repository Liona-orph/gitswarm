"""GitHub CLI/API helpers for issues and pull requests."""
import json
import re
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


REPO_ROOT = None
STATE_DIR = None

_ISSUES_CACHE = {"ts": 0, "data": None}
_PRS_CACHE = {"ts": 0, "data": None}
_MILESTONES_CACHE = {"ts": 0, "data": None}
_NOTIFS_CACHE = {"ts": 0, "data": None}

# Per-issue / per-PR detail caches. Keyed by int issue/pr number. Used to make
# re-selecting an issue or PR feel instant in the dashboard. TTL is short
# (snapshot poll is every 4s) so changes from GitHub are picked up quickly.
_ISSUE_META_CACHE = {}   # {num: {"ts": float, "data": dict}}
_PR_META_CACHE = {}      # {num: {"ts": float, "data": dict}}
_ISSUE_META_TTL = 30
_PR_META_TTL = 30
_PR_DIFF_CACHE = {}      # {num: {"ts": float, "data": str}}
_PR_DIFF_TTL = 120
_PR_CI_CACHE = {}        # {num: {"ts": float, "data": dict}}
_PR_CI_TTL = 60
SUGGESTED_LABELS = frozenset({
    "needs-validation",
    "agent-friendly",
    "claim-next",
    "good first issue",
})

_SLUG_CACHE = {"ts": 0, "value": ""}
_SLUG_TTL = 300

_CACHE_VERSION = 1
_CACHE_DIR_NAME = ".gh-cache"

_DETAIL_EXECUTOR = ThreadPoolExecutor(max_workers=8, thread_name_prefix="gh-detail")

# Stale-while-revalidate plumbing. When a cached entry is past its TTL we
# return it immediately and kick off a background refresh — but only one
# refresh per key may be in flight at a time, otherwise the 4s snapshot
# poll would queue up redundant `gh` calls.
_INFLIGHT_LOCK = threading.Lock()
_INFLIGHT = set()


def _trigger_bg_refresh(key, refresh_fn):
    with _INFLIGHT_LOCK:
        if key in _INFLIGHT:
            return
        _INFLIGHT.add(key)

    def run():
        try:
            refresh_fn()
        except Exception:
            pass
        finally:
            with _INFLIGHT_LOCK:
                _INFLIGHT.discard(key)

    _DETAIL_EXECUTOR.submit(run)


def init(repo_root: Path, state_dir: Path):
    global REPO_ROOT, STATE_DIR
    REPO_ROOT = repo_root
    STATE_DIR = state_dir
    # Switching repo context: fully drop the cached slug and all in-memory data
    # so the next fetch resolves against the new checkout. We clear the *values*
    # (not just timestamps) because issue/PR numbers collide across repos — a
    # stale-while-revalidate read would briefly show the previous project's data
    # under the new project's name. Disk cache is keyed per project via STATE_DIR.
    _SLUG_CACHE.update({"ts": 0, "value": ""})
    for cache in (_ISSUES_CACHE, _PRS_CACHE, _MILESTONES_CACHE, _NOTIFS_CACHE):
        cache["ts"] = 0
        cache["data"] = None
    _ISSUE_META_CACHE.clear()
    _PR_META_CACHE.clear()
    _PR_DIFF_CACHE.clear()
    _PR_CI_CACHE.clear()


def _cache_dir():
    if STATE_DIR is None:
        return None
    return STATE_DIR / _CACHE_DIR_NAME


def _cache_name(*parts):
    tokens = []
    for part in parts:
        text = str(part)
        tokens.append(re.sub(r"[^A-Za-z0-9_.-]+", "_", text))
    return "-".join(tokens)


def _cache_path(*parts):
    cache_dir = _cache_dir()
    if cache_dir is None:
        return None
    return cache_dir / f"{_cache_name(*parts)}.json"


def _read_cache(*parts):
    path = _cache_path(*parts)
    if path is None or not path.exists():
        return None
    try:
        raw = json.loads(path.read_text())
    except Exception:
        return None
    if not isinstance(raw, dict) or raw.get("version") != _CACHE_VERSION:
        return None
    return {"ts": float(raw.get("ts") or 0), "data": raw.get("data")}


def _write_cache(data, *parts, ts=None):
    path = _cache_path(*parts)
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": _CACHE_VERSION,
            "ts": ts if ts is not None else time.time(),
            "data": data,
        }
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False))
        tmp.replace(path)
    except Exception:
        pass


def _cache_hit(cache, ttl):
    cached = cache.get("data")
    if cached is None:
        return False
    return time.time() - cache.get("ts", 0) < ttl


def _text_preview(text, limit=180):
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return ""
    blocks = [b.strip() for b in re.split(r"\n{2,}", text) if b.strip()]
    snippet = blocks[0] if blocks else text.splitlines()[0]
    snippet = re.sub(r"\s+", " ", snippet)
    if len(snippet) > limit:
        snippet = snippet[: max(0, limit - 1)].rstrip() + "…"
    return snippet


def _issue_label_suggestions(title, body):
    hay = f"{title}\n{body}".lower()
    suggestions = []
    rules = [
        ("needs-validation", [r"\bmaybe\b", r"\bshould we\b", r"\bidea\b", r"\bexplore\b", r"\bquestion\b"]),
        ("agent-friendly", [r"\bagent\b", r"\bdashboard\b", r"\bterminal\b", r"\bworktree\b", r"\bpty\b"]),
        ("claim-next", [r"\bimplement\b", r"\bfix\b", r"\badd\b", r"\bbuild\b", r"\bship\b"]),
        ("good first issue", [r"\bsmall\b", r"\bbeginner\b", r"\bintro\b", r"\beasy\b"]),
    ]
    for label, pats in rules:
        if any(re.search(pat, hay) for pat in pats):
            suggestions.append(label)
    return suggestions[:3]


def _normalize_milestone(raw):
    if not isinstance(raw, dict):
        return None
    return {
        "number": raw.get("number"),
        "title": raw.get("title") or "",
        "description": raw.get("description") or "",
        "state": raw.get("state") or "",
        "open_issues": raw.get("open_issues", raw.get("openIssues", 0)) or 0,
        "closed_issues": raw.get("closed_issues", raw.get("closedIssues", 0)) or 0,
        "due_on": raw.get("due_on", raw.get("dueOn")) or None,
        "created_at": raw.get("created_at", raw.get("createdAt")) or "",
        "updated_at": raw.get("updated_at", raw.get("updatedAt")) or "",
        "url": raw.get("url") or raw.get("html_url") or "",
    }


def gh_error(exc):
    if isinstance(exc, subprocess.CalledProcessError):
        msg = (exc.stderr or exc.output or "").strip()
        return msg or str(exc)
    if isinstance(exc, subprocess.TimeoutExpired):
        return f"timed out after {exc.timeout}s"
    return str(exc)


def is_transient_gh_error(msg):
    low = (msg or "").lower()
    return any(term in low for term in (
        "eof", "timed out", "timeout", "connection reset",
        "tls handshake", "502", "503", "504",
    ))


def run_gh(args, timeout=20, retries=2):
    last = None
    for attempt in range(retries + 1):
        try:
            result = subprocess.run(
                ["gh", *args],
                capture_output=True, text=True, timeout=timeout,
                cwd=str(REPO_ROOT) if REPO_ROOT else None,
            )
        except subprocess.TimeoutExpired as e:
            last = e
            if attempt < retries:
                time.sleep(0.4 * (attempt + 1))
                continue
            raise
        if result.returncode == 0:
            return result.stdout
        last = subprocess.CalledProcessError(
            result.returncode, ["gh", *args], output=result.stdout, stderr=result.stderr
        )
        if attempt >= retries or not is_transient_gh_error(gh_error(last)):
            raise last
        time.sleep(0.4 * (attempt + 1))
    raise last


def github_repo_slug():
    # The slug is effectively constant for the life of the process, so cache it.
    # Recomputing on every issue/PR fetch costs ~10ms per call and adds nothing.
    now = time.time()
    if _SLUG_CACHE["value"] and now - _SLUG_CACHE["ts"] < _SLUG_TTL:
        return _SLUG_CACHE["value"]
    remote = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "remote", "get-url", "origin"],
        capture_output=True, text=True, timeout=5, check=True,
    ).stdout.strip()
    m = re.search(r"github\.com[:/]([^/]+)/(.+?)(?:\.git)?$", remote.rstrip("/"))
    if m:
        slug = f"{m.group(1)}/{m.group(2)}"
    else:
        slug = run_gh(["repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"], timeout=10).strip()
    _SLUG_CACHE.update({"ts": now, "value": slug})
    return slug


def gh_api_json(path, timeout=20, retries=2):
    return json.loads(run_gh(["api", path], timeout=timeout, retries=retries))


def gh_api_paginated(path, timeout=30, retries=2):
    try:
        raw = run_gh(["api", "--paginate", "--slurp", path], timeout=timeout, retries=retries)
        pages = json.loads(raw)
        if not isinstance(pages, list):
            return []
        out = []
        for page in pages:
            if isinstance(page, list):
                out.extend(page)
            elif page:
                out.append(page)
        return out
    except Exception:
        raw = gh_api_json(path, timeout=timeout, retries=retries)
        return raw if isinstance(raw, list) else []


def gh_api_text(path, headers=None, timeout=20, retries=2):
    args = ["api"]
    for header in headers or []:
        args.extend(["-H", header])
    args.append(path)
    return run_gh(args, timeout=timeout, retries=retries)


def _user_login(raw):
    user = raw.get("user") or raw.get("author") or {}
    if isinstance(user, dict):
        return user.get("login") or ""
    return str(user or "")


def _normalize_comment(raw):
    if not isinstance(raw, dict):
        return None
    return {
        "id": raw.get("id"),
        "author": _user_login(raw),
        "body": raw.get("body") or "",
        "url": raw.get("html_url") or raw.get("url") or "",
        "created_at": raw.get("created_at") or raw.get("createdAt") or "",
        "updated_at": raw.get("updated_at") or raw.get("updatedAt") or "",
    }


def _normalize_review(raw):
    if not isinstance(raw, dict):
        return None
    return {
        "id": raw.get("id"),
        "author": _user_login(raw),
        "state": raw.get("state") or "",
        "body": raw.get("body") or "",
        "url": raw.get("html_url") or raw.get("url") or "",
        "submitted_at": raw.get("submitted_at") or raw.get("submittedAt") or "",
    }


def _normalize_review_comment(raw):
    comment = _normalize_comment(raw)
    if not comment:
        return None
    comment.update({
        "path": raw.get("path") or "",
        "line": raw.get("line") or raw.get("original_line"),
        "diff_hunk": raw.get("diff_hunk") or "",
    })
    return comment


def _fetch_pr_meta_remote(pr_num, key):
    slug = github_repo_slug()
    # All four GitHub API calls are independent — fan out in parallel.
    # Total wall-clock drops from sum(~4 × 800ms) ≈ 3.2s to max ≈ 1s.
    pr_fut = _DETAIL_EXECUTOR.submit(
        gh_api_json, f"repos/{slug}/pulls/{pr_num}", 20, 2
    )
    reviews_fut = _DETAIL_EXECUTOR.submit(
        gh_api_paginated, f"repos/{slug}/pulls/{pr_num}/reviews?per_page=100", 30, 1
    )
    comments_fut = _DETAIL_EXECUTOR.submit(
        gh_api_paginated, f"repos/{slug}/issues/{pr_num}/comments?per_page=100", 30, 1
    )
    review_comments_fut = _DETAIL_EXECUTOR.submit(
        gh_api_paginated, f"repos/{slug}/pulls/{pr_num}/comments?per_page=100", 30, 1
    )

    raw = pr_fut.result()
    meta = {
        "number": raw.get("number"),
        "title": raw.get("title") or "",
        "body": raw.get("body") or "",
        "url": raw.get("html_url"),
        "headRefName": (raw.get("head") or {}).get("ref") or "",
        "head": (raw.get("head") or {}).get("ref") or "",
        "base": (raw.get("base") or {}).get("ref") or "",
        "author": ((raw.get("user") or {}).get("login") or ""),
        "isDraft": bool(raw.get("draft")),
        "mergeable": raw.get("mergeable"),
        "state": raw.get("state"),
        "mergedAt": raw.get("merged_at"),
        "reviewDecision": "",
        "comments": [],
        "reviews": [],
        "review_comments": [],
    }
    try:
        reviews = reviews_fut.result()
        meta["reviews"] = [item for item in (_normalize_review(review) for review in reviews) if item]
        latest_by_user = {}
        for review in meta["reviews"]:
            user = review.get("author") or ""
            state = (review.get("state") or "").upper()
            if user and state in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}:
                latest_by_user[user] = state
        states = set(latest_by_user.values())
        if "CHANGES_REQUESTED" in states:
            meta["reviewDecision"] = "CHANGES_REQUESTED"
        elif "APPROVED" in states:
            meta["reviewDecision"] = "APPROVED"
    except Exception:
        pass
    try:
        comments = comments_fut.result()
        meta["comments"] = [item for item in (_normalize_comment(comment) for comment in comments) if item]
    except Exception:
        pass
    try:
        review_comments = review_comments_fut.result()
        meta["review_comments"] = [
            item for item in (_normalize_review_comment(comment) for comment in review_comments) if item
        ]
    except Exception:
        pass
    _PR_META_CACHE[key] = {"ts": time.time(), "data": meta}
    _write_cache(meta, "pr-meta", key, ts=_PR_META_CACHE[key]["ts"])
    return meta


def fetch_pr_meta(pr_num: int):
    try:
        key = int(pr_num)
    except (TypeError, ValueError):
        key = pr_num
    cached = _PR_META_CACHE.get(key)
    now = time.time()
    if cached and now - cached["ts"] < _PR_META_TTL:
        return cached["data"]
    if key not in _PR_META_CACHE:
        disk = _read_cache("pr-meta", key)
        if disk and disk.get("data") is not None:
            _PR_META_CACHE[key] = disk
    cached = _PR_META_CACHE.get(key)
    if cached and cached.get("data") is not None:
        _trigger_bg_refresh(
            ("pr-meta", key),
            lambda: _fetch_pr_meta_remote(pr_num, key),
        )
        return cached["data"]
    return _fetch_pr_meta_remote(pr_num, key)


def invalidate_pr_meta(pr_num=None):
    if pr_num is None:
        _PR_META_CACHE.clear()
        return
    try:
        _PR_META_CACHE.pop(int(pr_num), None)
    except (TypeError, ValueError):
        _PR_META_CACHE.pop(pr_num, None)


def _fetch_issue_meta_remote(issue_num, key):
    slug = github_repo_slug()
    # The two gh API calls are independent — run them in parallel so the user
    # waits for max(meta, comments) ~= 1s instead of the sum ~= 2s.
    meta_future = _DETAIL_EXECUTOR.submit(
        gh_api_json, f"repos/{slug}/issues/{issue_num}", 15, 2
    )
    comments_future = _DETAIL_EXECUTOR.submit(
        gh_api_paginated, f"repos/{slug}/issues/{issue_num}/comments?per_page=100", 30, 1
    )
    raw = meta_future.result()
    comments = comments_future.result()

    labels = [
        label.get("name")
        for label in raw.get("labels", [])
        if isinstance(label, dict) and label.get("name")
    ]
    body = raw.get("body") or ""
    data = {
        "number": raw.get("number"),
        "body": body,
        "title": raw.get("title") or "",
        "state": raw.get("state") or "",
        "url": raw.get("html_url") or "",
        "labels": labels,
        "assignees": [a.get("login") for a in raw.get("assignees", []) if isinstance(a, dict) and a.get("login")],
        "author": ((raw.get("user") or {}).get("login") or ""),
        "created_at": raw.get("created_at") or "",
        "updated_at": raw.get("updated_at") or "",
        "in_progress": "in-progress" in labels,
        "claim_next": "claim-next" in labels,
        "parked": "needs-validation" in labels,
        "summary": _text_preview(body, 180) or "no body yet",
        "suggested_labels": _issue_label_suggestions(raw.get("title") or "", body),
        "comment_count": raw.get("comments") or 0,
        "comments": [item for item in (_normalize_comment(comment) for comment in comments) if item],
        "milestone": _normalize_milestone(raw.get("milestone")),
    }
    _ISSUE_META_CACHE[key] = {"ts": time.time(), "data": data}
    _write_cache(data, "issue-meta", key, ts=_ISSUE_META_CACHE[key]["ts"])
    return data


def fetch_issue_meta(issue_num):
    # Short-TTL cache: re-selecting the same issue within ~30s skips the
    # 1-2s round-trip entirely. Past TTL we still serve disk cache instantly
    # and refresh in the background, so selecting an issue never blocks.
    try:
        key = int(issue_num)
    except (TypeError, ValueError):
        key = issue_num
    cached = _ISSUE_META_CACHE.get(key)
    now = time.time()
    if cached and now - cached["ts"] < _ISSUE_META_TTL:
        return cached["data"]
    if key not in _ISSUE_META_CACHE:
        disk = _read_cache("issue-meta", key)
        if disk and disk.get("data") is not None:
            _ISSUE_META_CACHE[key] = disk
    cached = _ISSUE_META_CACHE.get(key)
    if cached and cached.get("data") is not None:
        _trigger_bg_refresh(
            ("issue-meta", key),
            lambda: _fetch_issue_meta_remote(issue_num, key),
        )
        return cached["data"]
    return _fetch_issue_meta_remote(issue_num, key)


def invalidate_issue_meta(issue_num=None):
    """Drop cached issue detail so the next fetch reloads from GitHub."""
    if issue_num is None:
        _ISSUE_META_CACHE.clear()
        return
    try:
        _ISSUE_META_CACHE.pop(int(issue_num), None)
    except (TypeError, ValueError):
        _ISSUE_META_CACHE.pop(issue_num, None)


def fetch_issue_body(issue_num: str):
    return fetch_issue_meta(issue_num).get("body") or ""


def update_issue(issue_num: int, title=None, body=None, state=None):
    if not (1 <= issue_num <= 9999):
        return {"error": "bad issue number"}
    slug = github_repo_slug()
    args = ["api", "-X", "PATCH"]
    if title is not None:
        args.extend(["-f", f"title={title}"])
    if body is not None:
        args.extend(["-f", f"body={body}"])
    if state is not None:
        args.extend(["-f", f"state={state}"])
    args.append(f"repos/{slug}/issues/{issue_num}")
    try:
        raw = run_gh(args, timeout=20, retries=2)
        invalidate_caches()
        return json.loads(raw)
    except Exception as e:
        return {"error": gh_error(e)}


def add_issue_label(issue_num: int, label: str):
    """Apply one of the locally derived suggestion labels to an issue."""
    try:
        number = int(issue_num)
    except (TypeError, ValueError):
        return {"error": "bad issue number"}
    if not (1 <= number <= 9999):
        return {"error": "bad issue number"}
    label = str(label or "").strip()
    if label not in SUGGESTED_LABELS:
        return {"error": "label is not an allowed suggestion"}
    slug = github_repo_slug()
    try:
        run_gh([
            "issue", "edit", str(number), "--repo", slug,
            "--add-label", label,
        ], timeout=20, retries=2)
        invalidate_caches()
        invalidate_issue_meta(number)
        return {"added": True, "issue": number, "label": label}
    except Exception as e:
        return {"error": gh_error(e)}


def close_issue(issue_num: int):
    return update_issue(issue_num, state="closed")


def create_issue(title: str, body: str = ""):
    title = (title or "").strip()
    if not title:
        return {"error": "title is required"}
    slug = github_repo_slug()
    args = ["issue", "create", "--repo", slug, "--title", title]
    args.extend(["--body", body or ""])
    try:
        out = run_gh(args, timeout=30, retries=2).strip()
        invalidate_caches()
        m = re.search(r"/issues/(\d+)", out)
        return {
            "number": int(m.group(1)) if m else None,
            "url": out or "",
            "title": title,
        }
    except Exception as e:
        return {"error": gh_error(e)}


def _fetch_pr_diff_remote(pr_num, key):
    slug = github_repo_slug()
    path = f"repos/{slug}/pulls/{pr_num}"
    try:
        diff = gh_api_text(
            path,
            headers=["Accept: application/vnd.github.v3.diff"],
            timeout=30,
            retries=2,
        )
    except Exception as rest_err:
        try:
            diff = run_gh(["pr", "diff", str(pr_num)], timeout=30, retries=1)
        except Exception as diff_err:
            raise RuntimeError(f"REST diff failed: {gh_error(rest_err)}; gh pr diff failed: {gh_error(diff_err)}")
    ts = time.time()
    _PR_DIFF_CACHE[key] = {"ts": ts, "data": diff}
    _write_cache(diff, "pr-diff", key, ts=ts)
    return diff


def fetch_pr_diff(pr_num: int):
    try:
        key = int(pr_num)
    except (TypeError, ValueError):
        key = pr_num
    cached = _PR_DIFF_CACHE.get(key)
    now = time.time()
    if cached and now - cached["ts"] < _PR_DIFF_TTL:
        return cached["data"]
    if key not in _PR_DIFF_CACHE:
        disk = _read_cache("pr-diff", key)
        if disk and disk.get("data") is not None:
            _PR_DIFF_CACHE[key] = disk
    cached = _PR_DIFF_CACHE.get(key)
    if cached and cached.get("data") is not None:
        _trigger_bg_refresh(("pr-diff", key), lambda: _fetch_pr_diff_remote(pr_num, key))
        return cached["data"]
    return _fetch_pr_diff_remote(pr_num, key)


def _fetch_pr_ci_remote(pr_num, key):
    slug = github_repo_slug()
    raw = gh_api_json(f"repos/{slug}/pulls/{pr_num}", timeout=15, retries=2)
    checks = raw.get("statusCheckRollup") or []
    out = []
    for c in checks if isinstance(checks, list) else []:
        name = c.get("name") or c.get("context") or "check"
        state = (c.get("conclusion") or c.get("status") or "").upper()
        if state == "SUCCESS":
            status = "pass"
        elif state in ("FAILURE", "ERROR", "ACTION_REQUIRED"):
            status = "fail"
        elif state in ("IN_PROGRESS", "PENDING", "QUEUED", "REQUESTED"):
            status = "pending"
        else:
            status = "unknown"
        out.append({"name": name, "status": status})
    result = {"number": pr_num, "checks": out}
    ts = time.time()
    _PR_CI_CACHE[key] = {"ts": ts, "data": result}
    _write_cache(result, "pr-ci", key, ts=ts)
    return result


def fetch_pr_ci_status(pr_num: int):
    try:
        key = int(pr_num)
    except (TypeError, ValueError):
        key = pr_num
    cached = _PR_CI_CACHE.get(key)
    now = time.time()
    if cached and now - cached["ts"] < _PR_CI_TTL:
        return cached["data"]
    if key not in _PR_CI_CACHE:
        disk = _read_cache("pr-ci", key)
        if disk and disk.get("data") is not None:
            _PR_CI_CACHE[key] = disk
    cached = _PR_CI_CACHE.get(key)
    if cached and cached.get("data") is not None:
        _trigger_bg_refresh(("pr-ci", key), lambda: _fetch_pr_ci_remote(pr_num, key))
        return cached["data"]
    return _fetch_pr_ci_remote(pr_num, key)


def _fetch_issues_remote():
    out = subprocess.run(
        ["gh", "issue", "list", "--state", "open",
         "--limit", "100", "--json", "number,title,body,labels,url,author,assignees,comments,createdAt,updatedAt,state,milestone"],
        capture_output=True, text=True, timeout=20, check=True,
        cwd=str(REPO_ROOT) if REPO_ROOT else None,
    ).stdout
    issues = json.loads(out)
    for it in issues:
        it["labels"] = [l["name"] for l in it.get("labels", [])]
        it["assignees"] = [a.get("login") for a in it.get("assignees", []) if a.get("login")]
        it["in_progress"] = "in-progress" in it["labels"]
        it["claim_next"] = "claim-next" in it["labels"]
        it["parked"] = "needs-validation" in it["labels"]
        it["body"] = it.get("body") or ""
        it["milestone"] = _normalize_milestone(it.get("milestone"))
        it["summary"] = _text_preview(it["body"], 180) or "no body yet"
        it["suggested_labels"] = _issue_label_suggestions(it.get("title") or "", it["body"])
        author = it.get("author") or {}
        it["author"] = author.get("login") if isinstance(author, dict) else ""
        raw_comments = it.get("comments") or []
        it["comment_count"] = len(raw_comments) if isinstance(raw_comments, list) else 0
        it.pop("comments", None)
    ts = time.time()
    _ISSUES_CACHE.update({"ts": ts, "data": issues})
    _write_cache(issues, "issues", ts=ts)
    return issues


def list_issues():
    # Fast path: fresh in-memory cache.
    if _cache_hit(_ISSUES_CACHE, 20):
        return _ISSUES_CACHE["data"]
    # Hydrate memory from disk on first call after server start.
    if _ISSUES_CACHE.get("data") is None:
        disk = _read_cache("issues")
        if disk and disk.get("data") is not None:
            _ISSUES_CACHE.update(disk)
    # SWR: serve whatever we have (even if past TTL) and refresh in the
    # background. The 4s snapshot poll picks up the fresh data on the next
    # tick — never blocks the dashboard load.
    if _ISSUES_CACHE.get("data") is not None:
        _trigger_bg_refresh("issues", _fetch_issues_remote)
        return _ISSUES_CACHE["data"]
    # Cold start with no disk cache: must block.
    try:
        return _fetch_issues_remote()
    except Exception as e:
        return [{"error": str(e)}]


def _fetch_milestones_remote():
    slug = github_repo_slug()
    raw = gh_api_json(f"repos/{slug}/milestones?state=all&per_page=100", timeout=20, retries=2)
    milestones = []
    for item in raw if isinstance(raw, list) else []:
        milestone = _normalize_milestone(item)
        if milestone:
            milestones.append(milestone)
    milestones.sort(key=lambda item: (
        0 if item.get("state") == "open" else 1,
        item.get("due_on") or "9999-12-31T23:59:59Z",
        item.get("number") or 0,
        item.get("title") or "",
    ))
    ts = time.time()
    _MILESTONES_CACHE.update({"ts": ts, "data": milestones})
    _write_cache(milestones, "milestones", ts=ts)
    return milestones


def list_milestones():
    if _cache_hit(_MILESTONES_CACHE, 60):
        return _MILESTONES_CACHE["data"]
    if _MILESTONES_CACHE.get("data") is None:
        disk = _read_cache("milestones")
        if disk and disk.get("data") is not None:
            _MILESTONES_CACHE.update(disk)
    if _MILESTONES_CACHE.get("data") is not None:
        _trigger_bg_refresh("milestones", _fetch_milestones_remote)
        return _MILESTONES_CACHE["data"]
    try:
        return _fetch_milestones_remote()
    except Exception as e:
        return [{"error": str(e)}]


def close_milestone(number: int):
    slug = github_repo_slug()
    try:
        run_gh(["api", "--method", "PATCH", f"repos/{slug}/milestones/{number}",
                "--field", "state=closed"], timeout=20, retries=2)
        invalidate_caches()
        return {"closed": True, "number": number}
    except subprocess.CalledProcessError as e:
        return {"error": (e.stderr or e.stdout or "").strip() or "close milestone failed"}


def _fetch_prs_remote():
    out = subprocess.run(
        ["gh", "pr", "list", "--state", "open", "--limit", "60",
         "--json", "number,title,body,isDraft,headRefName,baseRefName,url,reviewDecision,mergeable,labels,statusCheckRollup,comments,author,createdAt,updatedAt"],
        capture_output=True, text=True, timeout=20, check=True,
        cwd=str(REPO_ROOT) if REPO_ROOT else None,
    ).stdout
    prs = json.loads(out)
    for pr in prs:
        pr["labels"] = [l["name"] for l in pr.get("labels", [])]
        checks = pr.get("statusCheckRollup") or []
        ci_states = [(c.get("conclusion") or c.get("status") or "").upper() for c in checks]
        failing_checks = []
        pending_checks = []
        for c in checks if isinstance(checks, list) else []:
            name = c.get("name") or c.get("context") or "check"
            state = (c.get("conclusion") or c.get("status") or "").upper()
            if state in ("FAILURE", "ERROR", "ACTION_REQUIRED"):
                failing_checks.append(name)
            elif state not in ("SUCCESS", "COMPLETED", "NEUTRAL", "SKIPPED"):
                pending_checks.append(name)
        if not ci_states:
            pr["ci"] = "none"
        elif any(s == "FAILURE" for s in ci_states):
            pr["ci"] = "fail"
        elif all(s in ("SUCCESS", "COMPLETED", "NEUTRAL", "SKIPPED") for s in ci_states):
            pr["ci"] = "pass"
        else:
            pr["ci"] = "pending"
        pr["failing_checks"] = failing_checks
        pr["pending_checks"] = pending_checks
        pr["body"] = pr.get("body") or ""
        pr["summary"] = _text_preview(pr["body"], 180) or "no body yet"
        pr["head"] = pr.get("headRefName") or ""
        pr["base"] = pr.get("baseRefName") or ""
        author = pr.get("author") or {}
        pr["author"] = author.get("login") if isinstance(author, dict) else ""
        del pr["statusCheckRollup"]
        comments = pr.get("comments") or []
        pr["reviewed_by_codex"] = any(
            (c.get("body") or "").startswith("# Reviewer-agent verdict")
            for c in comments
        )
        url_file = STATE_DIR / f"review-{pr['number']}.url"
        try:
            if url_file.exists():
                pr["review_url"] = url_file.read_text().strip() or None
        except Exception:
            pass
        del pr["comments"]
    ts = time.time()
    _PRS_CACHE.update({"ts": ts, "data": prs})
    _write_cache(prs, "prs", ts=ts)
    return prs


def list_prs():
    if _cache_hit(_PRS_CACHE, 20):
        return _PRS_CACHE["data"]
    if _PRS_CACHE.get("data") is None:
        disk = _read_cache("prs")
        if disk and disk.get("data") is not None:
            _PRS_CACHE.update(disk)
    if _PRS_CACHE.get("data") is not None:
        _trigger_bg_refresh("prs", _fetch_prs_remote)
        return _PRS_CACHE["data"]
    try:
        return _fetch_prs_remote()
    except Exception as e:
        return [{"error": str(e)}]


def invalidate_caches():
    # Mark in-memory caches stale so the next call goes through the SWR
    # path. Disk cache is intentionally kept — it lets the upcoming snapshot
    # poll return the stale-but-good data immediately while a background
    # refresh fetches the new state. The poll-after-next sees fresh data.
    _ISSUES_CACHE["ts"] = 0
    _PRS_CACHE["ts"] = 0
    _MILESTONES_CACHE["ts"] = 0
    _NOTIFS_CACHE["ts"] = 0
    for entry in _ISSUE_META_CACHE.values():
        entry["ts"] = 0
    for entry in _PR_META_CACHE.values():
        entry["ts"] = 0
    for entry in _PR_DIFF_CACHE.values():
        entry["ts"] = 0
    for entry in _PR_CI_CACHE.values():
        entry["ts"] = 0


def _normalize_notification(raw):
    if not isinstance(raw, dict):
        return None
    reason = raw.get("reason") or raw.get("reason", "")
    subject = raw.get("subject") or {}
    return {
        "id": str(raw.get("id", "")),
        "reason": reason,
        "unread": bool(raw.get("unread", False)),
        "updated_at": raw.get("updated_at") or "",
        "subject_title": subject.get("title") or "",
        "subject_type": subject.get("type") or "",
        "subject_url": subject.get("url") or "",
        "repository_name": (raw.get("repository") or {}).get("name") or "",
        "repository_full_name": (raw.get("repository") or {}).get("full_name") or "",
    }


def _fetch_notifications_remote(all_read, reason):
    params = []
    if all_read:
        params.append("all=true")
    if reason:
        params.append(f"reason={reason}")
    qs = "&".join(params)
    path = "/notifications" + (f"?{qs}" if qs else "")
    raw = gh_api_json(path)
    if isinstance(raw, dict) and "error" in raw:
        raise RuntimeError(raw["error"])
    items = [_normalize_notification(n) for n in raw or [] if _normalize_notification(n)]
    ts = time.time()
    _NOTIFS_CACHE.update({"ts": ts, "data": items, "key": (all_read, reason)})
    _write_cache(items, "notifications", all_read, reason, ts=ts)
    return items


def list_notifications(all_read=False, reason="owner", pages=3):
    """
    Fetch GitHub notifications via `gh api /notifications`.
    Returns a flat list of normalised notification objects, oldest first.
    Cached for 30 s unless `all_read` or `reason` differ from cache key.
    Stale cache is served immediately while a background refresh runs.
    """
    cache_key = (all_read, reason)
    now = time.time()
    if (
        _NOTIFS_CACHE["data"] is not None
        and _NOTIFS_CACHE.get("key") == cache_key
        and now - _NOTIFS_CACHE["ts"] < 30
    ):
        return _NOTIFS_CACHE["data"]
    if _NOTIFS_CACHE.get("key") != cache_key or _NOTIFS_CACHE.get("data") is None:
        disk = _read_cache("notifications", all_read, reason)
        if disk and disk.get("data") is not None:
            _NOTIFS_CACHE.update({"ts": disk.get("ts") or 0, "data": disk["data"], "key": cache_key})
    if _NOTIFS_CACHE.get("data") is not None and _NOTIFS_CACHE.get("key") == cache_key:
        _trigger_bg_refresh(
            ("notifications", all_read, reason),
            lambda: _fetch_notifications_remote(all_read, reason),
        )
        return _NOTIFS_CACHE["data"]
    try:
        return _fetch_notifications_remote(all_read, reason)
    except Exception as e:
        return [{"error": str(e)}]
