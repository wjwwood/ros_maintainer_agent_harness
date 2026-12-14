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

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any, Dict, List, Optional, Tuple

from .approval import ApprovalManager
from .audit import format_audit_record, read_audit_records
from .devcontainer import (
    attach_to_session_opencode,
    check_token_and_environment,
    exec_in_session_container,
    get_session_attach_info,
    inspect_session_container_mounts,
    save_workspace_env_var,
    start_session_container,
    stop_session_container,
    write_devcontainer_config,
)
from .hooks import (
    evaluate_pre_tool_use,
    install_hooks_config,
)
from .instructions import write_workspace_agent_instructions
from .mcp_config import (
    get_agent_launch_info,
    install_global_mcp_config,
    write_session_mcp_configs,
)
from .rules import MaintainerRules
from .timeline import TimelineLogger
from .workspace import WorkspaceLayout
from .worktree import (
    read_session_metadata,
    SessionManager,
    write_session_metadata,
)

VALID_SESSION_STATUSES = (
    'active',
    'investigating',
    'local_tests_passing',
    'waiting_for_ci',
    'needs_review',
    'ready_to_merge',
    'blocked',
    'done',
)

_LAZY_SERVER_ATTRS = {
    'perform_create_pull_request',
    'perform_edit_pull_request',
    'perform_find_restarted_ci',
    'perform_git_push',
    'perform_launch_jenkins_ci',
    'perform_push_release',
    'perform_run_bloom_release',
    'run_server',
}

_LAZY_CI_ATTRS = {
    'CITracker',
    'JenkinsManager',
}

_LAZY_HUB_ATTRS = {
    'format_conversation_link',
    'format_session_dir_link',
    'get_next_actions',
    'get_workspace_status',
    'start_session_conversation',
}

_LAZY_SCAFFOLDER_ATTRS = {
    'scaffold_session_from_pr',
}

_LAZY_WATCH_ATTRS = {
    'WatchManagerService',
    'WatchStore',
    'get_watch_daemon_status',
    'read_watch_daemon_logs',
    'register_pr_watch',
    'run_watch_daemon_loop',
    'start_watch_daemon',
    'stop_watch_daemon',
}


def __getattr__(name: str):
    if name in _LAZY_SERVER_ATTRS:
        from . import server as _srv
        val = getattr(_srv, name)
        globals()[name] = val
        return val
    if name in _LAZY_CI_ATTRS:
        from . import ci as _ci
        val = getattr(_ci, name)
        globals()[name] = val
        return val
    if name in _LAZY_HUB_ATTRS:
        from . import hub as _hub
        val = getattr(_hub, name)
        globals()[name] = val
        return val
    if name in _LAZY_SCAFFOLDER_ATTRS:
        from . import scaffolder as _scaf
        val = getattr(_scaf, name)
        globals()[name] = val
        return val
    if name in _LAZY_WATCH_ATTRS:
        from . import watch as _watch
        val = getattr(_watch, name)
        globals()[name] = val
        return val
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _lazy(name: str):
    if name in globals():
        return globals()[name]
    return __getattr__(name)


def get_default_workspace_path() -> Path:
    env_ws = os.environ.get('ROS_MAINTAINER_WS') or os.environ.get('ROS2_MAINTAINER_WS')
    if env_ws:
        return Path(env_ws).resolve()

    # Search upward from cwd for an initialized workspace
    cwd = Path.cwd().resolve()
    curr = cwd
    while True:
        if (curr / 'config' / 'policy.yaml').exists() and (curr / 'tools').exists():
            return curr
        if curr.parent == curr:
            break
        curr = curr.parent

    # Fall back to ~/ros_maintenance_ws if it is an initialized workspace
    try:
        home_ws = (Path.home() / 'ros_maintenance_ws').resolve()
        if (home_ws / 'config' / 'policy.yaml').exists() and (home_ws / 'tools').exists():
            return home_ws
    except Exception:
        pass

    return cwd


def handle_init(args: argparse.Namespace) -> int:
    ws_path = Path(args.workspace).resolve() if args.workspace else get_default_workspace_path()
    layout = WorkspaceLayout(ws_path)

    if layout.is_initialized():
        if not (ws_path / 'AGENTS.md').exists():
            write_workspace_agent_instructions(ws_path)
        install_hooks_config(target_dir=ws_path, workspace_root=ws_path)
        print(f"Workspace already initialized at: {ws_path}")
        return 0

    layout.initialize()
    print(f"✅ Successfully initialized maintainer workspace at: {ws_path}")
    print(f"  - Config:    {layout.config_dir}")
    print(f"  - Tools:     {layout.tools_dir}")
    print(f"  - Repos:     {layout.shared_repos_dir}")
    print(f"  - Sessions:  {layout.sessions_dir}")
    print(f"  - Audit log: {layout.audit_dir}")
    print(f"  - Agent instructions: {ws_path / 'AGENTS.md'} (+ CLAUDE.md)")
    return 0


def handle_doctor(args: argparse.Namespace) -> int:
    ws_path = Path(args.workspace).resolve() if args.workspace else get_default_workspace_path()
    report = check_token_and_environment(ws_path)

    if getattr(args, 'json', False):
        print(json.dumps(report, indent=2))
        return 0 if report['ready'] else 1

    print(f"=== ROS Maintainer Harness Doctor ({report['workspace_root']}) ===")
    ws_icon = '✅' if report['workspace_initialized'] else '❌'
    rt_icon = '✅' if report['container_runtime'] else '❌'
    tok_icon = '✅' if report['container_token_configured'] else '⚠️ '
    host_icon = '✅' if report['host_token_configured'] else '⚠️ '
    mcp_icon = '✅' if report['global_mcp_configured'] else '⚠️ '

    eng = report.get('engine', {})
    gw = report.get('gateway_service', {})
    wd = report.get('watch_daemon', {})
    hub = report.get('hub', {})
    oc = report.get('opencode', {})

    eng_icon = '✅' if eng.get('reachable') and not eng.get('arch_mismatch') else '⚠️ '
    gw_icon = '✅' if gw.get('running') and gw.get('version_matches_host') else '⚠️ '
    wd_active = bool(wd.get('watch_runner_active'))
    wd_count = int(wd.get('active_watches', 0))
    wd_icon = '✅' if wd_active else ('ℹ️ ' if wd_count == 0 else '⚠️ ')
    wd_mode = (
        'gateway'
        if wd.get('gateway_running')
        else ('daemon' if wd.get('running') else 'idle')
    )
    hub_icon = '✅' if hub.get('running') and hub.get('mounts_verified') else '⚠️ '
    oc_icon = '✅' if oc.get('installed') and oc.get('llm_credential_configured') else '⚠️ '

    print(
        f"  {ws_icon} Workspace initialized:       "
        f"{report['workspace_initialized']} (v{report.get('host_version', '0.1.0')})"
    )
    print(f"  {rt_icon} Container runtime:           {report['container_runtime'] or 'NOT FOUND'}")
    print(
        f"  {eng_icon} Container engine:            "
        f"{eng.get('kind', 'unknown')} (reachable: {eng.get('reachable')}, "
        f"host_arch: {eng.get('host_arch')}, engine_arch: {eng.get('engine_arch')})"
    )
    print(
        f"  {gw_icon} Gateway launch service:      "
        f"running={gw.get('running')} ({gw.get('bind_host')}:{gw.get('port')}, "
        f"reachable_from_hub={gw.get('reachable_from_hub')})"
    )
    print(
        f"  {wd_icon} PR/CI watch runner:          "
        f"mode={wd_mode}, active_watches={wd_count}"
    )
    print(
        f"  {hub_icon} Hub container:               "
        f"image={hub.get('image_present')}, running={hub.get('running')}, "
        f"mounts_verified={hub.get('mounts_verified')}"
    )
    print(
        f"  {oc_icon} OpenCode & LLM credentials:  "
        f"installed={oc.get('installed')} ({oc.get('version') or 'N/A'}), "
        f"llm_key={oc.get('llm_credential_configured')}"
    )
    print(
        f"  {tok_icon} Container GitHub token:      "
        f"{report['container_token_configured']} (mode: {report['container_token_mode']})"
    )
    host_src = report.get('host_auth_source') or ('unknown' if report['host_token_configured'] else 'none')
    host_err_note = (
        f", gh_error={report['gh_auth_error']}"
        if report.get('gh_auth_error') and not report['host_token_configured']
        else ''
    )
    print(
        f"  {host_icon} Host GitHub auth detected:   "
        f"{report['host_token_configured']} (source: {host_src}{host_err_note})"
    )
    print(f"  {mcp_icon} Global MCP config installed: {report['global_mcp_configured']}")

    if report['warnings']:
        print("\nWarnings:")
        for w in report['warnings']:
            print(f"  ⚠️  {w}")

    if report['recommendations']:
        print("\nRecommended Actions:")
        for r in report['recommendations']:
            print(f"  -> {r}")

    if report['ready']:
        print("\n✅ Environment is ready for containerized session execution.")
        return 0
    else:
        print("\n❌ Action required before starting agent sessions (see recommendations above).")
        return 1


def handle_token_setup(args: argparse.Namespace) -> int:
    ws_path = Path(args.workspace).resolve() if args.workspace else get_default_workspace_path()
    layout = WorkspaceLayout(ws_path)
    if not layout.is_initialized():
        layout.initialize()

    updated = False
    if args.no_token:
        env_file = save_workspace_env_var(ws_path, 'ROS_CONTAINER_GITHUB_TOKEN', 'none')
        print(f"✅ Configured explicit unauthenticated container mode (ROS_CONTAINER_GITHUB_TOKEN=none) in {env_file}")
        updated = True
    elif args.container_token:
        env_file = save_workspace_env_var(ws_path, 'ROS_CONTAINER_GITHUB_TOKEN', args.container_token.strip())
        print(f"✅ Saved read-only container token (ROS_CONTAINER_GITHUB_TOKEN) to {env_file} (mode 0600)")
        updated = True

    if args.host_token:
        env_file = save_workspace_env_var(ws_path, 'ROS_HOST_GITHUB_TOKEN', args.host_token.strip())
        print(f"✅ Saved host token (ROS_HOST_GITHUB_TOKEN) to {env_file} (mode 0600)")
        updated = True

    llm_key_arg = getattr(args, 'llm_key', None)
    if llm_key_arg:
        if '=' not in llm_key_arg:
            print("Error: --llm-key must be formatted as KEY=VALUE (e.g. ANTHROPIC_API_KEY=sk-...).", file=sys.stderr)
            return 1
        k, v = llm_key_arg.split('=', 1)
        k = k.strip()
        v = v.strip()
        env_file = save_workspace_env_var(ws_path, k, v)
        print(f"✅ Saved LLM credential ({k}) to {env_file} (mode 0600)")
        updated = True

    if not updated:
        print(
            "Error: Provide `--container-token <TOKEN>`, `--no-token`, `--host-token <TOKEN>`, "
            "or `--llm-key KEY=VALUE`.",
            file=sys.stderr,
        )
        return 1

    return 0


def handle_mcp_install(args: argparse.Namespace) -> int:
    ws_path = Path(args.workspace).resolve() if args.workspace else get_default_workspace_path()
    layout = WorkspaceLayout(ws_path)
    if not layout.is_initialized():
        layout.initialize()

    if args.target == 'all':
        targets = ['gemini', 'claude']
    else:
        targets = [args.target or 'gemini']

    written = install_global_mcp_config(
        workspace_path=ws_path,
        transport=args.transport or 'stdio',
        host=args.host or '127.0.0.1',
        port=args.port or 8765,
        targets=targets,
    )
    hook_written = install_hooks_config(
        target_dir=ws_path,
        workspace_root=ws_path,
        include_global=bool(getattr(args, 'global_hooks', False)),
    )
    print(f"✅ Registered ros-maintainer-harness MCP server for workspace '{ws_path}':")
    for target_name, path in written.items():
        print(f"  - {target_name:<8} -> {path}")
    print("✅ Installed PreToolUse container routing hooks:")
    for hook_name, path in hook_written.items():
        print(f"  - {hook_name:<12} -> {path}")
    return 0


def handle_session_create(args: argparse.Namespace) -> int:
    ws_path = Path(args.workspace).resolve() if args.workspace else get_default_workspace_path()
    layout = WorkspaceLayout(ws_path)
    if not layout.is_initialized():
        layout.initialize()

    mgr = SessionManager(layout)
    session = mgr.create_session(
        session_id=args.session_id,
        topic=args.topic,
        distro=args.distro or 'rolling',
        custom_image=args.image,
    )
    print(f"✅ Created session '{args.session_id}' (distro: {session.distro}) at: {session.session_dir}")
    if session.devcontainer_path:
        print(f"  - Devcontainer: {session.devcontainer_path}")

    if args.repo and args.branch:
        repo_path = Path(args.repo).resolve()
        if not repo_path.exists():
            print(f"Error: Repository path '{repo_path}' does not exist.", file=sys.stderr)
            return 1

        wt_path = mgr.attach_worktree(
            session_id=args.session_id,
            repo_dir=repo_path,
            branch_name=args.branch,
            base_ref=args.base or 'HEAD',
        )
        print(f"  - Attached worktree: {wt_path} (branch: {args.branch})")

    return 0


def handle_session_devcontainer(args: argparse.Namespace) -> int:
    ws_path = Path(args.workspace).resolve() if args.workspace else get_default_workspace_path()
    layout = WorkspaceLayout(ws_path)
    mgr = SessionManager(layout)

    if not mgr.session_exists(args.session_id):
        print(f"Error: Session '{args.session_id}' does not exist.", file=sys.stderr)
        return 1

    session_dir = mgr.get_session_dir(args.session_id)
    writable_shared = bool(getattr(args, 'writable_shared_repos', False))
    config_file = write_devcontainer_config(
        session_dir=session_dir,
        workspace_root=layout.root,
        distro=args.distro or 'rolling',
        custom_image=args.image,
        writable_shared_repos=writable_shared,
    )
    print(f"✅ Generated .devcontainer configuration at: {config_file}")
    return 0


def handle_session_list(args: argparse.Namespace) -> int:
    ws_path = Path(args.workspace).resolve() if args.workspace else get_default_workspace_path()
    layout = WorkspaceLayout(ws_path)
    mgr = SessionManager(layout)
    sessions = mgr.list_sessions()

    if not sessions:
        print(f"No active sessions found in workspace: {ws_path}")
        return 0

    print(f"\nActive Sessions in {ws_path}:")
    print("=" * 70)
    for s in sessions:
        print(f"📁 Session: {s.session_id}")
        print(f"   Directory: {s.session_dir}")
        if s.active_branches:
            for repo, branch in s.active_branches.items():
                print(f"   * {repo} -> branch: {branch}")
        else:
            print("   * No worktrees attached yet")
        print("-" * 70)
    return 0


def handle_session_prune(args: argparse.Namespace) -> int:
    ws_path = Path(args.workspace).resolve() if args.workspace else get_default_workspace_path()
    layout = WorkspaceLayout(ws_path)
    mgr = SessionManager(layout)

    if not mgr.session_exists(args.session_id):
        print(f"Error: Session '{args.session_id}' does not exist.", file=sys.stderr)
        return 1

    session_dir = mgr.get_session_dir(args.session_id)
    success = mgr.prune_session(args.session_id, force=args.force)
    if success:
        print(f"✅ Successfully pruned session '{args.session_id}'.")
        return 0
    else:
        if session_dir.exists():
            print(
                f"Error: Failed to completely prune session '{args.session_id}': "
                f"'{session_dir}' still exists (root-owned container artifacts could not be removed).",
                file=sys.stderr,
            )
        else:
            print(f"Failed to prune session '{args.session_id}'.", file=sys.stderr)
        return 1


def handle_session_launch(args: argparse.Namespace) -> int:
    ws_path = Path(args.workspace).resolve() if args.workspace else get_default_workspace_path()
    layout = WorkspaceLayout(ws_path)
    mgr = SessionManager(layout)

    if not mgr.session_exists(args.session_id):
        print(f"Error: Session '{args.session_id}' does not exist.", file=sys.stderr)
        return 1

    session_dir = mgr.get_session_dir(args.session_id)
    info = mgr.get_session_info(args.session_id)
    distro = info.distro if info else 'rolling'

    # Ensure MCP configs exist
    write_session_mcp_configs(
        session_dir=session_dir,
        workspace_path=layout.root,
        transport=args.transport or 'stdio',
    )

    agent_name = args.agent or 'claude'
    launch_info = get_agent_launch_info(
        session_id=args.session_id,
        session_dir=session_dir,
        workspace_path=layout.root,
        distro=distro,
        agent=agent_name,
    )

    if args.dry_run or args.print_env:
        print(f"🚀 Launch configuration for session '{args.session_id}':")
        print(f"  - Agent:     {launch_info['agent']}")
        print(f"  - Directory: {launch_info['session_dir']}")
        print(f"  - Command:   {' '.join(launch_info['command'])}")
        print("  - Environment:")
        for k, v in launch_info['environment'].items():
            print(f"      {k}={v}")
        return 0

    print(f"🚀 Launching agent '{agent_name}' in session '{args.session_id}'...")
    env = os.environ.copy()
    env.update(launch_info['environment'])

    try:
        res = subprocess.run(launch_info['command'], cwd=str(session_dir), env=env)
        return res.returncode
    except FileNotFoundError:
        print(f"Error: Executable for agent '{agent_name}' not found on PATH.", file=sys.stderr)
        print("Run with --dry-run to inspect the command line and environment variables.", file=sys.stderr)
        return 1


