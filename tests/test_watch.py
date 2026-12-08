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

import asyncio
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from ros_maintainer_agent_harness.audit import read_audit_records
from ros_maintainer_agent_harness.auth import caller_context, CallerIdentity
from ros_maintainer_agent_harness.ci import CITracker
from ros_maintainer_agent_harness.cli import handle_watch, parse_args
from ros_maintainer_agent_harness.config import WatchPolicy
from ros_maintainer_agent_harness.hub import get_workspace_status
from ros_maintainer_agent_harness.server import create_mcp_server
from ros_maintainer_agent_harness.watch import (
    GitHubPRPoller,
    WatchEvent,
    WatchManagerService,
    WatchNotifier,
    WatchStore,
)
from ros_maintainer_agent_harness.workspace import WorkspaceLayout
from ros_maintainer_agent_harness.worktree import SessionManager, write_session_metadata


def _call_mcp_tool(mcp_server, tool_name: str, **kwargs) -> dict:
    res = asyncio.run(mcp_server.call_tool(tool_name, kwargs))
    if isinstance(res, tuple) and len(res) == 2 and isinstance(res[1], dict):
        if 'result' not in res[1]:
            return res[1]
    content_list = getattr(res, 'content', None)
    if content_list is None:
        content_list = res[0] if isinstance(res, tuple) else res
    for item in content_list:
        text = getattr(item, 'text', None)
        if text is not None:
            stripped = text.strip()
            if stripped.startswith('{'):
                return json.loads(stripped)
            return {'success': True, 'text': text}
    raise AssertionError(f"Unexpected call_tool response for {tool_name}: {res!r}")


class _FakeResponse:
    def __init__(self, status_code: int, payload=None, headers=None):
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}

    def json(self):
        return self._payload


