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

import dataclasses
import fnmatch
from pathlib import Path
import re
from typing import List, Optional, Tuple
import yaml

DEFAULT_BLOCKED_BRANCH_PATTERNS = [
    r'^(main|master)$',
    r'^(rolling|jazzy|iron|humble|galactic|foxy|eloquent|dashing|crystal|bouncy|ardent|kilted|lyrical|noetic)$',
]

DEFAULT_ALLOWED_BRANCH_PATTERNS = [
    r'^[a-zA-Z0-9][a-zA-Z0-9_./-]*[a-zA-Z0-9_-]$',
    r'^[a-zA-Z0-9_-]+/[a-zA-Z0-9_-]+$',
    r'^fix/[a-zA-Z0-9_-]+$',
    r'^patch-[0-9]+$',
]

DEFAULT_ALLOWED_REPOSITORIES = [
    'ros2/*',
    'ament/*',
    'ros/*',
    'ros-tooling/*',
    'ros-infrastructure/*',
]


@dataclasses.dataclass
class GitPushPolicy:
    allowed_branch_patterns: List[str] = dataclasses.field(
        default_factory=lambda: list(DEFAULT_ALLOWED_BRANCH_PATTERNS)
    )
    blocked_branch_patterns: List[str] = dataclasses.field(
        default_factory=lambda: list(DEFAULT_BLOCKED_BRANCH_PATTERNS)
    )
    allowed_repositories: List[str] = dataclasses.field(
        default_factory=lambda: list(DEFAULT_ALLOWED_REPOSITORIES)
    )
    require_approval_for_external_forks: bool = True
    require_force_with_lease: bool = True


@dataclasses.dataclass
class JenkinsCIPolicy:
    ci_server: str = 'https://ci.ros2.org'
    max_concurrent_runs_per_pr: int = 1
    cooldown_seconds: int = 300
    auto_cancel_superseded: bool = True


@dataclasses.dataclass
class PullRequestPolicy:
    default_creation_mode: str = 'web_url'  # 'web_url' or 'api'


@dataclasses.dataclass
class ServerConfig:
    host: str = '127.0.0.1'
    port: int = 8765
    transport: str = 'streamable-http'  # 'sse', 'stdio', or 'streamable-http'
    allow_hub_exec_in_session: bool = True
    allow_session_release_tools: bool = False


@dataclasses.dataclass
class ContainerPolicy:
    allowed_images: List[str] = dataclasses.field(default_factory=list)
    cpus: Optional[str] = '4'
    memory: Optional[str] = '8g'
    pids_limit: Optional[int] = 1024
    max_concurrent_sessions: int = 8
    seccomp_unconfined: bool = True


@dataclasses.dataclass
class WatchPolicy:
    default_interval_seconds: int = 180
    min_interval_seconds: int = 30
    max_active_watches: int = 20
    auto_start_daemon: bool = True
    webhook_url: Optional[str] = None
    allow_remote_webhooks: bool = False
    notify_command: Optional[str] = None
    triage_command: Optional[str] = None