def handle_session_mcp_config(args: argparse.Namespace) -> int:
    ws_path = Path(args.workspace).resolve() if args.workspace else get_default_workspace_path()
    layout = WorkspaceLayout(ws_path)
    mgr = SessionManager(layout)

    if not mgr.session_exists(args.session_id):
        print(f"Error: Session '{args.session_id}' does not exist.", file=sys.stderr)
        return 1

    session_dir = mgr.get_session_dir(args.session_id)
    written = write_session_mcp_configs(
        session_dir=session_dir,
        workspace_path=layout.root,
        transport=args.transport or 'stdio',
        host=args.host or '127.0.0.1',
        port=args.port or 8765,
    )

    print(f"✅ Generated MCP client configuration files in session '{args.session_id}':")
    for fmt, p in written.items():
        print(f"  - {fmt:<8} -> {p}")
    return 0


def handle_session_from_pr(args: argparse.Namespace) -> int:
    scaffold_session_from_pr = _lazy('scaffold_session_from_pr')

    ws_path = Path(args.workspace).resolve() if args.workspace else get_default_workspace_path()
    layout = WorkspaceLayout(ws_path)

    print(f"🔍 Harvesting Pull Request metadata for '{args.pr_ref}'...")
    try:
        res = scaffold_session_from_pr(
            workspace=layout,
            pr_ref=args.pr_ref,
            session_id=args.session_id,
            distro=args.distro,
        )
    except Exception as e:
        print(f"Error scaffolding session from PR: {e}", file=sys.stderr)
        return 1

    print(f"✅ Successfully scaffolded session '{res.session_id}':")
    print(f"  - PR:         {res.pr_metadata.title} ({res.pr_metadata.url})")
    print(f"  - Target:     {res.distro} (base: {res.pr_metadata.base_ref})")
    print(f"  - Directory:  {res.session_dir}")
    print(f"  - Worktree:   {res.worktree_path}")
    print(f"  - Task File:  {res.task_file}")
    print(f"  - Timeline:   {res.timeline_path}")

    env_report = check_token_and_environment(layout.root)
    if not env_report['container_token_configured']:
        print(
            "\n⚠️  Note: ROS_CONTAINER_GITHUB_TOKEN is not configured yet.\n"
            "   Before starting the session container, run:\n"
            "     ros-maintainer-harness token-setup --container-token <READONLY_PAT>\n"
            "   or opt into unauthenticated container mode:\n"
            "     ros-maintainer-harness token-setup --no-token"
        )

    if args.launch:
        launch_args = argparse.Namespace(
            workspace=str(layout.root),
            session_id=res.session_id,
            agent=args.launch,
            transport=None,
            dry_run=False,
            print_env=False,
        )
        return handle_session_launch(launch_args)

    return 0


def handle_session_up(args: argparse.Namespace) -> int:
    ws_path = Path(args.workspace).resolve() if args.workspace else get_default_workspace_path()
    layout = WorkspaceLayout(ws_path)
    mgr = SessionManager(layout)

    if not mgr.session_exists(args.session_id):
        print(f"Error: Session '{args.session_id}' does not exist.", file=sys.stderr)
        return 1

    session_dir = mgr.get_session_dir(args.session_id)
    info = mgr.get_session_info(args.session_id)
    distro = args.distro or (info.distro if info and info.distro else 'rolling')
    writable_shared = getattr(args, 'writable_shared_repos', None)

    print(f"🐳 Starting sandbox container for session '{args.session_id}' (distro: {distro})...")
    res = start_session_container(
        session_id=args.session_id,
        session_dir=session_dir,
        workspace_root=layout.root,
        distro=distro,
        custom_image=args.image,
        writable_shared_repos=writable_shared,
    )
    if not res.get('success'):
        print(f"Error starting container: {res.get('error')}", file=sys.stderr)
        return 1

    mode_str = 'writable shared_repos' if res.get('writable_shared_repos') else 'read-only shared_repos'
    print(f"✅ Container '{res.get('container_name')}' is {res.get('status')} ({res.get('runtime')}, {mode_str}).")
    return 0


def handle_session_exec(args: argparse.Namespace) -> int:
    cmd_parts = list(args.exec_command or [])
    workdir = args.workdir or '/workspace'
    timeout = args.timeout or 600
    no_auto_start = bool(args.no_auto_start)
    ws_override = args.workspace

    while cmd_parts and cmd_parts[0] != '--' and cmd_parts[0].startswith('-'):
        opt = cmd_parts.pop(0)
        if opt in ('-d', '--workdir') and cmd_parts:
            workdir = cmd_parts.pop(0)
        elif opt.startswith('--workdir='):
            workdir = opt.split('=', 1)[1]
        elif opt in ('-w', '--workspace') and cmd_parts:
            ws_override = cmd_parts.pop(0)
        elif opt.startswith('--workspace='):
            ws_override = opt.split('=', 1)[1]
        elif opt == '--timeout' and cmd_parts:
            timeout = int(cmd_parts.pop(0))
        elif opt.startswith('--timeout='):
            timeout = int(opt.split('=', 1)[1])
        elif opt == '--no-auto-start':
            no_auto_start = True
        else:
            cmd_parts.insert(0, opt)
            break

    ws_path = Path(ws_override).resolve() if ws_override else get_default_workspace_path()
    layout = WorkspaceLayout(ws_path)
    mgr = SessionManager(layout)

    if not mgr.session_exists(args.session_id):
        print(f"Error: Session '{args.session_id}' does not exist.", file=sys.stderr)
        return 1

    if cmd_parts and cmd_parts[0] == '--':
        cmd_parts = cmd_parts[1:]
    if not cmd_parts:
        print("Error: Provide a command to execute inside the session container.", file=sys.stderr)
        return 1

    command_str = ' '.join(cmd_parts) if len(cmd_parts) > 1 else cmd_parts[0]
    session_dir = mgr.get_session_dir(args.session_id)
    info = mgr.get_session_info(args.session_id)
    distro = info.distro if info and info.distro else 'rolling'

    res = exec_in_session_container(
        session_id=args.session_id,
        command=command_str,
        workdir=workdir,
        timeout=timeout,
        auto_start=not no_auto_start,
        session_dir=session_dir,
        workspace_root=layout.root,
        distro=distro,
    )
    if res.get('stdout'):
        sys.stdout.write(res['stdout'])
    if res.get('stderr'):
        sys.stderr.write(res['stderr'])
    return int(res.get('returncode', 0 if res.get('success') else 1))


def handle_session_down(args: argparse.Namespace) -> int:
    res = stop_session_container(session_id=args.session_id)
    if res.get('success'):
        print(f"✅ Stopped and removed container '{res.get('container_name')}'.")
        return 0
    else:
        print(f"Error stopping container: {res.get('error') or res.get('output')}", file=sys.stderr)
        return 1


def handle_session_inspect_mounts(args: argparse.Namespace) -> int:
    ws_path = Path(args.workspace).resolve() if args.workspace else get_default_workspace_path()
    layout = WorkspaceLayout(ws_path)
    mgr = SessionManager(layout)
    session_dir = mgr.get_session_dir(args.session_id) if mgr.session_exists(args.session_id) else None

    report = inspect_session_container_mounts(
        session_id=args.session_id,
        workspace_root=ws_path,
        session_dir=session_dir,
    )
    if getattr(args, 'json', False):
        print(json.dumps(report, indent=2))
    else:
        if report['verified']:
            print(
                f"✅ Container '{report['container_name']}' mounts verified against expected session spec "
                f"({len(report['actual_mounts'])} mount(s))."
            )
        else:
            print(
                f"❌ Container '{report['container_name']}' mount verification failed:",
                file=sys.stderr,
            )
            for drift in report.get('drifts', []):
                print(f"  - {drift}", file=sys.stderr)
    return 0 if report['verified'] else 1


def handle_session_attach_info(args: argparse.Namespace) -> int:
    ws_path = Path(args.workspace).resolve() if args.workspace else get_default_workspace_path()
    layout = WorkspaceLayout(ws_path)
    mgr = SessionManager(layout)
    if not mgr.session_exists(args.session_id):
        print(f"Error: Session '{args.session_id}' does not exist.", file=sys.stderr)
        return 1

    session_dir = mgr.get_session_dir(args.session_id)
    info = get_session_attach_info(
        session_id=args.session_id,
        workspace_root=ws_path,
        session_dir=session_dir,
    )
    if getattr(args, 'json', False):
        print(json.dumps(info, indent=2))
    else:
        print(f"🔗 OpenCode Attach Info for Session '{args.session_id}':")
        print(f"  - Container:        {info['container_name']} (running={info['container_running']})")
        print(f"  - Agent running:    {info['agent_running']}")
        print(f"  - URL:              {info.get('url') or 'N/A'}")
        print(f"  - OpenCode Session: {info.get('opencode_session_id') or 'N/A'}")
        print(f"  - Password env:     {info.get('password_env_var')} (configured={info.get('password_configured')})")
        print(f"  - Attach command:   {info.get('attach_command')}")
    return 0


def handle_session_attach(args: argparse.Namespace) -> int:
    ws_path = Path(args.workspace).resolve() if args.workspace else get_default_workspace_path()
    res = attach_to_session_opencode(session_id=args.session_id, workspace_root=ws_path)
    if not res.get('success') and res.get('error'):
        print(f"❌ {res['error']}", file=sys.stderr)
    return 0 if res.get('success') else 1


def handle_session_migrate_worktrees(args: argparse.Namespace) -> int:
    ws_path = Path(args.workspace).resolve() if args.workspace else get_default_workspace_path()
    layout = WorkspaceLayout(ws_path)
    mgr = SessionManager(layout)

    if getattr(args, 'all_sessions', False):
        target_ids = [s.session_id for s in mgr.list_sessions()]
    elif getattr(args, 'session_id', None):
        if not mgr.session_exists(args.session_id):
            print(f"Error: Session '{args.session_id}' does not exist.", file=sys.stderr)
            return 1
        target_ids = [args.session_id]
    else:
        print("Error: Specify a <session_id> or pass --all.", file=sys.stderr)
        return 1

    migrated_map = {}
    for sid in target_ids:
        paths = mgr.migrate_legacy_worktrees(sid)
        migrated_map[sid] = [p.name for p in paths]

    if getattr(args, 'json', False):
        print(json.dumps({'migrated': migrated_map}, indent=2))
    else:
        total = sum(len(v) for v in migrated_map.values())
        if total == 0:
            print("✅ No legacy linked Git worktrees required migration.")
        else:
            for sid, repos in migrated_map.items():
                if repos:
                    print(f"✅ Migrated session '{sid}': {', '.join(repos)}")
    return 0


def handle_hub(args: argparse.Namespace) -> int:
    from .hub_container import (
        attach_to_hub_opencode,
        build_hub_image,
        DEFAULT_HUB_OPENCODE_PORT,
        get_hub_container_logs,
        get_hub_container_status,
        inspect_hub_container_mounts,
        restart_hub_container,
        run_hub_shell,
        start_hub_container,
        stop_hub_container,
    )

    ws_path = Path(args.workspace).resolve() if args.workspace else get_default_workspace_path()
    layout = WorkspaceLayout(ws_path)
    action = getattr(args, 'hub_action', None)

    if action == 'build':
        source_repo = Path(args.source_repo).resolve() if getattr(args, 'source_repo', None) else None
        res = build_hub_image(
            source_repo=source_repo,
            tag=getattr(args, 'tag', None) or 'ros-maintainer-harness-hub:latest',
            no_cache=bool(getattr(args, 'no_cache', False)),
            platform=getattr(args, 'platform', None),
        )
        if getattr(args, 'json', False):
            print(json.dumps(res, indent=2))
        else:
            if res.get('success'):
                print(
                    f"✅ Built Hub image '{res.get('image')}' "
                    f"(tagged '{res.get('version_tag')}')."
                )
            else:
                print(f"❌ Hub image build failed: {res.get('error')}", file=sys.stderr)
        return 0 if res.get('success') else 1

    elif action == 'start':
        if not layout.is_initialized():
            layout.initialize()
        res = start_hub_container(
            workspace_root=ws_path,
            custom_image=getattr(args, 'image', None),
            port=int(getattr(args, 'port', DEFAULT_HUB_OPENCODE_PORT) or DEFAULT_HUB_OPENCODE_PORT),
            start_gateway=bool(getattr(args, 'start_gateway', False)),
        )
        if getattr(args, 'json', False):
            print(json.dumps(res, indent=2))
        else:
            if res.get('success'):
                print(
                    f"✅ Hub container '{res.get('container_name')}' is {res.get('status')} "
                    f"(OpenCode: {res.get('opencode_url')})."
                )
            else:
                print(f"❌ Failed to start Hub container: {res.get('error')}", file=sys.stderr)
        return 0 if res.get('success') else 1

    elif action == 'stop':
        res = stop_hub_container(workspace_root=ws_path)
        if getattr(args, 'json', False):
            print(json.dumps(res, indent=2))
        else:
            if res.get('success'):
                print(f"✅ Stopped and removed Hub container '{res.get('container_name')}'.")
            else:
                print(f"❌ Failed to stop Hub container: {res.get('error') or res.get('output')}", file=sys.stderr)
        return 0 if res.get('success') else 1

    elif action == 'restart':
        if not layout.is_initialized():
            layout.initialize()
        res = restart_hub_container(
            workspace_root=ws_path,
            custom_image=getattr(args, 'image', None),
            port=int(getattr(args, 'port', DEFAULT_HUB_OPENCODE_PORT) or DEFAULT_HUB_OPENCODE_PORT),
            start_gateway=bool(getattr(args, 'start_gateway', False)),
        )
        if getattr(args, 'json', False):
            print(json.dumps(res, indent=2))
        else:
            if res.get('success'):
                print(
                    f"✅ Restarted Hub container '{res.get('container_name')}' "
                    f"(OpenCode: {res.get('opencode_url')})."
                )
            else:
                print(f"❌ Failed to restart Hub container: {res.get('error')}", file=sys.stderr)
        return 0 if res.get('success') else 1

    elif action == 'status':
        res = get_hub_container_status(workspace_root=ws_path)
        if getattr(args, 'json', False):
            print(json.dumps(res, indent=2))
        else:
            icon = '🟢' if res.get('running') else '⚪'
            print(f"{icon} Hub Container: {res.get('container_name')} (running={res.get('running')})")
            print(
                f"  - Image:            {res.get('image')} "
                f"(v{res.get('image_version') or 'unknown'}, sha={res.get('image_git_sha') or 'unknown'})"
            )
            print(f"  - Host version:     v{res.get('host_version')}")
            print(f"  - Gateway reachable:{res.get('gateway_reachable_from_hub')}")
            print(f"  - Mounts verified:  {res.get('mounts_verified')}")
            if res.get('version_mismatch_warning'):
                print(f"  ⚠️  {res['version_mismatch_warning']}")
            for d in res.get('drifts', []):
                print(f"  ❌ Drift: {d}")
        return 0 if res.get('running') and res.get('mounts_verified') else 1

    elif action == 'logs':
        res = get_hub_container_logs(
            tail=int(getattr(args, 'lines', 100) or 100),
            follow=bool(getattr(args, 'follow', False)),
        )
        if res.get('logs'):
            sys.stdout.write(res['logs'])
        elif res.get('error'):
            print(res['error'], file=sys.stderr)
        return 0 if res.get('success') else 1

    elif action == 'shell':
        res = run_hub_shell(command=getattr(args, 'command_str', None))
        if res.get('stdout'):
            sys.stdout.write(res['stdout'])
        if res.get('stderr'):
            sys.stderr.write(res['stderr'])
        return int(res.get('returncode', 0 if res.get('success') else 1))

    elif action == 'attach':
        res = attach_to_hub_opencode(workspace_root=ws_path)
        if not res.get('success') and res.get('error'):
            print(f"❌ {res['error']}", file=sys.stderr)
        return 0 if res.get('success') else 1

    elif action == 'inspect-mounts':
        report = inspect_hub_container_mounts(workspace_root=ws_path)
        if getattr(args, 'json', False):
            print(json.dumps(report, indent=2))
        else:
            if report['verified']:
                print(
                    f"✅ Hub container '{report['container_name']}' mounts verified against expected spec "
                    f"({len(report['actual_mounts'])} mount(s))."
                )
            else:
                print(f"❌ Hub container '{report['container_name']}' mount verification failed:", file=sys.stderr)
                for drift in report.get('drifts', []):
                    print(f"  - {drift}", file=sys.stderr)
        return 0 if report['verified'] else 1

    print("Run `ros-maintainer-harness hub --help` for hub commands.")
    return 0


def handle_redeploy(args: argparse.Namespace) -> int:
    from .hub_container import redeploy_snapshot

    ws_path = Path(args.workspace).resolve() if args.workspace else get_default_workspace_path()
    source_repo = Path(args.source_repo).resolve() if getattr(args, 'source_repo', None) else None
    res = redeploy_snapshot(
        workspace_root=ws_path,
        source_repo=source_repo,
        allow_dirty=bool(getattr(args, 'allow_dirty', False)),
        also_host=bool(getattr(args, 'also_host', False)),
    )
    if getattr(args, 'json', False):
        print(json.dumps(res, indent=2))
    else:
        if res.get('success'):
            old_v = res.get('old_versions', {})
            new_v = res.get('new_versions', {})
            print(
                f"✅ Redeployed harness snapshot {new_v.get('version')} ({new_v.get('git_sha')}) "
                f"[image: {new_v.get('version_tag')}]"
            )
            print(
                f"  - Previous versions: host={old_v.get('host')}, "
                f"gateway={old_v.get('gateway')}, hub={old_v.get('hub')}"
            )
            print(f"  - Host non-editable install updated: {new_v.get('host_installed')}")
            print("  - Active session containers were left untouched.")
        else:
            print(f"❌ Redeploy failed: {res.get('error')}", file=sys.stderr)
    return 0 if res.get('success') else 1