class TestWatchManager(unittest.TestCase):

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.temp_dir.name)
        self.ws_root = self.tmp_path / 'ws'
        self.state_dir = self.tmp_path / 'state'
        self._env_patch = patch.dict(
            os.environ,
            {
                'ROS_MAINTAINER_STATE_DIR': str(self.state_dir),
                'ROS_MAINTAINER_DISABLE_WATCH_DAEMON_AUTOSTART': '1',
            },
        )
        self._env_patch.start()
        self.layout = WorkspaceLayout(self.ws_root)
        self.layout.initialize()
        self.mgr = SessionManager(self.layout)
        self.session = self.mgr.create_session('pr-ament_lint-613', topic='Fix linter')
        write_session_metadata(
            self.session.session_dir,
            {
                'pr_ref': 'ament/ament_lint#613',
                'pr_url': 'https://github.com/ament/ament_lint/pull/613',
                'conversation_id': 'conv-session-613',
                'hub_conversation_id': 'conv-hub-root',
                'started_by_hub': True,
            },
        )

    def tearDown(self):
        self._env_patch.stop()
        self.temp_dir.cleanup()

    def test_watch_store_upsert_dedup_limits_and_readonly_list(self):
        # Listing on an uninitialized path must not create parent directories
        uninit_watches = self.tmp_path / 'uninit' / 'audit' / 'watches.json'
        empty_store = WatchStore(uninit_watches)
        self.assertEqual(empty_store.list_watches(), [])
        self.assertFalse(uninit_watches.parent.exists())

        store = WatchStore(self.layout.watches_path)
        w1, created1 = store.upsert_watch(
            session_id='pr-ament_lint-613',
            pr_ref='ament/ament_lint#613',
            interval_seconds=10,  # clamped to min_interval_seconds=30
            min_interval_seconds=30,
            max_active_watches=2,
        )
        self.assertTrue(created1)
        self.assertEqual(w1.interval_seconds, 30)
        self.assertEqual(w1.pr_url, 'https://github.com/ament/ament_lint/pull/613')

        # Upsert same (session, pr) updates in-place instead of creating a duplicate
        w1_upd, created_again = store.upsert_watch(
            session_id='pr-ament_lint-613',
            pr_ref='https://github.com/ament/ament_lint/pull/613',
            events=['comments', 'ci'],
            interval_seconds=120,
            max_active_watches=2,
        )
        self.assertFalse(created_again)
        self.assertEqual(w1_upd.watch_id, w1.watch_id)
        self.assertEqual(w1_upd.events, ['comments', 'ci'])
        self.assertEqual(w1_upd.interval_seconds, 120)

        # Second distinct watch fits limit=2, third raises RuntimeError
        w2, created2 = store.upsert_watch(
            session_id='pr-ament_lint-613',
            pr_ref='ros2/rclcpp#100',
            max_active_watches=2,
        )
        self.assertTrue(created2)
        with self.assertRaises(RuntimeError):
            store.upsert_watch(
                session_id='pr-ament_lint-613',
                pr_ref='ros2/rclcpp#101',
                max_active_watches=2,
            )

        # Stop by watch_id, then stop remaining by session_id
        stopped1 = store.stop_watch(watch_id=w2.watch_id, reason='done')
        self.assertEqual(len(stopped1), 1)
        self.assertEqual(stopped1[0].watch_id, w2.watch_id)

        stopped2 = store.stop_watch(session_id='pr-ament_lint-613')
        self.assertEqual(len(stopped2), 1)
        self.assertEqual(stopped2[0].watch_id, w1.watch_id)
        self.assertEqual(store.list_watches(include_inactive=False), [])
        self.assertEqual(len(store.list_watches(include_inactive=True)), 2)

    def test_session_prune_automatically_stops_active_watches(self):
        store = WatchStore(self.layout.watches_path)
        w, _ = store.upsert_watch(
            session_id='pr-ament_lint-613',
            pr_ref='ament/ament_lint#613',
        )
        self.assertEqual(len(store.list_watches(session_id='pr-ament_lint-613')), 1)

        pruned = self.mgr.prune_session('pr-ament_lint-613', force=True)
        self.assertTrue(pruned)
        self.assertEqual(store.list_watches(session_id='pr-ament_lint-613'), [])
        all_w = store.list_watches(session_id='pr-ament_lint-613', include_inactive=True)
        self.assertEqual(all_w[0].watch_id, w.watch_id)
        self.assertEqual(all_w[0].status, 'STOPPED')

    def test_poller_etag_304_and_event_detection(self):
        store = WatchStore(self.layout.watches_path)
        watch, _ = store.upsert_watch(
            session_id='pr-ament_lint-613',
            pr_ref='ament/ament_lint#613',
            ignore_authors=['wjwwood'],
        )

        # Seed a Jenkins CI run in CITracker
        ci_tracker = CITracker(self.layout.ci_runs_path)
        ci_tracker.record_run(
            pr_url=watch.pr_url,
            session_id=watch.session_id,
            job_name='ci_launcher',
            build_num=42,
            job_url='https://ci.ros2.org/job/ci_launcher/42/',
            status='RUNNING',
            parameters={},
        )

        # Phase 1: baseline capture
        phase = {'step': 1}
        seen_if_none_match = []

        def fake_get(url, headers=None, timeout=15):
            headers = headers or {}
            if 'If-None-Match' in headers:
                seen_if_none_match.append((url, headers['If-None-Match']))
            step = phase['step']
            if step == 1:
                if url.endswith('/pulls/613'):
                    return _FakeResponse(
                        200,
                        {'state': 'open', 'merged': False, 'draft': False, 'head': {'sha': 'aaa11111'}},
                        {'ETag': '"etag-pr-1"'},
                    )
                if '/issues/613/comments' in url:
                    return _FakeResponse(
                        200,
                        [{'id': 10, 'user': {'login': 'alice'}, 'body': 'initial'}],
                        {'ETag': '"e-ic-1"'},
                    )
                if '/pulls/613/comments' in url:
                    return _FakeResponse(200, [], {'ETag': '"e-rc-1"'})
                if '/pulls/613/reviews' in url:
                    return _FakeResponse(200, [], {'ETag': '"e-rv-1"'})
                if '/check-runs' in url:
                    return _FakeResponse(
                        200,
                        {'check_runs': [{'name': 'flake8', 'status': 'in_progress', 'conclusion': None}]},
                        {'ETag': '"e-ck-1"'},
                    )
                if url.endswith('/status'):
                    return _FakeResponse(
                        200,
                        {'statuses': [{'context': 'dco', 'state': 'pending'}]},
                        {'ETag': '"e-st-1"'},
                    )
            if step == 2:
                return _FakeResponse(304, None, {})
            if step == 3:
                if url.endswith('/pulls/613'):
                    return _FakeResponse(
                        200,
                        {'state': 'open', 'merged': False, 'draft': False, 'head': {'sha': 'bbb22222'}},
                        {'ETag': '"etag-pr-3"'},
                    )
                if '/issues/613/comments' in url:
                    return _FakeResponse(
                        200,
                        [
                            {'id': 10, 'user': {'login': 'alice'}, 'body': 'initial'},
                            {'id': 11, 'user': {'login': 'wjwwood'}, 'body': 'ignored own comment'},
                            {
                                'id': 12,
                                'user': {'login': 'contributor'},
                                'body': 'Pushed requested fix!',
                                'html_url': 'https://gh/c/12',
                            },
                        ],
                        {'ETag': '"e-ic-3"'},
                    )
                if '/pulls/613/comments' in url:
                    return _FakeResponse(
                        200,
                        [{'id': 20, 'user': {'login': 'reviewer'}, 'path': 'setup.py', 'body': 'Nit here'}],
                        {'ETag': '"e-rc-3"'},
                    )
                if '/pulls/613/reviews' in url:
                    return _FakeResponse(
                        200,
                        [{'id': 30, 'state': 'CHANGES_REQUESTED', 'user': {'login': 'reviewer'}, 'body': 'Please fix'}],
                        {'ETag': '"e-rv-3"'},
                    )
                if '/check-runs' in url:
                    return _FakeResponse(
                        200,
                        {'check_runs': [{'name': 'flake8', 'status': 'completed', 'conclusion': 'failure'}]},
                        {'ETag': '"e-ck-3"'},
                    )
                if url.endswith('/status'):
                    return _FakeResponse(
                        200,
                        {'statuses': [{'context': 'dco', 'state': 'success'}]},
                        {'ETag': '"e-st-3"'},
                    )
            if step == 4:
                if url.endswith('/pulls/613'):
                    return _FakeResponse(
                        200,
                        {'state': 'closed', 'merged': True, 'draft': False, 'head': {'sha': 'bbb22222'}},
                        {'ETag': '"etag-pr-4"'},
                    )
                return _FakeResponse(304, None, {})
            raise AssertionError(f"Unexpected GET {url} in step {step}")

        fake_session = MagicMock()
        fake_session.get.side_effect = fake_get
        fake_jenkins = MagicMock()
        fake_jenkins.fetch_build_status.return_value = {'success': True, 'status': 'RUNNING'}

        poller = GitHubPRPoller(
            self.layout,
            session=fake_session,
            token='fake-token',
            jenkins_mgr=fake_jenkins,
        )

        # Step 1: baseline only emits 0 events
        ev1, err1, closed1 = poller.poll_watch(watch, capture_baseline_only=True)
        self.assertIsNone(err1)
        self.assertFalse(closed1)
        self.assertEqual(ev1, [])
        self.assertEqual(watch.etags.get('pr'), '"etag-pr-1"')
        self.assertEqual(watch.baseline.get('head_sha'), 'aaa11111')

        # Step 2: all 304 Not Modified -> sends ETags, emits 0 events
        phase['step'] = 2
        ev2, err2, closed2 = poller.poll_watch(watch, capture_baseline_only=False)
        self.assertIsNone(err2)
        self.assertFalse(closed2)
        self.assertEqual(ev2, [])
        self.assertTrue(any(etag == '"etag-pr-1"' for _, etag in seen_if_none_match))

        # Step 3: comment + ignored comment + inline comment + review + commit + check + status + Jenkins UNSTABLE
        phase['step'] = 3
        fake_jenkins.fetch_build_status.return_value = {'success': True, 'status': 'UNSTABLE'}
        ev3, err3, closed3 = poller.poll_watch(watch, capture_baseline_only=False)
        self.assertIsNone(err3)
        self.assertFalse(closed3)
        kinds = {e.kind for e in ev3}
        self.assertEqual(
            kinds,
            {'commit', 'issue_comment', 'review_comment', 'review', 'ci_check', 'ci_status', 'jenkins_ci'},
        )
        # Ignored author 'wjwwood' must not appear in events
        self.assertFalse(any(e.author == 'wjwwood' for e in ev3))

        # Step 4: PR merged -> emits state event and pr_closed=True
        phase['step'] = 4
        ev4, err4, closed4 = poller.poll_watch(watch, capture_baseline_only=False)
        self.assertIsNone(err4)
        self.assertTrue(closed4)
        self.assertEqual([e.kind for e in ev4], ['state'])
        self.assertIn('MERGED', ev4[0].summary)

    def test_notifier_backends_triage_webhook_policy_and_no_resurrection(self):
        store = WatchStore(self.layout.watches_path)
        watch, _ = store.upsert_watch(
            session_id='pr-ament_lint-613',
            pr_ref='ament/ament_lint#613',
            notify_backend='agentapi',
        )
        events = [WatchEvent(kind='issue_comment', summary='New comment by @alice on ament/ament_lint#613')]

        # 1. agentapi backend strips ANTIGRAVITY_SOURCE_METADATA and ANTIGRAVITY_PROJECT_ID
        notifier = WatchNotifier(self.layout, state_dir=self.state_dir)
        with patch.dict(
            os.environ,
            {'ANTIGRAVITY_SOURCE_METADATA': 'meta', 'ANTIGRAVITY_PROJECT_ID': 'proj'},
        ):
            with patch('ros_maintainer_agent_harness.hub.find_agentapi_executable', return_value='/usr/bin/agentapi'):
                with patch(
                    'ros_maintainer_agent_harness.watch.subprocess.run',
                    return_value=subprocess.CompletedProcess([], 0, stdout='sent', stderr=''),
                ) as mock_run:
                    res = notifier.notify(watch, events)
                    self.assertTrue(res['delivered'])
                    self.assertEqual(res['backend'], 'agentapi')
                    call_argv = mock_run.call_args.args[0]
                    self.assertEqual(call_argv[:3], ['/usr/bin/agentapi', 'send-message', 'conv-session-613'])
                    self.assertNotIn('-m', call_argv)
                    call_env = mock_run.call_args.kwargs['env']
                    self.assertNotIn('ANTIGRAVITY_SOURCE_METADATA', call_env)
                    self.assertNotIn('ANTIGRAVITY_PROJECT_ID', call_env)

        # 2. Webhook policy blocks non-localhost unless allow_remote_webhooks=True
        watch.notify_backend = 'webhook'
        watch.notify_target = 'https://evil.example.com/hook'
        res_blocked = notifier.notify(watch, events)
        self.assertFalse(res_blocked['delivered'])
        self.assertIn('blocked by policy', res_blocked['error'])

        watch.notify_target = 'http://127.0.0.1:9999/hook'
        with patch('ros_maintainer_agent_harness.watch.requests.post', return_value=_FakeResponse(200)) as mock_post:
            res_local = notifier.notify(watch, events)
            self.assertTrue(res_local['delivered'])
            mock_post.assert_called_once()

        # 3. OpenCode backend sends message to existing session
        watch.notify_backend = 'opencode'
        write_session_metadata(
            self.session.session_dir,
            {'opencode_url': 'http://127.0.0.1:4100', 'opencode_session_id': 'oc-sess-7'},
        )
        with patch(
            'ros_maintainer_agent_harness.hub.seed_opencode_session_prompt',
            return_value={'success': True, 'opencode_session_id': 'oc-sess-7'},
        ) as mock_oc:
            res_oc = notifier.notify(watch, events)
            self.assertTrue(res_oc['delivered'])
            self.assertEqual(res_oc['backend'], 'opencode')
            self.assertEqual(mock_oc.call_args.kwargs['existing_session_id'], 'oc-sess-7')

        # 4. System-1 triage suppresses wake when command returns {"wake": false}
        triage_notifier = WatchNotifier(
            self.layout,
            policy=WatchPolicy(triage_command='triage-bin --fast'),
            state_dir=self.state_dir,
        )
        with patch(
            'ros_maintainer_agent_harness.watch.subprocess.run',
            return_value=subprocess.CompletedProcess(
                [], 0, stdout='{"wake": false, "summary": "bot noise"}', stderr=''
            ),
        ):
            res_sup = triage_notifier.notify(watch, events)
            self.assertFalse(res_sup['delivered'])
            self.assertTrue(res_sup['suppressed_by_triage'])

        # 5. Notifying after session directory is deleted does NOT resurrect the pruned session
        watch.notify_backend = 'none'
        self.mgr.prune_session('pr-ament_lint-613', force=True)
        self.assertFalse(self.session.session_dir.exists())
        res_pruned = notifier.notify(watch, events)
        self.assertTrue(res_pruned['delivered'])
        self.assertFalse(self.session.session_dir.exists())
        records = read_audit_records(self.layout.audit_log_path, limit=20)
        self.assertTrue(any(r.get('action') == 'pr_watch_notify' for r in records))

    def test_watch_manager_service_once_auto_stop_and_pruned_cleanup(self):
        store = WatchStore(self.layout.watches_path)
        w_once, _ = store.upsert_watch(
            session_id='pr-ament_lint-613',
            pr_ref='ament/ament_lint#613',
            once=True,
            notify_backend='none',
        )
        # Seed baseline so first poll_due_watches_once is a real check (not baseline capture)
        w_once.baseline = {'state': 'OPEN', 'head_sha': 'abc'}
        store.update_watch(w_once)

        fake_poller = MagicMock()
        fake_poller.poll_watch.return_value = (
            [WatchEvent(kind='issue_comment', summary='Hello')],
            None,
            False,
        )
        svc = WatchManagerService(self.layout, poller=fake_poller, state_dir=self.state_dir)
        out = svc.poll_due_watches_once(force=True)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]['auto_stopped_reason'], 'one-shot watch triggered')
        self.assertEqual(store.list_watches(include_inactive=False), [])

        # Missing session directory auto-stops watch without polling GitHub
        w_ghost, _ = store.upsert_watch(
            session_id='deleted-session-999',
            pr_ref='ros2/rclcpp#1',
            notify_backend='none',
        )
        fake_poller.reset_mock()
        out_ghost = svc.poll_due_watches_once(force=True)
        self.assertEqual(len(out_ghost), 1)
        self.assertEqual(out_ghost[0]['action'], 'auto_stopped_pruned_session')
        fake_poller.poll_watch.assert_not_called()
        self.assertEqual(store.list_watches(include_inactive=False), [])

    def test_cli_watch_commands_and_hub_status_integration(self):
        args_add = parse_args([
            '-w', str(self.ws_root),
            'watch', 'add', '-s', 'pr-ament_lint-613',
            '--events', 'comments', 'ci',
            '--interval', '90',
            '--no-baseline', '--no-daemon', '--json',
        ])
        buf = io.StringIO()
        with patch('sys.stdout', buf):
            rc = handle_watch(args_add)
        self.assertEqual(rc, 0)
        added = json.loads(buf.getvalue())
        self.assertTrue(added['success'])
        watch_id = added['watch']['watch_id']
        self.assertEqual(added['watch']['events'], ['comments', 'ci'])

        # Hub status includes active watches count and per-session watches
        ws_status = get_workspace_status(self.layout, check_containers=False, state_dir=self.state_dir)
        self.assertEqual(ws_status['summary']['active_watches'], 1)
        self.assertEqual(len(ws_status['active_watches']), 1)
        sess_entry = next(s for s in ws_status['sessions'] if s['session_id'] == 'pr-ament_lint-613')
        self.assertEqual(len(sess_entry['watches']), 1)

        # CLI list
        args_list = parse_args(['-w', str(self.ws_root), 'watch', 'list', '-s', 'pr-ament_lint-613', '--json'])
        buf_list = io.StringIO()
        with patch('sys.stdout', buf_list):
            rc_list = handle_watch(args_list)
        self.assertEqual(rc_list, 0)
        self.assertEqual(json.loads(buf_list.getvalue())['count'], 1)

        # CLI remove
        args_rm = parse_args([
            '-w', str(self.ws_root), 'watch', 'remove', watch_id, '-s', 'pr-ament_lint-613', '--json',
        ])
        buf_rm = io.StringIO()
        with patch('sys.stdout', buf_rm):
            rc_rm = handle_watch(args_rm)
        self.assertEqual(rc_rm, 0)
        self.assertEqual(json.loads(buf_rm.getvalue())['stopped_count'], 1)

    def test_mcp_watch_tools_and_rbac_isolation(self):
        s2 = self.mgr.create_session('pr-rclcpp-200', topic='Admin session')
        write_session_metadata(
            s2.session_dir,
            {
                'pr_ref': 'ros2/rclcpp#200',
                'pr_url': 'https://github.com/ros2/rclcpp/pull/200',
                'started_by_hub': False,
            },
        )
        mcp = create_mcp_server(self.layout, require_auth=True)

        # Pre-seed an admin watch on s2 without live HTTP
        store = WatchStore(self.layout.watches_path)
        s2_watch, _ = store.upsert_watch(session_id='pr-rclcpp-200', pr_ref='ros2/rclcpp#200')

        # 1. session:pr-ament_lint-613 can register, list, and stop its own watch, but never s2's
        s1_caller = CallerIdentity(role='session:pr-ament_lint-613', token_id='tok_s1')
        with caller_context(s1_caller):
            with patch(
                'ros_maintainer_agent_harness.watch.GitHubPRPoller.poll_watch',
                return_value=([], None, False),
            ):
                reg = _call_mcp_tool(mcp, 'watch_pr', session_id='pr-ament_lint-613', notify_backend='none')
            self.assertTrue(reg['success'])
            s1_wid = reg['watch']['watch_id']

            # Listing from session:s1 only sees s1's watches (not s2's)
            listed = _call_mcp_tool(mcp, 'list_watches')
            self.assertEqual(listed['count'], 1)
            self.assertEqual(listed['watches'][0]['session_id'], 'pr-ament_lint-613')

            # Denied: registering or stopping s2's watch by session_id or watch_id
            bad_reg = _call_mcp_tool(mcp, 'watch_pr', session_id='pr-rclcpp-200')
            self.assertFalse(bad_reg['authorized'])

            bad_unwatch = _call_mcp_tool(mcp, 'unwatch_pr', watch_id=s2_watch.watch_id)
            self.assertFalse(bad_unwatch['authorized'])

            # Allowed: stopping own watch
            ok_unwatch = _call_mcp_tool(mcp, 'unwatch_pr', watch_id=s1_wid)
            self.assertTrue(ok_unwatch['success'])
            self.assertEqual(ok_unwatch['stopped_count'], 1)

        # 2. hub caller can watch s1 (started_by_hub=True), denied on s2 (started_by_hub=False)
        hub_caller = CallerIdentity(role='hub', token_id='tok_hub')
        with caller_context(hub_caller):
            with patch(
                'ros_maintainer_agent_harness.watch.GitHubPRPoller.poll_watch',
                return_value=([], None, False),
            ):
                hub_s1 = _call_mcp_tool(mcp, 'watch_pr', session_id='pr-ament_lint-613', notify_backend='none')
            self.assertTrue(hub_s1['success'])

            hub_s2 = _call_mcp_tool(mcp, 'watch_pr', session_id='pr-rclcpp-200')
            self.assertFalse(hub_s2['authorized'])

            hub_unwatch_s2 = _call_mcp_tool(mcp, 'unwatch_pr', watch_id=s2_watch.watch_id)
            self.assertFalse(hub_unwatch_s2['authorized'])


if __name__ == '__main__':
    unittest.main()