@dataclasses.dataclass
class HarnessPolicy:
    github_username: str = ''
    signing_key_id: Optional[str] = None
    git_push: GitPushPolicy = dataclasses.field(default_factory=GitPushPolicy)
    jenkins_ci: JenkinsCIPolicy = dataclasses.field(default_factory=JenkinsCIPolicy)
    pull_request: PullRequestPolicy = dataclasses.field(default_factory=PullRequestPolicy)
    server: ServerConfig = dataclasses.field(default_factory=ServerConfig)
    containers: ContainerPolicy = dataclasses.field(default_factory=ContainerPolicy)
    watch: WatchPolicy = dataclasses.field(default_factory=WatchPolicy)

    def is_branch_push_allowed(
        self,
        branch_name: str,
        allow_distro_branch: bool = False,
    ) -> bool:
        """Check if branch name matches allowed patterns and does not match blocked base branches."""
        if (
            not branch_name
            or ':' in branch_name
            or '..' in branch_name
            or '//' in branch_name
            or branch_name.startswith('-')
        ):
            return False

        if not allow_distro_branch:
            # 1. Built-in hard invariant check: Never push to base distro branches on upstream/own repos
            for blocked_pat in DEFAULT_BLOCKED_BRANCH_PATTERNS:
                if re.match(blocked_pat, branch_name):
                    return False

            # 2. Check user-configured blocked patterns
            for blocked_pat in self.git_push.blocked_branch_patterns:
                if re.match(blocked_pat, branch_name):
                    return False

        # 3. Check allowed branch patterns
        for allowed_pat in self.git_push.allowed_branch_patterns:
            if re.match(allowed_pat, branch_name):
                return True

        return False

    def is_repository_allowed(self, repo_full_name: str) -> bool:
        """Check if repository full name matches allowed repository patterns."""
        for pattern in self.git_push.allowed_repositories:
            if fnmatch.fnmatch(repo_full_name, pattern):
                return True
        return False

    def is_external_fork(self, repo_full_name: str) -> bool:
        """
        Check if repository is an external 3rd-party fork (i.e. not in standard orgs or user account).
        """
        if not repo_full_name:
            return False
        parts = repo_full_name.split('/')
        if len(parts) != 2:
            return True
        org = parts[0].lower()
        if self.github_username and org == self.github_username.lower():
            return False
        if org in ('ros2', 'ros-tooling', 'ament', 'ros', 'osrf', 'ros-infrastructure'):
            return False
        return True

    def validate_git_push(
        self,
        branch_name: str,
        repo_full_name: Optional[str] = None,
        force_with_lease: bool = False,
        force: bool = False,
    ) -> Tuple[bool, str, bool]:
        """
        Validate whether a git push operation is permitted.

        Returns:
            (is_allowed: bool, reason: str, requires_approval: bool)
        """
        if not branch_name or ':' in branch_name or branch_name.startswith('-'):
            return (
                False,
                (
                    f"Branch '{branch_name}' does not match allowed branch naming patterns "
                    "(refspec syntax ':' and leading dashes are forbidden)."
                ),
                False,
            )

        is_ext_fork = bool(repo_full_name and self.is_external_fork(repo_full_name))

        # 1. Invariant: Check base and blocked branch patterns on non-external-fork repositories.
        # External contributors often open PRs directly from their fork's 'rolling' or 'main' branch;
        # pushing to an external contributor fork is gated by maintainer approval in step 4.
        if not is_ext_fork:
            for blocked_pat in DEFAULT_BLOCKED_BRANCH_PATTERNS:
                if re.match(blocked_pat, branch_name):
                    return (
                        False,
                        f"Direct push to protected base branch '{branch_name}' is forbidden by safety policy.",
                        False,
                    )

            for blocked_pat in self.git_push.blocked_branch_patterns:
                if re.match(blocked_pat, branch_name):
                    return (
                        False,
                        f"Push to branch '{branch_name}' is blocked by configured policy.",
                        False,
                    )

        # 2. Check branch allowed patterns
        if not self.is_branch_push_allowed(branch_name, allow_distro_branch=is_ext_fork):
            return (
                False,
                f"Branch '{branch_name}' does not match allowed branch naming patterns.",
                False,
            )

        # 3. Force push rules
        if force and not force_with_lease and self.git_push.require_force_with_lease:
            return (
                False,
                "Force push without '--force-with-lease' is prohibited by safety policy.",
                False,
            )

        # 4. External fork check
        if repo_full_name and self.is_external_fork(repo_full_name):
            if self.git_push.require_approval_for_external_forks:
                return (
                    True,
                    f"Pushing to external contributor fork '{repo_full_name}' requires maintainer approval.",
                    True,
                )
            return (
                False,
                f"Repository '{repo_full_name}' is not in allowed repositories policy list.",
                False,
            )

        # 5. Check repository allowlist (empty list denies all)
        if not self.git_push.allowed_repositories:
            return (
                False,
                "Repository allowlist is empty; no repositories are permitted by policy.",
                False,
            )
        if not repo_full_name or not repo_full_name.strip():
            return (
                False,
                "Repository allowlist is enforced but target repository name is unknown or unspecified.",
                True,
            )
        if not self.is_repository_allowed(repo_full_name):
            # Also allow user's own fork if configured
            if not (self.github_username and repo_full_name.startswith(f"{self.github_username}/")):
                return (
                    False,
                    f"Repository '{repo_full_name}' is not in allowed repositories policy list.",
                    False,
                )

        return (True, "Push policy validation succeeded.", False)

    def validate_jenkins_ci(
        self,
        pr_url: str,
        active_runs_count: int = 0,
        seconds_since_last_run: Optional[float] = None,
    ) -> Tuple[bool, str, bool]:
        """
        Validate whether launching a Jenkins CI build is permitted.

        Returns:
            (is_allowed: bool, reason: str, requires_approval: bool)
        """
        if active_runs_count >= self.jenkins_ci.max_concurrent_runs_per_pr:
            return (
                False,
                f"Active CI runs ({active_runs_count}) reached maximum limit "
                f"({self.jenkins_ci.max_concurrent_runs_per_pr}) for PR {pr_url}.",
                False,
            )

        if (
            seconds_since_last_run is not None
            and seconds_since_last_run < self.jenkins_ci.cooldown_seconds
        ):
            remaining = int(self.jenkins_ci.cooldown_seconds - seconds_since_last_run)
            return (
                False,
                f"CI cooldown active for {pr_url}: {remaining}s remaining before next run.",
                False,
            )

        return (True, "CI launch policy validation succeeded.", False)

    def validate_pull_request_creation(
        self,
        repo_full_name: str,
        base_branch: str = 'rolling',
    ) -> Tuple[bool, str, bool]:
        """
        Validate pull request creation (Invariant: API creation requires maintainer approval).

        Returns:
            (is_allowed: bool, reason: str, requires_approval: bool)
        """
        if not self.is_repository_allowed(repo_full_name):
            return (
                False,
                f"Target repository '{repo_full_name}' is not in allowed repositories policy.",
                False,
            )

        # Invariant: PR creation via API always requires maintainer approval
        return (
            True,
            f"Creating PR against '{repo_full_name}' ({base_branch}) requires explicit maintainer approval.",
            True,
        )