def handle_session_start_conversation(args: argparse.Namespace) -> int:
    start_session_conversation = _lazy('start_session_conversation')

    ws_path = Path(args.workspace).resolve() if args.workspace else get_default_workspace_path()
    layout = WorkspaceLayout(ws_path)

    try:
        res = start_session_conversation(
            workspace=layout,
            pr_ref=args.pr,
            session_id=args.session_id,
            distro=args.distro,
            extra_instructions=args.instructions,
            hub_conversation_id=args.hub_conversation_id,
            mode=args.mode,
            model=args.model,
        )
    except Exception as e:
        print(f"Error starting session conversation: {e}", file=sys.stderr)
        return 1

    print(f"✅ Prepared dedicated task conversation for session '{res['session_id']}'")
    print(f"  - Session dir:   {res['session_dir']}")
    print(f"  - Launch method: {res['launch_method']}")
    if res.get('conversation_id'):
        print(f"  - Conversation:  {res['conversation_link']}")
    if args.mode == 'prompt_only':
        print("\n--- Task Prompt ---")
        print(res['task_prompt'])
    return 0


def handle_session_status(args: argparse.Namespace) -> int:
    format_conversation_link = _lazy('format_conversation_link')
    format_session_dir_link = _lazy('format_session_dir_link')

    ws_path = Path(args.workspace).resolve() if args.workspace else get_default_workspace_path()
    layout = WorkspaceLayout(ws_path)
    mgr = SessionManager(layout)

    if not mgr.session_exists(args.session_id):
        print(f"Error: Session '{args.session_id}' does not exist.", file=sys.stderr)
        return 1

    session_dir = mgr.get_session_dir(args.session_id)
    updates = {}
    if args.set_status:
        updates['status'] = args.set_status
    if args.conversation_id:
        updates['conversation_id'] = args.conversation_id
    if args.hub_conversation_id:
        updates['hub_conversation_id'] = args.hub_conversation_id
    if args.topic:
        updates['topic'] = args.topic

    if updates:
        meta = write_session_metadata(session_dir, updates)
    else:
        meta = read_session_metadata(session_dir)

    if args.message or args.milestone:
        tl = TimelineLogger(args.session_id, session_dir, layout.audit_log_path)
        tl.log_status(message=args.message or f"Updated status to '{args.set_status}'.", milestone=args.milestone)

    conv_link = format_conversation_link(args.session_id, meta.get('conversation_id'))
    dir_link = format_session_dir_link(args.session_id, session_dir)
    print(f"📁 Session Status: {args.session_id}")
    print(f"  - Status:       {meta.get('status')}")
    print(f"  - Distro:       {meta.get('distro')}")
    print(f"  - Directory:    {dir_link}")
    print(f"  - Topic/Title:  {meta.get('topic') or meta.get('pr_title') or 'N/A'}")
    print(f"  - PR:           {meta.get('pr_ref') or meta.get('pr_url') or 'N/A'}")
    print(f"  - Conversation: {conv_link or 'Not linked'}")
    print(f"  - Hub Conv ID:  {meta.get('hub_conversation_id') or 'N/A'}")
    return 0


def handle_status(args: argparse.Namespace) -> int:
    get_workspace_status = _lazy('get_workspace_status')

    ws_path = Path(args.workspace).resolve() if args.workspace else get_default_workspace_path()
    layout = WorkspaceLayout(ws_path)
    status = get_workspace_status(layout, check_containers=not args.no_containers)

    if args.json:
        print(json.dumps(status, indent=2))
        return 0

    summary = status['summary']
    print(f"=== ROS Maintainer Hub Status ({status['workspace_root']}) ===")
    print(
        f"Sessions: {summary['total_sessions']} | "
        f"Running Containers: {summary['running_containers']} | "
        f"Pending Approvals: {summary['pending_approvals']} | "
        f"Active CI: {summary['active_ci_runs']} | "
        f"Active Watches: {summary.get('active_watches', 0)}"
    )
    print("=" * 72)

    if not status['sessions']:
        print("No active sessions.")
    else:
        for s in status['sessions']:
            c_str = '🟢 running' if s['container_running'] else '⚪ stopped'
            conv_str = s.get('conversation_link') or 'none'
            dir_str = s.get('session_dir_link') or s.get('session_dir')
            print(f"📁 {s['session_id']} [{s['status']}] (distro: {s['distro']}, container: {c_str})")
            if s.get('pr_ref') or s.get('topic'):
                print(f"   PR/Topic:     {s.get('pr_ref') or ''} {s.get('topic') or ''}".strip())
            print(f"   Directory:    {dir_str}")
            print(f"   Conversation: {conv_str}")
            if s.get('latest_milestone'):
                print(f"   Milestone:    {s['latest_milestone']}")
            if s.get('latest_ci_run'):
                ci = s['latest_ci_run']
                print(f"   Latest CI:    [{ci.get('status')}] {ci.get('job_url')}")
            if s.get('pending_approvals'):
                print(f"   Approvals:    {len(s['pending_approvals'])} pending")
            if s.get('watches'):
                w_labels = ', '.join(
                    f"{w.get('watch_id')} ({w.get('owner')}/{w.get('repo')}#{w.get('pr_number')}, "
                    f"every {w.get('interval_seconds')}s)"
                    for w in s['watches']
                )
                print(f"   Watches:      {w_labels}")
            print("-" * 72)

    return 0


def handle_next(args: argparse.Namespace) -> int:
    get_next_actions = _lazy('get_next_actions')

    ws_path = Path(args.workspace).resolve() if args.workspace else get_default_workspace_path()
    layout = WorkspaceLayout(ws_path)
    res = get_next_actions(
        workspace=layout,
        repos=args.repo,
        include_github_prs=not args.no_github,
        limit_prs=args.limit,
    )

    if args.json:
        print(json.dumps(res, indent=2))
        return 0

    print(f"=== Recommended Next Actions ({res['workspace_root']}) ===")
    if not res['actions']:
        print("No pending actions or open PRs found.")
        return 0

    for idx, act in enumerate(res['actions'], 1):
        print(f"{idx}. [{act['priority']}] {act['title']}")
        if act.get('details'):
            print(f"   Details: {act['details']}")
        if act.get('suggested_command'):
            print(f"   Command: {act['suggested_command']}")
    return 0


def handle_rules(args: argparse.Namespace) -> int:
    ws_path = Path(args.workspace).resolve() if args.workspace else get_default_workspace_path()
    layout = WorkspaceLayout(ws_path)
    rules = MaintainerRules(layout.rules_path)

    if args.rules_action == 'show':
        print(rules.load_content())
        return 0
    elif args.rules_action == 'add':
        if not args.category or not args.rule:
            print("Error: Must provide category and rule text.", file=sys.stderr)
            return 1
        rules.record_preference(args.category, args.rule)
        print(f"✅ Added rule to category '{args.category}': {args.rule}")
        return 0

    return 0


def handle_serve(args: argparse.Namespace) -> int:
    run_server = _lazy('run_server')

    ws_path = Path(args.workspace).resolve() if args.workspace else get_default_workspace_path()
    layout = WorkspaceLayout(ws_path)
    if not layout.is_initialized():
        layout.initialize()

    policy = layout.get_policy()
    transport = args.transport or policy.server.transport or 'stdio'
    host = args.host or policy.server.host or '127.0.0.1'
    port = args.port or policy.server.port or 8765
    require_auth = bool(getattr(args, 'require_auth', False))
    allow_wide_bind = bool(getattr(args, 'allow_wide_bind', False))

    try:
        print(f"🚀 Starting ROS Maintainer MCP Server Gateway on {host}:{port} (transport: {transport})...")
        run_server(
            workspace=layout,
            transport=transport,
            host=host,
            port=port,
            require_auth=require_auth,
            allow_wide_bind=allow_wide_bind,
        )
    except ValueError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    return 0


def handle_gateway(args: argparse.Namespace) -> int:
    from .gateway import (
        get_gateway_status,
        install_gateway_service,
        read_gateway_logs,
        restart_gateway_service,
        start_gateway_service,
        stop_gateway_service,
    )

    ws_path = Path(args.workspace).resolve() if args.workspace else get_default_workspace_path()
    layout = WorkspaceLayout(ws_path)
    if not layout.is_initialized():
        layout.initialize()

    policy = layout.get_policy()
    action = getattr(args, 'gateway_action', None)
    as_json = bool(getattr(args, 'json', False))

    if action == 'start':
        host = getattr(args, 'host', None) or policy.server.host or '127.0.0.1'
        port = getattr(args, 'port', None) or policy.server.port or 8765
        transport = getattr(args, 'transport', None) or policy.server.transport or 'streamable-http'
        allow_wide_bind = bool(getattr(args, 'allow_wide_bind', False))
        foreground = bool(getattr(args, 'foreground', False))

        if foreground:
            run_server = _lazy('run_server')
            try:
                run_server(
                    workspace=layout,
                    transport=transport,
                    host=host,
                    port=port,
                    require_auth=True,
                    allow_wide_bind=allow_wide_bind,
                )
                return 0
            except ValueError as e:
                print(f"Error: {e}", file=sys.stderr)
                return 1

        res = start_gateway_service(
            workspace_path=ws_path,
            host=host,
            port=port,
            transport=transport,
            allow_wide_bind=allow_wide_bind,
        )
        if as_json:
            print(json.dumps(res, indent=2))
            return 0 if res.get('success') else 1
        if not res.get('success'):
            print(f"Error starting gateway: {res.get('error')}", file=sys.stderr)
            return 1
        if res.get('already_running'):
            print(f"ℹ️  Gateway already running (PID {res.get('pid')}) at {res.get('url')}")
        else:
            print(f"✅ Started Host Launch Service Gateway (PID {res.get('pid')}) at {res.get('url')}")
        return 0

    elif action == 'stop':
        res = stop_gateway_service()
        if as_json:
            print(json.dumps(res, indent=2))
            return 0 if res.get('success') else 1
        if res.get('status') == 'not_running':
            print("ℹ️  Gateway is not running.")
        else:
            print(f"✅ Stopped Gateway (PID {res.get('pid')}).")
        return 0

    elif action == 'restart':
        host = getattr(args, 'host', None) or policy.server.host or '127.0.0.1'
        port = getattr(args, 'port', None) or policy.server.port or 8765
        transport = getattr(args, 'transport', None) or policy.server.transport or 'streamable-http'
        allow_wide_bind = bool(getattr(args, 'allow_wide_bind', False))
        res = restart_gateway_service(
            workspace_path=ws_path,
            host=host,
            port=port,
            transport=transport,
            allow_wide_bind=allow_wide_bind,
        )
        if as_json:
            print(json.dumps(res, indent=2))
            return 0 if res.get('success') else 1
        if not res.get('success'):
            print(f"Error restarting gateway: {res.get('error')}", file=sys.stderr)
            return 1
        print(f"✅ Restarted Host Launch Service Gateway (PID {res.get('pid')}) at {res.get('url')}")
        return 0

    elif action == 'status':
        host = getattr(args, 'host', None) or policy.server.host or '127.0.0.1'
        port = getattr(args, 'port', None) or policy.server.port or 8765
        res = get_gateway_status(host=host, port=port)
        if as_json:
            print(json.dumps(res, indent=2))
            return 0
        icon = '🟢' if res.get('running') else '⚪'
        print(f"{icon} Gateway Status: {'running' if res.get('running') else 'stopped'}")
        print(f"  - PID:          {res.get('pid') or 'N/A'}")
        print(f"  - Endpoint:     {res.get('url')}")
        print(f"  - Healthy:      {res.get('healthy')}")
        print(f"  - Active tokens:{res.get('active_tokens')}")
        print(f"  - State dir:    {res.get('state_dir')}")
        return 0

    elif action == 'logs':
        lines = getattr(args, 'lines', 50)
        text = read_gateway_logs(lines=lines)
        if text:
            sys.stdout.write(text)
            if not text.endswith('\n'):
                sys.stdout.write('\n')
        else:
            print("No gateway logs found.")
        return 0

    elif action == 'install-service':
        host = getattr(args, 'host', None) or policy.server.host or '127.0.0.1'
        port = getattr(args, 'port', None) or policy.server.port or 8765
        output_arg = getattr(args, 'output', None)
        res = install_gateway_service(
            workspace_path=ws_path,
            host=host,
            port=port,
            output_path=Path(output_arg).resolve() if output_arg else None,
            print_only=bool(getattr(args, 'print_only', False)),
            service_type=getattr(args, 'service_type', 'auto') or 'auto',
            load=bool(getattr(args, 'load', False)),
            enable=bool(getattr(args, 'enable', False)),
        )
        if as_json:
            print(json.dumps(res, indent=2))
            return 0 if res.get('success') else 1
        if not res.get('success'):
            print(f"Error: {res.get('error')}", file=sys.stderr)
            return 1
        if getattr(args, 'print_only', False):
            content = res.get('unit_content') or res.get('plist_content') or ''
            sys.stdout.write(content)
            return 0
        if res.get('service_type') == 'systemd':
            print(f"✅ Wrote systemd user unit to: {res.get('unit_path')}")
            if res.get('enabled'):
                print(f"✅ Enabled and started {res.get('unit_name')} via systemctl --user.")
            elif res.get('enable_error'):
                print(f"⚠️  Could not enable systemd unit automatically: {res.get('enable_error')}", file=sys.stderr)
            else:
                print(
                    "   To enable and start now, run:\n"
                    f"     systemctl --user daemon-reload && systemctl --user enable --now {res.get('unit_name')}"
                )
        else:
            print(f"✅ Wrote launchd plist to: {res.get('plist_path')}")
        return 0

    print("Run `ros-maintainer-harness gateway --help` for gateway commands.")
    return 0


def handle_policy(args: argparse.Namespace) -> int:
    ws_path = Path(args.workspace).resolve() if args.workspace else get_default_workspace_path()
    layout = WorkspaceLayout(ws_path)
    policy = layout.get_policy()

    if args.policy_action == 'show':
        if layout.policy_path.exists():
            with open(layout.policy_path, 'r', encoding='utf-8') as f:
                print(f.read())
        else:
            print("Policy file does not exist. Run `ros-maintainer-harness init` first.")
        return 0
    elif args.policy_action == 'check':
        if not args.branch:
            print("Error: --branch is required for policy check.", file=sys.stderr)
            return 1
        allowed, msg, requires_approval = policy.validate_git_push(
            branch_name=args.branch,
            repo_full_name=args.repo,
            force_with_lease=args.force_with_lease,
            force=args.force,
        )
        if allowed:
            if requires_approval:
                print(f"⚠️  POLICY PENDING: {msg}")
            else:
                print(f"✅ POLICY ALLOWED: Branch '{args.branch}' is permitted.")
        else:
            print(f"❌ POLICY DENIED: {msg}", file=sys.stderr)
            return 1
        return 0

    return 0


def handle_audit(args: argparse.Namespace) -> int:
    ws_path = Path(args.workspace).resolve() if args.workspace else get_default_workspace_path()
    layout = WorkspaceLayout(ws_path)

    if not layout.audit_log_path.exists():
        print(f"No audit log records found at: {layout.audit_log_path}")
        return 0

    records = read_audit_records(
        audit_log_path=layout.audit_log_path,
        limit=args.limit,
        session_id=args.session,
        action=args.action_type,
        status=args.status,
    )

    if not records:
        print("No matching audit log entries found.")
        return 0

    print(f"\nAudit Log Records ({len(records)} entries):")
    print("=" * 90)
    for rec in records:
        print(format_audit_record(rec))
    print("=" * 90)
    return 0


def handle_approval(args: argparse.Namespace) -> int:
    ws_path = Path(args.workspace).resolve() if args.workspace else get_default_workspace_path()
    layout = WorkspaceLayout(ws_path)
    approval_mgr = ApprovalManager(layout.audit_dir / 'approvals.json')

    if args.approval_action == 'list':
        requests = approval_mgr.list_requests(status=args.status)
        if not requests:
            print("No approval requests found.")
            return 0
        print(f"\nApproval Requests ({len(requests)}):")
        print("=" * 80)
        for r in requests:
            print(f"🎟️  Ticket: {r.ticket_id} [{r.status}]")
            print(f"   Action: {r.action} -> {r.target}")
            print(f"   Reason: {r.reason}")
            if r.resolved_by:
                print(f"   Resolved by: {r.resolved_by} (comment: {r.resolution_comment})")
            print("-" * 80)
        return 0
    elif args.approval_action == 'approve':
        try:
            req = approval_mgr.approve_request(
                ticket_id=args.ticket_id,
                maintainer=args.maintainer or 'maintainer',
                comment=args.comment,
            )
            print(f"✅ Approved ticket '{req.ticket_id}' for action '{req.action}'.")
            return 0
        except KeyError as e:
            print(f"Error: {e}", file=sys.stderr)
            return 1
    elif args.approval_action == 'reject':
        try:
            req = approval_mgr.reject_request(
                ticket_id=args.ticket_id,
                maintainer=args.maintainer or 'maintainer',
                comment=args.comment,
            )
            print(f"❌ Rejected ticket '{req.ticket_id}' for action '{req.action}'.")
            return 0
        except KeyError as e:
            print(f"Error: {e}", file=sys.stderr)
            return 1

    return 0


