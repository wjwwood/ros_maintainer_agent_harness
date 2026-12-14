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

from __future__ import annotations

import dataclasses
import datetime
import json
import logging
import os
from pathlib import Path
import re
import threading
import time
import subprocess
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

import requests
import yaml

from .file_lock import atomic_write_text, exclusive_file_lock
from .gateway import resolve_host_github_token

logger = logging.getLogger(__name__)

ROS_DISTRO_TO_UBUNTU_DISTRO = {
    'noetic': 'focal',
    'humble': 'jammy',
    'iron': 'jammy',
    'jazzy': 'noble',
    'kilted': 'noble',
    'lyrical': 'resolute',
    'rolling': '',
}

ROS_DISTRO_TO_RHEL_DISTRO = {
    'humble': '8',
    'iron': '9',
    'jazzy': '9',
    'kilted': '9',
    'lyrical': '10',
    'rolling': '',
}

DEFAULT_CI_LAUNCHER_PARAMS: Dict[str, Any] = {
    'CI_BRANCH_TO_TEST': '',
    'CI_SCRIPTS_BRANCH': 'master',
    'CI_ROS2_REPOS_URL': '',
    'CI_ROS2_SUPPLEMENTAL_REPOS_URL': '',
    'CI_PIXI_TOML_URL': '',
    'CI_COLCON_BRANCH': '',
    'CI_UBUNTU_DISTRO': 'resolute',
    'CI_EL_RELEASE': '10',
    'CI_ROS_DISTRO': 'rolling',
    'CI_COLCON_MIXIN_URL': 'https://raw.githubusercontent.com/colcon/colcon-mixin-repository/master/index.yaml',
    'CI_CMAKE_BUILD_TYPE': 'None',
    'CI_BUILD_ARGS': (
        '--event-handlers console_cohesion+ console_package_list+ '
        '--cmake-args -DINSTALL_EXAMPLES=OFF -DSECURITY=ON -DAPPEND_PROJECT_NAME_TO_INCLUDEDIR=ON'
    ),
    'CI_ISOLATED': True,
    'CI_USE_WHITESPACE_IN_PATHS': False,
    'CI_USE_CONNEXTDDS': True,
    'CI_USE_CONNEXT_DEBS': False,
    'CI_USE_CYCLONEDDS': True,
    'CI_USE_FASTRTPS_STATIC': True,
    'CI_USE_FASTRTPS_DYNAMIC': False,
    'CI_COMPILE_WITH_CLANG': False,
    'CI_ENABLE_COVERAGE': False,
    'CI_TEST_ARGS': (
        '--event-handlers console_cohesion+ --retest-until-pass 2 '
        '--ctest-args -LE xfail --pytest-args -m "not xfail" --executor sequential'
    ),
}