def load_policy(config_path: Path) -> HarnessPolicy:
    """Load policy configuration from a YAML file with schema validation and legacy key support."""
    import warnings

    if not config_path.exists():
        return HarnessPolicy()

    with open(config_path, 'r', encoding='utf-8') as f:
        data = yaml.safe_load(f) or {}

    if not isinstance(data, dict):
        warnings.warn(f"Invalid policy.yaml format in {config_path}: expected a mapping.", stacklevel=2)
        return HarnessPolicy()

    known_top_keys = {
        'version',
        'identity',
        'github_username',
        'policies',
        'git',
        'jenkins',
        'pull_request',
        'server',
        'containers',
        'watch',
    }
    unknown_top = set(data.keys()) - known_top_keys
    if unknown_top:
        warnings.warn(
            f"Unknown top-level keys in {config_path}: {sorted(unknown_top)}",
            stacklevel=2,
        )

    policies_block = data.get('policies') or {}
    if isinstance(policies_block, dict):
        known_policy_keys = {
            'git_push', 'git', 'jenkins_ci', 'jenkins', 'pull_request', 'server', 'containers', 'watch',
        }
        unknown_pol = set(policies_block.keys()) - known_policy_keys
        if unknown_pol:
            warnings.warn(
                f"Unknown keys under 'policies' in {config_path}: {sorted(unknown_pol)}",
                stacklevel=2,
            )
    else:
        policies_block = {}

    git_push_data = (
        policies_block.get('git_push')
        or policies_block.get('git')
        or data.get('git')
        or {}
    )
    known_git_keys = {
        'allowed_branch_patterns',
        'blocked_branch_patterns',
        'allowed_repositories',
        'require_approval_for_external_forks',
        'require_fork_approval',
        'require_force_with_lease',
        'enforce_force_with_lease',
    }
    if isinstance(git_push_data, dict):
        unknown_git = set(git_push_data.keys()) - known_git_keys
        if unknown_git:
            warnings.warn(
                f"Unknown git_push policy keys in {config_path}: {sorted(unknown_git)}",
                stacklevel=2,
            )
    else:
        git_push_data = {}

    req_fork_approval = git_push_data.get(
        'require_approval_for_external_forks',
        git_push_data.get('require_fork_approval', True),
    )
    req_fwl = git_push_data.get(
        'require_force_with_lease',
        git_push_data.get('enforce_force_with_lease', True),
    )

    git_push_policy = GitPushPolicy(
        allowed_branch_patterns=git_push_data.get(
            'allowed_branch_patterns', list(DEFAULT_ALLOWED_BRANCH_PATTERNS)
        ),
        blocked_branch_patterns=git_push_data.get(
            'blocked_branch_patterns', list(DEFAULT_BLOCKED_BRANCH_PATTERNS)
        ),
        allowed_repositories=git_push_data.get(
            'allowed_repositories', list(DEFAULT_ALLOWED_REPOSITORIES)
        ),
        require_approval_for_external_forks=bool(req_fork_approval),
        require_force_with_lease=bool(req_fwl),
    )

    jenkins_data = (
        policies_block.get('jenkins_ci')
        or policies_block.get('jenkins')
        or data.get('jenkins')
        or {}
    )
    known_jenkins_keys = {
        'ci_server',
        'max_concurrent_runs_per_pr',
        'cooldown_seconds',
        'auto_cancel_superseded',
    }
    if isinstance(jenkins_data, dict):
        unknown_jenkins = set(jenkins_data.keys()) - known_jenkins_keys
        if unknown_jenkins:
            warnings.warn(
                f"Unknown jenkins_ci policy keys in {config_path}: {sorted(unknown_jenkins)}",
                stacklevel=2,
            )
    else:
        jenkins_data = {}

    jenkins_policy = JenkinsCIPolicy(
        ci_server=jenkins_data.get('ci_server', 'https://ci.ros2.org'),
        max_concurrent_runs_per_pr=jenkins_data.get('max_concurrent_runs_per_pr', 1),
        cooldown_seconds=jenkins_data.get('cooldown_seconds', 300),
        auto_cancel_superseded=jenkins_data.get('auto_cancel_superseded', True),
    )

    pr_data = policies_block.get('pull_request') or data.get('pull_request') or {}
    pr_policy = PullRequestPolicy(
        default_creation_mode=pr_data.get('default_creation_mode', 'web_url'),
    )

    server_data = policies_block.get('server') or data.get('server') or {}
    server_config = ServerConfig(
        host=server_data.get('host', '127.0.0.1'),
        port=server_data.get('port', 8765),
        transport=server_data.get('transport', 'streamable-http'),
        allow_hub_exec_in_session=bool(server_data.get('allow_hub_exec_in_session', True)),
        allow_session_release_tools=bool(server_data.get('allow_session_release_tools', False)),
    )

    containers_data = policies_block.get('containers') or data.get('containers') or {}
    if not isinstance(containers_data, dict):
        containers_data = {}
    raw_cpus = containers_data.get('cpus', '4')
    raw_mem = containers_data.get('memory', '8g')
    raw_pids = containers_data.get('pids_limit', 1024)
    container_policy = ContainerPolicy(
        allowed_images=list(containers_data.get('allowed_images') or []),
        cpus=str(raw_cpus) if raw_cpus is not None and str(raw_cpus).strip() else None,
        memory=str(raw_mem) if raw_mem is not None and str(raw_mem).strip() else None,
        pids_limit=int(raw_pids) if raw_pids is not None else None,
        max_concurrent_sessions=int(containers_data.get('max_concurrent_sessions', 8)),
        seccomp_unconfined=bool(containers_data.get('seccomp_unconfined', True)),
    )

    watch_data = policies_block.get('watch') or data.get('watch') or {}
    if not isinstance(watch_data, dict):
        watch_data = {}
    watch_policy = WatchPolicy(
        default_interval_seconds=int(watch_data.get('default_interval_seconds', 180)),
        min_interval_seconds=int(watch_data.get('min_interval_seconds', 30)),
        max_active_watches=int(watch_data.get('max_active_watches', 20)),
        auto_start_daemon=bool(watch_data.get('auto_start_daemon', True)),
        webhook_url=str(watch_data['webhook_url']).strip() if watch_data.get('webhook_url') else None,
        allow_remote_webhooks=bool(watch_data.get('allow_remote_webhooks', False)),
        notify_command=str(watch_data['notify_command']).strip() if watch_data.get('notify_command') else None,
        triage_command=str(watch_data['triage_command']).strip() if watch_data.get('triage_command') else None,
    )

    identity_data = data.get('identity') or {}
    return HarnessPolicy(
        github_username=identity_data.get('github_username') or data.get('github_username', ''),
        signing_key_id=identity_data.get('signing_key_id'),
        git_push=git_push_policy,
        jenkins_ci=jenkins_policy,
        pull_request=pr_policy,
        server=server_config,
        containers=container_policy,
        watch=watch_policy,
    )