def _print_warnings_report(warnings_report: Dict[str, Any]) -> None:
    """Print Warnings-NG analyzer counts and deduplicated top issues."""
    analyzers = warnings_report.get('analyzers') or []
    if not warnings_report.get('success') or not analyzers:
        return
    print("\nWarnings & Static Analysis:")
    dedup_issues: Dict[Tuple[str, Any, str, str], Dict[str, Any]] = {}
    for entry in analyzers:
        slug = entry.get('id', 'unknown')
        total_sz = entry.get('total_size', 0)
        new_sz = entry.get('new_size', 0)
        qgates = entry.get('quality_gates') or {}
        gate_str = qgates.get('overallResult') or 'INFO'
        print(f"  - {slug}: total={total_sz}, new={new_sz} (quality gate: {gate_str})")
        for issue in entry.get('issues') or []:
            first_line = str(issue.get('message') or '').splitlines()[0] if issue.get('message') else ''
            key = (
                str(issue.get('file') or ''),
                issue.get('line') or 0,
                str(issue.get('category') or ''),
                first_line,
            )
            if key not in dedup_issues:
                dedup_issues[key] = {'analyzers': [slug], 'issue': issue, 'first_line': first_line}
            elif slug not in dedup_issues[key]['analyzers']:
                dedup_issues[key]['analyzers'].append(slug)
    for item in list(dedup_issues.values())[:15]:
        iss = item['issue']
        loc = iss.get('file') or '<unknown>'
        if iss.get('line'):
            loc = f"{loc}:{iss['line']}"
        cat = f" [{iss['category']}]" if iss.get('category') else ''
        origins = ', '.join(item['analyzers'])
        print(f"    * {loc}{cat} ({origins}): {item['first_line']}")


def handle_ci(args: argparse.Namespace) -> int:
    CITracker = _lazy('CITracker')
    JenkinsManager = _lazy('JenkinsManager')

    ws_path = Path(args.workspace).resolve() if args.workspace else get_default_workspace_path()
    layout = WorkspaceLayout(ws_path)
    ci_tracker = CITracker(layout.ci_runs_path)
    policy = layout.get_policy()
    jenkins_mgr = JenkinsManager(
        ci_server=policy.jenkins_ci.ci_server,
        tracker=ci_tracker,
        workspace_root=layout.root,
    )

    if args.ci_action == 'list':
        runs = ci_tracker.list_runs(session_id=args.session, pr_url=args.pr, status=args.status, limit=args.limit)
        if not runs:
            print("No CI runs found.")
            return 0
        print(f"{'STATUS':<12} {'BUILD #':<10} {'PR':<30} {'SESSION':<20} {'JOB URL'}")
        print("-" * 100)
        for r in runs:
            print(f"{r.status:<12} {r.build_num:<10} {r.pr_url:<30} {r.session_id:<20} {r.job_url}")
        return 0

    elif args.ci_action == 'status':
        run = ci_tracker.get_run(args.target)
        target_url = run.job_url if run else args.target
        if not target_url or not target_url.startswith(('http://', 'https://')):
            print(
                f"Error: No tracked Jenkins CI run found for '{args.target}'. "
                "Pass a full Jenkins build URL or launch CI first.",
                file=sys.stderr,
            )
            return 1

        if args.wait:
            print(f"Polling CI build at '{target_url}' (timeout: {args.timeout}s)...")
            res = jenkins_mgr.poll_job_until_complete(
                target_url,
                timeout_seconds=float(args.timeout),
                poll_interval_seconds=float(args.interval),
            )
            if run and res.get('success'):
                ci_tracker.update_run(
                    job_url=target_url,
                    status=res.get('status'),
                    duration_seconds=res.get('duration_seconds'),
                    test_summary=res.get('test_summary'),
                    failure_reason=res.get('failure_reason'),
                    log_excerpt=res.get('log_excerpt'),
                    artifacts=res.get('artifacts', []),
                )
        else:
            res = jenkins_mgr.fetch_build_status(target_url)
            if run and res.get('success') and res.get('status') and res.get('status') != 'UNKNOWN':
                ci_tracker.update_run(
                    job_url=target_url,
                    status=res.get('status'),
                    duration_seconds=res.get('duration_seconds'),
                    artifacts=res.get('artifacts', []),
                )

        if not res.get('success'):
            print(f"Error: {res.get('error', 'Failed to fetch build status')}", file=sys.stderr)
            return 1

        print(f"Build Status: {res.get('status')}")
        if res.get('duration_seconds'):
            print(f"Duration:     {res['duration_seconds']:.1f}s")
        if res.get('full_display_name'):
            print(f"Display Name: {res['full_display_name']}")
        print(f"Job URL:      {target_url}")

        test_summary = res.get('test_summary') or jenkins_mgr.fetch_test_report(target_url)
        if test_summary.get('success'):
            tot = test_summary.get('total', 0)
            pas = test_summary.get('passed', 0)
            fai = test_summary.get('failed', 0)
            skp = test_summary.get('skipped', 0)
            print(f"Tests:        Total: {tot}, Passed: {pas}, Failed: {fai}, Skipped: {skp}")
            failures = test_summary.get('failures', [])
            if failures:
                print("\nFailed Tests:")
                for f in failures[:10]:
                    print(f"  ❌ {f.get('class_name')}.{f.get('name')}")
                    if f.get('error_details'):
                        print(f"     Details: {f['error_details'][:150]}")
        if res.get('status') in ('UNSTABLE', 'FAILURE'):
            _print_warnings_report(jenkins_mgr.fetch_warnings_report(target_url))
        return 0

    elif args.ci_action == 'summary':
        run = ci_tracker.get_run(args.target)
        target_url = run.job_url if run else args.target
        if not target_url or not target_url.startswith(('http://', 'https://')):
            print(
                f"Error: No tracked Jenkins CI run found for '{args.target}'. "
                "Pass a full Jenkins build URL or launch CI first.",
                file=sys.stderr,
            )
            return 1

        build_info = jenkins_mgr.fetch_build_status(target_url)
        test_report = jenkins_mgr.fetch_test_report(target_url)
        status = build_info.get('status', 'UNKNOWN')

        warnings_report = None
        if status in ('UNSTABLE', 'FAILURE'):
            warnings_report = jenkins_mgr.fetch_warnings_report(target_url)

        excerpt = None
        tail_requested = bool(getattr(args, 'tail', False))
        if tail_requested:
            excerpt = jenkins_mgr.fetch_console_excerpt(
                target_url,
                max_lines=args.max_lines,
                tail=True,
            )
        elif status in ('FAILURE', 'UNSTABLE', 'ABORTED'):
            excerpt = jenkins_mgr.fetch_console_excerpt(target_url, max_lines=args.max_lines)

        if run and build_info.get('success') and status and status != 'UNKNOWN':
            ci_tracker.update_run(
                job_url=target_url,
                status=status,
                duration_seconds=build_info.get('duration_seconds'),
                test_summary=test_report if test_report.get('success') else None,
                log_excerpt=excerpt,
                artifacts=build_info.get('artifacts', []),
            )

        print(f"=== CI Summary for {target_url} ===")
        print(f"Status: {status}")
        if build_info.get('duration_seconds'):
            print(f"Duration: {build_info['duration_seconds']:.1f}s")
        if test_report.get('success'):
            pas = test_report.get('passed', 0)
            tot = test_report.get('total', 0)
            fai = test_report.get('failed', 0)
            skp = test_report.get('skipped', 0)
            print(f"Tests: Passed: {pas} / Total: {tot} (Failed: {fai}, Skipped: {skp})")
            for f in test_report.get('failures', [])[:10]:
                print(f"  ❌ {f.get('name')}: {f.get('error_details', '')[:100]}")

        if warnings_report:
            _print_warnings_report(warnings_report)

        if excerpt is not None:
            header = 'Console Log Tail' if tail_requested else 'Console Log Excerpt'
            print(f"\n--- {header} ---")
            print(excerpt)
        return 0

    elif args.ci_action == 'cancel':
        run = ci_tracker.get_run(args.target)
        target_url = run.job_url if run else args.target
        if not target_url or not target_url.startswith(('http://', 'https://')):
            print(
                f"Error: No tracked Jenkins CI run found for '{args.target}'. "
                "Pass a full Jenkins build URL or launch CI first.",
                file=sys.stderr,
            )
            return 1
        res = jenkins_mgr.cancel_job(target_url)
        if res.get('success'):
            print(f"✅ Successfully cancelled CI build at '{target_url}'.")
            return 0
        else:
            print(f"Error cancelling CI build: {res.get('error')}", file=sys.stderr)
            return 1

    elif args.ci_action == 'launch':
        pr_url = args.pr_opt or args.pr_target
        if not pr_url and args.session:
            session_dir = layout.sessions_dir / args.session
            meta = read_session_metadata(session_dir)
            pr_url = meta.get('pr_url') or meta.get('pr_ref') or ''

        packages = None
        if args.packages:
            packages = []
            for p in args.packages:
                packages.extend([item.strip() for item in p.split(',') if item.strip()])

        extra_repos = JenkinsManager.normalize_extra_repos(args.extra_repos) or None

        res = _lazy('perform_launch_jenkins_ci')(
            workspace=layout,
            session_id=args.session,
            pr_url=pr_url,
            target_distro=args.distro,
            job_type=args.job_type,
            only_fixes_test=args.only_fixes_test,
            packages=packages,
            colcon_build_args=args.colcon_build_args,
            colcon_test_args=args.colcon_test_args,
            cmake_args=args.cmake_args,
            extra_repos=extra_repos,
            comment=args.comment,
            reason=args.reason,
            approval_ticket_id=args.approval_ticket_id,
            dry_run=args.dry_run,
            ci_tracker=ci_tracker,
        )
        if getattr(args, 'json', False):
            print(json.dumps(res, indent=2))
        else:
            if res.get('success'):
                print(f"✅ Launched Jenkins CI ({res.get('status')}): {res.get('job_url')}")
                if res.get('pull_requests'):
                    print(f"  - Pull Requests: {', '.join(res['pull_requests'])}")
                if res.get('packages'):
                    print(f"  - Packages: {', '.join(res['packages'])}")
                if res.get('gist_url'):
                    print(f"  - Gist:    {res.get('gist_url')}")
                if res.get('comment_url'):
                    print(f"  - Comment: {res.get('comment_url')}")
            elif res.get('status') == 'RATE_LIMITED':
                print(
                    f"⏳ CI launch rate-limited: {res.get('error')} "
                    f"(Created approval ticket: {res.get('ticket_id')})",
                    file=sys.stderr,
                )
            else:
                print(f"❌ CI launch failed ({res.get('status')}): {res.get('error')}", file=sys.stderr)
        return 0 if res.get('success') else 1

    elif args.ci_action == 'find-restarted':
        target_url = args.pr_opt or args.target
        if not target_url and args.session:
            session_dir = layout.sessions_dir / args.session
            meta = read_session_metadata(session_dir)
            target_url = meta.get('pr_url') or meta.get('pr_ref')
        if not target_url:
            print("Error: PR or comment URL must be provided.", file=sys.stderr)
            return 1

        res = _lazy('perform_find_restarted_ci')(
            workspace=layout,
            session_id=args.session,
            pr_or_comment_url=target_url,
            update_comment=args.update_comment,
            reason=args.reason,
            dry_run=args.dry_run,
            ci_tracker=ci_tracker,
        )
        if getattr(args, 'json', False):
            print(json.dumps(res, indent=2))
        else:
            print(json.dumps(res, indent=2))
        return 0 if res.get('success', True) else 1

    return 0


def handle_git_push(args: argparse.Namespace) -> int:
    ws_path = Path(args.workspace).resolve() if args.workspace else get_default_workspace_path()
    layout = WorkspaceLayout(ws_path)
    res = _lazy('perform_git_push')(
        workspace=layout,
        session_id=args.session,
        repo_path=args.repo_path,
        branch=args.branch,
        remote=args.remote or 'origin',
        force_with_lease=args.force_with_lease,
        force=args.force,
        reason=args.reason,
        approval_ticket_id=args.approval_ticket_id,
        dry_run=args.dry_run,
        tag=getattr(args, 'tag', None),
    )
    if getattr(args, 'json', False):
        print(json.dumps(res, indent=2))
    else:
        if res.get('success'):
            print(f"✅ Git push succeeded ({res.get('status')}) -> {res.get('target')}")
            if res.get('output'):
                print(res['output'])
        elif res.get('status') == 'PENDING_APPROVAL':
            print(
                f"🎟️  PENDING_APPROVAL: {res.get('message')}\n"
                f"   Approve with: ros-maintainer-harness -w {layout.root} approval approve {res.get('ticket_id')}\n"
                f"   Then re-run with: --approval-ticket-id {res.get('ticket_id')}"
            )
        else:
            err_msg = res.get('error') or res.get('output') or res.get('message')
            print(f"❌ Git push {res.get('status')}: {err_msg}", file=sys.stderr)
    return 0 if res.get('success') else 1


def handle_release(args: argparse.Namespace) -> int:
    ws_path = Path(args.workspace).resolve() if args.workspace else get_default_workspace_path()
    layout = WorkspaceLayout(ws_path)

    if args.release_action == 'push':
        res = _lazy('perform_push_release')(
            workspace=layout,
            session_id=args.session,
            repo_path=args.repo_path,
            target_branch=args.target_branch,
            tag=args.tag,
            remote=args.remote or 'origin',
            reason=args.reason,
            approval_ticket_id=args.approval_ticket_id,
            dry_run=args.dry_run,
        )
        if getattr(args, 'json', False):
            print(json.dumps(res, indent=2))
        else:
            if res.get('success'):
                print(f"✅ Release push succeeded ({res.get('status')}) -> {res.get('target')}")
                if res.get('output'):
                    print(res['output'])
            elif res.get('status') == 'PENDING_APPROVAL':
                tid = res.get('ticket_id')
                print(
                    f"🎟️  PENDING_APPROVAL: {res.get('message')}\n"
                    f"   Approve with: ros-maintainer-harness -w {layout.root} approval approve {tid}\n"
                    f"   Then re-run with: --approval-ticket-id {tid}"
                )
            else:
                err_msg = res.get('error') or res.get('output') or res.get('message')
                print(f"❌ Release push {res.get('status')}: {err_msg}", file=sys.stderr)
        return 0 if res.get('success') else 1

    elif args.release_action == 'bloom':
        repository = getattr(args, 'repository_opt', None) or getattr(args, 'repository', None) or ''
        if not repository:
            print("Error: Provide repository name (e.g. 'launch' or 'launch_ros').", file=sys.stderr)
            return 1
        res = _lazy('perform_run_bloom_release')(
            workspace=layout,
            session_id=args.session,
            repository=repository,
            rosdistro=args.rosdistro or 'rolling',
            track=args.track,
            non_interactive=not getattr(args, 'interactive', False),
            pretend=args.pretend or args.dry_run,
            no_web=True,
            no_pull_request=args.no_pull_request,
            pull_request_only=args.pull_request_only,
            reason=args.reason,
            approval_ticket_id=args.approval_ticket_id,
            dry_run=args.dry_run,
            timeout_seconds=getattr(args, 'timeout_seconds', 3600),
        )
        if getattr(args, 'json', False):
            print(json.dumps(res, indent=2))
        else:
            if res.get('success'):
                print(f"✅ bloom-release succeeded ({res.get('status')}) -> {res.get('target')}")
                if res.get('rosdistro_pr_url'):
                    print(f"🔗 rosdistro Pull Request: {res.get('rosdistro_pr_url')}")
                if res.get('output'):
                    print(res['output'])
            elif res.get('status') == 'PENDING_APPROVAL':
                tid = res.get('ticket_id')
                print(
                    f"🎟️  PENDING_APPROVAL: {res.get('message')}\n"
                    f"   Approve with: ros-maintainer-harness -w {layout.root} approval approve {tid}\n"
                    f"   Then re-run with: --approval-ticket-id {tid}"
                )
            else:
                err_msg = res.get('error') or res.get('output') or res.get('message')
                print(f"❌ bloom-release {res.get('status')}: {err_msg}", file=sys.stderr)
                if res.get('error') and res.get('output'):
                    print(res['output'], file=sys.stderr)
        return 0 if res.get('success') else 1

    print("Run `ros-maintainer-harness release --help` for release commands.")
    return 0


