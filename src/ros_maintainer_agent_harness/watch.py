# Copyright 2026 Open Source Robotics Foundation, Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Agent-agnostic host-side PR and CI watch manager with ETag polling and pluggable wake backends."""

from __future__ import annotations

from contextlib import contextmanager
import dataclasses
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple
import urllib.parse
import uuid

import requests

from .audit import append_audit_record, redact_credentials
from .auth import ensure_private_dir, get_default_state_dir
from .ci import CITracker, JenkinsManager
from .config import WatchPolicy
from .devcontainer import load_session_attach_state, load_workspace_env
from .gateway import get_gateway_status, is_pid_alive, load_state_credentials
from .pr_harvester import parse_pr_reference
from .timeline import TimelineLogger
from .workspace import WorkspaceLayout
from .worktree import read_session_metadata

logger = logging.getLogger(__name__)

VALID_WATCH_EVENTS = ('comments', 'reviews', 'commits', 'ci', 'state')
VALID_NOTIFY_BACKENDS = ('auto', 'agentapi', 'opencode', 'webhook', 'command', 'none')
LOCALHOST_HOSTS = frozenset({'127.0.0.1', 'localhost', '::1'})


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _parse_iso_ts(raw: Optional[str]) -> Optional[float]:
    if not raw:
        return None
    try:
        cleaned = raw.strip()
        if cleaned.endswith('Z'):
            cleaned = cleaned[:-1] + '+00:00'
        return datetime.fromisoformat(cleaned).timestamp()
    except Exception:
        return None


def _truncate_excerpt(text: Optional[str], max_chars: int = 240) -> str:
    if not text:
        return ''
    cleaned = ' '.join(str(text).split())
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[:max_chars - 3].rstrip() + '...'


def normalize_watch_events(events: Optional[Sequence[str]]) -> List[str]:
    """Validate and normalize requested watch event categories."""
    if not events:
        return list(VALID_WATCH_EVENTS)
    normalized: List[str] = []
    for raw in events:
        for item in str(raw).split(','):
            cleaned = item.strip().lower()
            if not cleaned:
                continue
            if cleaned not in VALID_WATCH_EVENTS:
                raise ValueError(
                    f"Unknown watch event '{cleaned}'. Valid events: {', '.join(VALID_WATCH_EVENTS)}."
                )
            if cleaned not in normalized:
                normalized.append(cleaned)
    return normalized or list(VALID_WATCH_EVENTS)


def normalize_notify_backend(backend: Optional[str]) -> str:
    cleaned = (backend or 'auto').strip().lower()
    if cleaned not in VALID_NOTIFY_BACKENDS:
        raise ValueError(
            f"Unknown notify backend '{cleaned}'. Valid backends: {', '.join(VALID_NOTIFY_BACKENDS)}."
        )
    return cleaned


@dataclasses.dataclass
class WatchEvent:
    kind: str
    summary: str
    author: Optional[str] = None
    url: Optional[str] = None
    excerpt: str = ''
    details: Dict[str, Any] = dataclasses.field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return dataclasses.asdict(self)


@dataclasses.dataclass
class WatchRecord:
    watch_id: str
    session_id: str
    pr_url: str
    owner: str
    repo: str
    pr_number: int
    status: str = 'ACTIVE'  # ACTIVE, PAUSED, COMPLETED, STOPPED
    events: List[str] = dataclasses.field(default_factory=lambda: list(VALID_WATCH_EVENTS))
    interval_seconds: int = 180
    auto_stop_on_close: bool = True
    once: bool = False
    notify_backend: str = 'auto'
    notify_target: Optional[str] = None
    ignore_authors: List[str] = dataclasses.field(default_factory=list)
    etags: Dict[str, str] = dataclasses.field(default_factory=dict)
    baseline: Dict[str, Any] = dataclasses.field(default_factory=dict)
    created_at: str = dataclasses.field(default_factory=_utc_now_iso)
    updated_at: str = dataclasses.field(default_factory=_utc_now_iso)
    last_checked_at: Optional[str] = None
    last_notified_at: Optional[str] = None
    notification_count: int = 0
    last_error: Optional[str] = None
    reason: str = ''

    @property
    def shorthand(self) -> str:
        return f"{self.owner}/{self.repo}#{self.pr_number}"

    def to_dict(self) -> Dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> 'WatchRecord':
        fields = {f.name for f in dataclasses.fields(cls)}
        filtered = {k: v for k, v in data.items() if k in fields}
        return cls(**filtered)