def dump_default_policy_yaml() -> str:
    """Generate default policy.yaml string."""
    return """# ROS Maintainer Agent Harness - Policy Configuration
version: 1

identity:
  github_username: ""
  signing_key_id: ""

policies:
  git_push:
    allowed_branch_patterns:
      - '^[a-zA-Z0-9][a-zA-Z0-9_./-]*[a-zA-Z0-9_-]$'
      - '^[a-zA-Z0-9_-]+/[a-zA-Z0-9_-]+$'
      - '^fix/[a-zA-Z0-9_-]+$'
      - '^patch-[0-9]+$'
    blocked_branch_patterns:
      - '^(main|master|rolling|jazzy|iron|humble|galactic|foxy|kilted|lyrical|noetic)$'
    allowed_repositories:
      - 'ros2/*'
      - 'ament/*'
      - 'ros/*'
      - 'ros-tooling/*'
      - 'ros-infrastructure/*'
    require_approval_for_external_forks: true
    require_force_with_lease: true

  jenkins_ci:
    ci_server: 'https://ci.ros2.org'
    max_concurrent_runs_per_pr: 1
    cooldown_seconds: 300
    auto_cancel_superseded: true

  pull_request:
    default_creation_mode: 'web_url'

  server:
    host: '127.0.0.1'
    port: 8765
    transport: 'streamable-http'
    allow_hub_exec_in_session: true
    allow_session_release_tools: false

  containers:
    allowed_images: []
    cpus: '4'
    memory: '8g'
    pids_limit: 1024
    max_concurrent_sessions: 8
    seccomp_unconfined: true

  watch:
    default_interval_seconds: 180
    min_interval_seconds: 30
    max_active_watches: 20
    auto_start_daemon: true
    webhook_url: ''
    allow_remote_webhooks: false
    notify_command: ''
    triage_command: ''
"""