def handle_create_pr(args: argparse.Namespace) -> int:
    ws_path = Path(args.workspace).resolve() if args.workspace else get_default_workspace_path()
    layout = WorkspaceLayout(ws_path)
    res = _lazy('perform_create_pull_request')(
        workspace=layout,
        session_id=args.session,
        repo=args.repo,
        title=args.title,
        body=args.body or '',
        head=args.head,
        base=args.base or 'rolling',
        reason=args.reason,
        approval_ticket_id=args.approval_ticket_id,
        dry_run=args.dry_run,
        body_file=getattr(args, 'body_file', None),
        web_url=getattr(args, 'web_url', None),
    )
    if getattr(args, 'json', False):
        print(json.dumps(res, indent=2))
    else:
        for w in res.get('template_warnings', []):
            print(f"⚠️  PR Template Warning: {w}", file=sys.stderr)
        if res.get('success'):
            if res.get('mode') == 'web_url':
                print(f"🔗 Pre-filled GitHub PR creation URL ready ({res.get('status')}):")
                print(f"   {res.get('compare_url') or res.get('pr_url')}")
                print(
                    "   (Open this link in your browser to review the diff, title, and description "
                    "before clicking 'Create pull request'.)"
                )
            else:
                print(f"✅ Created Pull Request ({res.get('status')}): {res.get('pr_url')}")
        elif res.get('status') == 'PENDING_APPROVAL':
            print(
                f"🎟️  PENDING_APPROVAL: {res.get('message')}\n"
                f"   Approve with: ros-maintainer-harness -w {layout.root} approval approve {res.get('ticket_id')}\n"
                f"   Then re-run with: --approval-ticket-id {res.get('ticket_id')}"
            )
        else:
            print(f"❌ Create PR {res.get('status')}: {res.get('error')}", file=sys.stderr)
    return 0 if res.get('success') else 1