def extract_default_job_params(job_info: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Extract default parameter values from Jenkins job metadata, falling back to DEFAULT_CI_LAUNCHER_PARAMS."""
    params = dict(DEFAULT_CI_LAUNCHER_PARAMS)
    if not isinstance(job_info, dict):
        return params
    containers = list(job_info.get('property') or []) + list(job_info.get('actions') or [])
    for prop in containers:
        if not isinstance(prop, dict):
            continue
        for pdef in prop.get('parameterDefinitions') or []:
            if not isinstance(pdef, dict):
                continue
            name = pdef.get('name')
            default_obj = pdef.get('defaultParameterValue')
            if name and isinstance(default_obj, dict) and 'value' in default_obj:
                params[name] = default_obj['value']
    return params


def _extract_package_name(package_xml: Path) -> Optional[str]:
    """Extract the <name> tag from a ROS package.xml file."""
    try:
        content = package_xml.read_text(encoding='utf-8', errors='replace')
        m = re.search(r'<name>\s*([^<\s]+)\s*</name>', content)
        if m:
            return m.group(1).strip()
    except Exception:
        pass
    return None


def detect_session_packages(session_dir: Path) -> List[str]:
    """
    Auto-detect affected ROS 2 package names from a session directory by inspecting
    changed files in the session metadata or git worktree and locating enclosing package.xml files.
    """
    if not session_dir.is_dir():
        return []

    meta: Dict[str, Any] = {}
    meta_file = session_dir / 'session.json'
    if meta_file.is_file():
        try:
            meta = json.loads(meta_file.read_text(encoding='utf-8'))
        except Exception:
            meta = {}

    src_dir = session_dir / 'src'
    repo_dirs: List[Path] = []
    if src_dir.is_dir():
        repo_dirs = [
            p for p in sorted(src_dir.iterdir())
            if p.is_dir() and (p / '.git').exists()
        ]
        if not repo_dirs:
            repo_dirs = [p for p in sorted(src_dir.iterdir()) if p.is_dir()]

    packages: List[str] = []
    seen: set[str] = set()

    primary_repo_str, _ = parse_pr_url(str(meta.get('pr_ref') or meta.get('pr_url') or ''))
    primary_repo_name = (primary_repo_str or '').rsplit('/', 1)[-1]

    for repo_dir in repo_dirs:
        changed_files: List[str] = []
        raw_changed = meta.get('changed_files')
        if isinstance(raw_changed, list) and raw_changed:
            if (
                len(repo_dirs) == 1
                or (primary_repo_name and repo_dir.name == primary_repo_name)
                or any((repo_dir / str(f)).exists() for f in raw_changed if f)
            ):
                changed_files.extend([str(f) for f in raw_changed if f])

        if not changed_files and (repo_dir / '.git').exists():
            from .git_ops import git_safe_cmd
            base_ref = meta.get('base_ref') or 'rolling'
            for diff_range in (f'origin/{base_ref}...HEAD', f'{base_ref}...HEAD', 'HEAD~1...HEAD'):
                try:
                    res = subprocess.run(
                        git_safe_cmd(repo_dir, 'diff', '--name-only', diff_range),
                        cwd=str(repo_dir),
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                    if res.returncode == 0 and res.stdout.strip():
                        changed_files.extend(
                            [line.strip() for line in res.stdout.splitlines() if line.strip()]
                        )
                        break
                except Exception:
                    pass

        found_in_repo = False
        for rel_path in changed_files:
            curr = (repo_dir / rel_path).parent
            while True:
                pkg_xml = curr / 'package.xml'
                if pkg_xml.is_file():
                    pkg_name = _extract_package_name(pkg_xml)
                    if pkg_name:
                        found_in_repo = True
                        if pkg_name not in seen:
                            seen.add(pkg_name)
                            packages.append(pkg_name)
                    break
                if curr == repo_dir or curr.parent == curr or not str(curr).startswith(str(repo_dir)):
                    break
                curr = curr.parent

        if not found_in_repo:
            pkg_xml = repo_dir / 'package.xml'
            if pkg_xml.is_file():
                pkg_name = _extract_package_name(pkg_xml)
                if pkg_name and pkg_name not in seen:
                    seen.add(pkg_name)
                    packages.append(pkg_name)

    return packages


@dataclasses.dataclass
class CIRunRecord:
    pr_url: str
    session_id: str
    job_name: str
    build_num: int
    job_url: str
    status: str  # PENDING, QUEUED, RUNNING, SUCCESS, UNSTABLE, FAILURE, ABORTED, CANCELLED, UNKNOWN
    timestamp: float
    iso_time: str
    completed_time: Optional[str] = None
    duration_seconds: Optional[float] = None
    estimated_duration_seconds: Optional[float] = None
    parameters: Dict[str, Any] = dataclasses.field(default_factory=dict)
    test_summary: Optional[Dict[str, Any]] = None
    failure_reason: Optional[str] = None
    log_excerpt: Optional[str] = None
    artifacts: List[Dict[str, Any]] = dataclasses.field(default_factory=list)
    queue_item_url: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> CIRunRecord:
        # Filter out unknown fields for forward compatibility
        valid_fields = {f.name for f in dataclasses.fields(cls)}
        filtered = {k: v for k, v in data.items() if k in valid_fields}
        return cls(**filtered)


class CITracker:
    """Tracks active and historical Jenkins CI runs launched via the gateway."""

    def __init__(self, storage_file: Path):
        self.storage_file = storage_file
        self._lock = threading.Lock()

    def _load_runs(self) -> List[CIRunRecord]:
        if not self.storage_file.exists():
            return []
        try:
            with open(self.storage_file, 'r', encoding='utf-8') as f:
                data = json.load(f)
            return [CIRunRecord.from_dict(r) for r in data]
        except Exception:
            return []

    def _save_runs(self, runs: List[CIRunRecord]) -> None:
        data = [r.to_dict() for r in runs]
        atomic_write_text(self.storage_file, json.dumps(data, indent=2) + '\n')

    def record_run(
        self,
        pr_url: str,
        session_id: str,
        job_name: str,
        build_num: int,
        job_url: str,
        status: str = 'PENDING',
        parameters: Optional[Dict[str, Any]] = None,
        queue_item_url: Optional[str] = None,
    ) -> CIRunRecord:
        now = time.time()
        iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        rec = CIRunRecord(
            pr_url=pr_url,
            session_id=session_id,
            job_name=job_name,
            build_num=build_num,
            job_url=job_url,
            status=status,
            timestamp=now,
            iso_time=iso,
            parameters=parameters or {},
            queue_item_url=queue_item_url,
        )
        with self._lock, exclusive_file_lock(self.storage_file):
            runs = self._load_runs()
            runs.append(rec)
            self._save_runs(runs)
        return rec

    @staticmethod
    def _urls_equal(url_a: Optional[str], url_b: Optional[str]) -> bool:
        if not url_a or not url_b:
            return False
        a = url_a.strip().rstrip('/')
        b = url_b.strip().rstrip('/')
        if a == b:
            return True
        if a.startswith('http://'):
            a = 'https://' + a[len('http://'):]
        if b.startswith('http://'):
            b = 'https://' + b[len('http://'):]
        return a == b

    @staticmethod
    def _pr_matches(run_pr_url: str, query_pr_url: str) -> bool:
        if not run_pr_url or not query_pr_url:
            return False
        if run_pr_url.strip().rstrip('/') == query_pr_url.strip().rstrip('/'):
            return True
        parsed_query = parse_pr_url(query_pr_url)
        if parsed_query != (None, None):
            return parse_pr_url(run_pr_url) == parsed_query
        return False

    def get_run(self, job_url_or_id: str) -> Optional[CIRunRecord]:
        """Find a run by job_url or build number or PR URL."""
        if not self.storage_file.exists():
            return None
        with self._lock, exclusive_file_lock(self.storage_file):
            runs = self._load_runs()

        target = job_url_or_id.strip().rstrip('/')
        # Match by exact URL (scheme-normalized http vs https)
        for r in runs:
            if self._urls_equal(r.job_url, target):
                return r

        # Match by queue item URL
        for r in reversed(runs):
            if r.queue_item_url and self._urls_equal(r.queue_item_url, target):
                return r

        # Match by build_num if numeric
        if target.isdigit():
            b_num = int(target)
            for r in reversed(runs):
                if r.build_num == b_num:
                    return r

        # Match by PR URL or shorthand
        for r in reversed(runs):
            if self._pr_matches(r.pr_url, target):
                return r

        return None

    def get_active_runs(self) -> List[CIRunRecord]:
        """Return all active (PENDING, QUEUED, RUNNING, or BUILDING) runs."""
        if not self.storage_file.exists():
            return []
        with self._lock, exclusive_file_lock(self.storage_file):
            runs = self._load_runs()
        return [
            r for r in runs
            if r.status.upper() in ('PENDING', 'QUEUED', 'RUNNING', 'BUILDING')
        ]

    def get_active_runs_count(self, pr_url: str) -> int:
        if not self.storage_file.exists():
            return 0
        with self._lock, exclusive_file_lock(self.storage_file):
            runs = self._load_runs()
        active = [
            r for r in runs
            if self._pr_matches(r.pr_url, pr_url)
            and r.status.upper() in ('PENDING', 'QUEUED', 'RUNNING', 'BUILDING')
        ]
        return len(active)

    def get_seconds_since_last_run(self, pr_url: str) -> Optional[float]:
        if not self.storage_file.exists():
            return None
        with self._lock, exclusive_file_lock(self.storage_file):
            runs = [r for r in self._load_runs() if self._pr_matches(r.pr_url, pr_url)]
        if not runs:
            return None
        latest = max(runs, key=lambda r: r.timestamp)
        return max(0.0, time.time() - latest.timestamp)

    def get_latest_run_for_session(self, session_id: str) -> Optional[CIRunRecord]:
        if not self.storage_file.exists():
            return None
        with self._lock, exclusive_file_lock(self.storage_file):
            runs = [r for r in self._load_runs() if r.session_id == session_id]
        if not runs:
            return None
        return max(runs, key=lambda r: r.timestamp)

    def list_runs(
        self,
        session_id: Optional[str] = None,
        pr_url: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = 50,
    ) -> List[CIRunRecord]:
        if not self.storage_file.exists():
            return []
        with self._lock, exclusive_file_lock(self.storage_file):
            runs = self._load_runs()

        res = list(runs)
        if session_id:
            res = [r for r in res if r.session_id == session_id]
        if pr_url:
            res = [r for r in res if self._pr_matches(r.pr_url, pr_url)]
        if status:
            res = [r for r in res if r.status.upper() == status.upper()]

        res.sort(key=lambda r: r.timestamp, reverse=True)
        return res[:limit]

    def update_run_status(self, job_url: str, new_status: str) -> bool:
        if not self.storage_file.exists():
            return False
        with self._lock, exclusive_file_lock(self.storage_file):
            runs = self._load_runs()
            updated = False
            for r in runs:
                if self._urls_equal(r.job_url, job_url) or (
                    r.queue_item_url and self._urls_equal(r.queue_item_url, job_url)
                ):
                    r.status = new_status
                    updated = True
            if updated:
                self._save_runs(runs)
        return updated

    def update_run(
        self,
        job_url: str,
        status: Optional[str] = None,
        duration_seconds: Optional[float] = None,
        test_summary: Optional[Dict[str, Any]] = None,
        failure_reason: Optional[str] = None,
        log_excerpt: Optional[str] = None,
        artifacts: Optional[List[Dict[str, Any]]] = None,
        new_job_url: Optional[str] = None,
        new_build_num: Optional[int] = None,
    ) -> Optional[CIRunRecord]:
        """Update full build status and test results for a run record."""
        if not self.storage_file.exists():
            return None
        target_url = job_url.rstrip('/')
        updated_rec = None
        with self._lock, exclusive_file_lock(self.storage_file):
            runs = self._load_runs()
            for r in runs:
                if self._urls_equal(r.job_url, target_url) or (
                    r.queue_item_url and self._urls_equal(r.queue_item_url, target_url)
                ):
                    if new_job_url:
                        r.job_url = new_job_url
                    if new_build_num is not None:
                        r.build_num = new_build_num
                    if status:
                        r.status = status
                        if status.upper() in ('SUCCESS', 'UNSTABLE', 'FAILURE', 'ABORTED', 'CANCELLED'):
                            r.completed_time = datetime.datetime.now(datetime.timezone.utc).isoformat()
                    if duration_seconds is not None:
                        r.duration_seconds = duration_seconds
                    if test_summary is not None:
                        r.test_summary = test_summary
                    if failure_reason is not None:
                        r.failure_reason = failure_reason
                    if log_excerpt is not None:
                        r.log_excerpt = log_excerpt
                    if artifacts is not None:
                        r.artifacts = artifacts
                    updated_rec = r
            if updated_rec:
                self._save_runs(runs)
        return updated_rec


def parse_pr_url(pr_url: str) -> Tuple[Optional[str], Optional[int]]:
    """
    Parse repo and PR number from URL or shorthand.

    Examples:
        - https://github.com/ros2/rclcpp/pull/160 -> ('ros2/rclcpp', 160)
        - https://github.com/ros2/rclcpp/pull/160#issuecomment-123456 -> ('ros2/rclcpp', 160)
        - https://github.com/ros2/rclcpp/pull/160?tab=files -> ('ros2/rclcpp', 160)
        - https://github.com/ros2/rclcpp/pull/160/files -> ('ros2/rclcpp', 160)
        - ros2/rclcpp#160 -> ('ros2/rclcpp', 160)
    """
    if not pr_url:
        return (None, None)

    raw = pr_url.strip()

    # 1. Shorthand: ros2/rclcpp#160
    m_short = re.match(r'^([a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+)#(\d+)$', raw)
    if m_short:
        return (m_short.group(1), int(m_short.group(2)))

    # 2. Full GitHub PR URL (clean query and comment anchor)
    cleaned = raw.split('#')[0].split('?')[0].rstrip('/')
    m_url = re.match(r'^https?://github\.com/([a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+)/pull/(\d+)(?:/.*)?$', cleaned)
    if m_url:
        return (m_url.group(1), int(m_url.group(2)))

    return (None, None)


class JenkinsManager:
    """Manages Jenkins CI triggering, status querying, test failure extraction, and log parsing."""

    def __init__(
        self,
        ci_server: str = 'https://ci.ros2.org',
        tracker: Optional[CITracker] = None,
        auth: Optional[Tuple[str, str]] = None,
        workspace_root: Optional[Path] = None,
        state_dir: Optional[Path] = None,
    ):
        self.ci_server = ci_server.rstrip('/')
        self.tracker = tracker
        self.auth = auth
        self.workspace_root = workspace_root.resolve() if workspace_root is not None else None
        self.state_dir = state_dir.resolve() if state_dir is not None else None
        self._last_auth_diagnostics: Dict[str, Any] = {}
        self.session = requests.Session()
        if self.auth:
            self.session.auth = self.auth

    def _resolve_workspace_root(self) -> Optional[Path]:
        if self.workspace_root is not None:
            return self.workspace_root
        if self.tracker is not None:
            try:
                sf = self.tracker.storage_file.resolve()
                if sf.parent.name == 'audit':
                    return sf.parent.parent
            except Exception:
                pass
        env_ws = (os.environ.get('ROS_MAINTAINER_WS') or os.environ.get('ROS2_MAINTAINER_WS') or '').strip()
        if env_ws:
            return Path(env_ws).expanduser().resolve()
        return None

    @staticmethod
    def normalize_packages(packages: Optional[Union[List[str], str]]) -> List[str]:
        if not packages:
            return []
        if isinstance(packages, str):
            return [p.strip() for p in re.split(r'[\s,]+', packages) if p.strip()]
        return [str(p).strip() for p in packages if str(p).strip()]

    @staticmethod
    def normalize_extra_repos(extra_repos: Optional[Union[List[str], str]]) -> List[str]:
        if not extra_repos:
            return []
        if isinstance(extra_repos, str):
            return [item.strip() for item in re.split(r'[\s,]+', extra_repos) if item.strip()]
        result: List[str] = []
        for raw in extra_repos:
            if not raw:
                continue
            result.extend([item.strip() for item in re.split(r'[\s,]+', str(raw)) if item.strip()])
        return result

    @classmethod
    def build_extra_ci_args(
        cls,
        packages: Optional[Union[List[str], str]] = None,
        only_fixes_test: bool = False,
        colcon_build_args: Optional[str] = None,
        colcon_test_args: Optional[str] = None,
        cmake_args: Optional[str] = None,
    ) -> Tuple[str, str]:
        pkg_list = cls.normalize_packages(packages)
        extra_build_args = ''
        extra_test_args = ''
        if pkg_list:
            pkg_str = ' '.join(pkg_list)
            if only_fixes_test:
                extra_build_args += f' --packages-up-to {pkg_str}'
                extra_test_args += f' --packages-select {pkg_str}'
            else:
                extra_build_args += f' --packages-above-and-dependencies {pkg_str}'
                extra_test_args += f' --packages-above {pkg_str}'
        if colcon_build_args and colcon_build_args.strip():
            extra_build_args += f' {colcon_build_args.strip()}'
        if colcon_test_args and colcon_test_args.strip():
            extra_test_args += f' {colcon_test_args.strip()}'
        if cmake_args and cmake_args.strip():
            extra_build_args += f' --cmake-args {cmake_args.strip()}'
        return (extra_build_args, extra_test_args)

    @classmethod
    def build_ci_args(
        cls,
        packages: Optional[Union[List[str], str]] = None,
        only_fixes_test: bool = False,
        colcon_build_args: Optional[str] = None,
        colcon_test_args: Optional[str] = None,
        cmake_args: Optional[str] = None,
    ) -> Tuple[str, str]:
        extra_build, extra_test = cls.build_extra_ci_args(
            packages=packages,
            only_fixes_test=only_fixes_test,
            colcon_build_args=colcon_build_args,
            colcon_test_args=colcon_test_args,
            cmake_args=cmake_args,
        )
        build_args = f"{DEFAULT_CI_LAUNCHER_PARAMS['CI_BUILD_ARGS']}{extra_build}"
        test_args = f"{DEFAULT_CI_LAUNCHER_PARAMS['CI_TEST_ARGS']}{extra_test}"
        return (build_args, test_args)

    def _resolve_github_auth(self) -> Optional[Tuple[str, str]]:
        """Resolve GitHub (username, token) on the host for Gist creation and Jenkins OAuth."""
        if self.auth:
            return self.auth

        token, diag = resolve_host_github_token(
            workspace_root=self._resolve_workspace_root(),
            state_dir=self.state_dir,
        )
        self._last_auth_diagnostics = diag
        if not token:
            return None

        try:
            resp = self.session.get(
                'https://api.github.com/user',
                headers={
                    'Authorization': f'token {token}',
                    'Accept': 'application/vnd.github+json',
                },
                timeout=15,
            )
            if resp.status_code == 200:
                login = resp.json().get('login')
                if login:
                    self.auth = (login, token)
                    self.session.auth = self.auth
                    return self.auth
        except Exception:
            pass
        return None

    def _apply_repo_override(
        self,
        master_repos: Dict[str, Any],
        target_repo: str,
        version: str,
        gh_headers: Dict[str, str],
        known_base_repo: Optional[str] = None,
    ) -> Optional[str]:
        """
        Insert or replace a repository entry in ``master_repos`` without leaving duplicate
        checkouts of the same repository (e.g. ``ros2/rosidl_dds`` alongside ``nwn/rosidl_dds``).

        Returns the resolved upstream base repository full name (if identified).
        """
        cleaned_repo = target_repo.strip().strip('/')
        if cleaned_repo.lower().endswith('.git'):
            cleaned_repo = cleaned_repo[:-4]

        exact_keys = [k for k in list(master_repos.keys()) if k.lower() == cleaned_repo.lower()]
        for k in exact_keys:
            master_repos.pop(k, None)
        had_exact = bool(exact_keys)

        resolved_base_repo: Optional[str] = known_base_repo.strip() if known_base_repo else None
        if resolved_base_repo:
            for k in list(master_repos.keys()):
                if k.lower() == resolved_base_repo.lower():
                    master_repos.pop(k, None)
        elif not had_exact:
            try:
                repo_resp = self.session.get(
                    f'https://api.github.com/repos/{cleaned_repo}',
                    headers=gh_headers,
                    timeout=15,
                )
                if repo_resp.status_code == 200:
                    repo_info = repo_resp.json()
                    if isinstance(repo_info, dict):
                        parent_name = (repo_info.get('parent') or {}).get('full_name')
                        source_name = (repo_info.get('source') or {}).get('full_name')
                        for cand in (parent_name, source_name):
                            if isinstance(cand, str) and cand.strip():
                                cand_clean = cand.strip()
                                if resolved_base_repo is None:
                                    resolved_base_repo = cand_clean
                                for k in list(master_repos.keys()):
                                    if k.lower() == cand_clean.lower():
                                        master_repos.pop(k, None)
            except Exception:
                pass

        repo_basename = cleaned_repo.rsplit('/', 1)[-1].lower()
        for k, v in list(master_repos.items()):
            k_base = k.rsplit('/', 1)[-1].lower()
            v_url = str((v or {}).get('url') or '').rstrip('/')
            if v_url.lower().endswith('.git'):
                v_url = v_url[:-4]
            url_base = v_url.rsplit('/', 1)[-1].lower() if '/' in v_url else ''
            if k_base == repo_basename or (url_base and url_base == repo_basename):
                master_repos.pop(k, None)
                if resolved_base_repo is None:
                    resolved_base_repo = k

        master_repos[cleaned_repo] = {
            'type': 'git',
            'url': f'https://github.com/{cleaned_repo}.git',
            'version': version.strip(),
        }
        return resolved_base_repo

    def _discover_open_pr_for_branch(
        self,
        base_repo: Optional[str],
        head_repo: str,
        branch: str,
        gh_headers: Dict[str, str],
    ) -> Optional[str]:
        """Return ``<base_repo>#<num>`` if a single open PR matches ``<head_owner>:<branch>``."""
        upstream = (base_repo or head_repo).strip()
        if '/' not in upstream or '/' not in head_repo:
            return None
        head_owner = head_repo.strip().split('/', 1)[0]
        try:
            resp = self.session.get(
                f'https://api.github.com/repos/{upstream}/pulls',
                headers=gh_headers,
                params={'state': 'open', 'head': f'{head_owner}:{branch.strip()}'},
                timeout=15,
            )
            if resp.status_code == 200:
                pulls = resp.json()
                if (
                    isinstance(pulls, list)
                    and len(pulls) == 1
                    and isinstance(pulls[0], dict)
                    and isinstance(pulls[0].get('number'), int)
                ):
                    return f"{upstream}#{pulls[0]['number']}"
        except Exception:
            pass
        return None

    def create_ci_gist(
        self,
        repo: str,
        pr_num: int,
        target_distro: str,
        token: str,
        extra_repos: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Create a public ros2.repos GitHub Gist pointing the PR and any companion repos at their branches."""
        gh_headers = {
            'Authorization': f'token {token}',
            'Accept': 'application/vnd.github+json',
        }

        # 1. Fetch ros2.repos for target_distro
        raw_repos_url = f'https://raw.githubusercontent.com/ros2/ros2/{target_distro}/ros2.repos'
        repos_resp = self.session.get(raw_repos_url, timeout=20)
        if repos_resp.status_code != 200:
            raise RuntimeError(
                f"Failed to fetch ros2.repos for '{target_distro}' (HTTP {repos_resp.status_code})."
            )
        toplevel = yaml.safe_load(repos_resp.text) or {}
        master_repos = dict(toplevel.get('repositories') or {})

        # 2. Fetch primary PR details from GitHub API
        pr_api_url = f'https://api.github.com/repos/{repo}/pulls/{pr_num}'
        pr_resp = self.session.get(pr_api_url, headers=gh_headers, timeout=20)
        if pr_resp.status_code != 200:
            raise RuntimeError(
                f"Failed to fetch PR metadata from {pr_api_url} (HTTP {pr_resp.status_code})."
            )
        pr_data = pr_resp.json()
        pr_ref = pr_data['head']['ref']
        head_repo_info = pr_data['head'].get('repo') or {}
        base_repo_info = pr_data['base'].get('repo') or {}
        pr_repo = head_repo_info.get('full_name') or repo
        base_repo = base_repo_info.get('full_name') or repo

        self._apply_repo_override(
            master_repos=master_repos,
            target_repo=pr_repo,
            version=pr_ref,
            gh_headers=gh_headers,
            known_base_repo=base_repo,
        )
        pull_requests: List[str] = [f'{base_repo}#{pr_num}']

        # 3. Apply companion PRs or extra owner/repo:branch overrides (deduplicating upstream keys)
        for entry in self.normalize_extra_repos(extra_repos):
            comp_repo, comp_pr_num = parse_pr_url(entry)
            if comp_repo and comp_pr_num:
                comp_api_url = f'https://api.github.com/repos/{comp_repo}/pulls/{comp_pr_num}'
                comp_resp = self.session.get(comp_api_url, headers=gh_headers, timeout=20)
                if comp_resp.status_code != 200:
                    raise RuntimeError(
                        f"Failed to fetch companion PR metadata from {comp_api_url} "
                        f"(HTTP {comp_resp.status_code})."
                    )
                comp_data = comp_resp.json()
                comp_ref = comp_data['head']['ref']
                comp_head_repo = (comp_data['head'].get('repo') or {}).get('full_name') or comp_repo
                comp_base_repo = (comp_data['base'].get('repo') or {}).get('full_name') or comp_repo
                self._apply_repo_override(
                    master_repos=master_repos,
                    target_repo=comp_head_repo,
                    version=comp_ref,
                    gh_headers=gh_headers,
                    known_base_repo=comp_base_repo,
                )
                comp_label = f'{comp_base_repo}#{comp_pr_num}'
                if comp_label not in pull_requests:
                    pull_requests.append(comp_label)
            else:
                sep = ':' if ':' in entry else ('@' if '@' in entry else '')
                if not sep or entry.startswith(('http://', 'https://')):
                    raise ValueError(
                        f"Invalid extra_repos entry '{entry}': expected 'owner/repo:branch', "
                        "'owner/repo#num', or a GitHub PR URL."
                    )
                r_name, r_branch = entry.split(sep, 1)
                r_name = r_name.strip()
                r_branch = r_branch.strip()
                if '/' not in r_name or not r_branch:
                    raise ValueError(
                        f"Invalid extra_repos entry '{entry}': expected 'owner/repo:branch', "
                        "'owner/repo#num', or a GitHub PR URL."
                    )
                resolved_base = self._apply_repo_override(
                    master_repos=master_repos,
                    target_repo=r_name,
                    version=r_branch,
                    gh_headers=gh_headers,
                )
                discovered_pr = self._discover_open_pr_for_branch(
                    base_repo=resolved_base,
                    head_repo=r_name,
                    branch=r_branch,
                    gh_headers=gh_headers,
                )
                if discovered_pr and discovered_pr not in pull_requests:
                    pull_requests.append(discovered_pr)

        yaml_out = yaml.dump({'repositories': master_repos}, default_flow_style=False)
        gist_desc = (
            f'CI input for PR {pull_requests[0]}'
            if len(pull_requests) == 1
            else f"CI input for PRs {', '.join(pull_requests)}"
        )
        gist_payload = {
            'description': gist_desc,
            'public': True,
            'files': {
                'ros2.repos': {'content': yaml_out},
            },
        }
        gist_resp = self.session.post(
            'https://api.github.com/gists',
            headers=gh_headers,
            json=gist_payload,
            timeout=20,
        )
        if gist_resp.status_code not in (200, 201):
            raise RuntimeError(
                f"Failed to create ros2.repos Gist (HTTP {gist_resp.status_code}): {gist_resp.text[:200]}"
            )
        gist_data = gist_resp.json()
        raw_url = gist_data['files']['ros2.repos']['raw_url']
        html_url = gist_data.get('html_url', raw_url)
        return {
            'raw_url': raw_url,
            'html_url': html_url,
            'pr_ref': pr_ref,
            'pr_repo': pr_repo,
            'base_repo': base_repo,
            'pull_requests': pull_requests,
        }

    @staticmethod
    def _extract_gist_hash(url: Optional[str]) -> Optional[str]:
        if not url:
            return None
        from urllib.parse import urlparse

        if 'gist.githubusercontent.com' in url:
            parts = urlparse(url).path.strip('/').split('/')
            if len(parts) >= 2 and parts[1]:
                return parts[1]
        return None

    def _build_matches_repos_url(
        self,
        job_url: str,
        expected_repos_url: str,
        auth: Optional[Tuple[str, str]] = None,
    ) -> Optional[bool]:
        """
        Verify whether a Jenkins build's ``CI_ROS2_REPOS_URL`` parameter matches ``expected_repos_url``.
        Returns:
            - ``True`` if the build exposes a matching ``CI_ROS2_REPOS_URL`` parameter.
            - ``False`` if the build does not exist yet (404) or has a conflicting ``CI_ROS2_REPOS_URL``.
            - ``None`` if the API payload did not expose build parameters (e.g. minimal test mocks).
        """
        cleaned = job_url.rstrip('/')
        expected_clean = expected_repos_url.strip()
        expected_hash = self._extract_gist_hash(expected_clean)
        try:
            kwargs: Dict[str, Any] = {'timeout': 10}
            if auth is not None:
                kwargs['auth'] = auth
            resp = self.session.get(
                f'{cleaned}/api/json?tree=result,building,actions[parameters[name,value]]',
                **kwargs,
            )
        except Exception:
            return None

        if resp.status_code == 404:
            return False
        if resp.status_code != 200:
            return None
        try:
            data = resp.json()
        except Exception:
            return None
        if not isinstance(data, dict):
            return None

        for action in data.get('actions') or []:
            if not isinstance(action, dict):
                continue
            for param in action.get('parameters') or []:
                if (
                    isinstance(param, dict)
                    and param.get('name') == 'CI_ROS2_REPOS_URL'
                    and isinstance(param.get('value'), str)
                    and param['value'].strip()
                ):
                    actual_val = param['value'].strip()
                    if actual_val == expected_clean:
                        return True
                    actual_hash = self._extract_gist_hash(actual_val)
                    if expected_hash and actual_hash and actual_hash == expected_hash:
                        return True
                    return False
        return None

    @staticmethod
    def extract_child_jobs_from_console(
        console_text: str,
    ) -> Tuple[List[str], List[Dict[str, Any]]]:
        """
        Extract Markdown badge lines and child job descriptors from ci_launcher console output.
        Filters out skipped platforms (for example EOL Windows CI on Humble) when the console
        records ``Triggering a new build of <job>`` or explicit skip / missing trigger-file notices.
        """
        text = console_text or ''
        parsed_entries: List[Tuple[str, Dict[str, Any]]] = []
        for line in text.splitlines():
            if line.startswith('* ') and '[![Build Status]' in line:
                m_child = re.search(
                    r'\(\s*(https?://[^)\s]+/job/([^/]+)/(\d+)/?)\s*\)',
                    line,
                )
                if m_child:
                    c_url, c_name, c_num = (
                        m_child.group(1),
                        m_child.group(2),
                        int(m_child.group(3)),
                    )
                    if not c_url.endswith('/'):
                        c_url += '/'
                    parsed_entries.append((
                        line,
                        {
                            'job_name': c_name,
                            'build_num': c_num,
                            'job_url': c_url,
                        },
                    ))

        triggered_jobs = set(
            re.findall(r'Triggering a new build of\s+([A-Za-z0-9_.-]+)', text)
        )
        skipped_jobs = set()
        if (
            re.search(r'skipping\s+windows\s+ci', text, re.IGNORECASE)
            or re.search(r'trigger_win_build\.properties\s+did\s+not\s+exist', text, re.IGNORECASE)
        ):
            skipped_jobs.add('ci_windows')
        if (
            re.search(r'skipping\s+linux-rhel\s+ci', text, re.IGNORECASE)
            or re.search(r'trigger_rhel_build\.properties\s+did\s+not\s+exist', text, re.IGNORECASE)
        ):
            skipped_jobs.add('ci_linux-rhel')
        if re.search(r'skipping\s+linux-aarch64\s+ci', text, re.IGNORECASE):
            skipped_jobs.add('ci_linux-aarch64')
        if re.search(r'skipping\s+(?:macos|osx)\s+ci', text, re.IGNORECASE):
            skipped_jobs.add('ci_osx')

        badge_lines: List[str] = []
        child_jobs: List[Dict[str, Any]] = []
        for line, job_desc in parsed_entries:
            jname = job_desc['job_name']
            if jname in skipped_jobs:
                continue
            if triggered_jobs and jname not in triggered_jobs:
                continue
            badge_lines.append(line)
            child_jobs.append(job_desc)

        return badge_lines, child_jobs

    def launch_ci(
        self,
        session_id: str,
        pr_url: str,
        target_distro: Optional[str] = None,
        job_type: Optional[str] = None,
        only_fixes_test: bool = False,
        packages: Optional[Union[List[str], str]] = None,
        colcon_build_args: Optional[str] = None,
        colcon_test_args: Optional[str] = None,
        cmake_args: Optional[str] = None,
        extra_repos: Optional[List[str]] = None,
        comment: bool = False,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        """
        Trigger a Jenkins CI run for the given pull request.
        """
        import sys

        repo, pr_num = parse_pr_url(pr_url)
        distro = target_distro or 'rolling'
        job_name = job_type or 'ci_launcher'
        pkg_list = self.normalize_packages(packages)
        extra_build_args, extra_test_args = self.build_extra_ci_args(
            packages=pkg_list,
            only_fixes_test=only_fixes_test,
            colcon_build_args=colcon_build_args,
            colcon_test_args=colcon_test_args,
            cmake_args=cmake_args,
        )
        build_args, test_args = self.build_ci_args(
            packages=pkg_list,
            only_fixes_test=only_fixes_test,
            colcon_build_args=colcon_build_args,
            colcon_test_args=colcon_test_args,
            cmake_args=cmake_args,
        )

        in_test_harness = (
            bool(os.environ.get('PYTEST_CURRENT_TEST'))
            or 'unittest' in sys.modules
        )
        use_live = not dry_run and (self.auth is not None or not in_test_harness)

        if use_live and repo and pr_num:
            auth_pair = self._resolve_github_auth()
            if not auth_pair and not in_test_harness:
                gh_err = (self._last_auth_diagnostics or {}).get('gh_auth_error')
                extra_hint = ''
                if gh_err:
                    extra_hint = (
                        f" (`gh auth token` failed: {gh_err}; after a Linux reboot your desktop "
                        "keyring may be locked: unlock it or run `gh auth login`)."
                    )
                raise RuntimeError(
                    "Cannot launch Jenkins CI: no host GitHub authentication token found"
                    f"{extra_hint} Configure `gh auth login`, run "
                    "`ros-maintainer-harness token-setup --host-token <TOKEN>`, or set "
                    "`ROS_HOST_GITHUB_TOKEN` / `ROS_CI_GITHUB_TOKEN` on the host."
                )
            if auth_pair:
                username, token = auth_pair
                gist_info = self.create_ci_gist(
                    repo=repo,
                    pr_num=pr_num,
                    target_distro=distro,
                    token=token,
                    extra_repos=extra_repos,
                )

                # 1. Fetch CSRF crumb and job definition/nextBuildNumber from Jenkins
                crumb_headers: Dict[str, str] = {}
                try:
                    crumb_resp = self.session.get(
                        f'{self.ci_server}/crumbIssuer/api/json',
                        auth=(username, token),
                        timeout=15,
                    )
                    if crumb_resp.status_code == 200:
                        c_data = crumb_resp.json()
                        c_field = c_data.get('crumbRequestField') or 'Jenkins-Crumb'
                        c_val = c_data.get('crumb')
                        if c_val:
                            crumb_headers[c_field] = c_val
                except Exception:
                    pass

                job_info_resp = self.session.get(
                    f'{self.ci_server}/job/{job_name}/api/json',
                    auth=(username, token),
                    timeout=15,
                )
                if job_info_resp.status_code != 200:
                    raise RuntimeError(
                        f"Failed to query Jenkins job '{job_name}' (HTTP {job_info_resp.status_code})."
                    )
                job_info_data = job_info_resp.json() or {}
                build_num = int(job_info_data.get('nextBuildNumber', 1))
                job_url = f'{self.ci_server}/job/{job_name}/{build_num}/'

                job_params = extract_default_job_params(job_info_data)
                job_params['CI_ROS2_REPOS_URL'] = gist_info['raw_url']
                job_params['CI_ROS_DISTRO'] = distro
                ubuntu_distro = ROS_DISTRO_TO_UBUNTU_DISTRO.get(distro, '')
                if ubuntu_distro:
                    job_params['CI_UBUNTU_DISTRO'] = ubuntu_distro
                el_release = ROS_DISTRO_TO_RHEL_DISTRO.get(distro, '')
                if el_release:
                    job_params['CI_EL_RELEASE'] = el_release
                job_params['CI_BUILD_ARGS'] = f"{job_params.get('CI_BUILD_ARGS', '').rstrip()}{extra_build_args}"
                job_params['CI_TEST_ARGS'] = f"{job_params.get('CI_TEST_ARGS', '').rstrip()}{extra_test_args}"

                build_p = [{'name': k, 'value': v} for k, v in sorted(job_params.items())]
                json_payload = json.dumps({
                    'parameter': build_p[0] if len(build_p) == 1 else build_p,
                    'statusCode': '303',
                    'redirectTo': '.',
                })
                post_data = {'json': json_payload, **job_params}

                trigger_resp = self.session.post(
                    f'{self.ci_server}/job/{job_name}/buildWithParameters',
                    data=post_data,
                    headers=crumb_headers,
                    auth=(username, token),
                    allow_redirects=False,
                    timeout=20,
                )
                if trigger_resp.status_code not in (200, 201, 302, 303):
                    raise RuntimeError(
                        f"Jenkins buildWithParameters failed (HTTP {trigger_resp.status_code}): "
                        f"{trigger_resp.text[:200]}"
                    )

                # If Jenkins returned a queue item Location header (.../queue/item/<id>/),
                # poll it until it materializes into an executable build (up to ~30s).
                queue_loc = (trigger_resp.headers or {}).get('Location', '')
                queue_item_url: Optional[str] = None
                queue_materialized = False
                queue_cancelled = False
                if '/queue/item/' in queue_loc:
                    queue_item_url = f"{queue_loc.rstrip('/')}/"
                    queue_api_url = f"{queue_loc.rstrip('/')}/api/json"
                    max_queue_polls = 30
                    for q_attempt in range(max_queue_polls):
                        try:
                            q_resp = self.session.get(
                                queue_api_url,
                                auth=(username, token),
                                timeout=10,
                            )
                            if q_resp.status_code == 200:
                                q_data = q_resp.json() or {}
                                if q_data.get('cancelled'):
                                    queue_cancelled = True
                                    break
                                executable = q_data.get('executable') or {}
                                exec_num = executable.get('number')
                                exec_url = executable.get('url')
                                if exec_num is not None:
                                    build_num = int(exec_num)
                                    job_url = (
                                        f"{exec_url.rstrip('/')}/"
                                        if exec_url
                                        else f"{self.ci_server}/job/{job_name}/{build_num}/"
                                    )
                                    queue_materialized = True
                                    break
                        except Exception:
                            pass
                        if q_attempt + 1 < max_queue_polls:
                            time.sleep(1.0)

                # 2. Poll ci_launcher console output ONLY when we have an actual build URL
                # (never scrape a speculative nextBuildNumber when queue_item_url has not materialized).
                child_jobs: List[Dict[str, Any]] = []
                badge_lines: List[str] = []
                expected_repos_url = gist_info['raw_url']
                expected_gist_hash = self._extract_gist_hash(expected_repos_url)
                build_verified = False

                if queue_item_url and not queue_materialized:
                    # Stay QUEUED against the unique queue_item_url so we never collide with
                    # or scrape a concurrent launch that claimed nextBuildNumber.
                    build_num = 0
                    job_url = queue_item_url
                else:
                    polls = 8
                    for poll_idx in range(polls):
                        match_res = self._build_matches_repos_url(
                            job_url=job_url,
                            expected_repos_url=expected_repos_url,
                            auth=(username, token),
                        )
                        if match_res is False:
                            # Either build doesn't exist yet (404) or belongs to a different PR's gist.
                            # Try once to recover our true build number by gist hash if shifted.
                            if expected_gist_hash:
                                recovered = self.find_latest_job_build(
                                    job_name=job_name,
                                    start_build_num=max(1, build_num - 2),
                                    gist_hash=expected_gist_hash,
                                )
                                rec_num = recovered.get('build_num')
                                if (
                                    isinstance(rec_num, int)
                                    and rec_num != build_num
                                    and recovered.get('status') not in ('UNKNOWN', 'ERROR', None)
                                ):
                                    build_num = rec_num
                                    job_url = f'{self.ci_server}/job/{job_name}/{build_num}/'
                                    continue
                            if poll_idx + 1 < polls:
                                time.sleep(2.0)
                            continue
                        elif match_res is True:
                            build_verified = True

                        try:
                            con_resp = self.session.get(
                                f'{job_url}consoleText',
                                auth=(username, token),
                                timeout=15,
                            )
                            if con_resp.status_code == 200 and '* Linux ' in con_resp.text:
                                # Extra guard: reject console text referencing another PR's gist hash
                                if expected_gist_hash and not build_verified:
                                    seen_gists = set(
                                        re.findall(
                                            r'https://gist\.githubusercontent\.com/[^/\s]+/([A-Za-z0-9]+)/',
                                            con_resp.text,
                                        )
                                    )
                                    if seen_gists and expected_gist_hash not in seen_gists:
                                        break
                                # Wait for Jenkins to finish writing `Triggering a new build of ...`
                                # / `Finished:` lines unless this is our final poll attempt.
                                is_complete_log = (
                                    'Finished:' in con_resp.text
                                    or 'Not triggering' in con_resp.text
                                    or poll_idx == polls - 1
                                )
                                if is_complete_log:
                                    badge_lines, child_jobs = self.extract_child_jobs_from_console(con_resp.text)
                                    if child_jobs or 'Finished:' in con_resp.text:
                                        break
                        except Exception:
                            pass
                        if poll_idx + 1 < polls:
                            time.sleep(2.0)

                if self.tracker:
                    if queue_cancelled:
                        launcher_status = 'CANCELLED'
                    elif child_jobs:
                        launcher_status = 'SUCCESS'
                    elif queue_item_url and not queue_materialized:
                        launcher_status = 'QUEUED'
                    else:
                        launcher_status = 'PENDING'
                    self.tracker.record_run(
                        pr_url=pr_url,
                        session_id=session_id,
                        job_name=job_name,
                        build_num=build_num,
                        job_url=job_url,
                        status=launcher_status,
                        parameters=job_params,
                        queue_item_url=queue_item_url,
                    )
                    for cj in child_jobs:
                        self.tracker.record_run(
                            pr_url=pr_url,
                            session_id=session_id,
                            job_name=cj['job_name'],
                            build_num=cj['build_num'],
                            job_url=cj['job_url'],
                            status='PENDING',
                            parameters=job_params,
                        )

                badges_block = '\n'.join(badge_lines)
                pr_list = gist_info.get('pull_requests') or [f"{gist_info['base_repo']}#{pr_num}"]
                prs_bullets = '\n'.join(f'* {p}' for p in pr_list)
                comment_md = (
                    f"Pull Requests:\n{prs_bullets}\n\n"
                    f"Gist: {gist_info['raw_url']}\n"
                    f"BUILD args: {extra_build_args.strip()}\n"
                    f"TEST args: {extra_test_args.strip()}\n"
                    f"ROS Distro: {distro}\n"
                    f"Job: {job_name}\n"
                    f"{job_name} ran: {job_url}\n"
                    f"{badges_block}\n"
                )

                comment_url = None
                if comment:
                    c_resp = self.session.post(
                        f'https://api.github.com/repos/{repo}/issues/{pr_num}/comments',
                        headers={
                            'Authorization': f'token {token}',
                            'Accept': 'application/vnd.github+json',
                        },
                        json={'body': comment_md},
                        timeout=20,
                    )
                    if c_resp.status_code in (200, 201):
                        comment_url = c_resp.json().get('html_url')

                return {
                    'success': True,
                    'job_name': job_name,
                    'build_num': build_num,
                    'job_url': job_url,
                    'queue_item_url': queue_item_url,
                    'gist_url': gist_info['raw_url'],
                    'gist_html_url': gist_info['html_url'],
                    'pull_requests': pr_list,
                    'child_jobs': child_jobs,
                    'comment_markdown': comment_md,
                    'comment_url': comment_url,
                    'target_distro': distro,
                    'only_fixes_test': only_fixes_test,
                    'packages': pkg_list,
                    'parameters': job_params,
                    'dry_run': dry_run,
                }

        build_num = int(time.time()) % 100000 + 10000  # simulated build number if dry-run
        job_url = f"{self.ci_server}/job/{job_name}/{build_num}/"

        params = {
            'PR_REPO': repo or pr_url,
            'PR_NUM': pr_num,
            'ROS_DISTRO': distro,
            'ONLY_FIXES_TEST': only_fixes_test,
            'PACKAGES': pkg_list,
            'CI_BUILD_ARGS': build_args,
            'CI_TEST_ARGS': test_args,
        }

        if not dry_run and self.tracker:
            self.tracker.record_run(
                pr_url=pr_url,
                session_id=session_id,
                job_name=job_name,
                build_num=build_num,
                job_url=job_url,
                status='PENDING',
                parameters=params,
            )

        return {
            'success': True,
            'job_name': job_name,
            'build_num': build_num,
            'job_url': job_url,
            'target_distro': distro,
            'only_fixes_test': only_fixes_test,
            'packages': pkg_list,
            'parameters': params,
            'dry_run': dry_run,
        }

    def refresh_active_runs_for_pr(self, pr_url: str) -> int:
        """
        Poll Jenkins for any tracked active (PENDING/RUNNING/BUILDING) runs matching ``pr_url``
        and update ``self.tracker`` if they have transitioned to a new or terminal state.

        Returns the number of tracker records updated.
        """
        if not self.tracker or not pr_url:
            return 0
        target_parsed = parse_pr_url(pr_url)
        updated_count = 0
        for run in self.tracker.get_active_runs():
            matches_pr = (run.pr_url == pr_url)
            if not matches_pr and target_parsed != (None, None):
                matches_pr = (parse_pr_url(run.pr_url) == target_parsed)
            if not matches_pr:
                continue
            status_info = self.fetch_build_status(run.job_url)
            if not status_info.get('success'):
                continue
            live_status = status_info.get('status')
            if live_status and live_status != run.status:
                self.tracker.update_run(
                    job_url=run.job_url,
                    status=live_status,
                    duration_seconds=status_info.get('duration_seconds'),
                    artifacts=status_info.get('artifacts'),
                )
                updated_count += 1
        return updated_count

    def _normalize_ci_url(self, url: str) -> str:
        """
        Upgrade ``http://`` URLs targeting ``self.ci_server``'s host to ``https://``
        when ``self.ci_server`` uses HTTPS (prevents 301/302 POST->GET 405 errors).
        """
        from urllib.parse import urlparse, urlunparse

        raw = (url or '').strip()
        if not raw:
            return raw
        srv = urlparse(self.ci_server)
        parsed = urlparse(raw)
        if (
            srv.scheme == 'https'
            and parsed.scheme == 'http'
            and parsed.netloc.lower() == srv.netloc.lower()
        ):
            return urlunparse(parsed._replace(scheme='https'))
        return raw

    def _fetch_crumb_headers(self, timeout: int = 10) -> Dict[str, str]:
        crumb_headers: Dict[str, str] = {}
        try:
            crumb_resp = self.session.get(
                f'{self.ci_server}/crumbIssuer/api/json',
                timeout=timeout,
            )
            if crumb_resp.status_code == 200:
                c_data = crumb_resp.json()
                if isinstance(c_data, dict):
                    c_field = c_data.get('crumbRequestField') or 'Jenkins-Crumb'
                    c_val = c_data.get('crumb')
                    if c_val:
                        crumb_headers[c_field] = c_val
        except Exception:
            pass
        return crumb_headers

    def _get_with_auth_retry(self, url: str, timeout: int) -> requests.Response:
        """Perform a GET request and retry once with GitHub OAuth credentials if Jenkins returns 401/403."""
        norm_url = self._normalize_ci_url(url)
        resp = self.session.get(norm_url, timeout=timeout)
        if resp.status_code in (401, 403) and not self.auth:
            if self._resolve_github_auth():
                resp = self.session.get(norm_url, timeout=timeout)
        return resp

    def _post_with_auth_retry(
        self,
        url: str,
        timeout: int,
        allow_redirects: bool = False,
    ) -> requests.Response:
        """
        Perform a POST request with HTTPS normalization, CSRF crumb, and ``allow_redirects=False``,
        retrying once with GitHub OAuth and CSRF crumb if Jenkins returns 401/403.
        """
        norm_url = self._normalize_ci_url(url)
        headers: Dict[str, str] = self._fetch_crumb_headers(timeout=min(timeout, 10)) if self.auth else {}
        post_kwargs: Dict[str, Any] = {'timeout': timeout, 'allow_redirects': allow_redirects}
        if headers:
            post_kwargs['headers'] = headers
        resp = self.session.post(norm_url, **post_kwargs)
        if resp.status_code in (401, 403):
            if not self.auth:
                self._resolve_github_auth()
            if self.auth:
                retry_headers = self._fetch_crumb_headers(timeout=min(timeout, 10))
                retry_kwargs: Dict[str, Any] = {'timeout': timeout, 'allow_redirects': allow_redirects}
                if retry_headers:
                    retry_kwargs['headers'] = retry_headers
                resp = self.session.post(norm_url, **retry_kwargs)
        return resp

    def _check_queued_build(
        self,
        cleaned_url: str,
        timeout: int = 10,
        _allow_redirect: bool = True,
    ) -> Optional[Dict[str, Any]]:
        """
        Check whether a 404 build URL corresponds to a build still waiting in the Jenkins queue
        (or one whose build number shifted while queued).
        """
        from urllib.parse import urlparse

        m = re.match(r'^(?P<server>https?://.+)/job/(?P<job_name>[^/]+)/(?P<build_num>\d+)$', cleaned_url)
        if not m:
            return None

        server = m.group('server').rstrip('/')
        job_name = m.group('job_name')
        build_num = int(m.group('build_num'))
        tracked = self.tracker.get_run(cleaned_url) if self.tracker else None

        # 1. Check recorded Jenkins queue item URL if available
        if tracked and tracked.queue_item_url:
            try:
                q_api = f"{tracked.queue_item_url.rstrip('/')}/api/json"
                q_resp = self._get_with_auth_retry(q_api, timeout=min(timeout, 10))
                if q_resp.status_code == 200:
                    q_item = q_resp.json()
                    if isinstance(q_item, dict):
                        if q_item.get('cancelled'):
                            return {
                                'success': True,
                                'job_url': cleaned_url,
                                'status': 'CANCELLED',
                                'building': False,
                                'result': 'CANCELLED',
                                'duration_seconds': None,
                                'estimated_duration_seconds': None,
                                'artifacts': [],
                                'full_display_name': f"{job_name} #{build_num} (cancelled in queue)",
                            }
                        executable = q_item.get('executable') or {}
                        if isinstance(executable, dict) and executable.get('number') is not None:
                            exec_num = int(executable['number'])
                            raw_exec_url = str(executable.get('url') or '').rstrip('/')
                            exec_url = raw_exec_url or f"{server}/job/{job_name}/{exec_num}"
                            if self.tracker and exec_url != cleaned_url:
                                self.tracker.update_run(
                                    job_url=cleaned_url,
                                    new_job_url=f"{exec_url}/",
                                    new_build_num=exec_num,
                                )
                            if _allow_redirect and exec_url != cleaned_url:
                                return self.fetch_build_status(exec_url, timeout=timeout)
                        return {
                            'success': True,
                            'job_url': cleaned_url,
                            'status': 'QUEUED',
                            'building': False,
                            'queued': True,
                            'queue_item_url': tracked.queue_item_url,
                            'queue_reason': q_item.get('why'),
                            'result': None,
                            'duration_seconds': None,
                            'estimated_duration_seconds': None,
                            'artifacts': [],
                            'full_display_name': f"{job_name} #{build_num} (queued)",
                        }
            except Exception:
                pass

        # Extract gist_hash from tracked parameters if available
        gist_hash: Optional[str] = None
        if tracked and isinstance(tracked.parameters, dict):
            gist_url = str(tracked.parameters.get('CI_ROS2_REPOS_URL') or '')
            if 'gist.githubusercontent.com' in gist_url:
                parts = urlparse(gist_url).path.strip('/').split('/')
                if len(parts) >= 2:
                    gist_hash = parts[1]

        # 2. Inspect active Jenkins queue (/queue/api/json)
        try:
            q_resp = self._get_with_auth_retry(f"{server}/queue/api/json", timeout=min(timeout, 8))
            if q_resp.status_code == 200:
                q_json = q_resp.json()
                if isinstance(q_json, dict):
                    items = q_json.get('items') or []
                    job_queue = [
                        it for it in items
                        if isinstance(it, dict) and (it.get('task') or {}).get('name') == job_name
                    ]
                    if job_queue:
                        if gist_hash:
                            for idx, it in enumerate(job_queue):
                                if gist_hash in str(it.get('params') or ''):
                                    return {
                                        'success': True,
                                        'job_url': cleaned_url,
                                        'status': 'QUEUED',
                                        'building': False,
                                        'queued': True,
                                        'queue_position': idx + 1,
                                        'queue_reason': it.get('why'),
                                        'result': None,
                                        'duration_seconds': None,
                                        'estimated_duration_seconds': None,
                                        'artifacts': [],
                                        'full_display_name': f"{job_name} #{build_num} (queued)",
                                    }
                        nb_resp = self._get_with_auth_retry(
                            f"{server}/job/{job_name}/api/json?tree=nextBuildNumber",
                            timeout=min(timeout, 8),
                        )
                        if nb_resp.status_code == 200:
                            nb_json = nb_resp.json()
                            next_b = nb_json.get('nextBuildNumber') if isinstance(nb_json, dict) else None
                            if isinstance(next_b, int) and next_b <= build_num <= next_b + len(job_queue) + 2:
                                return {
                                    'success': True,
                                    'job_url': cleaned_url,
                                    'status': 'QUEUED',
                                    'building': False,
                                    'queued': True,
                                    'queue_reason': job_queue[0].get('why'),
                                    'result': None,
                                    'duration_seconds': None,
                                    'estimated_duration_seconds': None,
                                    'artifacts': [],
                                    'full_display_name': f"{job_name} #{build_num} (queued)",
                                }
        except Exception:
            pass

        # 3. If tracked with gist_hash and already left queue under a shifted build number, follow it
        if _allow_redirect and gist_hash:
            shifted = self.find_latest_job_build(
                job_name=job_name,
                start_build_num=max(1, build_num - 5),
                gist_hash=gist_hash,
            )
            shifted_num = shifted.get('build_num')
            if (
                isinstance(shifted_num, int)
                and shifted_num != build_num
                and shifted.get('status') not in ('UNKNOWN', 'ERROR', None)
            ):
                shifted_url = f"{server}/job/{job_name}/{shifted_num}"
                if self.tracker:
                    self.tracker.update_run(
                        job_url=cleaned_url,
                        new_job_url=f"{shifted_url}/",
                        new_build_num=shifted_num,
                    )
                return self.fetch_build_status(shifted_url, timeout=timeout)

        return None

    def _poll_queue_item_url(
        self,
        queue_item_url: str,
        tracked_job_url: str,
        timeout: int = 15,
        _allow_redirect: bool = True,
    ) -> Optional[Dict[str, Any]]:
        """Query a Jenkins `/queue/item/<id>/api/json` URL and follow executable builds once started."""
        cleaned_q = queue_item_url.rstrip('/')
        try:
            q_resp = self._get_with_auth_retry(f"{cleaned_q}/api/json", timeout=min(timeout, 10))
            if q_resp.status_code != 200:
                return None
            q_item = q_resp.json()
            if not isinstance(q_item, dict):
                return None
            task_name = str((q_item.get('task') or {}).get('name') or 'ci_launcher')
            if q_item.get('cancelled'):
                if self.tracker:
                    self.tracker.update_run(job_url=tracked_job_url, status='CANCELLED')
                return {
                    'success': True,
                    'job_url': tracked_job_url.rstrip('/'),
                    'status': 'CANCELLED',
                    'building': False,
                    'result': 'CANCELLED',
                    'duration_seconds': None,
                    'estimated_duration_seconds': None,
                    'artifacts': [],
                    'full_display_name': f"{task_name} (cancelled in queue)",
                }
            executable = q_item.get('executable') or {}
            if isinstance(executable, dict) and executable.get('number') is not None:
                exec_num = int(executable['number'])
                raw_exec_url = str(executable.get('url') or '').rstrip('/')
                exec_url = raw_exec_url or f"{self.ci_server}/job/{task_name}/{exec_num}"
                if self.tracker and exec_url != tracked_job_url.rstrip('/'):
                    self.tracker.update_run(
                        job_url=tracked_job_url,
                        status='PENDING',
                        new_job_url=f"{exec_url}/",
                        new_build_num=exec_num,
                    )
                if _allow_redirect:
                    return self.fetch_build_status(exec_url, timeout=timeout, _check_queue=False)
            return {
                'success': True,
                'job_url': tracked_job_url.rstrip('/'),
                'status': 'QUEUED',
                'building': False,
                'queued': True,
                'queue_item_url': f"{cleaned_q}/",
                'queue_reason': q_item.get('why'),
                'result': None,
                'duration_seconds': None,
                'estimated_duration_seconds': None,
                'artifacts': [],
                'full_display_name': f"{task_name} (queued)",
            }
        except Exception:
            return None

    def fetch_build_status(
        self,
        job_url: str,
        timeout: int = 15,
        queue_item_url: Optional[str] = None,
        _check_queue: bool = True,
    ) -> Dict[str, Any]:
        """
        Fetch build status and details from Jenkins API (<job_url>/api/json),
        supporting Jenkins `/queue/item/<id>/` URLs and queued build redirections.
        """
        cleaned_url = job_url.rstrip('/')

        if '/queue/item/' in cleaned_url:
            q_info = self._poll_queue_item_url(cleaned_url, cleaned_url, timeout=timeout)
            if q_info is not None:
                return q_info
            return {
                'success': False,
                'job_url': cleaned_url,
                'status': 'NOT_FOUND',
                'error': f"Queued build at '{cleaned_url}' not found on Jenkins.",
            }

        if _check_queue:
            tracked = self.tracker.get_run(cleaned_url) if self.tracker else None
            effective_q_url = queue_item_url or (tracked.queue_item_url if tracked else None)
            if effective_q_url and tracked and tracked.status.upper() == 'QUEUED':
                q_info = self._poll_queue_item_url(effective_q_url, cleaned_url, timeout=timeout)
                if q_info is not None:
                    return q_info

        api_url = f"{cleaned_url}/api/json"

        try:
            resp = self._get_with_auth_retry(api_url, timeout=timeout)
            if resp.status_code == 200:
                data = resp.json()
                building = data.get('building', False)
                result = data.get('result')  # SUCCESS, UNSTABLE, FAILURE, ABORTED, None
                duration_ms = data.get('duration', 0)
                estimated_ms = data.get('estimatedDuration', 0)

                status = 'RUNNING' if building else (result or 'PENDING')
                duration_sec = duration_ms / 1000.0 if duration_ms else None
                est_duration_sec = estimated_ms / 1000.0 if estimated_ms else None

                artifacts = [
                    {'name': a.get('fileName'), 'path': a.get('relativePath')}
                    for a in data.get('artifacts', [])
                ]

                return {
                    'success': True,
                    'job_url': cleaned_url,
                    'status': status,
                    'building': building,
                    'result': result,
                    'duration_seconds': duration_sec,
                    'estimated_duration_seconds': est_duration_sec,
                    'artifacts': artifacts,
                    'full_display_name': data.get('fullDisplayName'),
                }
            elif resp.status_code == 404:
                queued_info = self._check_queued_build(cleaned_url, timeout=timeout)
                if queued_info is not None:
                    return queued_info
                return {
                    'success': False,
                    'job_url': cleaned_url,
                    'status': 'NOT_FOUND',
                    'error': f"Build at '{cleaned_url}' not found on Jenkins.",
                }
            else:
                return {
                    'success': False,
                    'job_url': cleaned_url,
                    'status': 'UNKNOWN',
                    'error': f"Jenkins API returned HTTP {resp.status_code}: {resp.text[:200]}",
                }
        except Exception as e:
            return {
                'success': False,
                'job_url': cleaned_url,
                'status': 'UNREACHABLE',
                'error': f"Failed to connect to Jenkins: {e}",
            }

    DEFAULT_WARNINGS_ANALYZERS = ('gcc', 'clang', 'cmake', 'clang-tidy', 'msbuild')

    _POST_BUILD_STATUS_RE = re.compile(
        r"(?:"
        r"Build step ['\"].*['\"] changed build result"
        r"|Evaluating quality gates"
        r"|≪(?:Unstable|Failed)≫"
        r"|-> Some quality gates have been missed"
        r"|^Summary:\s+\d+\s+packages?\s+finished"
        r"|^Finished:\s+(?:UNSTABLE|FAILURE|ABORTED)\b"
        r")"
    )
    _NOISY_RUNTIME_LOG_RE = re.compile(
        r"^(?:\d+:\s*)?(?:"
        r"\[(?:ERROR|WARN|INFO|DEBUG)\]\s+\[\d+\.\d+\]"
        r"|\[\s*(?:OK|RUN)\s*\]"
        r"|\d+:\s*\[(?:ERROR|WARN)\]"
        r")"
    )
    _BUILD_ERROR_LINE_RE = re.compile(
        r"(?:"
        r":\d+(?::\d+)?:\s*(?:fatal\s+)?error:"
        r"|\berror\s+C\d+:"
        r"|\bfatal error:"
        r"|\bCMake Error\b"
        r"|(?:^|\s)FAILED:"
        r"|(?:^|\s)FAILURES!"
        r"|Failed\s+<<<"
        r"|Aborted\s+<<<"
        r"|Traceback \(most recent call last\):"
        r"|^error:"
        r")",
        re.IGNORECASE,
    )

    def fetch_test_report(self, job_url: str, timeout: int = 15) -> Dict[str, Any]:
        """
        Fetch test summary and extract failure details from Jenkins testReport API.
        """
        cleaned_url = self._normalize_ci_url(job_url).rstrip('/')
        api_url = f"{cleaned_url}/testReport/api/json"

        try:
            resp = self._get_with_auth_retry(api_url, timeout=timeout)
            if resp.status_code == 200:
                data = resp.json()
                fail_count = int(data.get('failCount') or 0)
                skip_count = int(data.get('skipCount') or 0)
                raw_pass = data.get('passCount')
                raw_total = data.get('totalCount')

                child_reports = data.get('childReports', []) or []
                if raw_pass is None and raw_total is None and child_reports:
                    agg_pass = 0
                    agg_total = 0
                    agg_fail = 0
                    agg_skip = 0
                    saw_pass = False
                    saw_total = False
                    for child in child_reports:
                        c_res = (child or {}).get('result') or {}
                        c_fail = int(c_res.get('failCount') or 0)
                        c_skip = int(c_res.get('skipCount') or 0)
                        agg_fail += c_fail
                        agg_skip += c_skip
                        if c_res.get('passCount') is not None:
                            saw_pass = True
                            agg_pass += int(c_res.get('passCount') or 0)
                        elif c_res.get('totalCount') is not None:
                            saw_total = True
                            c_tot = int(c_res.get('totalCount') or 0)
                            agg_total += c_tot
                            agg_pass += max(0, c_tot - c_fail - c_skip)
                    if saw_pass or saw_total:
                        fail_count = agg_fail or fail_count
                        skip_count = agg_skip or skip_count
                        pass_count = max(0, agg_pass)
                        total_count = agg_total if (saw_total and not saw_pass) else (
                            pass_count + fail_count + skip_count
                        )
                    else:
                        pass_count = 0
                        total_count = fail_count + skip_count
                elif raw_pass is not None:
                    pass_count = max(0, int(raw_pass))
                    total_count = (
                        max(0, int(raw_total))
                        if raw_total is not None
                        else (pass_count + fail_count + skip_count)
                    )
                elif raw_total is not None:
                    total_count = max(0, int(raw_total))
                    pass_count = max(0, total_count - fail_count - skip_count)
                else:
                    pass_count = 0
                    total_count = fail_count + skip_count

                failures = []
                # Extract cases from suites
                for suite in data.get('suites', []):
                    for case in suite.get('cases', []):
                        if case.get('status') in ('FAILED', 'REGRESSION') or case.get('errorDetails'):
                            failures.append({
                                'class_name': case.get('className', ''),
                                'name': case.get('name', ''),
                                'status': case.get('status', 'FAILED'),
                                'duration': case.get('duration', 0.0),
                                'error_details': (case.get('errorDetails') or '').strip(),
                                'error_stack_trace': (case.get('errorStackTrace') or '').strip()[:2000],
                            })

                # Extract cases from childReports (multi-configuration / matrix builds)
                for child in child_reports:
                    child_res = child.get('result', {})
                    for suite in child_res.get('suites', []):
                        for case in suite.get('cases', []):
                            if case.get('status') in ('FAILED', 'REGRESSION') or case.get('errorDetails'):
                                failures.append({
                                    'class_name': case.get('className', ''),
                                    'name': case.get('name', ''),
                                    'status': case.get('status', 'FAILED'),
                                    'duration': case.get('duration', 0.0),
                                    'error_details': (case.get('errorDetails') or '').strip(),
                                    'error_stack_trace': (case.get('errorStackTrace') or '').strip()[:2000],
                                })

                return {
                    'success': True,
                    'total': total_count,
                    'passed': pass_count,
                    'failed': fail_count,
                    'skipped': skip_count,
                    'failures': failures[:50],  # cap at 50 to prevent huge payloads
                }
            elif resp.status_code == 404:
                return {
                    'success': False,
                    'total': 0,
                    'passed': 0,
                    'failed': 0,
                    'skipped': 0,
                    'failures': [],
                    'note': 'No JUnit test report found for this build.',
                }
            else:
                return {
                    'success': False,
                    'error': f"HTTP {resp.status_code} fetching test report.",
                }
        except Exception as e:
            return {'success': False, 'error': str(e)}

    def fetch_warnings_report(
        self,
        job_url: str,
        analyzers: Optional[Sequence[str]] = None,
        max_issues_per_analyzer: int = 10,
        timeout: int = 10,
    ) -> Dict[str, Any]:
        """
        Fetch Warnings-NG static analysis and compiler warning counts and issue details.
        """
        cleaned_url = self._normalize_ci_url(job_url).rstrip('/')
        slugs = tuple(analyzers or self.DEFAULT_WARNINGS_ANALYZERS)
        results: List[Dict[str, Any]] = []

        try:
            for slug in slugs:
                api_url = f"{cleaned_url}/{slug}/api/json"
                try:
                    resp = self._get_with_auth_retry(api_url, timeout=timeout)
                except Exception:
                    continue
                if resp.status_code != 200:
                    continue
                try:
                    data = resp.json()
                except Exception:
                    continue
                if not isinstance(data, dict) or 'totalSize' not in data:
                    continue

                total_size = int(data.get('totalSize') or 0)
                new_size = int(data.get('newSize') or 0)
                fixed_size = int(data.get('fixedSize') or 0)
                qgates = data.get('qualityGates') or {}
                overall_gate = str(qgates.get('overallResult') or '').upper()
                gate_items = qgates.get('resultItems') or []
                gate_triggered = overall_gate in ('UNSTABLE', 'FAILURE', 'WARNING') or any(
                    str((item or {}).get('result') or '').upper() in ('UNSTABLE', 'FAILURE', 'WARNING')
                    for item in gate_items
                    if isinstance(item, dict)
                )

                if total_size == 0 and not gate_triggered:
                    continue

                issues: List[Dict[str, Any]] = []
                if total_size > 0 and max_issues_per_analyzer > 0:
                    try:
                        all_resp = self._get_with_auth_retry(f"{cleaned_url}/{slug}/all/api/json", timeout=timeout)
                        if all_resp.status_code == 200:
                            all_data = all_resp.json()
                            raw_issues = all_data.get('issues', []) if isinstance(all_data, dict) else []
                            for issue in raw_issues[:max_issues_per_analyzer]:
                                if not isinstance(issue, dict):
                                    continue
                                issues.append({
                                    'file': issue.get('fileName') or issue.get('baseName') or '',
                                    'line': issue.get('lineStart') or 0,
                                    'severity': issue.get('severity') or '',
                                    'category': issue.get('category') or issue.get('type') or '',
                                    'message': str(issue.get('message') or issue.get('toString') or '').strip()[:300],
                                })
                    except Exception:
                        pass

                results.append({
                    'id': slug,
                    'total_size': total_size,
                    'new_size': new_size,
                    'fixed_size': fixed_size,
                    'quality_gates': qgates,
                    'issues': issues,
                    'url': f"{cleaned_url}/{slug}/",
                })

            return {
                'success': True,
                'total_warnings': sum(a['total_size'] for a in results),
                'analyzers': results,
            }
        except Exception as e:
            return {'success': False, 'total_warnings': 0, 'analyzers': [], 'error': str(e)}

    def fetch_console_excerpt(
        self,
        job_url: str,
        max_lines: int = 100,
        timeout: int = 20,
        tail: bool = False,
    ) -> str:
        """
        Fetch and extract error or post-build status lines (or raw tail) from Jenkins console text.
        """
        cleaned_url = self._normalize_ci_url(job_url).rstrip('/')
        log_url = f"{cleaned_url}/consoleText"

        try:
            resp = self._get_with_auth_retry(log_url, timeout=timeout)
            if resp.status_code == 200:
                lines = resp.text.splitlines()
                if tail:
                    return "\n".join(lines[-max_lines:])

                error_lines: List[str] = []
                status_lines: List[str] = []
                for idx, line in enumerate(lines):
                    if self._POST_BUILD_STATUS_RE.search(line):
                        start = max(0, idx - 1)
                        end = min(len(lines), idx + 2)
                        status_lines.extend(
                            ctx for ctx in lines[start:end]
                            if not self._NOISY_RUNTIME_LOG_RE.search(ctx.strip())
                        )
                        continue
                    if self._NOISY_RUNTIME_LOG_RE.search(line.strip()):
                        continue
                    if self._BUILD_ERROR_LINE_RE.search(line):
                        start = max(0, idx - 2)
                        end = min(len(lines), idx + 3)
                        error_lines.extend(
                            ctx for ctx in lines[start:end]
                            if not self._NOISY_RUNTIME_LOG_RE.search(ctx.strip())
                        )

                def _dedup(seq: List[str]) -> List[str]:
                    seen = set()
                    return [x for x in seq if not (x in seen or seen.add(x))]

                dedup_errors = _dedup(error_lines)
                dedup_status = _dedup(status_lines)

                if dedup_errors or dedup_status:
                    if dedup_status and dedup_errors:
                        status_budget = min(len(dedup_status), max(15, max_lines // 2))
                        err_budget = max(0, max_lines - status_budget)
                        chosen_errors = dedup_errors[-err_budget:] if err_budget else []
                        chosen_status = dedup_status[-status_budget:]
                        combined = _dedup(chosen_errors + chosen_status)
                        return "\n".join(combined[-max_lines:])
                    if dedup_status:
                        return "\n".join(dedup_status[-max_lines:])
                    return "\n".join(dedup_errors[-max_lines:])
                return "\n".join(lines[-max_lines:])
            return f"[Console text unavailable: HTTP {resp.status_code}]"
        except Exception as e:
            return f"[Console text unavailable: {e}]"

    def poll_job_until_complete(
        self,
        job_url: str,
        timeout_seconds: float = 60.0,
        poll_interval_seconds: float = 5.0,
    ) -> Dict[str, Any]:
        """
        Poll a Jenkins build on the host until completion or timeout.
        """
        start_time = time.time()
        active_url = job_url
        while time.time() - start_time < timeout_seconds:
            status_info = self.fetch_build_status(active_url)
            if status_info.get('job_url'):
                active_url = status_info['job_url']
            if not status_info.get('success'):
                # Return immediately if unrecoverable error
                return status_info

            status = status_info.get('status', 'UNKNOWN')
            if status in ('SUCCESS', 'UNSTABLE', 'FAILURE', 'ABORTED', 'CANCELLED'):
                # Fetch test report and summary
                test_rep = self.fetch_test_report(active_url)
                status_info['test_summary'] = test_rep
                if status in ('FAILURE', 'UNSTABLE'):
                    status_info['log_excerpt'] = self.fetch_console_excerpt(active_url)
                return status_info

            time.sleep(poll_interval_seconds)

        # Timed out waiting
        latest_status = self.fetch_build_status(active_url)
        latest_status['timeout_reached'] = True
        return latest_status

    def _find_queue_item_id_for_job(
        self,
        cleaned_url: str,
        tracked: Optional[CIRunRecord],
        timeout: int = 10,
    ) -> Optional[int]:
        """Locate the Jenkins queue item ID for a queued build without matching unrelated PRs."""
        m_q = re.search(r'/queue/item/(\d+)', cleaned_url)
        if m_q:
            return int(m_q.group(1))
        if tracked and tracked.queue_item_url:
            m_tq = re.search(r'/queue/item/(\d+)', tracked.queue_item_url)
            if m_tq:
                return int(m_tq.group(1))

        m_job = re.match(r'^https?://.+?/job/(?P<job_name>[^/]+)/(?P<build_num>\d+)$', cleaned_url)
        job_name = m_job.group('job_name') if m_job else (tracked.job_name if tracked else None)
        if not job_name:
            return None

        expected_repos_url = ''
        if tracked and isinstance(tracked.parameters, dict):
            expected_repos_url = str(tracked.parameters.get('CI_ROS2_REPOS_URL') or '').strip()
        gist_hash = self._extract_gist_hash(expected_repos_url)

        launcher_builds: set = set()
        if self.tracker and tracked:
            for r in self.tracker.list_runs(session_id=tracked.session_id, limit=50):
                if (
                    r.job_name == 'ci_launcher'
                    and r.build_num > 0
                    and self.tracker._pr_matches(r.pr_url, tracked.pr_url)
                ):
                    launcher_builds.add(r.build_num)

        try:
            q_resp = self._get_with_auth_retry(f"{self.ci_server}/queue/api/json", timeout=min(timeout, 10))
            if q_resp.status_code != 200:
                return None
            q_data = q_resp.json()
            if not isinstance(q_data, dict):
                return None
            for item in q_data.get('items') or []:
                if not isinstance(item, dict):
                    continue
                if (item.get('task') or {}).get('name') != job_name:
                    continue
                qid = item.get('id')
                if not isinstance(qid, int):
                    continue
                params_str = str(item.get('params') or '')
                if expected_repos_url and expected_repos_url in params_str:
                    return qid
                if gist_hash and gist_hash in params_str:
                    return qid
                if launcher_builds:
                    causes: List[Dict[str, Any]] = []
                    for act in item.get('actions') or []:
                        if isinstance(act, dict):
                            causes.extend(c for c in (act.get('causes') or []) if isinstance(c, dict))
                    causes.extend(c for c in (item.get('causes') or []) if isinstance(c, dict))
                    for cause in causes:
                        if (
                            cause.get('upstreamProject') == 'ci_launcher'
                            and cause.get('upstreamBuild') in launcher_builds
                        ):
                            return qid
        except Exception:
            pass
        return None

    def _cancel_queue_item(
        self,
        queue_item_id: int,
        orig_job_url: str,
        timeout: int = 15,
    ) -> Dict[str, Any]:
        """Cancel a queued Jenkins build via ``POST /queue/cancelItem?id=<qid>``."""
        cancel_url = f"{self.ci_server}/queue/cancelItem?id={queue_item_id}"
        resp = self._post_with_auth_retry(cancel_url, timeout=timeout, allow_redirects=False)
        if resp.status_code in (200, 204, 302, 303):
            if self.tracker:
                self.tracker.update_run_status(orig_job_url, 'CANCELLED')
            return {
                'success': True,
                'job_url': orig_job_url.rstrip('/'),
                'status': 'CANCELLED',
                'queue_item_id': queue_item_id,
            }
        return {
            'success': False,
            'job_url': orig_job_url.rstrip('/'),
            'queue_item_id': queue_item_id,
            'error': f"Failed to cancel queued item {queue_item_id}: HTTP {resp.status_code}",
        }

    def cancel_job(self, job_url: str, timeout: int = 15) -> Dict[str, Any]:
        """
        Abort / stop a running or queued Jenkins job.
        Normalizes ``http://`` URLs to ``https://``, passes CSRF crumb and ``allow_redirects=False``,
        and falls back to ``POST /queue/cancelItem?id=<qid>`` when the build is still queued (HTTP 404).
        """
        cleaned_url = job_url.rstrip('/')
        tracked = self.tracker.get_run(cleaned_url) if self.tracker else None

        try:
            # 1. Direct queue item URL
            m_q = re.search(r'/queue/item/(\d+)$', cleaned_url)
            if m_q:
                return self._cancel_queue_item(int(m_q.group(1)), job_url, timeout=timeout)

            # 2. Attempt stopping the running build
            stop_url = self._normalize_ci_url(f"{cleaned_url}/stop")
            resp = self._post_with_auth_retry(stop_url, timeout=timeout, allow_redirects=False)
            if resp.status_code in (200, 204, 302, 303):
                if self.tracker:
                    self.tracker.update_run_status(job_url, 'CANCELLED')
                return {'success': True, 'job_url': cleaned_url, 'status': 'CANCELLED'}

            # 3. If build is not materialized yet (404) or tracked as QUEUED, cancel via queue API
            if resp.status_code == 404 or (tracked and tracked.status.upper() == 'QUEUED'):
                qid = self._find_queue_item_id_for_job(cleaned_url, tracked, timeout=min(timeout, 10))
                if qid is not None:
                    q_res = self._cancel_queue_item(qid, job_url, timeout=timeout)
                    if q_res.get('success'):
                        return q_res
                    # If cancelItem returned 404, the item may have just left the queue and started
                    if tracked and tracked.queue_item_url:
                        q_info = self._poll_queue_item_url(
                            tracked.queue_item_url,
                            cleaned_url,
                            timeout=min(timeout, 10),
                            _allow_redirect=False,
                        )
                        if q_info and q_info.get('status') == 'CANCELLED':
                            return {'success': True, 'job_url': cleaned_url, 'status': 'CANCELLED'}
                    return q_res
                return {
                    'success': False,
                    'job_url': cleaned_url,
                    'error': (
                        f"Failed to stop job: HTTP {resp.status_code} "
                        "(build not found and no matching queued item found in Jenkins queue)."
                    ),
                }

            return {
                'success': False,
                'job_url': cleaned_url,
                'error': f"Failed to stop job: HTTP {resp.status_code}",
            }
        except Exception as e:
            return {'success': False, 'job_url': cleaned_url, 'error': str(e)}

    @staticmethod
    def parse_comment_target(target: str) -> Tuple[Optional[str], Optional[int], Optional[int]]:
        """
        Parse a comment or PR target string into `(repo_full_name, pr_number, comment_id)`.
        """
        cleaned = (target or '').strip()
        m = re.search(
            r'github\.com/(?P<org>[^/]+)/(?P<repo>[^/#]+)/(?:pull|issues)/(?P<pr>\d+)#issuecomment-(?P<cid>\d+)',
            cleaned,
        )
        if m:
            return f"{m.group('org')}/{m.group('repo')}", int(m.group('pr')), int(m.group('cid'))

        m = re.search(
            r'github\.com/(?P<org>[^/]+)/(?P<repo>[^/#]+)/issues/comments/(?P<cid>\d+)',
            cleaned,
        )
        if m:
            return f"{m.group('org')}/{m.group('repo')}", None, int(m.group('cid'))

        repo, pr_num = parse_pr_url(cleaned)
        return repo, pr_num, None

    @staticmethod
    def parse_ci_comment_body(
        body: str,
        comment_id: Optional[int] = None,
        html_url: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Parse a ROS 2 CI status comment body to extract Gist URL/hash, branch name,
        `ci_launcher` build number, and per-platform job references.
        """
        from urllib.parse import urlparse

        gist_url: Optional[str] = None
        gist_hash: Optional[str] = None
        m_gist = re.search(r'Gist:\s*(?P<url>https://gist\.githubusercontent\.com/[^\s)]+)', body)
        if m_gist:
            gist_url = m_gist.group('url')
            parts = urlparse(gist_url).path.strip('/').split('/')
            if len(parts) >= 2:
                gist_hash = parts[1]

        branch_name: Optional[str] = None
        m_branch = re.search(r'Branch:\s*(?P<branch>[^\s)]+)', body)
        if m_branch:
            branch_name = m_branch.group('branch')

        launcher_build: Optional[int] = None
        m_launch = re.search(
            r'(?:ci_launcher ran:\s*https?://[^/\s]+/job/ci_launcher/|ci_launcher/)(?P<num>\d+)',
            body,
        )
        if m_launch:
            launcher_build = int(m_launch.group('num'))

        launcher_queue_url: Optional[str] = None
        m_q = re.search(
            r'ci_launcher ran:\s*(?P<qurl>https?://[^\s]+/queue/item/\d+/?)',
            body,
        )
        if m_q:
            launcher_queue_url = m_q.group('qurl')

        job_pattern = re.compile(
            r'^(?P<line>\s*\*\s*(?P<platform>[^\[\n]+?)\s*\[!\[Build Status\]\('
            r'(?P<badge_url>https?://[^)]*?job=(?P<job_name>[a-zA-Z0-9_\-]+)&build=(?P<build_num>\d+)[^)]*)\)'
            r'\]\((?P<job_url>https?://[^)]+)\))',
            re.MULTILINE,
        )

        jobs: List[Dict[str, Any]] = []
        for m in job_pattern.finditer(body):
            jobs.append({
                'platform': m.group('platform').strip(),
                'job_name': m.group('job_name'),
                'build_num': int(m.group('build_num')),
                'badge_url': m.group('badge_url'),
                'job_url': m.group('job_url'),
                'full_line': m.group('line'),
            })

        return {
            'comment_id': comment_id,
            'html_url': html_url,
            'body': body,
            'gist_url': gist_url,
            'gist_hash': gist_hash,
            'branch_name': branch_name,
            'launcher_build': launcher_build,
            'launcher_queue_url': launcher_queue_url,
            'jobs': jobs,
        }

    def find_latest_job_build(
        self,
        job_name: str,
        start_build_num: int,
        launcher_build: Optional[int] = None,
        gist_hash: Optional[str] = None,
        branch_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Search Jenkins build history and active queue for restarted builds of `job_name`
        matching `launcher_build` upstream lineage or `gist_hash`/`branch_name` parameters.
        """
        server = self.ci_server.rstrip('/')
        url = f"{server}/job/{job_name}/api/json?tree=builds[number,result,building]"
        try:
            r = self._get_with_auth_retry(url, timeout=10)
            if r.status_code != 200:
                return {
                    'job_name': job_name,
                    'build_num': start_build_num,
                    'status': 'UNKNOWN',
                    'is_queued': False,
                }
            build_list = r.json().get('builds', [])
        except Exception:
            return {
                'job_name': job_name,
                'build_num': start_build_num,
                'status': 'ERROR',
                'is_queued': False,
            }

        matching_builds: List[Tuple[int, str]] = []
        for b in build_list:
            b_num = b.get('number')
            if not isinstance(b_num, int) or b_num < start_build_num:
                continue

            b_url = (
                f"{server}/job/{job_name}/{b_num}/api/json?"
                "tree=result,building,actions[causes[upstreamBuild,upstreamProject],"
                "parameters[name,value]]"
            )
            try:
                b_r = self._get_with_auth_retry(b_url, timeout=8)
                if b_r.status_code != 200:
                    continue
                b_data = b_r.json()
                is_match = False
                for action in b_data.get('actions') or []:
                    if not isinstance(action, dict):
                        continue
                    if launcher_build is not None and 'causes' in action:
                        for cause in action.get('causes') or []:
                            if (
                                isinstance(cause, dict)
                                and cause.get('upstreamProject') == 'ci_launcher'
                                and cause.get('upstreamBuild') == launcher_build
                            ):
                                is_match = True
                    if not is_match and 'parameters' in action:
                        for param in action.get('parameters') or []:
                            if not isinstance(param, dict):
                                continue
                            p_name = param.get('name')
                            p_val = param.get('value')
                            if isinstance(p_val, str):
                                if gist_hash and p_name == 'CI_ROS2_REPOS_URL' and gist_hash in p_val:
                                    is_match = True
                                elif branch_name and p_name == 'CI_BRANCH_TO_TEST' and p_val == branch_name:
                                    is_match = True

                if is_match:
                    status = 'RUNNING' if b_data.get('building') else (b_data.get('result') or 'PENDING')
                    matching_builds.append((b_num, status))
            except Exception:
                continue

        if matching_builds:
            matching_builds.sort(key=lambda x: x[0])
            latest_num, latest_status = matching_builds[-1]
            return {
                'job_name': job_name,
                'build_num': latest_num,
                'status': latest_status,
                'is_queued': False,
            }

        # Check active Jenkins queue if no newer executed build was found
        try:
            q_r = self._get_with_auth_retry(f"{server}/queue/api/json", timeout=8)
            if q_r.status_code == 200:
                q_items = q_r.json().get('items', [])
                job_queue = [
                    item for item in q_items
                    if isinstance(item, dict) and (item.get('task') or {}).get('name') == job_name
                ]
                for idx, item in enumerate(job_queue):
                    is_queue_match = False
                    for action in item.get('actions') or []:
                        if not isinstance(action, dict):
                            continue
                        for cause in action.get('causes') or []:
                            if (
                                isinstance(cause, dict)
                                and launcher_build is not None
                                and cause.get('upstreamProject') == 'ci_launcher'
                                and cause.get('upstreamBuild') == launcher_build
                            ):
                                is_queue_match = True
                    for cause in item.get('causes') or []:
                        if (
                            isinstance(cause, dict)
                            and launcher_build is not None
                            and cause.get('upstreamProject') == 'ci_launcher'
                            and cause.get('upstreamBuild') == launcher_build
                        ):
                            is_queue_match = True

                    params_str = str(item.get('params') or '')
                    if gist_hash and gist_hash in params_str:
                        is_queue_match = True
                    elif branch_name and f"CI_BRANCH_TO_TEST={branch_name}" in params_str:
                        is_queue_match = True

                    if is_queue_match:
                        return {
                            'job_name': job_name,
                            'build_num': None,
                            'status': 'QUEUED',
                            'is_queued': True,
                            'queue_item_id': item.get('id'),
                            'queue_position': idx + 1,
                        }
        except Exception:
            pass

        return {
            'job_name': job_name,
            'build_num': start_build_num,
            'status': 'UNKNOWN',
            'is_queued': False,
        }

    @staticmethod
    def update_ci_comment_markdown(
        original_body: str,
        jobs: List[Dict[str, Any]],
        results: Dict[str, Dict[str, Any]],
    ) -> str:
        """Update job build numbers and badge/job URLs in a GitHub CI status comment."""
        updated_body = original_body
        for job in jobs:
            j_name = job['job_name']
            old_num = job['build_num']
            res = results.get(j_name)
            if not res or not res.get('build_num') or res['build_num'] == old_num:
                continue

            old_str = str(old_num)
            new_str = str(res['build_num'])
            new_badge_url = re.sub(
                rf'build={re.escape(old_str)}',
                f'build={new_str}',
                job['badge_url'],
            )
            new_job_url = re.sub(
                rf'/{re.escape(j_name)}/{re.escape(old_str)}/?',
                f'/{j_name}/{new_str}/',
                job['job_url'],
            )
            new_line = f"* {job['platform']} [![Build Status]({new_badge_url})]({new_job_url})"
            updated_body = updated_body.replace(job['full_line'], new_line)

        return updated_body

    def _backfill_launcher_badges(
        self,
        ci_info: Dict[str, Any],
        repo: Optional[str],
        pr_num: Optional[int],
        pr_or_comment_url: str,
        session_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Inspect ``ci_launcher`` console output to backfill child platform badges when a PR
        comment was posted while ``ci_launcher`` was still waiting in the Jenkins queue.
        """
        server = self.ci_server.rstrip('/')
        orig_launcher_num = ci_info.get('launcher_build')
        orig_queue_url = ci_info.get('launcher_queue_url')
        gist_hash = ci_info.get('gist_hash')
        resolved_num = orig_launcher_num

        if resolved_num is None and orig_queue_url:
            try:
                q_resp = self._get_with_auth_retry(f"{orig_queue_url.rstrip('/')}/api/json", timeout=10)
                if q_resp.status_code == 200:
                    q_data = q_resp.json() or {}
                    executable = q_data.get('executable') or {}
                    if isinstance(executable, dict) and executable.get('number') is not None:
                        resolved_num = int(executable['number'])
                    elif not q_data.get('cancelled'):
                        return {
                            'status': 'QUEUED',
                            'queue_item_url': orig_queue_url,
                        }
            except Exception:
                pass

        if resolved_num is not None:
            check_url = (
                f"{server}/job/ci_launcher/{resolved_num}/api/json?"
                "tree=result,building,actions[parameters[name,value]]"
            )
            try:
                r = self._get_with_auth_retry(check_url, timeout=10)
                if r.status_code == 200:
                    data = r.json()
                    if isinstance(data, dict) and gist_hash:
                        for action in data.get('actions') or []:
                            if not isinstance(action, dict):
                                continue
                            for param in action.get('parameters') or []:
                                if (
                                    isinstance(param, dict)
                                    and param.get('name') == 'CI_ROS2_REPOS_URL'
                                    and isinstance(param.get('value'), str)
                                    and param['value']
                                    and gist_hash not in param['value']
                                ):
                                    resolved_num = None
                                    break
                elif r.status_code == 404:
                    resolved_num = None
            except Exception:
                pass

        if resolved_num is None and (gist_hash or ci_info.get('branch_name') or orig_launcher_num is not None):
            search_res = self.find_latest_job_build(
                job_name='ci_launcher',
                start_build_num=max(1, (orig_launcher_num or 1) - 5),
                gist_hash=gist_hash,
                branch_name=ci_info.get('branch_name'),
            )
            if search_res.get('is_queued'):
                return {
                    'status': 'QUEUED',
                    'queue_item_id': search_res.get('queue_item_id'),
                    'queue_position': search_res.get('queue_position'),
                }
            if (
                isinstance(search_res.get('build_num'), int)
                and search_res.get('status') not in ('UNKNOWN', 'ERROR', None)
            ):
                resolved_num = int(search_res['build_num'])

        if resolved_num is None and orig_launcher_num is not None:
            status_info = self.fetch_build_status(f"{server}/job/ci_launcher/{orig_launcher_num}/")
            if status_info.get('status') == 'QUEUED':
                return {
                    'status': 'QUEUED',
                    'queue_position': status_info.get('queue_position'),
                }

        if resolved_num is None:
            return {'status': 'NOT_FOUND'}

        try:
            con_resp = self._get_with_auth_retry(
                f"{server}/job/ci_launcher/{resolved_num}/consoleText",
                timeout=15,
            )
        except Exception:
            return {'status': 'UNREACHABLE', 'launcher_build': resolved_num}

        if con_resp.status_code != 200:
            return {'status': 'PENDING', 'launcher_build': resolved_num}

        badge_lines, child_jobs = self.extract_child_jobs_from_console(con_resp.text)
        if not badge_lines:
            return {'status': 'RUNNING', 'launcher_build': resolved_num}

        base_body = ci_info['body']
        if orig_launcher_num is not None and resolved_num != orig_launcher_num:
            base_body = re.sub(
                rf'/job/ci_launcher/{re.escape(str(orig_launcher_num))}(/?)',
                f'/job/ci_launcher/{resolved_num}\\1',
                base_body,
            )
        elif orig_queue_url:
            base_body = base_body.replace(
                orig_queue_url,
                f"{server}/job/ci_launcher/{resolved_num}/",
            )

        badges_block = '\n'.join(badge_lines)
        m_ran = re.search(r'^(.*ci_launcher ran:\s*https?://[^\n]+)$', base_body, re.MULTILINE)
        if m_ran:
            insert_pos = m_ran.end()
            backfilled_body = (
                f"{base_body[:insert_pos]}\n{badges_block}\n{base_body[insert_pos:].lstrip()}"
            ).rstrip() + '\n'
        else:
            backfilled_body = f"{base_body.rstrip()}\n{badges_block}\n"

        if self.tracker:
            orig_url = orig_queue_url or f"{server}/job/ci_launcher/{orig_launcher_num or resolved_num}/"
            resolved_url = f"{server}/job/ci_launcher/{resolved_num}/"
            launcher_rec = self.tracker.get_run(orig_url) or self.tracker.get_run(resolved_url)
            rec_pr_url = (
                (launcher_rec.pr_url if launcher_rec else None)
                or (f"https://github.com/{repo}/pull/{pr_num}" if repo and pr_num else pr_or_comment_url)
            )
            rec_session_id = session_id or (launcher_rec.session_id if launcher_rec else '')
            rec_params = (
                dict(launcher_rec.parameters)
                if launcher_rec and launcher_rec.parameters
                else ({'CI_ROS2_REPOS_URL': ci_info['gist_url']} if ci_info.get('gist_url') else {})
            )
            if launcher_rec:
                self.tracker.update_run(
                    job_url=launcher_rec.job_url,
                    status='SUCCESS',
                    new_job_url=resolved_url,
                    new_build_num=resolved_num,
                )
            for cj in child_jobs:
                if self.tracker.get_run(cj['job_url']) is None:
                    self.tracker.record_run(
                        pr_url=rec_pr_url,
                        session_id=rec_session_id,
                        job_name=cj['job_name'],
                        build_num=cj['build_num'],
                        job_url=cj['job_url'],
                        status='PENDING',
                        parameters=rec_params,
                    )

        return {
            'status': 'BACKFILLED',
            'launcher_build': resolved_num,
            'backfilled_body': backfilled_body,
            'child_jobs': child_jobs,
        }

    def find_restarted_ci(
        self,
        pr_or_comment_url: str,
        update_comment: bool = False,
        dry_run: bool = False,
        session_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Check for restarted/rescheduled jobs on Jenkins for a PR or comment by inspecting the
        GitHub CI comment and querying Jenkins build history and queue (`ci.ros2.org`).
        """
        repo, pr_num, comment_id = self.parse_comment_target(pr_or_comment_url)
        if dry_run:
            return {
                'success': True,
                'target': pr_or_comment_url,
                'repo': repo,
                'pr_num': pr_num,
                'comment_id': comment_id,
                'restarted_jobs_found': 0,
                'restarted_jobs': [],
                'queued_jobs': [],
                'updated_comment': False,
                'message': f"[DRY RUN] Checked Jenkins CI status for {pr_or_comment_url}. No rescheduled jobs pending.",
                'dry_run': True,
            }

        auth_pair = self._resolve_github_auth()
        gh_headers = {'Accept': 'application/vnd.github+json'}
        if auth_pair:
            gh_headers['Authorization'] = f"token {auth_pair[1]}"

        comment_data: Optional[Dict[str, Any]] = None
        if repo:
            try:
                if comment_id is not None:
                    c_url = f"https://api.github.com/repos/{repo}/issues/comments/{comment_id}"
                    c_resp = self.session.get(c_url, headers=gh_headers, timeout=15)
                    if c_resp.status_code == 200:
                        comment_data = c_resp.json()
                elif pr_num is not None:
                    c_url = f"https://api.github.com/repos/{repo}/issues/{pr_num}/comments?per_page=100"
                    c_resp = self.session.get(c_url, headers=gh_headers, timeout=15)
                    if c_resp.status_code == 200 and isinstance(c_resp.json(), list):
                        for item in reversed(c_resp.json()):
                            body_txt = str(item.get('body') or '')
                            if 'ci_launcher' in body_txt or 'ci_linux' in body_txt or '[![Build Status]' in body_txt:
                                comment_data = item
                                break
            except Exception as e:
                logger.debug(f"Failed to fetch GitHub CI comment for {pr_or_comment_url}: {e}")

        if not comment_data or not comment_data.get('body'):
            return {
                'success': True,
                'target': pr_or_comment_url,
                'repo': repo,
                'pr_num': pr_num,
                'restarted_jobs_found': 0,
                'restarted_jobs': [],
                'queued_jobs': [],
                'updated_comment': False,
                'message': f"Checked Jenkins CI status for {pr_or_comment_url}. No rescheduled jobs pending.",
                'dry_run': False,
            }

        ci_info = self.parse_ci_comment_body(
            body=str(comment_data.get('body') or ''),
            comment_id=comment_data.get('id') or comment_id,
            html_url=comment_data.get('html_url'),
        )
        jobs = ci_info.get('jobs') or []
        backfilled_jobs: List[Dict[str, Any]] = []
        if not jobs and (ci_info.get('launcher_build') is not None or ci_info.get('gist_hash')):
            bf_res = self._backfill_launcher_badges(
                ci_info=ci_info,
                repo=repo,
                pr_num=pr_num,
                pr_or_comment_url=pr_or_comment_url,
                session_id=session_id,
            )
            bf_status = bf_res.get('status')
            if bf_status == 'BACKFILLED':
                backfilled_jobs = bf_res.get('child_jobs') or []
                ci_info = self.parse_ci_comment_body(
                    body=bf_res['backfilled_body'],
                    comment_id=ci_info.get('comment_id'),
                    html_url=ci_info.get('html_url'),
                )
                jobs = ci_info.get('jobs') or []
            elif bf_status == 'QUEUED':
                q_pos = bf_res.get('queue_position')
                pos_str = f" (position #{q_pos})" if q_pos else ""
                return {
                    'success': True,
                    'target': pr_or_comment_url,
                    'repo': repo,
                    'pr_num': pr_num,
                    'comment_id': ci_info.get('comment_id'),
                    'comment_url': ci_info.get('html_url'),
                    'launcher_build': ci_info.get('launcher_build'),
                    'launcher_queued': True,
                    'restarted_jobs_found': 0,
                    'restarted_jobs': [],
                    'queued_jobs': [{
                        'platform': 'ci_launcher',
                        'job_name': 'ci_launcher',
                        'initial_build': ci_info.get('launcher_build'),
                        'queue_item_id': bf_res.get('queue_item_id'),
                        'queue_position': q_pos,
                    }],
                    'updated_comment': False,
                    'message': (
                        f"ci_launcher is still queued on Jenkins{pos_str}; "
                        "child platform jobs have not been spawned yet."
                    ),
                    'dry_run': False,
                }
            elif bf_status in ('RUNNING', 'PENDING'):
                l_num = bf_res.get('launcher_build') or ci_info.get('launcher_build')
                return {
                    'success': True,
                    'target': pr_or_comment_url,
                    'repo': repo,
                    'pr_num': pr_num,
                    'comment_id': ci_info.get('comment_id'),
                    'comment_url': ci_info.get('html_url'),
                    'launcher_build': l_num,
                    'restarted_jobs_found': 0,
                    'restarted_jobs': [],
                    'queued_jobs': [],
                    'updated_comment': False,
                    'message': (
                        f"ci_launcher #{l_num} has not published child platform badges yet ({bf_status})."
                    ),
                    'dry_run': False,
                }

        if not jobs:
            return {
                'success': True,
                'target': pr_or_comment_url,
                'repo': repo,
                'pr_num': pr_num,
                'comment_id': ci_info.get('comment_id'),
                'restarted_jobs_found': 0,
                'restarted_jobs': [],
                'queued_jobs': [],
                'updated_comment': False,
                'message': f"No platform CI job badges found in comment on {pr_or_comment_url}.",
                'dry_run': False,
            }

        results_by_job: Dict[str, Dict[str, Any]] = {}
        restarted_jobs: List[Dict[str, Any]] = []
        queued_jobs: List[Dict[str, Any]] = []

        for job in jobs:
            j_name = job['job_name']
            old_num = job['build_num']
            res = self.find_latest_job_build(
                job_name=j_name,
                start_build_num=old_num,
                launcher_build=ci_info.get('launcher_build'),
                gist_hash=ci_info.get('gist_hash'),
                branch_name=ci_info.get('branch_name'),
            )
            results_by_job[j_name] = res
            if res.get('is_queued'):
                queued_jobs.append({
                    'platform': job['platform'],
                    'job_name': j_name,
                    'initial_build': old_num,
                    'queue_item_id': res.get('queue_item_id'),
                    'queue_position': res.get('queue_position'),
                })
            elif res.get('build_num') and res['build_num'] != old_num:
                new_num = res['build_num']
                new_url = f"{self.ci_server.rstrip('/')}/job/{j_name}/{new_num}/"
                restarted_jobs.append({
                    'platform': job['platform'],
                    'job_name': j_name,
                    'initial_build': old_num,
                    'latest_build': new_num,
                    'status': res.get('status'),
                    'job_url': new_url,
                })
                if self.tracker and self.tracker.get_run(new_url) is None:
                    old_rec = self.tracker.get_run(job['job_url'])
                    rec_pr = (
                        (old_rec.pr_url if old_rec else None)
                        or (f"https://github.com/{repo}/pull/{pr_num}" if repo and pr_num else pr_or_comment_url)
                    )
                    rec_sess = session_id or (old_rec.session_id if old_rec else '')
                    self.tracker.record_run(
                        pr_url=rec_pr,
                        session_id=rec_sess,
                        job_name=j_name,
                        build_num=new_num,
                        job_url=new_url,
                        status=res.get('status') or 'PENDING',
                        parameters=dict(old_rec.parameters) if old_rec and old_rec.parameters else {},
                    )

        updated_body = self.update_ci_comment_markdown(ci_info['body'], jobs, results_by_job)
        needs_comment_patch = bool(restarted_jobs or backfilled_jobs)
        comment_updated = False
        if needs_comment_patch and update_comment and ci_info.get('comment_id') and repo and auth_pair:
            try:
                patch_url = f"https://api.github.com/repos/{repo}/issues/comments/{ci_info['comment_id']}"
                p_resp = self.session.patch(
                    patch_url,
                    headers=gh_headers,
                    json={'body': updated_body},
                    timeout=15,
                )
                if p_resp.status_code == 200:
                    comment_updated = True
            except Exception as e:
                logger.warning(f"Failed to update GitHub comment #{ci_info.get('comment_id')}: {e}")

        if backfilled_jobs and restarted_jobs:
            summary_msg = (
                f"Backfilled {len(backfilled_jobs)} child job badge(s) from ci_launcher "
                f"#{ci_info.get('launcher_build')} and found {len(restarted_jobs)} restarted job(s) "
                f"for {pr_or_comment_url}."
            )
        elif backfilled_jobs:
            summary_msg = (
                f"Backfilled {len(backfilled_jobs)} child job badge(s) from ci_launcher "
                f"#{ci_info.get('launcher_build')} for {pr_or_comment_url}."
            )
        elif restarted_jobs or queued_jobs:
            summary_msg = (
                f"Found {len(restarted_jobs)} restarted job(s) and {len(queued_jobs)} queued job(s) "
                f"for {pr_or_comment_url}."
            )
        else:
            summary_msg = f"Checked Jenkins CI status for {pr_or_comment_url}. No rescheduled jobs pending."

        return {
            'success': True,
            'target': pr_or_comment_url,
            'repo': repo,
            'pr_num': pr_num,
            'comment_id': ci_info.get('comment_id'),
            'comment_url': ci_info.get('html_url'),
            'launcher_build': ci_info.get('launcher_build'),
            'backfilled_badges': len(backfilled_jobs),
            'backfilled_jobs': backfilled_jobs,
            'restarted_jobs_found': len(restarted_jobs),
            'restarted_jobs': restarted_jobs,
            'queued_jobs': queued_jobs,
            'updated_comment': comment_updated,
            'updated_comment_markdown': updated_body if needs_comment_patch else None,
            'message': summary_msg,
            'dry_run': False,
        }


class CIMonitorService:
    """
    Background monitor service that periodically polls active Jenkins CI runs,
    updates CITracker records, and logs milestone notifications to session timelines.
    """

    def __init__(
        self,
        tracker: CITracker,
        jenkins_mgr: JenkinsManager,
        sessions_dir: Path,
        audit_log_path: Optional[Path] = None,
        poll_interval_seconds: float = 60.0,
        on_complete_callback: Optional[Callable[[CIRunRecord], None]] = None,
    ):
        self.tracker = tracker
        self.jenkins_mgr = jenkins_mgr
        self.sessions_dir = sessions_dir
        self.audit_log_path = audit_log_path
        self.poll_interval = poll_interval_seconds
        self.on_complete_callback = on_complete_callback
        self._running = False
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        """Start background polling thread."""
        if self._running:
            return
        self._running = True
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._monitor_loop, daemon=True, name="CIMonitorThread")
        self._thread.start()
        logger.info("CIMonitorService started background polling.")

    def stop(self) -> None:
        """Stop background polling thread."""
        if not self._running:
            return
        self._running = False
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        logger.info("CIMonitorService stopped.")

    def is_running(self) -> bool:
        return self._running

    def poll_active_runs_once(self) -> List[CIRunRecord]:
        """Perform a single check across all active CI runs."""
        active_runs = self.tracker.get_active_runs()
        completed_runs = []

        for run in active_runs:
            status_info = self.jenkins_mgr.fetch_build_status(run.job_url)
            if not status_info.get('success'):
                continue

            status = status_info.get('status', 'UNKNOWN')
            if status == run.status:
                continue

            duration = status_info.get('duration_seconds')
            test_summary = None
            log_excerpt = None
            failure_reason = None
            artifacts = status_info.get('artifacts', [])

            if status in ('SUCCESS', 'UNSTABLE', 'FAILURE', 'ABORTED', 'CANCELLED'):
                test_summary = self.jenkins_mgr.fetch_test_report(run.job_url)
                if status in ('FAILURE', 'UNSTABLE'):
                    log_excerpt = self.jenkins_mgr.fetch_console_excerpt(run.job_url, max_lines=60)
                    if test_summary and test_summary.get('failed', 0) > 0:
                        fail_names = [f['name'] for f in test_summary.get('failures', [])[:5]]
                        failure_reason = f"{test_summary['failed']} test(s) failed: {', '.join(fail_names)}"
                    else:
                        failure_reason = "Build failed (see log excerpt)"

                # Update tracker record
                updated = self.tracker.update_run(
                    job_url=run.job_url,
                    status=status,
                    duration_seconds=duration,
                    test_summary=test_summary,
                    failure_reason=failure_reason,
                    log_excerpt=log_excerpt,
                    artifacts=artifacts,
                )
                if updated:
                    self._record_milestone_and_audit(updated)
                    completed_runs.append(updated)
                    if self.on_complete_callback:
                        try:
                            self.on_complete_callback(updated)
                        except Exception as e:
                            logger.error(f"Error in on_complete_callback: {e}")
            else:
                # Transitioning between active states (e.g. PENDING -> RUNNING)
                self.tracker.update_run(job_url=run.job_url, status=status)

        return completed_runs

    def _monitor_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.poll_active_runs_once()
            except Exception as e:
                logger.error(f"Exception in CI monitor loop: {e}", exc_info=True)

            self._stop_event.wait(self.poll_interval)

    def _record_milestone_and_audit(self, run: CIRunRecord) -> None:
        """Log timeline milestone (if session still exists) and audit record for completed CI build."""
        session_dir = self.sessions_dir / run.session_id
        from .timeline import TimelineLogger
        timeline = TimelineLogger(
            run.session_id,
            session_dir,
            self.audit_log_path,
            create_session_dir=False,
        )

        dur_str = f" in {run.duration_seconds:.1f}s" if run.duration_seconds else ""
        if run.status == 'SUCCESS':
            msg = f"Build #{run.build_num} finished successfully{dur_str} on `{run.job_name}`."
            timeline.log_milestone(milestone="Jenkins CI Succeeded", message=msg)
            timeline.log_action(
                action='jenkins_ci_completed',
                target=run.job_url,
                reason=f"CI build #{run.build_num} succeeded for {run.pr_url}",
                status='SUCCESS',
                details=run.to_dict(),
            )
        else:
            fail_detail = f" — {run.failure_reason}" if run.failure_reason else ""
            msg = f"Build #{run.build_num} failed with status {run.status}{dur_str}{fail_detail}."
            timeline.log_milestone(milestone="Jenkins CI Failed", message=msg)
            timeline.log_action(
                action='jenkins_ci_completed',
                target=run.job_url,
                reason=f"CI build #{run.build_num} {run.status.lower()} for {run.pr_url}",
                status=run.status,
                details=run.to_dict(),
            )