class WatchStore:
    """Thread-safe and process-safe JSON persistence for PR/CI watches."""

    def __init__(self, watches_path: Path):
        self.watches_path = watches_path
        self._lock = threading.RLock()

    @contextmanager
    def _file_lock(self) -> Iterator[None]:
        self.watches_path.parent.mkdir(parents=True, exist_ok=True)
        lock_file = self.watches_path.with_suffix('.lock')
        with self._lock:
            fh = open(lock_file, 'a+', encoding='utf-8')
            try:
                try:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                except Exception:
                    pass
                yield
            finally:
                try:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except Exception:
                    pass
                fh.close()

    def _load_unlocked(self) -> List[WatchRecord]:
        if not self.watches_path.exists():
            return []
        try:
            raw = json.loads(self.watches_path.read_text(encoding='utf-8'))
            if isinstance(raw, list):
                return [WatchRecord.from_dict(item) for item in raw if isinstance(item, dict)]
        except Exception:
            pass
        return []

    def _save_unlocked(self, records: List[WatchRecord]) -> None:
        self.watches_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.watches_path.with_name(f"{self.watches_path.name}.{os.getpid()}.tmp")
        payload = json.dumps([r.to_dict() for r in records], indent=2) + '\n'
        tmp_path.write_text(payload, encoding='utf-8')
        os.replace(tmp_path, self.watches_path)

    def list_watches(
        self,
        session_id: Optional[str] = None,
        include_inactive: bool = False,
    ) -> List[WatchRecord]:
        if not self.watches_path.exists():
            return []
        with self._file_lock():
            records = self._load_unlocked()
        out: List[WatchRecord] = []
        for rec in records:
            if not include_inactive and rec.status != 'ACTIVE':
                continue
            if session_id and rec.session_id != session_id:
                continue
            out.append(rec)
        return out

    def get_watch(self, watch_id_or_session: str) -> Optional[WatchRecord]:
        key = (watch_id_or_session or '').strip()
        if not key or not self.watches_path.exists():
            return None
        with self._file_lock():
            records = self._load_unlocked()
        for rec in records:
            if rec.watch_id == key:
                return rec
        for rec in reversed(records):
            if rec.status == 'ACTIVE' and (rec.session_id == key or rec.pr_url == key or rec.shorthand == key):
                return rec
        return None

    def upsert_watch(
        self,
        session_id: str,
        pr_ref: str,
        events: Optional[Sequence[str]] = None,
        interval_seconds: int = 180,
        auto_stop_on_close: bool = True,
        once: bool = False,
        notify_backend: str = 'auto',
        notify_target: Optional[str] = None,
        ignore_authors: Optional[Sequence[str]] = None,
        reason: str = '',
        max_active_watches: int = 20,
        min_interval_seconds: int = 30,
    ) -> Tuple[WatchRecord, bool]:
        """
        Create a new active watch or update an existing active watch for `(session_id, pr_url)`.
        Returns `(record, created_new)`.
        """
        owner, repo, pr_num = parse_pr_reference(pr_ref)
        canonical_url = f"https://github.com/{owner}/{repo}/pull/{pr_num}"
        norm_events = normalize_watch_events(events)
        norm_backend = normalize_notify_backend(notify_backend)
        clamped_interval = max(int(min_interval_seconds), int(interval_seconds))
        norm_ignore = [a.strip().lstrip('@') for a in (ignore_authors or []) if a and str(a).strip()]

        with self._file_lock():
            records = self._load_unlocked()
            now_iso = _utc_now_iso()
            for rec in records:
                if rec.status == 'ACTIVE' and rec.session_id == session_id and rec.pr_url == canonical_url:
                    rec.events = norm_events
                    rec.interval_seconds = clamped_interval
                    rec.auto_stop_on_close = bool(auto_stop_on_close)
                    rec.once = bool(once)
                    rec.notify_backend = norm_backend
                    if notify_target is not None:
                        rec.notify_target = notify_target
                    rec.ignore_authors = norm_ignore
                    if reason:
                        rec.reason = reason
                    rec.updated_at = now_iso
                    self._save_unlocked(records)
                    return rec, False

            active_count = sum(1 for r in records if r.status == 'ACTIVE')
            if max_active_watches > 0 and active_count >= max_active_watches:
                raise RuntimeError(
                    f"Maximum active watch limit reached ({active_count}/{max_active_watches}). "
                    "Stop an existing watch with 'ros-maintainer-harness watch remove <id>' first."
                )

            watch = WatchRecord(
                watch_id=f"watch-{uuid.uuid4().hex[:8]}",
                session_id=session_id,
                pr_url=canonical_url,
                owner=owner,
                repo=repo,
                pr_number=pr_num,
                status='ACTIVE',
                events=norm_events,
                interval_seconds=clamped_interval,
                auto_stop_on_close=bool(auto_stop_on_close),
                once=bool(once),
                notify_backend=norm_backend,
                notify_target=notify_target,
                ignore_authors=norm_ignore,
                created_at=now_iso,
                updated_at=now_iso,
                reason=reason,
            )
            records.append(watch)
            self._save_unlocked(records)
            return watch, True

    def update_watch(self, updated: WatchRecord) -> bool:
        with self._file_lock():
            records = self._load_unlocked()
            for idx, rec in enumerate(records):
                if rec.watch_id == updated.watch_id:
                    updated.updated_at = _utc_now_iso()
                    records[idx] = updated
                    self._save_unlocked(records)
                    return True
        return False

    def stop_watch(
        self,
        watch_id: Optional[str] = None,
        session_id: Optional[str] = None,
        reason: str = '',
        status: str = 'STOPPED',
    ) -> List[WatchRecord]:
        """Stop one watch by `watch_id`, or all active watches matching `session_id`."""
        if not self.watches_path.exists():
            return []
        stopped: List[WatchRecord] = []
        with self._file_lock():
            records = self._load_unlocked()
            now_iso = _utc_now_iso()
            for rec in records:
                if rec.status != 'ACTIVE':
                    continue
                matched = False
                if watch_id and (
                    rec.watch_id == watch_id
                    or rec.pr_url == watch_id
                    or rec.shorthand == watch_id
                    or rec.session_id == watch_id
                ):
                    if session_id and rec.session_id != session_id:
                        continue
                    matched = True
                elif not watch_id and session_id and rec.session_id == session_id:
                    matched = True
                if matched:
                    rec.status = status
                    rec.updated_at = now_iso
                    if reason:
                        rec.reason = reason
                    stopped.append(rec)
            if stopped:
                self._save_unlocked(records)
        return stopped

    def stop_watches_for_session(self, session_id: str, reason: str = '') -> List[WatchRecord]:
        return self.stop_watch(session_id=session_id, reason=reason)