def handle_edit_pr(args: argparse.Namespace) -> int:
    ws_path = Path(args.workspace).resolve() if args.workspace else get_default_workspace_path()
    layout = WorkspaceLayout(ws_path)
    pr_url = getattr(args, 'pr_opt', None) or getattr(args, 'pr_target', None)
    res = _lazy('perform_edit_pull_request')(
        workspace=layout,
        session_id=args.session,
        repo=args.repo,
        pr_number=args.number,
        pr_url=pr_url,
        title=args.title,
        body=args.body,
        body_file=getattr(args, 'body_file', None),
        reason=args.reason,
        approval_ticket_id=args.approval_ticket_id,
        dry_run=args.dry_run,
    )
    if getattr(args, 'json', False):
        print(json.dumps(res, indent=2))
    else:
        for w in res.get('template_warnings', []):
            print(f"⚠️  PR Template Warning: {w}", file=sys.stderr)
        if res.get('success'):
            print(f"✅ Updated Pull Request ({res.get('status')}): {res.get('pr_url')}")
        elif res.get('status') == 'PENDING_APPROVAL':
            print(
                f"🎟️  PENDING_APPROVAL: {res.get('message')}\n"
                f"   Approve with: ros-maintainer-harness -w {layout.root} approval approve {res.get('ticket_id')}\n"
                f"   Then re-run with: --approval-ticket-id {res.get('ticket_id')}"
            )
        else:
            print(f"❌ Edit PR {res.get('status')}: {res.get('error')}", file=sys.stderr)
    return 0 if res.get('success') else 1


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    ws_help = (
        'Maintainer workspace root directory '
        '(defaults to $ROS_MAINTAINER_WS, enclosing workspace, or current directory)'
    )
    ws_parent = argparse.ArgumentParser(add_help=False)
    ws_parent.add_argument(
        '-w', '--workspace',
        type=str,
        default=argparse.SUPPRESS,
        help=ws_help,
    )

    parser = argparse.ArgumentParser(
        prog='ros-maintainer-harness',
        description='ROS Maintainer Agent Harness & Workspace Manager',
    )
    parser.add_argument(
        '-w', '--workspace',
        type=str,
        default=None,
        help=ws_help,
    )

    subparsers = parser.add_subparsers(dest='command')

    # instructions
    subparsers.add_parser(
        'instructions', parents=[ws_parent],
        help='Show standard instructions and prompt for AI coding agents',
    )

    # init
    subparsers.add_parser(
        'init', parents=[ws_parent],
        help='Initialize workspace layout and default configs',
    )

    # doctor
    doc_parser = subparsers.add_parser(
        'doctor', parents=[ws_parent],
        help='Check workspace readiness, container engine, gateway service, Hub, OpenCode, tokens, and MCP config',
    )
    doc_parser.add_argument('--json', action='store_true', help='Output doctor report as JSON')

    # status (Hub dashboard)
    st_parser = subparsers.add_parser(
        'status', parents=[ws_parent],
        help='Show Maintainer Hub status dashboard across all active sessions, containers, CI, and approvals',
    )
    st_parser.add_argument('--json', action='store_true', help='Output status dashboard as JSON')
    st_parser.add_argument('--no-containers', action='store_true', help='Skip querying container runtime state')

    # next (Triage next actions)
    nx_parser = subparsers.add_parser(
        'next', parents=[ws_parent],
        help='Show prioritized next actions across in-flight sessions, approvals, CI, and open GitHub PRs',
    )
    nx_parser.add_argument(
        '-r', '--repo', action='append', default=None,
        help='GitHub repository (owner/repo) to query for open PRs (can be specified multiple times)',
    )
    nx_parser.add_argument('--no-github', action='store_true', help='Skip querying GitHub for open PRs')
    nx_parser.add_argument('-n', '--limit', type=int, default=10, help='Maximum open PRs to query (default: 10)')
    nx_parser.add_argument('--json', action='store_true', help='Output recommendations as JSON')

    # token-setup
    ts_parser = subparsers.add_parser(
        'token-setup', parents=[ws_parent],
        help='Configure read-only container GitHub token, host GitHub token, or LLM API key in host state',
    )
    ts_parser.add_argument(
        '--container-token', type=str, default=None,
        help='Read-only fine-grained GitHub PAT for container environments (ROS_CONTAINER_GITHUB_TOKEN)',
    )
    ts_parser.add_argument(
        '--no-token', action='store_true',
        help='Explicitly opt into unauthenticated container mode (sets ROS_CONTAINER_GITHUB_TOKEN=none)',
    )
    ts_parser.add_argument(
        '--host-token', type=str, default=None,
        help='Optional host GitHub token for the MCP gateway (ROS_HOST_GITHUB_TOKEN)',
    )
    ts_parser.add_argument(
        '--llm-key', type=str, default=None,
        help='LLM provider key in KEY=VALUE format (e.g. ANTHROPIC_API_KEY=sk-...)',
    )

    # mcp-install
    mcp_inst = subparsers.add_parser(
        'mcp-install', parents=[ws_parent],
        help='Register ros-maintainer-harness in global user MCP configs (~/.gemini, ~/.claude.json)',
    )
    mcp_inst.add_argument(
        '--target', choices=['gemini', 'antigravity', 'claude', 'opencode', 'all'], default='gemini',
        help='Target global MCP client config to update (default: gemini)',
    )
    mcp_inst.add_argument(
        '--transport', choices=['stdio', 'sse', 'streamable-http'], default='stdio',
        help='MCP transport protocol (default: stdio)',
    )
    mcp_inst.add_argument('--host', type=str, default='127.0.0.1', help='Host for network transport')
    mcp_inst.add_argument('--port', type=int, default=8765, help='Port for network transport')
    mcp_inst.add_argument(
        '--global-hooks', action='store_true', default=False,
        help='Also install PreToolUse hooks in ~/.gemini/config/hooks.json (default: workspace-scoped only)',
    )

    # serve
    serve_parser = subparsers.add_parser(
        'serve', parents=[ws_parent], help='Run the Host MCP Server Gateway'
    )
    serve_parser.add_argument(
        '--transport', choices=['stdio', 'sse', 'streamable-http'], default=None,
        help='MCP transport protocol (stdio, sse, or streamable-http)',
    )
    serve_parser.add_argument('--host', type=str, default=None, help='Server host (default: 127.0.0.1)')
    serve_parser.add_argument('--port', type=int, default=None, help='Server port (default: 8765)')
    serve_parser.add_argument(
        '--require-auth', action='store_true', default=False,
        help='Require role-scoped bearer token authentication on HTTP requests',
    )
    serve_parser.add_argument(
        '--allow-wide-bind', action='store_true', default=False,
        help='Allow binding to non-loopback addresses such as 0.0.0.0',
    )

    # gateway (Host Launch Service daemon management)
    gw_parser = subparsers.add_parser(
        'gateway', parents=[ws_parent],
        help='Manage the Host Launch Service HTTP MCP Gateway daemon (start, stop, restart, status, logs)',
    )
    gw_subparsers = gw_parser.add_subparsers(dest='gateway_action')

    gw_start = gw_subparsers.add_parser(
        'start', parents=[ws_parent], help='Start the Host Launch Service HTTP MCP Gateway'
    )
    gw_start.add_argument('--host', type=str, default=None, help='Bind host (default: 127.0.0.1)')
    gw_start.add_argument('--port', type=int, default=None, help='Bind port (default: 8765)')
    gw_start.add_argument(
        '--transport', choices=['streamable-http', 'sse'], default='streamable-http',
        help='Network MCP transport (default: streamable-http)',
    )
    gw_start.add_argument(
        '--allow-wide-bind', action='store_true', default=False,
        help='Allow binding to non-loopback addresses such as 0.0.0.0',
    )
    gw_start.add_argument(
        '--foreground', action='store_true', default=False,
        help='Run gateway in the foreground instead of detaching',
    )
    gw_start.add_argument('--json', action='store_true', help='Output JSON result')

    gw_stop = gw_subparsers.add_parser(
        'stop', parents=[ws_parent], help='Stop the running Host Launch Service Gateway'
    )
    gw_stop.add_argument('--json', action='store_true', help='Output JSON result')

    gw_restart = gw_subparsers.add_parser(
        'restart', parents=[ws_parent], help='Restart the Host Launch Service Gateway'
    )
    gw_restart.add_argument('--host', type=str, default=None, help='Bind host (default: 127.0.0.1)')
    gw_restart.add_argument('--port', type=int, default=None, help='Bind port (default: 8765)')
    gw_restart.add_argument(
        '--transport', choices=['streamable-http', 'sse'], default='streamable-http',
        help='Network MCP transport (default: streamable-http)',
    )
    gw_restart.add_argument(
        '--allow-wide-bind', action='store_true', default=False,
        help='Allow binding to non-loopback addresses such as 0.0.0.0',
    )
    gw_restart.add_argument('--json', action='store_true', help='Output JSON result')

    gw_status = gw_subparsers.add_parser(
        'status', parents=[ws_parent], help='Check Host Launch Service Gateway status and health'
    )
    gw_status.add_argument('--host', type=str, default=None, help='Target host (default: 127.0.0.1)')
    gw_status.add_argument('--port', type=int, default=None, help='Target port (default: 8765)')
    gw_status.add_argument('--json', action='store_true', help='Output JSON result')

    gw_logs = gw_subparsers.add_parser(
        'logs', parents=[ws_parent], help='Tail Host Launch Service Gateway logs'
    )
    gw_logs.add_argument('-n', '--lines', type=int, default=50, help='Number of trailing log lines (default: 50)')

    gw_service = gw_subparsers.add_parser(
        'install-service', parents=[ws_parent],
        help='Generate macOS launchd plist or Linux systemd --user unit for the Host Launch Service Gateway',
    )
    gw_service.add_argument('--host', type=str, default=None, help='Bind host (default: 127.0.0.1)')
    gw_service.add_argument('--port', type=int, default=None, help='Bind port (default: 8765)')
    gw_service.add_argument(
        '--service-type', choices=['auto', 'launchd', 'systemd'], default='auto',
        help='Service manager format (default: auto-detect by OS)',
    )
    gw_service.add_argument('--output', type=str, default=None, help='Custom output path for generated service file')
    gw_service.add_argument('--print-only', action='store_true', help='Print unit/plist to stdout without writing')
    gw_service.add_argument('--load', action='store_true', help='Load/enable service immediately after writing')
    gw_service.add_argument('--enable', action='store_true', help='Enable and start systemd --user service')
    gw_service.add_argument('--json', action='store_true', help='Output JSON result')

    # hub (Unprivileged Maintainer Hub container lifecycle)
    hub_parser = subparsers.add_parser(
        'hub', parents=[ws_parent],
        help='Build and manage the unprivileged Maintainer Hub container (no Docker socket)',
    )
    hub_subparsers = hub_parser.add_subparsers(dest='hub_action')

    hb_build = hub_subparsers.add_parser(
        'build', parents=[ws_parent],
        help='Build the Maintainer Hub container image from a wheel and packaged Dockerfile.hub',
    )
    hb_build.add_argument('--from', dest='source_repo', type=str, default=None, help='Source repository path')
    hb_build.add_argument(
        '--tag', type=str, default=None, help='Image tag (default: ros-maintainer-harness-hub:latest)'
    )
    hb_build.add_argument('--no-cache', action='store_true', help='Pass --no-cache to docker build')
    hb_build.add_argument('--platform', type=str, default=None, help='Target platform (e.g. linux/arm64, linux/amd64)')
    hb_build.add_argument('--json', action='store_true', help='Output JSON result')

    hb_start = hub_subparsers.add_parser(
        'start', parents=[ws_parent], help='Start the unprivileged Maintainer Hub container'
    )
    hb_start.add_argument('--image', type=str, default=None, help='Custom Hub image override')
    hb_start.add_argument('--port', type=int, default=4096, help='Localhost OpenCode port (default: 4096)')
    hb_start.add_argument(
        '--start-gateway', action='store_true', default=False,
        help='Automatically start the gateway launch service if it is not running',
    )
    hb_start.add_argument('--json', action='store_true', help='Output JSON result')

    hb_stop = hub_subparsers.add_parser(
        'stop', parents=[ws_parent], help='Stop the Maintainer Hub container (leaves session containers running)'
    )
    hb_stop.add_argument('--json', action='store_true', help='Output JSON result')

    hb_restart = hub_subparsers.add_parser(
        'restart', parents=[ws_parent], help='Restart the Maintainer Hub container'
    )
    hb_restart.add_argument('--image', type=str, default=None, help='Custom Hub image override')
    hb_restart.add_argument('--port', type=int, default=4096, help='Localhost OpenCode port (default: 4096)')
    hb_restart.add_argument(
        '--start-gateway', action='store_true', default=False,
        help='Automatically start the gateway launch service if it is not running',
    )
    hb_restart.add_argument('--json', action='store_true', help='Output JSON result')

    hb_status = hub_subparsers.add_parser(
        'status', parents=[ws_parent],
        help='Show Hub container status, image version, mounts, and gateway reachability',
    )
    hb_status.add_argument('--json', action='store_true', help='Output JSON result')

    hb_logs = hub_subparsers.add_parser(
        'logs', parents=[ws_parent], help='Show or follow Hub container logs'
    )
    hb_logs.add_argument('-n', '--lines', type=int, default=100, help='Number of trailing log lines (default: 100)')
    hb_logs.add_argument('-f', '--follow', action='store_true', help='Follow log output')

    hb_shell = hub_subparsers.add_parser(
        'shell', parents=[ws_parent], help='Open a debugging shell inside the Hub container'
    )
    hb_shell.add_argument('-c', '--command', dest='command_str', type=str, default=None, help='Optional command to run')

    hub_subparsers.add_parser(
        'attach', parents=[ws_parent], help='Attach OpenCode client on host to the Hub container agent'
    )

    hb_im = hub_subparsers.add_parser(
        'inspect-mounts', parents=[ws_parent],
        help='Inspect running Hub container mounts and verify against launch spec',
    )
    hb_im.add_argument('--json', action='store_true', help='Output verification report as JSON')

    # redeploy (Ship tested snapshot without disturbing live session containers)
    redeploy_parser = subparsers.add_parser(
        'redeploy', parents=[ws_parent],
        help='Build a wheel, rebuild Hub image, and restart Gateway and Hub without disturbing session containers',
    )
    redeploy_parser.add_argument(
        '--from', dest='source_repo', type=str, default=None,
        help='Path to harness repository (default: current harness repository)',
    )
    redeploy_parser.add_argument(
        '--allow-dirty', action='store_true', default=False,
        help='Allow redeploying from a working tree with uncommitted changes',
    )
    redeploy_parser.add_argument(
        '--also-host', action='store_true', default=False,
        help='Also install the non-editable wheel snapshot into the host user environment',
    )
    redeploy_parser.add_argument('--json', action='store_true', help='Output JSON result')

    # session
    session_parser = subparsers.add_parser(
        'session', parents=[ws_parent], help='Manage multi-task session environments'
    )
    session_subparsers = session_parser.add_subparsers(dest='session_action')

    # session create
    s_create = session_subparsers.add_parser(
        'create', parents=[ws_parent], help='Create a new session workspace'
    )
    s_create.add_argument('session_id', type=str, help='Unique session identifier (e.g. session-pr-160)')
    s_create.add_argument('--topic', type=str, default=None, help='Short topic/PR description')
    s_create.add_argument('--distro', type=str, default='rolling', help='Target ROS distro (default: rolling)')
    s_create.add_argument('--image', type=str, default=None, help='Custom Docker image override')
    s_create.add_argument('--repo', type=str, default=None, help='Path to source repository for worktree')
    s_create.add_argument('--branch', type=str, default=None, help='Branch name for session worktree')
    s_create.add_argument(
        '--base', type=str, default='HEAD', help='Base branch/commit to branch from (default: HEAD)'
    )

    # session devcontainer
    s_devcontainer = session_subparsers.add_parser(
        'devcontainer', parents=[ws_parent], help='Generate .devcontainer configuration for session'
    )
    s_devcontainer.add_argument('session_id', type=str, help='Session ID')
    s_devcontainer.add_argument('--distro', type=str, default='rolling', help='Target ROS distro (default: rolling)')
    s_devcontainer.add_argument('--image', type=str, default=None, help='Custom Docker image override')
    s_devcontainer.add_argument(
        '--writable-shared-repos', action='store_true', default=False,
        help='Mount shared_repos/ read-write (default: read-only)',
    )

    # session list
    session_subparsers.add_parser('list', parents=[ws_parent], help='List active sessions')

    # session prune
    s_prune = session_subparsers.add_parser(
        'prune', parents=[ws_parent], help='Prune session worktrees and directory'
    )
    s_prune.add_argument('session_id', type=str, help='Session ID to prune')
    s_prune.add_argument(
        '-f', '--force', action='store_true', help='Force remove worktree even if untracked changes exist'
    )

    # session launch
    s_launch = session_subparsers.add_parser(
        'launch', parents=[ws_parent], help='Launch AI coding agent or IDE in session'
    )
    s_launch.add_argument('session_id', type=str, help='Session ID')
    s_launch.add_argument(
        '--agent',
        choices=['claude', 'cursor', 'code', 'vscode', 'gemini', 'antigravity', 'opencode', 'shell'],
        default='claude',
        help='Agent or editor to launch (default: claude)',
    )
    s_launch.add_argument(
        '--transport', choices=['stdio', 'sse', 'streamable-http'], default=None,
        help='MCP transport protocol for client configs',
    )
    s_launch.add_argument(
        '--dry-run', action='store_true', help='Print command and environment variables without executing',
    )
    s_launch.add_argument('--print-env', action='store_true', help='Print launch environment variables')

    # session mcp-config
    s_mcp = session_subparsers.add_parser(
        'mcp-config', parents=[ws_parent], help='Generate MCP client configuration files in session'
    )
    s_mcp.add_argument('session_id', type=str, help='Session ID')
    s_mcp.add_argument(
        '--transport', choices=['stdio', 'sse', 'streamable-http'], default='stdio',
        help='MCP transport protocol (default: stdio)',
    )
    s_mcp.add_argument('--host', type=str, default='127.0.0.1', help='Host for network transport')
    s_mcp.add_argument('--port', type=int, default=8765, help='Port for network transport')

    # session from-pr
    s_from_pr = session_subparsers.add_parser(
        'from-pr', parents=[ws_parent],
        help='Automatically scaffold a session directly from a GitHub Pull Request',
    )
    s_from_pr.add_argument('pr_ref', type=str, help='PR URL or shorthand (e.g. ros2/rclcpp#160)')
    s_from_pr.add_argument('--session-id', type=str, default=None, help='Custom session ID override')
    s_from_pr.add_argument('--distro', type=str, default=None, help='Target ROS distro override')
    s_from_pr.add_argument(
        '--launch', choices=['claude', 'cursor', 'code', 'vscode', 'opencode', 'shell'], default=None,
        help='Automatically launch agent or IDE after scaffolding',
    )

    # session up
    s_up = session_subparsers.add_parser(
        'up', parents=[ws_parent], help='Start the detached sandbox container for a session'
    )
    s_up.add_argument('session_id', type=str, help='Session ID')
    s_up.add_argument('--distro', type=str, default=None, help='Optional ROS distro override')
    s_up.add_argument('--image', type=str, default=None, help='Optional container image override')
    s_up.add_argument(
        '--writable-shared-repos', dest='writable_shared_repos', action='store_true', default=None,
        help='Mount shared_repos/ read-write inside container (e.g. after pre-build security review)',
    )
    s_up.add_argument(
        '--read-only-shared-repos', dest='writable_shared_repos', action='store_false',
        help='Mount shared_repos/ read-only inside container (default)',
    )

    # session exec
    s_exec = session_subparsers.add_parser(
        'exec', parents=[ws_parent], help='Execute a command inside the session sandbox container'
    )
    s_exec.add_argument('session_id', type=str, help='Session ID')
    s_exec.add_argument('-d', '--workdir', type=str, default='/workspace', help='Working directory in container')
    s_exec.add_argument('--timeout', type=int, default=600, help='Command timeout in seconds (default: 600)')
    s_exec.add_argument(
        '--no-auto-start', action='store_true',
        help='Do not automatically start the container if it is not running',
    )
    s_exec.add_argument('exec_command', nargs=argparse.REMAINDER, help='Command to execute inside container')

    # session down
    s_down = session_subparsers.add_parser(
        'down', parents=[ws_parent], help='Stop and remove the sandbox container for a session'
    )
    s_down.add_argument('session_id', type=str, help='Session ID')

    # session inspect-mounts
    s_im = session_subparsers.add_parser(
        'inspect-mounts', parents=[ws_parent],
        help='Inspect running session container mounts and verify against launch spec',
    )
    s_im.add_argument('session_id', type=str, help='Session ID')
    s_im.add_argument('--json', action='store_true', help='Output verification report as JSON')

    # session attach-info
    s_ai = session_subparsers.add_parser(
        'attach-info', parents=[ws_parent],
        help='Return OpenCode attach metadata for a session without exposing the password',
    )
    s_ai.add_argument('session_id', type=str, help='Session ID')
    s_ai.add_argument('--json', action='store_true', help='Output attach info as JSON')

    # session attach
    s_att = session_subparsers.add_parser(
        'attach', parents=[ws_parent],
        help='Attach OpenCode client on host to the running session container agent',
    )
    s_att.add_argument('session_id', type=str, help='Session ID')

    # session start-conversation
    s_conv = session_subparsers.add_parser(
        'start-conversation', parents=[ws_parent],
        help='Scaffold a session (if needed) and start or prepare a dedicated task conversation',
    )
    s_conv.add_argument('--pr', type=str, default=None, help='PR URL or shorthand (e.g. ros2/rclcpp#160)')
    s_conv.add_argument('--session-id', type=str, default=None, help='Session ID')
    s_conv.add_argument('--distro', type=str, default=None, help='Target ROS distro override')
    s_conv.add_argument(
        '--mode', choices=['auto', 'opencode', 'agentapi', 'prompt_only'], default='auto',
        help='Launch method: auto, opencode (in-container agent), agentapi (top-level conversation), or prompt_only',
    )
    s_conv.add_argument('--model', choices=['flash_lite', 'flash', 'pro'], default=None, help='Model tier for agentapi')
    s_conv.add_argument('--hub-conversation-id', type=str, default=None, help='Parent Hub conversation ID')
    s_conv.add_argument('--instructions', type=str, default=None, help='Extra instructions for the task agent')

    # session status
    s_stat = session_subparsers.add_parser(
        'status', parents=[ws_parent],
        help='View or update session status, linked conversation ID, or milestone',
    )
    s_stat.add_argument('session_id', type=str, help='Session ID')
    s_stat.add_argument(
        '--set-status', choices=list(VALID_SESSION_STATUSES), default=None,
        help='Update session lifecycle status',
    )
    s_stat.add_argument('--conversation-id', type=str, default=None, help='Link task conversation ID')
    s_stat.add_argument('--hub-conversation-id', type=str, default=None, help='Link parent Hub conversation ID')
    s_stat.add_argument('--topic', type=str, default=None, help='Update session topic')
    s_stat.add_argument('--milestone', type=str, default=None, help='Log milestone to timeline.md')
    s_stat.add_argument('--message', type=str, default=None, help='Log status message to timeline.md')

    # session migrate-worktrees
    s_mig = session_subparsers.add_parser(
        'migrate-worktrees', parents=[ws_parent],
        help='Migrate legacy linked Git worktrees to standalone session .git/ with alternates',
    )
    s_mig.add_argument('session_id', type=str, nargs='?', default=None, help='Session ID to migrate')
    s_mig.add_argument('--all', dest='all_sessions', action='store_true', help='Migrate all sessions in workspace')
    s_mig.add_argument('--json', action='store_true', help='Output migration result as JSON')

    # session watch (convenience alias for watch add)
    s_watch = session_subparsers.add_parser(
        'watch', parents=[ws_parent],
        help='Register a host-side PR and CI watch for a session (alias for `watch add`)',
    )
    s_watch.add_argument('session_id', type=str, help='Session ID')
    s_watch.add_argument('--pr', '--pr-url', dest='pr', type=str, default=None, help='PR URL or shorthand')
    s_watch.add_argument(
        '--events', nargs='*', default=None,
        help='Event categories to watch: comments, reviews, commits, ci, state',
    )
    s_watch.add_argument('--interval', type=int, default=None, help='Polling interval in seconds')
    s_watch.add_argument('--once', action='store_true', default=False, help='Auto-stop after first wake event')
    s_watch.add_argument(
        '--no-auto-stop', action='store_true', default=False,
        help='Keep watching even after the PR is closed or merged',
    )
    s_watch.add_argument(
        '--notify-backend', choices=['auto', 'agentapi', 'opencode', 'webhook', 'command', 'none'],
        default='auto', help='Wake notification backend (default: auto)',
    )
    s_watch.add_argument('--notify-target', type=str, default=None, help='Conversation ID or webhook URL override')
    s_watch.add_argument(
        '--ignore-author', dest='ignore_authors', action='append', default=None,
        help='GitHub login to ignore for comments and reviews (repeatable)',
    )
    s_watch.add_argument('-m', '--reason', type=str, default='', help='Optional watch description')
    s_watch.add_argument('--no-baseline', action='store_true', default=False, help='Skip initial baseline fetch')
    s_watch.add_argument('--no-daemon', action='store_true', default=False, help='Do not auto-start watch daemon')
    s_watch.add_argument('--json', action='store_true', help='Output result as JSON')

    # git-push (policy-guarded remote push)
    gp_parser = subparsers.add_parser(
        'git-push', parents=[ws_parent],
        help='Push a branch to a Git remote with safety policy validation and audit logging',
    )
    gp_parser.add_argument('-s', '--session', type=str, required=True, help='Active session ID')
    gp_parser.add_argument(
        '-C', '--repo-path', '--repo', dest='repo_path', type=str, default=None,
        help='Path to repository worktree (defaults to the single worktree in sessions/<id>/src/)',
    )
    gp_parser.add_argument('-b', '--branch', type=str, required=True, help='Branch name to push')
    gp_parser.add_argument(
        '-t', '--tag', type=str, default=None,
        help='Optional release version tag (e.g. 3.10.2); delegates to release push (requires approval ticket)',
    )
    gp_parser.add_argument('--remote', type=str, default='origin', help='Remote name (default: origin)')
    gp_parser.add_argument('--force-with-lease', action='store_true', help='Use --force-with-lease')
    gp_parser.add_argument('--force', action='store_true', help='Request force push')
    gp_parser.add_argument('-m', '--reason', type=str, required=True, help='Mandatory explanation for the push')
    gp_parser.add_argument(
        '--approval-ticket-id', '--ticket', dest='approval_ticket_id', type=str, default=None,
        help='Approved ticket ID if pushing to an external contributor fork or release branch',
    )
    gp_parser.add_argument('--dry-run', action='store_true', help='Validate policy without network git push')
    gp_parser.add_argument('--json', action='store_true', help='Output result as JSON')

    # release (ticket-gated release push & bloom-release)
    rel_parser = subparsers.add_parser(
        'release', parents=[ws_parent],
        help='Ticket-gated ROS package release workflow (release push and bloom-release)',
    )
    rel_subparsers = rel_parser.add_subparsers(dest='release_action')

    rel_push = rel_subparsers.add_parser(
        'push', parents=[ws_parent],
        help='Push a local catkin_prepare_release commit and version tag to the upstream distro branch',
    )
    rel_push.add_argument('-s', '--session', type=str, required=True, help='Active session ID')
    rel_push.add_argument(
        '-C', '--repo-path', '--repo', dest='repo_path', type=str, default=None,
        help='Repository path or name (e.g. launch or src/launch)',
    )
    rel_push.add_argument(
        '-b', '--target-branch', '--branch', dest='target_branch', type=str, default='rolling',
        help='Target upstream release/distro branch (default: rolling)',
    )
    rel_push.add_argument(
        '-t', '--tag', type=str, required=True,
        help='Version tag created by catkin_prepare_release --no-push (e.g. 3.10.2)',
    )
    rel_push.add_argument('--remote', type=str, default='origin', help='Remote name (default: origin)')
    rel_push.add_argument('-m', '--reason', type=str, required=True, help='Mandatory explanation for release push')
    rel_push.add_argument(
        '--approval-ticket-id', '--ticket', dest='approval_ticket_id', type=str, default=None,
        help='Approved ticket ID from maintainer',
    )
    rel_push.add_argument('--dry-run', action='store_true', help='Run git push --dry-run after approval')
    rel_push.add_argument('--json', action='store_true', help='Output result as JSON')

    rel_bloom = rel_subparsers.add_parser(
        'bloom', parents=[ws_parent],
        help='Run bloom-release on the host for a ROS repository (requires maintainer approval ticket)',
    )
    rel_bloom.add_argument(
        'repository', nargs='?', default=None,
        help='ROS distro repository name (e.g. launch or launch_ros)',
    )
    rel_bloom.add_argument(
        '--repository', '--repo', dest='repository_opt', type=str, default=None,
        help='ROS distro repository name (e.g. launch or launch_ros)',
    )
    rel_bloom.add_argument('-s', '--session', type=str, required=True, help='Active session ID')
    rel_bloom.add_argument(
        '-r', '--rosdistro', '--ros-distro', '--distro', dest='rosdistro', type=str, default='rolling',
        help='Target ROS distribution (default: rolling)',
    )
    rel_bloom.add_argument(
        '-t', '--track', type=str, default=None,
        help='Release track name (defaults to --rosdistro)',
    )
    rel_bloom.add_argument(
        '-y', '--non-interactive', action='store_true', default=True,
        help='Pass --non-interactive to bloom-release (default: True)',
    )
    rel_bloom.add_argument(
        '--interactive', action='store_true', default=False,
        help='Run bloom-release without --non-interactive',
    )
    rel_bloom.add_argument(
        '--pretend', action='store_true', default=False,
        help='Pass --pretend to bloom-release',
    )
    rel_bloom.add_argument(
        '--no-pull-request', action='store_true', default=False,
        help='Pass --no-pull-request to bloom-release',
    )
    rel_bloom.add_argument(
        '--pull-request-only', '-p', action='store_true', default=False,
        help='Pass --pull-request-only to bloom-release',
    )
    rel_bloom.add_argument('-m', '--reason', type=str, required=True, help='Mandatory explanation for bloom-release')
    rel_bloom.add_argument(
        '--approval-ticket-id', '--ticket', dest='approval_ticket_id', type=str, default=None,
        help='Approved ticket ID from maintainer',
    )
    rel_bloom.add_argument('--dry-run', action='store_true', help='Alias for --pretend')
    rel_bloom.add_argument(
        '--timeout',
        dest='timeout_seconds',
        type=int,
        default=3600,
        help='Maximum total seconds to allow bloom-release to run (default: 3600)',
    )
    rel_bloom.add_argument('--json', action='store_true', help='Output result as JSON')

    # create-pr (policy-guarded PR creation)
    cpr_parser = subparsers.add_parser(
        'create-pr', parents=[ws_parent],
        help='Generate a pre-filled GitHub PR creation URL (default) or create a PR directly via the GitHub API',
    )
    cpr_parser.add_argument('-s', '--session', type=str, required=True, help='Active session ID')
    cpr_parser.add_argument('--repo', type=str, required=True, help='Target repository full name (e.g. ros2/rclcpp)')
    cpr_parser.add_argument('--title', type=str, required=True, help='Pull request title')
    cpr_parser.add_argument('--body', type=str, default='', help='Pull request description')
    cpr_parser.add_argument(
        '-F', '--body-file', dest='body_file', type=str, default=None,
        help='Read pull request description from file (resolved relative to session_dir or /workspace)',
    )
    cpr_parser.add_argument('--head', type=str, required=True, help='Head branch (e.g. wjwwood:feature_branch)')
    cpr_parser.add_argument('--base', type=str, default='rolling', help='Base branch (default: rolling)')
    cpr_parser.add_argument('-m', '--reason', type=str, required=True, help='Mandatory explanation for opening PR')
    cpr_parser.add_argument(
        '--web-url', dest='web_url', action='store_true', default=None,
        help='Generate a pre-filled GitHub compare URL for the maintainer to review in the browser (default)',
    )
    cpr_parser.add_argument(
        '--api', dest='web_url', action='store_false',
        help='Create the Pull Request directly via the GitHub REST API (requires maintainer approval ticket)',
    )
    cpr_parser.add_argument(
        '--approval-ticket-id', '--ticket', dest='approval_ticket_id', type=str, default=None,
        help='Approved ticket ID (when using --api)',
    )
    cpr_parser.add_argument('--dry-run', action='store_true', help='Simulate creation without GitHub API call')
    cpr_parser.add_argument('--json', action='store_true', help='Output result as JSON')

    # edit-pr (policy-guarded PR update)
    epr_parser = subparsers.add_parser(
        'edit-pr', parents=[ws_parent],
        help='Edit an existing GitHub Pull Request title or body with policy validation and approval gating',
    )
    epr_parser.add_argument(
        'pr_target', nargs='?', default=None, help='Optional PR URL or shorthand (e.g. ros2/launch#1025)'
    )
    epr_parser.add_argument('-s', '--session', type=str, required=True, help='Active session ID')
    epr_parser.add_argument('--repo', type=str, default=None, help='Target repository full name (e.g. ros2/launch)')
    epr_parser.add_argument(
        '--number', '--pr-number', dest='number', type=int, default=None, help='Pull request number'
    )
    epr_parser.add_argument('--pr', '--pr-url', dest='pr_opt', type=str, default=None, help='PR URL or shorthand')
    epr_parser.add_argument('--title', type=str, default=None, help='Updated pull request title')
    epr_parser.add_argument('--body', type=str, default=None, help='Updated pull request description')
    epr_parser.add_argument(
        '-F', '--body-file', dest='body_file', type=str, default=None,
        help='Read updated pull request description from file (resolved relative to session_dir or /workspace)',
    )
    epr_parser.add_argument('-m', '--reason', type=str, required=True, help='Mandatory explanation for editing PR')
    epr_parser.add_argument(
        '--approval-ticket-id', '--ticket', dest='approval_ticket_id', type=str, default=None,
        help='Approved ticket ID',
    )
    epr_parser.add_argument('--dry-run', action='store_true', help='Simulate edit without GitHub API call')
    epr_parser.add_argument('--json', action='store_true', help='Output result as JSON')

    # rules
    rules_parser = subparsers.add_parser(
        'rules', parents=[ws_parent], help='View or update maintainer style & preferences'
    )
    rules_subparsers = rules_parser.add_subparsers(dest='rules_action')
    rules_subparsers.add_parser('show', parents=[ws_parent], help='Display maintainer_rules.md')
    r_add = rules_subparsers.add_parser('add', parents=[ws_parent], help='Record a new preference rule')
    r_add.add_argument('category', type=str, help='Category name (e.g. Git, CI, Testing)')
    r_add.add_argument('rule', type=str, help='Rule text description')

    # policy
    policy_parser = subparsers.add_parser(
        'policy', parents=[ws_parent], help='Inspect or test safety policies'
    )
    policy_subparsers = policy_parser.add_subparsers(dest='policy_action')
    policy_subparsers.add_parser('show', parents=[ws_parent], help='Show policy.yaml configuration')
    p_check = policy_subparsers.add_parser(
        'check', parents=[ws_parent], help='Check whether a git push or action is allowed'
    )
    p_check.add_argument('--branch', type=str, required=True, help='Branch name to check')
    p_check.add_argument('--repo', type=str, default=None, help='Repository full name (e.g. ros2/rclcpp)')
    p_check.add_argument('--force', action='store_true', help='Check force push')
    p_check.add_argument('--force-with-lease', action='store_true', help='Check force-with-lease push')

    # audit
    audit_parser = subparsers.add_parser('audit', parents=[ws_parent], help='Inspect audit logs')
    audit_subparsers = audit_parser.add_subparsers(dest='audit_action')
    a_show = audit_subparsers.add_parser(
        'show', parents=[ws_parent], help='Show recent audit log records'
    )
    a_show.add_argument('-n', '--limit', type=int, default=20, help='Maximum number of records to show')
    a_show.add_argument('--session', type=str, default=None, help='Filter by session ID')
    a_show.add_argument('--action-type', type=str, default=None, help='Filter by action type')
    a_show.add_argument('--status', type=str, default=None, help='Filter by status (APPROVED, DENIED, etc.)')

    # approval
    appr_parser = subparsers.add_parser(
        'approval', parents=[ws_parent], help='Manage maintainer approval tickets'
    )
    appr_subparsers = appr_parser.add_subparsers(dest='approval_action')
    appr_list = appr_subparsers.add_parser('list', parents=[ws_parent], help='List approval requests')
    appr_list.add_argument('--status', choices=['PENDING', 'APPROVED', 'REJECTED'], default=None)

    appr_ok = appr_subparsers.add_parser(
        'approve', parents=[ws_parent], help='Approve an approval request'
    )
    appr_ok.add_argument('ticket_id', type=str, help='Ticket ID to approve')
    appr_ok.add_argument('--maintainer', type=str, default='maintainer', help='Approver name')
    appr_ok.add_argument('--comment', type=str, default=None, help='Approval comment')

    appr_no = appr_subparsers.add_parser(
        'reject', parents=[ws_parent], help='Reject an approval request'
    )
    appr_no.add_argument('ticket_id', type=str, help='Ticket ID to reject')
    appr_no.add_argument('--maintainer', type=str, default='maintainer', help='Rejecter name')
    appr_no.add_argument('--comment', type=str, default=None, help='Rejection comment')

    # ci
    ci_parser = subparsers.add_parser(
        'ci', parents=[ws_parent], help='Launch, query, and monitor Jenkins CI runs'
    )
    ci_subparsers = ci_parser.add_subparsers(dest='ci_action')

    ci_list = ci_subparsers.add_parser('list', parents=[ws_parent], help='List tracked CI runs')
    ci_list.add_argument('--session', type=str, default=None, help='Filter by session ID')
    ci_list.add_argument('--pr', type=str, default=None, help='Filter by PR URL or shorthand')
    ci_list.add_argument('--status', type=str, default=None, help='Filter by status (RUNNING, SUCCESS, etc.)')
    ci_list.add_argument('-n', '--limit', type=int, default=20, help='Max records to display')

    ci_status = ci_subparsers.add_parser(
        'status', parents=[ws_parent], help='Get build status for a CI job or PR'
    )
    ci_status.add_argument('target', type=str, help='Jenkins job URL, build number, or PR shorthand')
    ci_status.add_argument('--wait', action='store_true', help='Block and poll until build finishes')
    ci_status.add_argument('--timeout', type=int, default=120, help='Polling timeout in seconds (default: 120)')
    ci_status.add_argument('--interval', type=float, default=5.0, help='Polling interval in seconds (default: 5.0)')

    ci_summary = ci_subparsers.add_parser(
        'summary', parents=[ws_parent], help='Get concise failure diagnosis and log excerpt'
    )
    ci_summary.add_argument('target', type=str, help='Jenkins job URL, build number, or PR shorthand')
    ci_summary.add_argument('--max-lines', type=int, default=50, help='Max lines of error log excerpt')
    ci_summary.add_argument(
        '--tail',
        action='store_true',
        default=False,
        help='Return the raw last lines of console output instead of filtering for error lines',
    )

    ci_cancel = ci_subparsers.add_parser(
        'cancel', parents=[ws_parent], help='Abort a running Jenkins CI job'
    )
    ci_cancel.add_argument('target', type=str, help='Jenkins job URL or build number to cancel')
    ci_cancel.add_argument('--reason', type=str, required=True, help='Reason for aborting the build')

    ci_launch = ci_subparsers.add_parser(
        'launch', parents=[ws_parent],
        help='Launch a Jenkins CI run on ci.ros2.org with rate-limiting & cooldown checks',
    )
    ci_launch.add_argument('pr_target', nargs='?', default=None, help='PR URL or shorthand (e.g. ros2/launch#712)')
    ci_launch.add_argument('--pr', '--pr-url', dest='pr_opt', type=str, default=None, help='PR URL or shorthand')
    ci_launch.add_argument('-s', '--session', type=str, required=True, help='Active session ID')
    ci_launch.add_argument('--distro', '--target-distro', dest='distro', type=str, default=None, help='Target distro')
    ci_launch.add_argument('--job-type', type=str, default=None, help='Jenkins job type (default: ci_launcher)')
    ci_launch.add_argument('--only-fixes-test', action='store_true', help='Only run tests affected by PR')
    ci_launch.add_argument('--packages', nargs='*', default=None, help='ROS package names to build/test')
    ci_launch.add_argument('--colcon-build-args', type=str, default=None, help='Additional colcon build args')
    ci_launch.add_argument('--colcon-test-args', type=str, default=None, help='Additional colcon test args')
    ci_launch.add_argument('--cmake-args', type=str, default=None, help='Additional CMake args')
    ci_launch.add_argument(
        '--extra-repos', '--companion-prs',
        dest='extra_repos', action='extend', nargs='*', default=None,
        help='Companion PRs (owner/repo#num or URL) or extra owner/repo:branch entries',
    )
    ci_launch.add_argument('--comment', action='store_true', help='Post CI build badge comment on the GitHub PR')
    ci_launch.add_argument('-m', '--reason', type=str, required=True, help='Mandatory explanation for launching CI')
    ci_launch.add_argument(
        '--approval-ticket-id', '--ticket', dest='approval_ticket_id', type=str, default=None,
        help='Approved ticket ID if overriding rate-limit cooldown',
    )
    ci_launch.add_argument('--dry-run', action='store_true', help='Validate policy without calling Jenkins')
    ci_launch.add_argument('--json', action='store_true', help='Output result as JSON')

    ci_restart = ci_subparsers.add_parser(
        'find-restarted', parents=[ws_parent],
        help='Check for rescheduled/restarted Jenkins builds and optionally update PR comment',
    )
    ci_restart.add_argument('target', nargs='?', default=None, help='PR or comment URL to inspect')
    ci_restart.add_argument('--pr', '--url', dest='pr_opt', type=str, default=None, help='PR or comment URL')
    ci_restart.add_argument('-s', '--session', type=str, required=True, help='Active session ID')
    ci_restart.add_argument('--update-comment', action='store_true', help='Update GitHub PR comment in-place')
    ci_restart.add_argument('-m', '--reason', type=str, default=None, help='Explanation if updating comment')
    ci_restart.add_argument('--dry-run', action='store_true', help='Perform dry-run discovery without mutating')
    ci_restart.add_argument('--json', action='store_true', help='Output result as JSON')

    # watch (Host-side PR and CI watch manager)
    watch_parser = subparsers.add_parser(
        'watch', parents=[ws_parent],
        help='Manage zero-idle-token host-side PR and CI watches with pluggable wake notifications',
    )
    watch_subparsers = watch_parser.add_subparsers(dest='watch_action')

    w_add = watch_subparsers.add_parser(
        'add', parents=[ws_parent], help='Register a PR and CI watch for a session'
    )
    w_add.add_argument('-s', '--session', type=str, default=None, help='Session ID (inferred from CWD if omitted)')
    w_add.add_argument('--pr', '--pr-url', dest='pr', type=str, default=None, help='PR URL or shorthand')
    w_add.add_argument(
        '--events', nargs='*', default=None,
        help='Event categories: comments, reviews, commits, ci, state (default: all)',
    )
    w_add.add_argument('--interval', type=int, default=None, help='Polling interval in seconds')
    w_add.add_argument('--once', action='store_true', default=False, help='Auto-stop after first wake event')
    w_add.add_argument(
        '--no-auto-stop', action='store_true', default=False,
        help='Keep watching even after the PR is closed or merged',
    )
    w_add.add_argument(
        '--notify-backend', choices=['auto', 'agentapi', 'opencode', 'webhook', 'command', 'none'],
        default='auto', help='Wake notification backend (default: auto)',
    )
    w_add.add_argument('--notify-target', type=str, default=None, help='Conversation ID or webhook URL override')
    w_add.add_argument(
        '--ignore-author', dest='ignore_authors', action='append', default=None,
        help='GitHub login to ignore for comments and reviews (repeatable)',
    )
    w_add.add_argument('-m', '--reason', type=str, default='', help='Optional watch description')
    w_add.add_argument('--no-baseline', action='store_true', default=False, help='Skip initial baseline fetch')
    w_add.add_argument('--no-daemon', action='store_true', default=False, help='Do not auto-start watch daemon')
    w_add.add_argument('--json', action='store_true', help='Output result as JSON')

    w_list = watch_subparsers.add_parser(
        'list', parents=[ws_parent], help='List registered PR and CI watches'
    )
    w_list.add_argument('-s', '--session', type=str, default=None, help='Filter by session ID')
    w_list.add_argument('--all', dest='include_inactive', action='store_true', help='Include stopped/completed watches')
    w_list.add_argument('--json', action='store_true', help='Output result as JSON')

    for rm_alias in ('remove', 'stop'):
        w_rm = watch_subparsers.add_parser(
            rm_alias, parents=[ws_parent], help='Stop an active PR watch by watch ID, PR ref, or session ID'
        )
        w_rm.add_argument('target', nargs='?', default=None, help='Watch ID, PR shorthand/URL, or session ID')
        w_rm.add_argument('-s', '--session', type=str, default=None, help='Session ID whose watches to stop')
        w_rm.add_argument('-m', '--reason', type=str, default='', help='Optional reason for stopping watch')
        w_rm.add_argument('--json', action='store_true', help='Output result as JSON')

    w_check = watch_subparsers.add_parser(
        'check', parents=[ws_parent], help='Run a single poll pass across active PR watches'
    )
    w_check.add_argument('-s', '--session', type=str, default=None, help='Filter by session ID')
    w_check.add_argument('--due-only', action='store_true', default=False, help='Only poll watches past their interval')
    w_check.add_argument('--force', action='store_true', default=False, help='Force poll all matching watches now')
    w_check.add_argument('--dry-run', action='store_true', default=False, help='Detect events without waking/mutating')
    w_check.add_argument('--json', action='store_true', help='Output result as JSON')

    w_status = watch_subparsers.add_parser(
        'status', parents=[ws_parent], help='Show PR watch runner status and active watches'
    )
    w_status.add_argument('--json', action='store_true', help='Output result as JSON')

    w_daemon = watch_subparsers.add_parser(
        'daemon', parents=[ws_parent], help='Manage the standalone host PR watch daemon'
    )
    wd_sub = w_daemon.add_subparsers(dest='daemon_action')

    wd_start = wd_sub.add_parser('start', parents=[ws_parent], help='Start the detached host watch daemon')
    wd_start.add_argument('--tick-seconds', type=float, default=10.0, help='Loop tick interval in seconds')
    wd_start.add_argument(
        '--stay-running', action='store_true', default=False,
        help='Keep daemon running even when there are zero active watches',
    )
    wd_start.add_argument('--json', action='store_true', help='Output result as JSON')

    wd_stop = wd_sub.add_parser('stop', parents=[ws_parent], help='Stop the host watch daemon')
    wd_stop.add_argument('--json', action='store_true', help='Output result as JSON')

    wd_status = wd_sub.add_parser('status', parents=[ws_parent], help='Show host watch daemon status')
    wd_status.add_argument('--json', action='store_true', help='Output result as JSON')

    wd_logs = wd_sub.add_parser('logs', parents=[ws_parent], help='Show trailing watch daemon logs')
    wd_logs.add_argument('-n', '--lines', type=int, default=50, help='Number of trailing log lines (default: 50)')

    wd_run = wd_sub.add_parser('run', parents=[ws_parent], help='Run the watch daemon loop in the foreground')
    wd_run.add_argument('--tick-seconds', type=float, default=10.0, help='Loop tick interval in seconds')
    wd_run.add_argument(
        '--exit-when-idle', dest='exit_when_idle', action='store_true', default=False,
        help='Exit automatically after idle grace period when no active watches remain',
    )
    wd_run.add_argument(
        '--idle-grace', type=float, default=60.0,
        help='Seconds with zero active watches before idle exit (default: 60)',
    )

    # hook
    hook_parser = subparsers.add_parser(
        'hook', parents=[ws_parent], help='Lifecycle hook handlers for automatic container routing'
    )
    hook_subparsers = hook_parser.add_subparsers(dest='hook_action')

    h_pre = hook_subparsers.add_parser(
        'pre-tool-use', parents=[ws_parent], help='Evaluate PreToolUse hook payload from stdin'
    )
    h_pre.add_argument('--session', type=str, default=None, help='Explicit session ID override')

    h_inst = hook_subparsers.add_parser(
        'install', parents=[ws_parent], help='Install PreToolUse container routing hooks'
    )
    h_inst.add_argument('--session', type=str, default=None, help='Install hooks for a specific session ID')
    h_inst.add_argument('--global-hooks', action='store_true', help='Also install in ~/.gemini/config/hooks.json')

    return parser.parse_args(argv)


def handle_watch(args: argparse.Namespace) -> int:
    WatchManagerService = _lazy('WatchManagerService')
    WatchStore = _lazy('WatchStore')
    get_watch_daemon_status = _lazy('get_watch_daemon_status')
    read_watch_daemon_logs = _lazy('read_watch_daemon_logs')
    register_pr_watch = _lazy('register_pr_watch')
    run_watch_daemon_loop = _lazy('run_watch_daemon_loop')
    start_watch_daemon = _lazy('start_watch_daemon')
    stop_watch_daemon = _lazy('stop_watch_daemon')

    ws_path = Path(args.workspace).resolve() if args.workspace else get_default_workspace_path()
    layout = WorkspaceLayout(ws_path)
    if not layout.is_initialized():
        layout.initialize()

    action = getattr(args, 'watch_action', None)
    as_json = bool(getattr(args, 'json', False))

    if action == 'add':
        session_id = getattr(args, 'session', None)
        if not session_id:
            inferred = infer_session_context_from_cwd()
            if inferred:
                session_id = inferred[1]
            elif os.environ.get('ROS_MAINTAINER_SESSION_ID'):
                session_id = os.environ.get('ROS_MAINTAINER_SESSION_ID')
            elif getattr(args, 'pr', None):
                session_id = 'hub'
        if not session_id:
            msg = "Specify -s/--session <session_id> (or run inside sessions/<id>, or pass --pr <ref>)."
            if as_json:
                print(json.dumps({'success': False, 'error': msg}, indent=2))
            else:
                print(f"Error: {msg}", file=sys.stderr)
            return 1

        res = register_pr_watch(
            workspace=layout,
            session_id=session_id,
            pr_ref=getattr(args, 'pr', None),
            events=getattr(args, 'events', None),
            interval_seconds=getattr(args, 'interval', None),
            auto_stop_on_close=not bool(getattr(args, 'no_auto_stop', False)),
            once=bool(getattr(args, 'once', False)),
            notify_backend=getattr(args, 'notify_backend', 'auto') or 'auto',
            notify_target=getattr(args, 'notify_target', None),
            ignore_authors=getattr(args, 'ignore_authors', None),
            reason=getattr(args, 'reason', '') or '',
            capture_baseline=not bool(getattr(args, 'no_baseline', False)),
            ensure_daemon=not bool(getattr(args, 'no_daemon', False)),
        )
        if as_json:
            print(json.dumps(res, indent=2))
            return 0 if res.get('success') else 1
        if not res.get('success'):
            print(f"❌ Failed to register watch: {res.get('error')}", file=sys.stderr)
            return 1
        w = res['watch']
        verb = 'Registered' if res.get('created') else 'Updated'
        runner_mode = (res.get('runner') or {}).get('mode', 'unknown')
        print(
            f"✅ {verb} watch '{w['watch_id']}' for {w['owner']}/{w['repo']}#{w['pr_number']} "
            f"(session: {w['session_id']}, interval: {w['interval_seconds']}s, runner: {runner_mode})"
        )
        print(f"   Events: {', '.join(w['events'])} | Notify: {w['notify_backend']}")
        if res.get('baseline_error'):
            print(f"   ⚠️  Initial baseline check warning: {res['baseline_error']}", file=sys.stderr)
        return 0

    if action == 'list':
        store = WatchStore(layout.watches_path)
        watches = store.list_watches(
            session_id=getattr(args, 'session', None),
            include_inactive=bool(getattr(args, 'include_inactive', False)),
        )
        daemon = get_watch_daemon_status(ws_path)
        payload = {
            'watches': [w.to_dict() for w in watches],
            'count': len(watches),
            'watch_daemon': daemon,
        }
        if as_json:
            print(json.dumps(payload, indent=2))
            return 0
        mode = 'gateway' if daemon.get('gateway_running') else ('daemon' if daemon.get('running') else 'idle')
        print(f"=== PR/CI Watches ({len(watches)} shown, runner: {mode}) ===")
        if not watches:
            print("No matching watches.")
            return 0
        for w in watches:
            print(
                f"- {w.watch_id} [{w.status}] {w.shorthand} "
                f"(session: {w.session_id}, every {w.interval_seconds}s, backend: {w.notify_backend})"
            )
            print(
                f"  events={','.join(w.events)} | notifications={w.notification_count} "
                f"| last_checked={w.last_checked_at or 'never'}"
            )
            if w.last_error:
                print(f"  last_error={w.last_error}")
        return 0

    if action in ('remove', 'stop'):
        target = getattr(args, 'target', None)
        session_id = getattr(args, 'session', None)
        if not target and not session_id:
            inferred = infer_session_context_from_cwd()
            if inferred:
                session_id = inferred[1]
        if not target and not session_id:
            msg = "Specify a watch ID / PR ref or pass -s/--session <session_id>."
            if as_json:
                print(json.dumps({'success': False, 'error': msg}, indent=2))
            else:
                print(f"Error: {msg}", file=sys.stderr)
            return 1

        store = WatchStore(layout.watches_path)
        stopped = store.stop_watch(
            watch_id=target,
            session_id=session_id,
            reason=getattr(args, 'reason', '') or 'Stopped via CLI',
        )
        res = {
            'success': True,
            'stopped_count': len(stopped),
            'stopped': [w.to_dict() for w in stopped],
        }
        if as_json:
            print(json.dumps(res, indent=2))
            return 0
        if not stopped:
            print("ℹ️  No matching active watches found.")
        else:
            for w in stopped:
                print(f"✅ Stopped watch '{w.watch_id}' ({w.shorthand}, session: {w.session_id})")
        return 0

    if action == 'check':
        service = WatchManagerService(layout)
        force = not bool(getattr(args, 'due_only', False))
        results = service.poll_due_watches_once(
            force=force,
            session_id=getattr(args, 'session', None),
            dry_run=bool(getattr(args, 'dry_run', False)),
        )
        if as_json:
            print(json.dumps({'checked': len(results), 'results': results}, indent=2))
            return 0
        if not results:
            print("No active watches checked.")
            return 0
        for item in results:
            ev_count = len(item.get('events') or [])
            label = item.get('shorthand') or item.get('pr_url')
            print(f"- {item['watch_id']} ({label}): {ev_count} new event(s)")
            for ev in item.get('events') or []:
                print(f"  * {ev.get('summary')}")
            if item.get('error'):
                print(f"  ⚠️  {item['error']}")
            if item.get('auto_stopped_reason'):
                print(f"  ℹ️  Auto-stopped: {item['auto_stopped_reason']}")
        return 0

    if action == 'status':
        daemon = get_watch_daemon_status(ws_path)
        store = WatchStore(layout.watches_path)
        active = [w.to_dict() for w in store.list_watches(include_inactive=False)]
        payload = {'watch_daemon': daemon, 'active_watches': active}
        if as_json:
            print(json.dumps(payload, indent=2))
            return 0
        mode = 'gateway' if daemon.get('gateway_running') else ('daemon' if daemon.get('running') else 'idle')
        icon = '🟢' if daemon.get('watch_runner_active') else '⚪'
        print(f"{icon} Watch Runner: {mode} (active watches: {len(active)}, daemon PID: {daemon.get('pid') or 'N/A'})")
        print(f"  - Log file: {daemon.get('log_file')}")
        return 0

    if action == 'daemon':
        d_act = getattr(args, 'daemon_action', None)
        if d_act == 'start':
            res = start_watch_daemon(
                ws_path,
                exit_when_idle=not bool(getattr(args, 'stay_running', False)),
                tick_seconds=float(getattr(args, 'tick_seconds', 10.0) or 10.0),
            )
            if as_json:
                print(json.dumps(res, indent=2))
                return 0 if res.get('success') else 1
            if not res.get('success'):
                print(f"❌ Failed to start watch daemon: {res}", file=sys.stderr)
                return 1
            if res.get('already_running'):
                print(f"ℹ️  Watch daemon already running (PID {res.get('pid')}).")
            else:
                print(f"✅ Started host watch daemon (PID {res.get('pid')}).")
            return 0
        if d_act == 'stop':
            res = stop_watch_daemon(ws_path)
            if as_json:
                print(json.dumps(res, indent=2))
                return 0
            if res.get('status') == 'already_stopped':
                print("ℹ️  Watch daemon is not running.")
            else:
                print(f"✅ Stopped host watch daemon (PID {res.get('pid')}).")
            return 0
        if d_act == 'status':
            res = get_watch_daemon_status(ws_path)
            if as_json:
                print(json.dumps(res, indent=2))
                return 0
            icon = '🟢' if res.get('watch_runner_active') else '⚪'
            print(
                f"{icon} Watch Daemon: running={res.get('running')} (PID={res.get('pid') or 'N/A'}), "
                f"gateway_running={res.get('gateway_running')}, active_watches={res.get('active_watches')}"
            )
            return 0
        if d_act == 'logs':
            text = read_watch_daemon_logs(lines=int(getattr(args, 'lines', 50) or 50))
            if text:
                sys.stdout.write(text)
                if not text.endswith('\n'):
                    sys.stdout.write('\n')
            else:
                print("No watch daemon logs found.")
            return 0
        if d_act == 'run':
            return run_watch_daemon_loop(
                ws_path,
                tick_seconds=float(getattr(args, 'tick_seconds', 10.0) or 10.0),
                exit_when_idle=bool(getattr(args, 'exit_when_idle', False)),
                idle_grace_seconds=float(getattr(args, 'idle_grace', 60.0) or 60.0),
            )
        print("Run `ros-maintainer-harness watch daemon --help` for daemon commands.")
        return 0

    print("Run `ros-maintainer-harness watch --help` for watch commands.")
    return 0