def resolve_watch_github_token(workspace_root: Optional[Path] = None) -> Optional[str]:
    """
    Resolve a GitHub token on the host for read-only PR/CI polling.
    Checks host env/state first, then `gh auth token`, then container read-only PAT.
    """
    for env_key in ('ROS_HOST_GITHUB_TOKEN', 'GITHUB_TOKEN', 'GH_TOKEN'):
        val = (os.environ.get(env_key) or '').strip()
        if val and val.lower() != 'none':
            return val

    if workspace_root is not None:
        try:
            ws_env = load_workspace_env(workspace_root)
            for key in ('ROS_HOST_GITHUB_TOKEN', 'GITHUB_TOKEN', 'GH_TOKEN', 'ROS_CONTAINER_GITHUB_TOKEN'):
                val = (ws_env.get(key) or '').strip()
                if val and val.lower() != 'none':
                    return val
        except Exception:
            pass

    try:
        res = subprocess.run(
            ['gh', 'auth', 'token'],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    except Exception:
        pass

    return None


class GitHubPRPoller:
    """Conditional-ETag GitHub REST API and local Jenkins CITracker poller."""

    def __init__(
        self,
        workspace: WorkspaceLayout,
        session: Optional[requests.Session] = None,
        token: Optional[str] = None,
        jenkins_mgr: Optional[JenkinsManager] = None,
    ):
        self.workspace = workspace
        self.session = session or requests.Session()
        self.token = token if token is not None else resolve_watch_github_token(workspace.root)
        self.ci_tracker = CITracker(workspace.ci_runs_path)
        self._jenkins_mgr = jenkins_mgr

    def _github_get(
        self,
        url: str,
        etag: Optional[str] = None,
        timeout: int = 15,
    ) -> Tuple[int, Optional[Any], Optional[str], Optional[str]]:
        """
        Issue a conditional GET request against the GitHub REST API.
        Returns `(status_code, parsed_json_or_None, new_etag, error_message)`.
        """
        headers = {
            'Accept': 'application/vnd.github+json',
            'User-Agent': 'ros_maintainer_agent_harness',
        }
        if self.token:
            headers['Authorization'] = f"Bearer {self.token}"
        if etag:
            headers['If-None-Match'] = etag

        try:
            resp = self.session.get(url, headers=headers, timeout=timeout)
        except Exception as e:
            return 0, None, etag, redact_credentials(f"GitHub request failed: {e}")

        new_etag = resp.headers.get('ETag') or etag
        if resp.status_code == 304:
            return 304, None, new_etag, None
        if resp.status_code == 200:
            try:
                return 200, resp.json(), new_etag, None
            except Exception as e:
                return 200, None, new_etag, f"Failed to parse JSON from GitHub: {e}"
        if resp.status_code in (403, 429):
            rem = resp.headers.get('X-RateLimit-Remaining')
            reset_ts = resp.headers.get('X-RateLimit-Reset')
            return (
                resp.status_code,
                None,
                etag,
                f"GitHub rate limit or auth error (HTTP {resp.status_code}, remaining={rem}, reset={reset_ts}).",
            )
        return resp.status_code, None, etag, f"GitHub API returned HTTP {resp.status_code}."

    def _collect_jenkins_statuses(self, watch: WatchRecord, refresh_live: bool = True) -> Dict[str, str]:
        """Collect current Jenkins statuses for runs matching `watch.pr_url` or `watch.session_id`."""
        runs = self.ci_tracker.list_runs(limit=100)
        matched = [
            r for r in runs
            if (r.session_id and r.session_id == watch.session_id)
            or CITracker._pr_matches(r.pr_url, watch.pr_url)
        ]
        statuses: Dict[str, str] = {}
        for r in matched:
            cur_status = r.status
            if refresh_live and cur_status in ('PENDING', 'RUNNING', 'QUEUED') and r.job_url:
                try:
                    jmgr = self._jenkins_mgr
                    if jmgr is None:
                        policy = self.workspace.get_policy()
                        jmgr = JenkinsManager(ci_server=policy.jenkins_ci.ci_server, tracker=self.ci_tracker)
                        self._jenkins_mgr = jmgr
                    info = jmgr.fetch_build_status(r.job_url, queue_item_url=r.queue_item_url)
                    if info.get('success') and info.get('status'):
                        new_st = str(info['status'])
                        if new_st != cur_status:
                            self.ci_tracker.update_run(
                                job_url=r.job_url,
                                status=new_st,
                                duration_seconds=info.get('duration_seconds'),
                            )
                            cur_status = new_st
                except Exception:
                    pass
            statuses[r.job_url] = cur_status
        return statuses

    def poll_watch(
        self,
        watch: WatchRecord,
        capture_baseline_only: bool = False,
    ) -> Tuple[List[WatchEvent], Optional[str], bool]:
        """
        Poll GitHub (using conditional ETags) and local Jenkins CITracker for `watch`.
        Mutates `watch.etags`, `watch.baseline`, `watch.last_checked_at`, and `watch.last_error`.

        Returns:
            `(events, error_message, pr_is_closed_or_merged)`
        """
        events: List[WatchEvent] = []
        base = dict(watch.baseline or {})
        etags = dict(watch.etags or {})
        ignored = {a.lower() for a in (watch.ignore_authors or [])}
        api_base = f"https://api.github.com/repos/{watch.owner}/{watch.repo}"

        # 1. Poll PR metadata (state, merged, draft, head_sha)
        pr_code, pr_data, pr_etag, pr_err = self._github_get(
            f"{api_base}/pulls/{watch.pr_number}",
            etag=etags.get('pr'),
        )
        if pr_etag:
            etags['pr'] = pr_etag
        if pr_err:
            watch.last_checked_at = _utc_now_iso()
            watch.last_error = pr_err
            return [], pr_err, False

        head_sha = str(base.get('head_sha') or '')
        pr_state = str(base.get('state') or 'OPEN').upper()
        pr_merged = bool(base.get('merged', False))

        if pr_code == 200 and isinstance(pr_data, dict):
            raw_state = str(pr_data.get('state') or 'open').upper()
            pr_merged = bool(pr_data.get('merged', False))
            pr_state = 'MERGED' if pr_merged else raw_state
            new_sha = str((pr_data.get('head') or {}).get('sha') or '')
            new_draft = bool(pr_data.get('draft', False))

            if not capture_baseline_only:
                old_state = str(base.get('state') or '').upper()
                if 'state' in watch.events and old_state and old_state != pr_state:
                    events.append(WatchEvent(
                        kind='state',
                        summary=f"PR {watch.shorthand} state changed: {old_state} -> {pr_state}",
                        url=watch.pr_url,
                        details={'old_state': old_state, 'new_state': pr_state, 'merged': pr_merged},
                    ))
                old_draft = base.get('draft')
                if 'state' in watch.events and old_draft is not None and bool(old_draft) != new_draft:
                    label = 'converted to draft' if new_draft else 'marked ready for review'
                    events.append(WatchEvent(
                        kind='state',
                        summary=f"PR {watch.shorthand} was {label}",
                        url=watch.pr_url,
                        details={'draft': new_draft},
                    ))
                old_sha = str(base.get('head_sha') or '')
                if 'commits' in watch.events and old_sha and new_sha and old_sha != new_sha:
                    events.append(WatchEvent(
                        kind='commit',
                        summary=f"New commit pushed to {watch.shorthand}: {old_sha[:8]} -> {new_sha[:8]}",
                        url=f"{watch.pr_url}/commits/{new_sha}",
                        details={'old_sha': old_sha, 'new_sha': new_sha},
                    ))
                    # Invalidate check-runs / statuses ETags because head_sha changed
                    etags.pop('check_runs', None)
                    etags.pop('statuses', None)

            if new_sha:
                head_sha = new_sha
            base['state'] = pr_state
            base['merged'] = pr_merged
            base['draft'] = new_draft
            base['head_sha'] = head_sha

        # 2. Poll issue comments and inline PR review comments
        if 'comments' in watch.events:
            ic_code, ic_data, ic_etag, _ = self._github_get(
                f"{api_base}/issues/{watch.pr_number}/comments?per_page=100",
                etag=etags.get('issue_comments'),
            )
            if ic_etag:
                etags['issue_comments'] = ic_etag
            if ic_code == 200 and isinstance(ic_data, list):
                prev_id = int(base.get('last_issue_comment_id') or 0)
                max_id = prev_id
                for item in ic_data:
                    if not isinstance(item, dict):
                        continue
                    cid = int(item.get('id') or 0)
                    if cid > max_id:
                        max_id = cid
                    if capture_baseline_only or cid <= prev_id:
                        continue
                    author = str((item.get('user') or {}).get('login') or '')
                    if author.lower() in ignored:
                        continue
                    excerpt = _truncate_excerpt(item.get('body'))
                    events.append(WatchEvent(
                        kind='issue_comment',
                        summary=f"New comment by @{author or 'unknown'} on {watch.shorthand}",
                        author=author,
                        url=item.get('html_url') or watch.pr_url,
                        excerpt=excerpt,
                        details={'comment_id': cid},
                    ))
                base['last_issue_comment_id'] = max_id

            rc_code, rc_data, rc_etag, _ = self._github_get(
                f"{api_base}/pulls/{watch.pr_number}/comments?per_page=100",
                etag=etags.get('review_comments'),
            )
            if rc_etag:
                etags['review_comments'] = rc_etag
            if rc_code == 200 and isinstance(rc_data, list):
                prev_rc_id = int(base.get('last_review_comment_id') or 0)
                max_rc_id = prev_rc_id
                for item in rc_data:
                    if not isinstance(item, dict):
                        continue
                    cid = int(item.get('id') or 0)
                    if cid > max_rc_id:
                        max_rc_id = cid
                    if capture_baseline_only or cid <= prev_rc_id:
                        continue
                    author = str((item.get('user') or {}).get('login') or '')
                    if author.lower() in ignored:
                        continue
                    file_path = item.get('path') or ''
                    excerpt = _truncate_excerpt(item.get('body'))
                    loc = f" on `{file_path}`" if file_path else ''
                    events.append(WatchEvent(
                        kind='review_comment',
                        summary=f"New inline review comment by @{author or 'unknown'}{loc}",
                        author=author,
                        url=item.get('html_url') or watch.pr_url,
                        excerpt=excerpt,
                        details={'comment_id': cid, 'path': file_path},
                    ))
                base['last_review_comment_id'] = max_rc_id

        # 3. Poll PR reviews (APPROVED, CHANGES_REQUESTED, COMMENTED)
        if 'reviews' in watch.events:
            rv_code, rv_data, rv_etag, _ = self._github_get(
                f"{api_base}/pulls/{watch.pr_number}/reviews?per_page=100",
                etag=etags.get('reviews'),
            )
            if rv_etag:
                etags['reviews'] = rv_etag
            if rv_code == 200 and isinstance(rv_data, list):
                prev_rv_id = int(base.get('last_review_id') or 0)
                max_rv_id = prev_rv_id
                for item in rv_data:
                    if not isinstance(item, dict):
                        continue
                    rid = int(item.get('id') or 0)
                    rv_state = str(item.get('state') or '').upper()
                    if rv_state == 'PENDING':
                        continue
                    if rid > max_rv_id:
                        max_rv_id = rid
                    if capture_baseline_only or rid <= prev_rv_id:
                        continue
                    author = str((item.get('user') or {}).get('login') or '')
                    if author.lower() in ignored:
                        continue
                    excerpt = _truncate_excerpt(item.get('body'))
                    events.append(WatchEvent(
                        kind='review',
                        summary=f"Review ({rv_state}) submitted by @{author or 'unknown'} on {watch.shorthand}",
                        author=author,
                        url=item.get('html_url') or watch.pr_url,
                        excerpt=excerpt,
                        details={'review_id': rid, 'state': rv_state},
                    ))
                base['last_review_id'] = max_rv_id

        # 4. Poll GitHub check runs, commit statuses, and local Jenkins CITracker runs
        if 'ci' in watch.events:
            if head_sha:
                ck_code, ck_data, ck_etag, _ = self._github_get(
                    f"{api_base}/commits/{head_sha}/check-runs?per_page=100",
                    etag=etags.get('check_runs'),
                )
                if ck_etag:
                    etags['check_runs'] = ck_etag
                if ck_code == 200 and isinstance(ck_data, dict):
                    old_checks = dict(base.get('check_conclusions') or {})
                    new_checks: Dict[str, str] = {}
                    for run in (ck_data.get('check_runs') or []):
                        if not isinstance(run, dict):
                            continue
                        name = str(run.get('name') or '')
                        if not name:
                            continue
                        status_val = str(run.get('status') or '').upper()
                        concl_val = str(run.get('conclusion') or '').upper()
                        state_key = f"{status_val}:{concl_val}" if concl_val else status_val
                        new_checks[name] = state_key
                        if (
                            not capture_baseline_only
                            and status_val == 'COMPLETED'
                            and old_checks.get(name) != state_key
                        ):
                            events.append(WatchEvent(
                                kind='ci_check',
                                summary=f"Check '{name}' completed with {concl_val or status_val}",
                                url=run.get('html_url') or watch.pr_url,
                                details={'name': name, 'status': status_val, 'conclusion': concl_val},
                            ))
                    base['check_conclusions'] = new_checks

                st_code, st_data, st_etag, _ = self._github_get(
                    f"{api_base}/commits/{head_sha}/status",
                    etag=etags.get('statuses'),
                )
                if st_etag:
                    etags['statuses'] = st_etag
                if st_code == 200 and isinstance(st_data, dict):
                    old_statuses = dict(base.get('commit_statuses') or {})
                    new_statuses: Dict[str, str] = {}
                    for st_item in (st_data.get('statuses') or []):
                        if not isinstance(st_item, dict):
                            continue
                        ctx = str(st_item.get('context') or '')
                        st_val = str(st_item.get('state') or '').upper()
                        if not ctx:
                            continue
                        new_statuses[ctx] = st_val
                        if (
                            not capture_baseline_only
                            and st_val in ('SUCCESS', 'FAILURE', 'ERROR')
                            and old_statuses.get(ctx) != st_val
                        ):
                            events.append(WatchEvent(
                                kind='ci_status',
                                summary=f"Status '{ctx}' changed to {st_val}",
                                url=st_item.get('target_url') or watch.pr_url,
                                excerpt=_truncate_excerpt(st_item.get('description')),
                                details={'context': ctx, 'state': st_val},
                            ))
                    base['commit_statuses'] = new_statuses

            old_jenkins = dict(base.get('jenkins_statuses') or {})
            new_jenkins = self._collect_jenkins_statuses(watch, refresh_live=not capture_baseline_only)
            if not capture_baseline_only:
                for job_url, j_status in new_jenkins.items():
                    if (
                        j_status in ('SUCCESS', 'UNSTABLE', 'FAILURE', 'ABORTED', 'CANCELLED')
                        and old_jenkins.get(job_url) != j_status
                    ):
                        events.append(WatchEvent(
                            kind='jenkins_ci',
                            summary=f"Jenkins CI finished with {j_status}: {job_url}",
                            url=job_url,
                            details={'job_url': job_url, 'status': j_status},
                        ))
            base['jenkins_statuses'] = new_jenkins

        watch.etags = etags
        watch.baseline = base
        watch.last_checked_at = _utc_now_iso()
        watch.last_error = None
        pr_closed = pr_state in ('CLOSED', 'MERGED') or pr_merged
        return events, None, pr_closed


def format_watch_wake_message(
    watch: WatchRecord,
    events: Sequence[WatchEvent],
    auto_stopped_reason: Optional[str] = None,
    triage_summary: Optional[str] = None,
) -> str:
    """Build a concise, agent-readable wake notification message."""
    lines = [f"[PR Watch Update] {watch.shorthand} (session: {watch.session_id}, watch: {watch.watch_id})"]
    if triage_summary:
        lines.append(f"Summary: {triage_summary}")
    for ev in events:
        line = f"- {ev.summary}"
        if ev.url and ev.url not in ev.summary:
            line += f" ({ev.url})"
        lines.append(line)
        if ev.excerpt:
            lines.append(f"  > {ev.excerpt}")
    if auto_stopped_reason:
        lines.append(f"Note: Watch '{watch.watch_id}' auto-stopped ({auto_stopped_reason}).")
    return '\n'.join(lines)


class WatchNotifier:
    """Pluggable, backend-agnostic conversation wake dispatcher."""

    def __init__(
        self,
        workspace: WorkspaceLayout,
        policy: Optional[WatchPolicy] = None,
        state_dir: Optional[Path] = None,
    ):
        self.workspace = workspace
        self.policy = policy or workspace.get_policy().watch
        self.state_dir = state_dir

    def run_triage(
        self,
        watch: WatchRecord,
        events: Sequence[WatchEvent],
    ) -> Tuple[bool, Optional[str]]:
        """
        Optionally invoke `policy.triage_command` (System-1 filter) with event JSON on stdin.
        Returns `(should_wake, optional_summary)`. Fails open (`True, None`) on any error.
        """
        cmd_str = (self.policy.triage_command or '').strip()
        if not cmd_str:
            return True, None
        try:
            argv = shlex.split(cmd_str)
            if not argv:
                return True, None
            payload = {
                'watch_id': watch.watch_id,
                'session_id': watch.session_id,
                'pr_url': watch.pr_url,
                'shorthand': watch.shorthand,
                'events': [e.to_dict() for e in events],
            }
            res = subprocess.run(
                argv,
                input=json.dumps(payload),
                capture_output=True,
                text=True,
                timeout=20,
            )
            if res.returncode == 0 and res.stdout.strip():
                data = json.loads(res.stdout.strip())
                if isinstance(data, dict):
                    wake = bool(data.get('wake', True))
                    summary = str(data['summary']).strip() if data.get('summary') else None
                    return wake, summary
        except Exception as e:
            logger.warning("Watch triage command failed (defaulting to wake=True): %s", e)
        return True, None

    def _validate_webhook_url(self, url: str) -> Tuple[bool, str]:
        try:
            parsed = urllib.parse.urlparse(url)
        except Exception as e:
            return False, f"Invalid webhook URL: {e}"
        if parsed.scheme not in ('http', 'https') or not parsed.hostname:
            return False, f"Webhook URL must use http:// or https:// with a host: '{url}'."
        if not self.policy.allow_remote_webhooks and parsed.hostname.lower() not in LOCALHOST_HOSTS:
            return (
                False,
                (
                    f"Remote webhook host '{parsed.hostname}' is blocked by policy "
                    "(set policies.watch.allow_remote_webhooks: true to allow non-localhost URLs)."
                ),
            )
        return True, ''

    def _send_agentapi(self, target_conv_id: str, message: str) -> Dict[str, Any]:
        from .hub import find_agentapi_executable

        agentapi_bin = find_agentapi_executable()
        if not agentapi_bin:
            return {'delivered': False, 'backend': 'agentapi', 'error': "'agentapi' CLI not found on PATH."}
        env = os.environ.copy()
        env.pop('ANTIGRAVITY_SOURCE_METADATA', None)
        env.pop('ANTIGRAVITY_PROJECT_ID', None)
        try:
            res = subprocess.run(
                [agentapi_bin, 'send-message', target_conv_id, '-m', message],
                capture_output=True,
                text=True,
                timeout=20,
                env=env,
            )
            if res.returncode == 0:
                return {'delivered': True, 'backend': 'agentapi', 'target': target_conv_id}
            return {
                'delivered': False,
                'backend': 'agentapi',
                'target': target_conv_id,
                'error': redact_credentials((res.stderr or res.stdout or '').strip()[:300]),
            }
        except Exception as e:
            return {'delivered': False, 'backend': 'agentapi', 'target': target_conv_id, 'error': str(e)}

    def _send_opencode(self, session_id: str, message: str) -> Dict[str, Any]:
        from .hub import seed_opencode_session_prompt

        session_dir = self.workspace.sessions_dir / session_id
        meta = read_session_metadata(session_dir) if session_dir.is_dir() else {}
        attach_state = load_session_attach_state(session_id, state_dir=self.state_dir)
        oc_url = attach_state.get('url') or meta.get('opencode_url')
        oc_password = attach_state.get('password') or ''
        oc_session_id = attach_state.get('opencode_session_id') or meta.get('opencode_session_id')
        if not oc_url or not oc_session_id:
            return {
                'delivered': False,
                'backend': 'opencode',
                'error': f"No active OpenCode URL or session ID found for session '{session_id}'.",
            }
        res = seed_opencode_session_prompt(
            opencode_url=str(oc_url),
            password=str(oc_password),
            session_dir=session_dir,
            title=f"[{session_id}] PR Watch Update",
            prompt=message,
            existing_session_id=str(oc_session_id),
        )
        return {
            'delivered': bool(res.get('success')),
            'backend': 'opencode',
            'target': f"{oc_url}#{oc_session_id}",
            'error': res.get('error'),
        }

    def _send_webhook(self, url: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        ok, err = self._validate_webhook_url(url)
        if not ok:
            return {'delivered': False, 'backend': 'webhook', 'error': err}
        try:
            resp = requests.post(url, json=payload, timeout=15)
            if 200 <= resp.status_code < 300:
                return {'delivered': True, 'backend': 'webhook', 'target': url}
            return {
                'delivered': False,
                'backend': 'webhook',
                'target': url,
                'error': f"Webhook returned HTTP {resp.status_code}.",
            }
        except Exception as e:
            return {'delivered': False, 'backend': 'webhook', 'target': url, 'error': str(e)}

    def _send_command(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        cmd_str = (self.policy.notify_command or '').strip()
        if not cmd_str:
            return {
                'delivered': False,
                'backend': 'command',
                'error': "No 'policies.watch.notify_command' configured in policy.yaml.",
            }
        try:
            argv = shlex.split(cmd_str)
            res = subprocess.run(
                argv,
                input=json.dumps(payload),
                capture_output=True,
                text=True,
                timeout=30,
            )
            if res.returncode == 0:
                return {'delivered': True, 'backend': 'command', 'target': argv[0]}
            return {
                'delivered': False,
                'backend': 'command',
                'target': argv[0],
                'error': redact_credentials((res.stderr or res.stdout or '').strip()[:300]),
            }
        except Exception as e:
            return {'delivered': False, 'backend': 'command', 'error': str(e)}

    def notify(
        self,
        watch: WatchRecord,
        events: Sequence[WatchEvent],
        auto_stopped_reason: Optional[str] = None,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        """Run optional System-1 triage, log to timeline/audit, and dispatch wake message."""
        should_wake, triage_summary = self.run_triage(watch, events)
        message = format_watch_wake_message(
            watch,
            events,
            auto_stopped_reason=auto_stopped_reason,
            triage_summary=triage_summary,
        )
        payload = {
            'watch_id': watch.watch_id,
            'session_id': watch.session_id,
            'pr_url': watch.pr_url,
            'shorthand': watch.shorthand,
            'events': [e.to_dict() for e in events],
            'message': message,
            'auto_stopped_reason': auto_stopped_reason,
            'triage_summary': triage_summary,
        }

        if not should_wake:
            return {
                'delivered': False,
                'suppressed_by_triage': True,
                'backend': 'triage',
                'message': message,
            }

        if dry_run:
            return {
                'delivered': False,
                'dry_run': True,
                'backend': watch.notify_backend,
                'message': message,
            }

        session_dir = self.workspace.sessions_dir / watch.session_id
        meta = read_session_metadata(session_dir) if session_dir.is_dir() else {}

        backend = watch.notify_backend or 'auto'
        result: Dict[str, Any] = {'delivered': False, 'backend': backend}

        if backend == 'none':
            result = {'delivered': True, 'backend': 'none'}
        elif backend == 'opencode':
            result = self._send_opencode(watch.session_id, message)
        elif backend == 'agentapi':
            target_id = (
                watch.notify_target
                or meta.get('conversation_id')
                or meta.get('hub_conversation_id')
            )
            if not target_id:
                result = {
                    'delivered': False,
                    'backend': 'agentapi',
                    'error': f"No conversation_id found for session '{watch.session_id}'.",
                }
            else:
                result = self._send_agentapi(str(target_id), message)
        elif backend == 'webhook':
            target_url = watch.notify_target or self.policy.webhook_url
            if not target_url:
                result = {
                    'delivered': False,
                    'backend': 'webhook',
                    'error': "No webhook URL configured (pass --notify-target or policies.watch.webhook_url).",
                }
            else:
                result = self._send_webhook(str(target_url), payload)
        elif backend == 'command':
            result = self._send_command(payload)
        else:
            # Auto-detect best available wake backend: OpenCode -> agentapi -> webhook -> command
            attach_state = load_session_attach_state(watch.session_id, state_dir=self.state_dir)
            oc_url = attach_state.get('url') or meta.get('opencode_url')
            oc_sess = attach_state.get('opencode_session_id') or meta.get('opencode_session_id')
            conv_id = watch.notify_target or meta.get('conversation_id') or meta.get('hub_conversation_id')

            if oc_url and oc_sess:
                result = self._send_opencode(watch.session_id, message)
            elif conv_id:
                result = self._send_agentapi(str(conv_id), message)
            elif self.policy.webhook_url:
                result = self._send_webhook(self.policy.webhook_url, payload)
            elif self.policy.notify_command:
                result = self._send_command(payload)
            else:
                result = {
                    'delivered': False,
                    'backend': 'auto',
                    'error': (
                        f"No wake target configured for session '{watch.session_id}' "
                        "(no OpenCode session, conversation_id, webhook_url, or notify_command)."
                    ),
                }

        # Log milestone to existing session timeline without resurrecting pruned sessions
        timeline = TimelineLogger(
            watch.session_id,
            session_dir,
            self.workspace.audit_log_path,
            create_session_dir=False,
        )
        short_events = '; '.join(ev.summary for ev in events[:3])
        if len(events) > 3:
            short_events += f" (+{len(events) - 3} more)"
        timeline.log_milestone(milestone='PR Watch Update', message=short_events)
        if self.workspace.audit_log_path:
            append_audit_record(
                self.workspace.audit_log_path,
                {
                    'timestamp': _utc_now_iso(),
                    'session_id': watch.session_id,
                    'action': 'pr_watch_notify',
                    'target': watch.pr_url,
                    'status': 'DELIVERED' if result.get('delivered') else 'FAILED',
                    'reason': short_events,
                    'details': {
                        'watch_id': watch.watch_id,
                        'event_count': len(events),
                        'backend': result.get('backend'),
                        'delivered': bool(result.get('delivered')),
                        'error': result.get('error'),
                        'auto_stopped_reason': auto_stopped_reason,
                    },
                },
            )

        result['message'] = message
        return result


class WatchManagerService:
    """
    Background polling service that checks due watches in `audit/watches.json`,
    auto-cleans watches for pruned sessions or closed/merged PRs, and dispatches
    wake notifications when new PR/CI activity is detected.
    """

    def __init__(
        self,
        workspace: WorkspaceLayout,
        poller: Optional[GitHubPRPoller] = None,
        notifier: Optional[WatchNotifier] = None,
        tick_seconds: float = 10.0,
        state_dir: Optional[Path] = None,
        on_notify_callback: Optional[Callable[[WatchRecord, List[WatchEvent], Dict[str, Any]], None]] = None,
    ):
        self.workspace = workspace
        self.store = WatchStore(workspace.watches_path)
        self.poller = poller or GitHubPRPoller(workspace)
        self.notifier = notifier or WatchNotifier(workspace, state_dir=state_dir)
        self.tick_seconds = max(0.5, float(tick_seconds))
        self.on_notify_callback = on_notify_callback
        self._running = False
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._loop,
            daemon=True,
            name='RMAHWatchManagerThread',
        )
        self._thread.start()
        logger.info("WatchManagerService started background polling.")

    def stop(self) -> None:
        if not self._running:
            return
        self._running = False
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        logger.info("WatchManagerService stopped.")

    def is_running(self) -> bool:
        return self._running

    def _is_due(self, watch: WatchRecord, now_ts: float) -> bool:
        last_ts = _parse_iso_ts(watch.last_checked_at)
        if last_ts is None:
            return True
        return (now_ts - last_ts) >= max(5, int(watch.interval_seconds))

    def poll_due_watches_once(
        self,
        force: bool = False,
        session_id: Optional[str] = None,
        dry_run: bool = False,
    ) -> List[Dict[str, Any]]:
        """Check all active (and due, unless `force=True`) watches once and return per-watch outcomes."""
        active_watches = self.store.list_watches(session_id=session_id, include_inactive=False)
        now_ts = time.time()
        results: List[Dict[str, Any]] = []

        for watch in active_watches:
            # Auto-stop watches for sessions that have been pruned
            if watch.session_id and watch.session_id != 'hub':
                sdir = self.workspace.sessions_dir / watch.session_id
                if not sdir.is_dir():
                    self.store.stop_watch(
                        watch_id=watch.watch_id,
                        reason=f"Session '{watch.session_id}' no longer exists",
                        status='COMPLETED',
                    )
                    results.append({
                        'watch_id': watch.watch_id,
                        'session_id': watch.session_id,
                        'pr_url': watch.pr_url,
                        'action': 'auto_stopped_pruned_session',
                        'events': [],
                    })
                    continue

            if not force and not self._is_due(watch, now_ts):
                continue

            is_initial_baseline = not bool(watch.baseline)
            events, err, pr_closed = self.poller.poll_watch(
                watch,
                capture_baseline_only=is_initial_baseline,
            )

            auto_stop_reason: Optional[str] = None
            if pr_closed and watch.auto_stop_on_close:
                pr_st = str((watch.baseline or {}).get('state') or 'CLOSED')
                auto_stop_reason = f"PR {watch.shorthand} is {pr_st}"
            elif events and watch.once:
                auto_stop_reason = 'one-shot watch triggered'

            notify_result: Optional[Dict[str, Any]] = None
            if events:
                notify_result = self.notifier.notify(
                    watch,
                    events,
                    auto_stopped_reason=auto_stop_reason,
                    dry_run=dry_run,
                )
                if not dry_run and not notify_result.get('suppressed_by_triage'):
                    watch.last_notified_at = _utc_now_iso()
                    watch.notification_count += 1
                if self.on_notify_callback:
                    try:
                        self.on_notify_callback(watch, events, notify_result)
                    except Exception as cb_err:
                        logger.error("Watch on_notify_callback failed: %s", cb_err)

            if not dry_run:
                if auto_stop_reason:
                    watch.status = 'COMPLETED'
                self.store.update_watch(watch)

            results.append({
                'watch_id': watch.watch_id,
                'session_id': watch.session_id,
                'pr_url': watch.pr_url,
                'shorthand': watch.shorthand,
                'status': watch.status,
                'events': [e.to_dict() for e in events],
                'error': err,
                'auto_stopped_reason': auto_stop_reason,
                'notification': notify_result,
            })

        return results

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.poll_due_watches_once()
            except Exception as e:
                logger.error("Exception in WatchManagerService loop: %s", e, exc_info=True)
            self._stop_event.wait(self.tick_seconds)


# ---------------------------------------------------------------------------
# Standalone Host Watch Daemon Management
# ---------------------------------------------------------------------------

def _watch_daemon_paths(state_dir: Optional[Path] = None) -> Tuple[Path, Path, Path, Path]:
    base = (state_dir or get_default_state_dir()).resolve()
    ensure_private_dir(base)
    return (
        base,
        base / 'watch_daemon.pid',
        base / 'watch_daemon.json',
        base / 'watch_daemon.log',
    )


def get_watch_daemon_status(
    workspace_root: Optional[Path] = None,
    state_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Return status of the standalone host PR/CI watch daemon (and whether the HTTP gateway covers it)."""
    ws_root = (workspace_root or Path.cwd()).resolve()
    sdir, pid_file, meta_file, log_file = _watch_daemon_paths(state_dir)

    pid: Optional[int] = None
    meta: Dict[str, Any] = {}
    if meta_file.is_file():
        try:
            loaded = json.loads(meta_file.read_text(encoding='utf-8'))
            if isinstance(loaded, dict):
                meta = loaded
        except Exception:
            meta = {}
    if pid_file.is_file():
        try:
            pid = int(pid_file.read_text(encoding='utf-8').strip())
        except Exception:
            pid = None
    if pid is None and meta.get('pid'):
        try:
            pid = int(meta['pid'])
        except Exception:
            pid = None

    running = bool(pid is not None and is_pid_alive(pid))
    stale_cleaned = False
    if pid is not None and not running:
        for p in (pid_file, meta_file):
            try:
                if p.exists():
                    p.unlink()
                    stale_cleaned = True
            except OSError:
                pass
        pid = None

    gw_running = False
    try:
        gw_status = get_gateway_status(ws_root, state_dir=sdir)
        gw_running = bool(gw_status.get('running'))
    except Exception:
        gw_running = False

    active_watches = len(WatchStore(ws_root / 'audit' / 'watches.json').list_watches())
    return {
        'running': running,
        'pid': pid,
        'gateway_running': gw_running,
        'watch_runner_active': bool(running or gw_running),
        'active_watches': active_watches,
        'workspace_root': meta.get('workspace_root') or str(ws_root),
        'started_at': meta.get('started_at'),
        'state_dir': str(sdir),
        'log_file': str(log_file),
        'stale_pid_cleaned': stale_cleaned,
    }


def start_watch_daemon(
    workspace_root: Path,
    state_dir: Optional[Path] = None,
    exit_when_idle: bool = True,
    tick_seconds: float = 10.0,
    spawn_process: bool = True,
) -> Dict[str, Any]:
    """Start the lightweight detached host watch daemon."""
    ws_root = workspace_root.resolve()
    sdir, pid_file, meta_file, log_file = _watch_daemon_paths(state_dir)
    current = get_watch_daemon_status(ws_root, state_dir=sdir)
    if current['running']:
        out = dict(current)
        out['success'] = True
        out['already_running'] = True
        out['status'] = 'already_running'
        return out

    if not spawn_process:
        return {
            'success': True,
            'already_running': False,
            'status': 'dry_run',
            'workspace_root': str(ws_root),
            'state_dir': str(sdir),
            'log_file': str(log_file),
        }

    cmd = [
        sys.executable,
        '-m',
        'ros_maintainer_agent_harness.cli',
        '-w',
        str(ws_root),
        'watch',
        'daemon',
        'run',
        '--tick-seconds',
        str(tick_seconds),
    ]
    if exit_when_idle:
        cmd.append('--exit-when-idle')

    child_env = os.environ.copy()
    child_env['ROS_MAINTAINER_STATE_DIR'] = str(sdir)
    child_env['PYTHONIOENCODING'] = 'utf-8'
    child_env['PYTHONUTF8'] = '1'
    pkg_parent = str(Path(__file__).resolve().parent.parent)
    existing_pypath = child_env.get('PYTHONPATH', '')
    child_env['PYTHONPATH'] = (
        f"{pkg_parent}{os.pathsep}{existing_pypath}" if existing_pypath else pkg_parent
    )
    for k, v in load_state_credentials(sdir, workspace_root=ws_root).items():
        if v and k not in child_env:
            child_env[k] = v

    log_f = open(log_file, 'a', encoding='utf-8')
    try:
        log_file.chmod(0o600)
    except OSError:
        pass

    popen_kwargs: Dict[str, Any] = {
        'stdout': log_f,
        'stderr': subprocess.STDOUT,
        'stdin': subprocess.DEVNULL,
        'env': child_env,
        'cwd': str(ws_root),
    }
    if hasattr(os, 'setsid'):
        popen_kwargs['start_new_session'] = True

    proc = subprocess.Popen(cmd, **popen_kwargs)
    log_f.close()

    pid = int(proc.pid)
    now_iso = _utc_now_iso()
    pid_file.write_text(f"{pid}\n", encoding='utf-8')
    meta_file.write_text(
        json.dumps(
            {
                'pid': pid,
                'workspace_root': str(ws_root),
                'exit_when_idle': bool(exit_when_idle),
                'tick_seconds': float(tick_seconds),
                'started_at': now_iso,
            },
            indent=2,
        ) + '\n',
        encoding='utf-8',
    )
    for p in (pid_file, meta_file):
        try:
            p.chmod(0o600)
        except OSError:
            pass

    time.sleep(0.15)
    status = get_watch_daemon_status(ws_root, state_dir=sdir)
    status['success'] = bool(status['running'])
    status['already_running'] = False
    status['status'] = 'started' if status['running'] else 'failed'
    return status


def stop_watch_daemon(
    workspace_root: Optional[Path] = None,
    state_dir: Optional[Path] = None,
    timeout: float = 5.0,
) -> Dict[str, Any]:
    """Stop the standalone host watch daemon if running."""
    ws_root = (workspace_root or Path.cwd()).resolve()
    sdir, pid_file, meta_file, _ = _watch_daemon_paths(state_dir)
    current = get_watch_daemon_status(ws_root, state_dir=sdir)
    pid = current.get('pid')

    if not current['running'] or pid is None:
        return {
            'success': True,
            'status': 'already_stopped',
            'pid': None,
            'stale_pid_cleaned': current.get('stale_pid_cleaned', False),
        }

    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        pass

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not is_pid_alive(pid):
            break
        time.sleep(0.05)

    if is_pid_alive(pid):
        sigkill = getattr(signal, 'SIGKILL', signal.SIGTERM)
        try:
            os.kill(pid, sigkill)
        except OSError:
            pass

    for p in (pid_file, meta_file):
        try:
            if p.exists():
                p.unlink()
        except OSError:
            pass

    return {'success': True, 'status': 'stopped', 'pid': pid}


def read_watch_daemon_logs(state_dir: Optional[Path] = None, lines: int = 50) -> str:
    _, _, _, log_file = _watch_daemon_paths(state_dir)
    if not log_file.exists():
        return ''
    try:
        all_lines = log_file.read_text(encoding='utf-8', errors='replace').splitlines()
        return '\n'.join(all_lines[-lines:] if lines > 0 else all_lines)
    except Exception:
        return ''


def ensure_watch_runner_active(
    workspace_root: Path,
    state_dir: Optional[Path] = None,
    spawn_process: bool = True,
) -> Dict[str, Any]:
    """
    Ensure either the host HTTP gateway or the standalone host watch daemon is running
    for `workspace_root` (respecting `policy.watch.auto_start_daemon`).
    """
    ws_root = workspace_root.resolve()
    status = get_watch_daemon_status(ws_root, state_dir=state_dir)
    if status['gateway_running']:
        return {'active': True, 'mode': 'gateway', 'status': status}
    if status['running']:
        return {'active': True, 'mode': 'watch_daemon', 'status': status}

    layout = WorkspaceLayout(ws_root)
    policy = layout.get_policy()
    if not policy.watch.auto_start_daemon:
        return {'active': False, 'mode': 'disabled', 'status': status}

    in_test = bool(
        os.environ.get('PYTEST_CURRENT_TEST')
        or os.environ.get('ROS_MAINTAINER_DISABLE_WATCH_DAEMON_AUTOSTART') == '1'
    )
    start_res = start_watch_daemon(
        ws_root,
        state_dir=state_dir,
        exit_when_idle=True,
        spawn_process=(spawn_process and not in_test),
    )
    return {
        'active': bool(start_res.get('success')),
        'mode': 'watch_daemon',
        'status': start_res,
    }


def run_watch_daemon_loop(
    workspace_root: Path,
    tick_seconds: float = 10.0,
    exit_when_idle: bool = True,
    idle_grace_seconds: float = 60.0,
    state_dir: Optional[Path] = None,
) -> int:
    """Run the foreground watch daemon loop until terminated or idle grace expires."""
    ws_root = workspace_root.resolve()
    layout = WorkspaceLayout(ws_root)
    service = WatchManagerService(layout, tick_seconds=tick_seconds, state_dir=state_dir)
    stop_flag = threading.Event()

    def _handle_signal(_signum, _frame):
        stop_flag.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _handle_signal)
        except Exception:
            pass

    idle_since: Optional[float] = None
    while not stop_flag.is_set():
        # If the HTTP gateway started up in the meantime, yield to the gateway's WatchManagerService
        try:
            if get_gateway_status(ws_root, state_dir=state_dir).get('running'):
                break
        except Exception:
            pass

        try:
            service.poll_due_watches_once()
        except Exception as e:
            logger.error("Watch daemon poll error: %s", e)

        active = service.store.list_watches(include_inactive=False)
        if exit_when_idle:
            if not active:
                if idle_since is None:
                    idle_since = time.monotonic()
                elif (time.monotonic() - idle_since) >= idle_grace_seconds:
                    break
            else:
                idle_since = None

        stop_flag.wait(max(0.5, float(tick_seconds)))

    return 0


def register_pr_watch(
    workspace: WorkspaceLayout,
    session_id: str,
    pr_ref: Optional[str] = None,
    events: Optional[Sequence[str]] = None,
    interval_seconds: Optional[int] = None,
    auto_stop_on_close: bool = True,
    once: bool = False,
    notify_backend: str = 'auto',
    notify_target: Optional[str] = None,
    ignore_authors: Optional[Sequence[str]] = None,
    reason: str = '',
    capture_baseline: bool = True,
    ensure_daemon: bool = True,
    poller: Optional[GitHubPRPoller] = None,
    state_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    High-level helper used by both CLI (`watch add`) and MCP (`watch_pr`) to register a PR watch,
    capture its initial baseline snapshot, and ensure a host watch runner is active.
    """
    policy = workspace.get_policy()
    session_dir = workspace.sessions_dir / session_id
    meta = read_session_metadata(session_dir) if session_dir.is_dir() else {}

    resolved_pr = (pr_ref or meta.get('pr_url') or meta.get('pr_ref') or '').strip()
    if not resolved_pr:
        return {
            'success': False,
            'error': (
                f"Could not infer PR reference from session '{session_id}'. "
                "Pass --pr <owner/repo#num> (or PR URL) explicitly."
            ),
        }

    resolved_interval = (
        int(interval_seconds)
        if interval_seconds is not None
        else int(policy.watch.default_interval_seconds)
    )

    store = WatchStore(workspace.watches_path)
    try:
        watch, created = store.upsert_watch(
            session_id=session_id,
            pr_ref=resolved_pr,
            events=events,
            interval_seconds=resolved_interval,
            auto_stop_on_close=auto_stop_on_close,
            once=once,
            notify_backend=notify_backend,
            notify_target=notify_target,
            ignore_authors=ignore_authors,
            reason=reason,
            max_active_watches=policy.watch.max_active_watches,
            min_interval_seconds=policy.watch.min_interval_seconds,
        )
    except Exception as e:
        return {'success': False, 'error': str(e)}

    baseline_error: Optional[str] = None
    if capture_baseline:
        active_poller = poller or GitHubPRPoller(workspace)
        _, baseline_error, _ = active_poller.poll_watch(watch, capture_baseline_only=True)
        store.update_watch(watch)

    runner_info = (
        ensure_watch_runner_active(workspace.root, state_dir=state_dir)
        if ensure_daemon
        else {'active': False, 'mode': 'skipped'}
    )

    if workspace.audit_log_path:
        append_audit_record(
            workspace.audit_log_path,
            {
                'timestamp': _utc_now_iso(),
                'session_id': session_id,
                'action': 'watch_pr',
                'target': watch.pr_url,
                'status': 'APPROVED',
                'reason': reason or f"Started PR watch {watch.watch_id}",
                'details': {
                    'watch_id': watch.watch_id,
                    'created': created,
                    'events': watch.events,
                    'interval_seconds': watch.interval_seconds,
                    'notify_backend': watch.notify_backend,
                    'runner_mode': runner_info.get('mode'),
                },
            },
        )

    return {
        'success': True,
        'created': created,
        'watch': watch.to_dict(),
        'baseline_error': baseline_error,
        'runner': runner_info,
    }