def handle_session_watch(args: argparse.Namespace) -> int:
    args.session = args.session_id
    args.watch_action = 'add'
    return handle_watch(args)


def handle_hook(args: argparse.Namespace) -> int:
    ws_path = Path(args.workspace).resolve() if args.workspace else get_default_workspace_path()
    if args.hook_action == 'pre-tool-use':
        raw = sys.stdin.read().strip()
        if not raw:
            return 0
        try:
            payload = json.loads(raw)
        except Exception:
            return 0
        if not isinstance(payload, dict):
            return 0
        result = evaluate_pre_tool_use(
            payload=payload,
            workspace_root=ws_path,
            explicit_session_id=args.session,
        )
        if result:
            print(json.dumps(result))
        return 0
    elif args.hook_action == 'install':
        layout = WorkspaceLayout(ws_path)
        mgr = SessionManager(layout)
        target_dir = mgr.get_session_dir(args.session) if args.session else ws_path
        written = install_hooks_config(
            target_dir=target_dir,
            workspace_root=ws_path,
            session_id=args.session,
            include_global=args.global_hooks,
        )
        print(f"✅ Installed PreToolUse container routing hooks for '{target_dir}':")
        for fmt, p in written.items():
            print(f"  - {fmt:<12} -> {p}")
        return 0
    return 0


def handle_instructions(args: argparse.Namespace) -> int:
    from .instructions import get_agent_system_prompt
    print(get_agent_system_prompt())
    return 0


def main():
    args = parse_args()

    if not args.command:
        print("Run `ros-maintainer-harness --help` for usage instructions.")
        return 0

    if args.command == 'instructions':
        return handle_instructions(args)
    elif args.command == 'init':
        return handle_init(args)
    elif args.command == 'doctor':
        return handle_doctor(args)
    elif args.command == 'status':
        return handle_status(args)
    elif args.command == 'next':
        return handle_next(args)
    elif args.command == 'token-setup':
        return handle_token_setup(args)
    elif args.command == 'mcp-install':
        return handle_mcp_install(args)
    elif args.command == 'serve':
        return handle_serve(args)
    elif args.command == 'gateway':
        return handle_gateway(args)
    elif args.command == 'hub':
        return handle_hub(args)
    elif args.command == 'redeploy':
        return handle_redeploy(args)
    elif args.command == 'session':
        if args.session_action == 'create':
            return handle_session_create(args)
        elif args.session_action == 'devcontainer':
            return handle_session_devcontainer(args)
        elif args.session_action == 'list':
            return handle_session_list(args)
        elif args.session_action == 'prune':
            return handle_session_prune(args)
        elif args.session_action == 'launch':
            return handle_session_launch(args)
        elif args.session_action == 'mcp-config':
            return handle_session_mcp_config(args)
        elif args.session_action == 'from-pr':
            return handle_session_from_pr(args)
        elif args.session_action == 'up':
            return handle_session_up(args)
        elif args.session_action == 'exec':
            return handle_session_exec(args)
        elif args.session_action == 'down':
            return handle_session_down(args)
        elif args.session_action == 'inspect-mounts':
            return handle_session_inspect_mounts(args)
        elif args.session_action == 'attach-info':
            return handle_session_attach_info(args)
        elif args.session_action == 'attach':
            return handle_session_attach(args)
        elif args.session_action == 'start-conversation':
            return handle_session_start_conversation(args)
        elif args.session_action == 'status':
            return handle_session_status(args)
        elif args.session_action == 'migrate-worktrees':
            return handle_session_migrate_worktrees(args)
        elif args.session_action == 'watch':
            return handle_session_watch(args)
        else:
            print("Run `ros-maintainer-harness session --help` for session commands.")
            return 0
    elif args.command == 'git-push':
        return handle_git_push(args)
    elif args.command == 'release':
        return handle_release(args)
    elif args.command == 'create-pr':
        return handle_create_pr(args)
    elif args.command == 'edit-pr':
        return handle_edit_pr(args)
    elif args.command == 'rules':
        return handle_rules(args)
    elif args.command == 'policy':
        return handle_policy(args)
    elif args.command == 'audit':
        return handle_audit(args)
    elif args.command == 'approval':
        return handle_approval(args)
    elif args.command == 'ci':
        return handle_ci(args)
    elif args.command == 'watch':
        return handle_watch(args)
    elif args.command == 'hook':
        return handle_hook(args)

    return 0


def infer_session_context_from_cwd(
    cwd: Optional[Path] = None,
) -> Optional[Tuple[Path, str, Path, str]]:
    """
    Infer (workspace_root, session_id, session_dir, container_workdir) from a host directory
    inside `<workspace_root>/sessions/<session_id>[/<subdir>]`.
    """
    try:
        cur = (cwd or Path.cwd()).resolve()
    except Exception:
        return None
    parts = cur.parts
    for idx in range(len(parts) - 1, -1, -1):
        if parts[idx] == 'sessions' and idx + 1 < len(parts):
            ws_root = Path(*parts[:idx])
            session_id = parts[idx + 1]
            session_dir = ws_root / 'sessions' / session_id
            rel_parts = parts[idx + 2:]
            container_workdir = '/workspace' + ('/' + '/'.join(rel_parts) if rel_parts else '')
            return ws_root, session_id, session_dir, container_workdir
    return None


def infer_workspace_root_from_cwd(cwd: Optional[Path] = None) -> Optional[Path]:
    """
    Walk up from `cwd` looking for a maintainer workspace root containing `sessions/` and `config/`.
    """
    try:
        cur = (cwd or Path.cwd()).resolve()
    except Exception:
        return None
    for candidate in (cur, *cur.parents):
        try:
            if (candidate / 'sessions').is_dir() and (candidate / 'config').is_dir():
                return candidate
        except Exception:
            continue
    return None


def session_exec_main(argv: Optional[List[str]] = None) -> int:
    """
    Concise CLI entry point (`rmah-session-exec`) for executing commands inside a session container.
    Automatically infers workspace root, session ID, and container working directory from the host CWD
    when invoked inside `<workspace_root>/sessions/<session_id>[/<subdir>]`.
    """
    parser = argparse.ArgumentParser(
        prog='rmah-session-exec',
        description='Execute a command inside the active ROS session sandbox container',
    )
    parser.add_argument('-w', '--workspace', type=str, default=None, help='Maintainer workspace root')
    parser.add_argument('-s', '--session', type=str, default=None, help='Session ID (inferred from CWD if omitted)')
    parser.add_argument(
        '-d', '--workdir', type=str, default=None, help='Container workdir (inferred from CWD if omitted)'
    )
    parser.add_argument('--timeout', type=int, default=600, help='Command timeout in seconds (default: 600)')
    parser.add_argument('--no-auto-start', action='store_true', help='Do not auto-start container if stopped')
    parser.add_argument('exec_command', nargs=argparse.REMAINDER, help='Command to execute inside container')

    args = parser.parse_args(argv)
    inferred = infer_session_context_from_cwd()
    inferred_ws = inferred[0] if inferred else infer_workspace_root_from_cwd()

    ws_path = (
        Path(args.workspace).resolve()
        if args.workspace
        else (inferred_ws if inferred_ws else get_default_workspace_path())
    )
    session_id = args.session or (inferred[1] if inferred else os.environ.get('ROS_MAINTAINER_SESSION_ID'))
    workdir = args.workdir or (inferred[3] if inferred else '/workspace')

    cmd_parts = list(args.exec_command or [])
    while cmd_parts:
        opt = cmd_parts.pop(0)
        if opt == '--':
            break
        elif opt in ('-d', '--workdir') and cmd_parts:
            workdir = cmd_parts.pop(0)
        elif opt in ('-s', '--session') and cmd_parts:
            session_id = cmd_parts.pop(0)
        elif opt in ('-w', '--workspace') and cmd_parts:
            ws_path = Path(cmd_parts.pop(0)).resolve()
        elif opt == '--timeout' and cmd_parts:
            try:
                args.timeout = int(cmd_parts.pop(0))
            except ValueError:
                pass
        elif opt == '--no-auto-start':
            args.no_auto_start = True
        else:
            cmd_parts.insert(0, opt)
            break

    if cmd_parts and cmd_parts[0] == '--':
        cmd_parts = cmd_parts[1:]

    if cmd_parts:
        command_str = ' '.join(cmd_parts) if len(cmd_parts) > 1 else cmd_parts[0]
    elif not sys.stdin.isatty():
        command_str = sys.stdin.read().strip()
    else:
        command_str = ''

    if not session_id:
        print(
            "Error: Could not infer session ID from current working directory. "
            "Run inside <workspace>/sessions/<session_id> or pass -s <session_id>.",
            file=sys.stderr,
        )
        return 1

    if not command_str:
        print("Error: Provide a command to execute inside the session container.", file=sys.stderr)
        return 1

    layout = WorkspaceLayout(ws_path)
    mgr = SessionManager(layout)
    if not mgr.session_exists(session_id):
        print(f"Error: Session '{session_id}' does not exist in '{ws_path}'.", file=sys.stderr)
        return 1

    session_dir = mgr.get_session_dir(session_id)
    info = mgr.get_session_info(session_id)
    distro = info.distro if info and info.distro else 'rolling'

    res = exec_in_session_container(
        session_id=session_id,
        command=command_str,
        workdir=workdir,
        timeout=args.timeout,
        auto_start=not args.no_auto_start,
        session_dir=session_dir,
        workspace_root=layout.root,
        distro=distro,
    )
    if res.get('stdout'):
        sys.stdout.write(res['stdout'])
    if res.get('stderr'):
        sys.stderr.write(res['stderr'])
    return int(res.get('returncode', 0 if res.get('success') else 1))


if __name__ == '__main__':
    sys.exit(main())
