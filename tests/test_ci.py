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

from pathlib import Path
import tempfile
import unittest

from unittest.mock import MagicMock, patch

from ros_maintainer_agent_harness.ci import (
    CIMonitorService,
    CITracker,
    JenkinsManager,
    parse_pr_url,
)


class TestCI(unittest.TestCase):

    def test_parse_pr_url(self):
        self.assertEqual(
            parse_pr_url('https://github.com/ros2/rclcpp/pull/160'),
            ('ros2/rclcpp', 160),
        )
        self.assertEqual(
            parse_pr_url('https://github.com/ros2/rclcpp/pull/160#issuecomment-123456'),
            ('ros2/rclcpp', 160),
        )
        self.assertEqual(
            parse_pr_url('https://github.com/ros2/rclcpp/pull/160?tab=files'),
            ('ros2/rclcpp', 160),
        )
        self.assertEqual(
            parse_pr_url('https://github.com/ros2/rclcpp/pull/160/files'),
            ('ros2/rclcpp', 160),
        )
        self.assertEqual(
            parse_pr_url('ros2/rosidl_typesupport_fastrtps#99'),
            ('ros2/rosidl_typesupport_fastrtps', 99),
        )
        self.assertEqual(parse_pr_url('invalid_url'), (None, None))

    def test_ci_tracker_extended(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            tracker_file = Path(temp_dir) / 'ci_runs.json'
            tracker = CITracker(tracker_file)

            # Initially 0 active runs
            self.assertEqual(tracker.get_active_runs_count('ros2/rclcpp#160'), 0)
            self.assertIsNone(tracker.get_seconds_since_last_run('ros2/rclcpp#160'))

            # Record run
            rec = tracker.record_run(
                pr_url='ros2/rclcpp#160',
                session_id='session-1',
                job_name='ci_launcher',
                build_num=123,
                job_url='https://ci.ros2.org/job/ci_launcher/123/',
                status='RUNNING',
            )
            self.assertEqual(rec.status, 'RUNNING')
            self.assertEqual(tracker.get_active_runs_count('ros2/rclcpp#160'), 1)
            self.assertEqual(len(tracker.get_active_runs()), 1)

            # Lookup by ID / URL
            self.assertIsNotNone(tracker.get_run('https://ci.ros2.org/job/ci_launcher/123/'))
            self.assertIsNotNone(tracker.get_run('123'))
            self.assertIsNotNone(tracker.get_run('ros2/rclcpp#160'))

            # Update run with test summary
            test_summary = {'total': 100, 'passed': 98, 'failed': 2, 'skipped': 0, 'failures': [{'name': 'test_1'}]}
            updated = tracker.update_run(
                job_url='https://ci.ros2.org/job/ci_launcher/123/',
                status='FAILURE',
                duration_seconds=150.5,
                test_summary=test_summary,
                failure_reason='2 tests failed',
            )
            self.assertIsNotNone(updated)
            self.assertEqual(updated.status, 'FAILURE')
            self.assertEqual(updated.duration_seconds, 150.5)
            self.assertEqual(tracker.get_active_runs_count('ros2/rclcpp#160'), 0)

            # List runs with filters
            list_res = tracker.list_runs(session_id='session-1', status='FAILURE')
            self.assertEqual(len(list_res), 1)

    def test_jenkins_manager_fetch_build_status(self):
        tracker = MagicMock()
        mgr = JenkinsManager(ci_server='https://ci.ros2.org', tracker=tracker)

        # Mock successful build response
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            'building': False,
            'result': 'SUCCESS',
            'duration': 120000,
            'estimatedDuration': 130000,
            'fullDisplayName': 'ci_launcher #123',
            'artifacts': [{'fileName': 'results.tar.gz', 'relativePath': 'results.tar.gz'}],
        }

        with patch.object(mgr.session, 'get', return_value=mock_resp):
            res = mgr.fetch_build_status('https://ci.ros2.org/job/ci_launcher/123/')
            self.assertTrue(res['success'])
            self.assertEqual(res['status'], 'SUCCESS')
            self.assertEqual(res['duration_seconds'], 120.0)
            self.assertEqual(len(res['artifacts']), 1)

    def test_jenkins_manager_fetch_test_report(self):
        mgr = JenkinsManager(ci_server='https://ci.ros2.org')

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            'totalCount': 10,
            'failCount': 1,
            'skipCount': 0,
            'suites': [
                {
                    'cases': [
                        {
                            'className': 'rclcpp.test_executor',
                            'name': 'test_race_condition',
                            'status': 'FAILED',
                            'errorDetails': 'Expected: true, Actual: false',
                            'errorStackTrace': 'test_executor.cpp:45',
                            'duration': 0.5,
                        },
                        {
                            'className': 'rclcpp.test_executor',
                            'name': 'test_clean_shutdown',
                            'status': 'PASSED',
                            'duration': 0.1,
                        },
                    ]
                }
            ],
        }

        with patch.object(mgr.session, 'get', return_value=mock_resp):
            rep = mgr.fetch_test_report('https://ci.ros2.org/job/ci_launcher/123/')
            self.assertTrue(rep['success'])
            self.assertEqual(rep['total'], 10)
            self.assertEqual(rep['failed'], 1)
            self.assertEqual(rep['passed'], 9)
            self.assertEqual(len(rep['failures']), 1)
            self.assertEqual(rep['failures'][0]['name'], 'test_race_condition')
            self.assertEqual(rep['failures'][0]['error_details'], 'Expected: true, Actual: false')

    def test_jenkins_manager_fetch_console_excerpt(self):
        mgr = JenkinsManager(ci_server='https://ci.ros2.org')

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = (
            "Starting build...\n"
            "Scanning dependencies...\n"
            "/workspace/src/rclcpp/src/executor.cpp:42:10: error: 'mutex' was not declared in this scope\n"
            "   42 |   std::lock_guard<std::mutex> lock(mutex_);\n"
            "FAILED: CMakeFiles/rclcpp.dir/src/executor.cpp.o\n"
            "ninja: build stopped: subcommand failed.\n"
        )

        with patch.object(mgr.session, 'get', return_value=mock_resp):
            excerpt = mgr.fetch_console_excerpt('https://ci.ros2.org/job/ci_launcher/123/', max_lines=10)
            self.assertIn("error: 'mutex' was not declared", excerpt)
            self.assertIn("FAILED: CMakeFiles/rclcpp.dir/src/executor.cpp.o", excerpt)

    def test_jenkins_manager_cancel_job(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            tracker = CITracker(Path(temp_dir) / 'ci_runs.json')
            tracker.record_run(
                pr_url='ros2/rclcpp#160',
                session_id='session-1',
                job_name='ci_launcher',
                build_num=123,
                job_url='https://ci.ros2.org/job/ci_launcher/123/',
            )
            mgr = JenkinsManager(ci_server='https://ci.ros2.org', tracker=tracker)

            mock_resp = MagicMock()
            mock_resp.status_code = 200

            with patch.object(mgr.session, 'post', return_value=mock_resp):
                res = mgr.cancel_job('https://ci.ros2.org/job/ci_launcher/123/')
                self.assertTrue(res['success'])
                self.assertEqual(res['status'], 'CANCELLED')
                self.assertEqual(tracker.get_run('123').status, 'CANCELLED')

    def test_ci_monitor_service_lifecycle(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            tracker_file = temp_path / 'ci_runs.json'
            sessions_dir = temp_path / 'sessions'
            session_dir = sessions_dir / 'session-1'
            session_dir.mkdir(parents=True)
            audit_log = temp_path / 'audit.jsonl'

            tracker = CITracker(tracker_file)
            tracker.record_run(
                pr_url='ros2/rclcpp#160',
                session_id='session-1',
                job_name='ci_launcher',
                build_num=123,
                job_url='https://ci.ros2.org/job/ci_launcher/123/',
                status='RUNNING',
            )

            mgr = JenkinsManager(ci_server='https://ci.ros2.org', tracker=tracker)

            # Mock build status changing to SUCCESS
            mock_build = {
                'success': True,
                'status': 'SUCCESS',
                'building': False,
                'result': 'SUCCESS',
                'duration_seconds': 45.0,
                'artifacts': [],
            }
            mock_test = {'success': True, 'total': 10, 'passed': 10, 'failed': 0, 'skipped': 0}

            with patch.object(mgr, 'fetch_build_status', return_value=mock_build):
                with patch.object(mgr, 'fetch_test_report', return_value=mock_test):
                    service = CIMonitorService(
                        tracker=tracker,
                        jenkins_mgr=mgr,
                        sessions_dir=sessions_dir,
                        audit_log_path=audit_log,
                        poll_interval_seconds=1.0,
                    )
                    # 1. Test synchronous poll
                    completed = service.poll_active_runs_once()
                    self.assertEqual(len(completed), 1)
                    self.assertEqual(completed[0].status, 'SUCCESS')

                    # 2. Test start and stop
                    try:
                        service.start()
                        self.assertTrue(service.is_running())
                    finally:
                        service.stop()
                    self.assertFalse(service.is_running())

                    # Verify timeline entry was recorded
                    timeline_text = (session_dir / 'timeline.md').read_text(encoding='utf-8')
                    self.assertIn('🏆 **Milestone**: Jenkins CI Succeeded', timeline_text)
                    self.assertIn('Build #123 finished successfully in 45.0s', timeline_text)

    def test_jenkins_manager_live_launch_ci_with_gist_and_child_jobs(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            tracker = CITracker(Path(temp_dir) / 'ci_runs.json')
            mgr = JenkinsManager(
                ci_server='https://ci.ros2.org',
                tracker=tracker,
                auth=('testuser', 'testtoken'),
            )

            def fake_get(url, **kwargs):
                resp = MagicMock()
                resp.status_code = 200
                if 'ros2.repos' in url:
                    resp.text = (
                        "repositories:\n"
                        "  ros2/launch:\n"
                        "    type: git\n"
                        "    url: https://github.com/ros2/launch.git\n"
                        "    version: rolling\n"
                    )
                elif '/pulls/1002' in url:
                    resp.json.return_value = {
                        'head': {
                            'ref': 'fix-unique-junit-test-names',
                            'repo': {'full_name': 'sachingp19/launch'},
                        },
                        'base': {
                            'repo': {'full_name': 'ros2/launch'},
                        },
                    }
                elif 'crumbIssuer' in url:
                    resp.json.return_value = {
                        'crumbRequestField': 'Jenkins-Crumb',
                        'crumb': 'crumb-123',
                    }
                elif '/job/ci_launcher/api/json' in url:
                    resp.json.return_value = {'nextBuildNumber': 38000}
                elif 'consoleText' in url:
                    resp.text = (
                        "Started by user testuser\n"
                        "* Linux [![Build Status](http://ci.ros2.org/buildStatus/icon?job=ci_linux&build=25001)]"
                        "(http://ci.ros2.org/job/ci_linux/25001/)\n"
                        "* Windows [![Build Status](http://ci.ros2.org/buildStatus/icon?job=ci_windows&build=26001)]"
                        "(http://ci.ros2.org/job/ci_windows/26001/)\n"
                        "Finished: SUCCESS\n"
                    )
                return resp

            captured_posts = []

            def fake_post(url, **kwargs):
                captured_posts.append((url, kwargs))
                resp = MagicMock()
                resp.status_code = 201
                if 'api.github.com/gists' in url:
                    resp.json.return_value = {
                        'html_url': 'https://gist.github.com/testuser/abc123',
                        'files': {
                            'ros2.repos': {
                                'raw_url': 'https://gist.githubusercontent.com/testuser/abc123/raw/ros2.repos',
                            },
                        },
                    }
                elif 'buildWithParameters' in url:
                    resp.status_code = 302
                elif '/issues/1002/comments' in url:
                    resp.json.return_value = {
                        'html_url': 'https://github.com/ros2/launch/pull/1002#issuecomment-999',
                    }
                return resp

            with patch.object(mgr.session, 'get', side_effect=fake_get):
                with patch.object(mgr.session, 'post', side_effect=fake_post):
                    res = mgr.launch_ci(
                        session_id='pr-launch-1002',
                        pr_url='ros2/launch#1002',
                        target_distro='rolling',
                        only_fixes_test=True,
                        packages=['launch'],
                        comment=True,
                        dry_run=False,
                    )

            self.assertTrue(res['success'])
            self.assertEqual(res['build_num'], 38000)
            self.assertEqual(
                res['gist_url'],
                'https://gist.githubusercontent.com/testuser/abc123/raw/ros2.repos',
            )
            self.assertEqual(len(res['child_jobs']), 2)
            self.assertEqual(res['child_jobs'][0]['job_name'], 'ci_linux')
            self.assertEqual(res['child_jobs'][0]['build_num'], 25001)
            self.assertIn('--packages-up-to launch', res['parameters']['CI_BUILD_ARGS'])
            self.assertIn('--packages-select launch', res['parameters']['CI_TEST_ARGS'])
            self.assertEqual(res['parameters']['CI_EL_RELEASE'], '10')
            self.assertEqual(res['parameters']['CI_SCRIPTS_BRANCH'], 'master')

            # Verify Jenkins buildWithParameters POST used form `data` with `json` field
            jenkins_posts = [kw for url, kw in captured_posts if 'buildWithParameters' in url]
            self.assertEqual(len(jenkins_posts), 1)
            self.assertIn('data', jenkins_posts[0])
            self.assertIn('json', jenkins_posts[0]['data'])
            self.assertFalse(jenkins_posts[0].get('allow_redirects', True))

            self.assertEqual(
                res['comment_url'],
                'https://github.com/ros2/launch/pull/1002#issuecomment-999',
            )
            runs = tracker.list_runs(session_id='pr-launch-1002')
            self.assertEqual(len(runs), 3)

    def test_detect_session_packages_and_auto_launch(self):
        import json
        from ros_maintainer_agent_harness.ci import detect_session_packages
        from ros_maintainer_agent_harness.server import perform_launch_jenkins_ci
        from ros_maintainer_agent_harness.workspace import WorkspaceLayout

        with tempfile.TemporaryDirectory() as temp_dir:
            ws = WorkspaceLayout(Path(temp_dir))
            ws.initialize()
            session_dir = ws.sessions_dir / 'pr-launch-712'
            pkg_dir = session_dir / 'src' / 'launch' / 'launch'
            (pkg_dir / 'actions').mkdir(parents=True)
            (session_dir / 'src' / 'launch' / '.git').mkdir(parents=True)
            (pkg_dir / 'package.xml').write_text(
                '<?xml version="1.0"?>\n<package format="3">\n  <name>launch</name>\n</package>\n',
                encoding='utf-8',
            )
            (session_dir / 'session.json').write_text(
                json.dumps({
                    'session_id': 'pr-launch-712',
                    'pr_ref': 'ros2/launch#712',
                    'pr_url': 'https://github.com/ros2/launch/pull/712',
                    'distro': 'rolling',
                    'changed_files': ['launch/actions/include_launch_description.py'],
                }),
                encoding='utf-8',
            )

            detected = detect_session_packages(session_dir)
            self.assertEqual(detected, ['launch'])

            res = perform_launch_jenkins_ci(
                workspace=ws,
                session_id='pr-launch-712',
                reason='Test auto-detected PR URL and packages',
                dry_run=True,
            )
            self.assertTrue(res['success'])
            self.assertEqual(res['packages'], ['launch'])
            self.assertEqual(res['details']['target_distro'], 'rolling')

    def test_jenkins_manager_auth_retry_on_403(self):
        mgr = JenkinsManager(ci_server='https://ci.ros2.org')
        resp_403 = MagicMock()
        resp_403.status_code = 403
        resp_403.text = 'Authentication required'

        resp_200 = MagicMock()
        resp_200.status_code = 200
        resp_200.json.return_value = {
            'building': False,
            'result': 'SUCCESS',
            'duration': 12000,
            'estimatedDuration': 15000,
            'artifacts': [],
            'fullDisplayName': 'ci_linux #30675',
        }

        def fake_resolve():
            mgr.auth = ('testuser', 'testtoken')
            mgr.session.auth = mgr.auth
            return mgr.auth

        with patch.object(mgr, '_resolve_github_auth', side_effect=fake_resolve) as mock_resolve:
            with patch.object(mgr.session, 'get', side_effect=[resp_403, resp_200]) as mock_get:
                status = mgr.fetch_build_status('https://ci.ros2.org/job/ci_linux/30675/')
                self.assertTrue(status['success'])
                self.assertEqual(status['status'], 'SUCCESS')
                self.assertEqual(mock_resolve.call_count, 1)
                self.assertEqual(mock_get.call_count, 2)

    def test_find_restarted_ci_live_discovery_and_comment_update(self):
        mgr = JenkinsManager(
            ci_server='https://ci.ros2.org',
            auth=('testuser', 'testtoken'),
        )
        comment_body = (
            "Gist: https://gist.githubusercontent.com/testuser/abcdef123456/raw/ros2.repos\n"
            "BUILD args: --packages-above-and-dependencies rclcpp\n"
            "TEST args: --packages-above rclcpp\n"
            "ROS Distro: rolling\n"
            "Job: ci_launcher\n"
            "ci_launcher ran: https://ci.ros2.org/job/ci_launcher/38000\n"
            "* Linux [![Build Status](http://ci.ros2.org/buildStatus/icon?job=ci_linux&build=25001)]"
            "(http://ci.ros2.org/job/ci_linux/25001/)\n"
            "* Windows [![Build Status](http://ci.ros2.org/buildStatus/icon?job=ci_windows&build=26001)]"
            "(http://ci.ros2.org/job/ci_windows/26001/)\n"
        )

        def fake_get(url, **kwargs):
            resp = MagicMock()
            resp.status_code = 200
            if 'api.github.com/repos/ros2/rclcpp/issues/160/comments' in url:
                resp.json.return_value = [
                    {
                        'id': 987654,
                        'html_url': 'https://github.com/ros2/rclcpp/pull/160#issuecomment-987654',
                        'body': comment_body,
                    }
                ]
            elif '/job/ci_linux/api/json' in url:
                resp.json.return_value = {
                    'builds': [
                        {'number': 25005, 'result': 'SUCCESS', 'building': False},
                        {'number': 25001, 'result': 'ABORTED', 'building': False},
                    ]
                }
            elif '/job/ci_linux/25005/api/json' in url:
                resp.json.return_value = {
                    'building': False,
                    'result': 'SUCCESS',
                    'actions': [
                        {'causes': [{'upstreamProject': 'ci_launcher', 'upstreamBuild': 38000}]},
                    ],
                }
            elif '/job/ci_linux/25001/api/json' in url:
                resp.json.return_value = {
                    'building': False,
                    'result': 'ABORTED',
                    'actions': [
                        {'causes': [{'upstreamProject': 'ci_launcher', 'upstreamBuild': 38000}]},
                    ],
                }
            elif '/job/ci_windows/api/json' in url:
                resp.json.return_value = {'builds': []}
            elif '/queue/api/json' in url:
                resp.json.return_value = {
                    'items': [
                        {
                            'id': 444,
                            'task': {'name': 'ci_windows'},
                            'causes': [{'upstreamProject': 'ci_launcher', 'upstreamBuild': 38000}],
                            'params': 'CI_ROS2_REPOS_URL=https://gist.githubusercontent.com/testuser/abcdef123456',
                        }
                    ]
                }
            return resp

        mock_patch_resp = MagicMock()
        mock_patch_resp.status_code = 200

        with patch.object(mgr.session, 'get', side_effect=fake_get):
            with patch.object(mgr.session, 'patch', return_value=mock_patch_resp) as mock_patch:
                res = mgr.find_restarted_ci('ros2/rclcpp#160', update_comment=True, dry_run=False)
                self.assertTrue(res['success'])
                self.assertEqual(res['restarted_jobs_found'], 1)
                self.assertEqual(res['restarted_jobs'][0]['job_name'], 'ci_linux')
                self.assertEqual(res['restarted_jobs'][0]['initial_build'], 25001)
                self.assertEqual(res['restarted_jobs'][0]['latest_build'], 25005)
                self.assertEqual(len(res['queued_jobs']), 1)
                self.assertEqual(res['queued_jobs'][0]['job_name'], 'ci_windows')
                self.assertEqual(res['queued_jobs'][0]['queue_item_id'], 444)
                self.assertTrue(res['updated_comment'])
                self.assertIn('/ci_linux/25005/', res['updated_comment_markdown'])
                self.assertEqual(mock_patch.call_count, 1)

    def test_create_ci_gist_deduplicates_fork_extra_repos_and_discovers_companion_prs(self):
        import yaml

        with tempfile.TemporaryDirectory() as temp_dir:
            tracker = CITracker(Path(temp_dir) / 'ci_runs.json')
            mgr = JenkinsManager(
                ci_server='https://ci.ros2.org',
                tracker=tracker,
                auth=('testuser', 'testtoken'),
            )

            master_repos_yaml = (
                "repositories:\n"
                "  ros2/rosidl:\n"
                "    type: git\n"
                "    url: https://github.com/ros2/rosidl.git\n"
                "    version: rolling\n"
                "  ros2/rosidl_dds:\n"
                "    type: git\n"
                "    url: https://github.com/ros2/rosidl_dds.git\n"
                "    version: rolling\n"
                "  ros2/rosidl_python:\n"
                "    type: git\n"
                "    url: https://github.com/ros2/rosidl_python.git\n"
                "    version: rolling\n"
                "  ros2/rosidl_typesupport:\n"
                "    type: git\n"
                "    url: https://github.com/ros2/rosidl_typesupport.git\n"
                "    version: rolling\n"
                "  ros2/rosidl_typesupport_fastrtps:\n"
                "    type: git\n"
                "    url: https://github.com/ros2/rosidl_typesupport_fastrtps.git\n"
                "    version: rolling\n"
                "  ros2/rclcpp:\n"
                "    type: git\n"
                "    url: https://github.com/ros2/rclcpp.git\n"
                "    version: rolling\n"
            )

            def fake_get(url, **kwargs):
                resp = MagicMock()
                resp.status_code = 200
                if 'ros2.repos' in url:
                    resp.text = master_repos_yaml
                elif url == 'https://api.github.com/repos/ros2/rosidl/pulls/1013':
                    resp.json.return_value = {
                        'head': {
                            'ref': 'nwn-rosidl-find-package-idl',
                            'repo': {'full_name': 'nwn/rosidl'},
                        },
                        'base': {'repo': {'full_name': 'ros2/rosidl'}},
                    }
                elif url == 'https://api.github.com/repos/nwn/rosidl_dds':
                    resp.json.return_value = {
                        'full_name': 'nwn/rosidl_dds',
                        'parent': {'full_name': 'ros2/rosidl_dds'},
                        'source': {'full_name': 'ros2/rosidl_dds'},
                    }
                elif url == 'https://api.github.com/repos/ros2/rosidl_dds/pulls':
                    resp.json.return_value = [{'number': 66}]
                elif url == 'https://api.github.com/repos/ros2/rosidl_python/pulls/260':
                    resp.json.return_value = {
                        'head': {
                            'ref': 'nwn-rosidl-find-package-idl',
                            'repo': {'full_name': 'nwn/rosidl_python'},
                        },
                        'base': {'repo': {'full_name': 'ros2/rosidl_python'}},
                    }
                elif url == 'https://api.github.com/repos/ros2/rosidl_typesupport/pulls/185':
                    resp.json.return_value = {
                        'head': {
                            'ref': 'nwn-rosidl-find-package-idl',
                            'repo': {'full_name': 'nwn/rosidl_typesupport'},
                        },
                        'base': {'repo': {'full_name': 'ros2/rosidl_typesupport'}},
                    }
                elif url == 'https://api.github.com/repos/nwn/rosidl_typesupport_fastrtps':
                    # Simulate missing fork metadata so basename fallback removes ros2/rosidl_typesupport_fastrtps
                    resp.status_code = 404
                    resp.json.return_value = {}
                elif url == 'https://api.github.com/repos/ros2/rosidl_typesupport_fastrtps/pulls':
                    resp.json.return_value = []
                elif 'crumbIssuer' in url:
                    resp.json.return_value = {'crumbRequestField': 'Jenkins-Crumb', 'crumb': 'c'}
                elif '/job/ci_launcher/api/json' in url:
                    resp.json.return_value = {'nextBuildNumber': 20900}
                elif 'consoleText' in url:
                    resp.text = (
                        "* Linux [![Build Status](http://ci.ros2.org/buildStatus/icon?job=ci_linux&build=31100)]"
                        "(http://ci.ros2.org/job/ci_linux/31100/)\n"
                    )
                else:
                    resp.json.return_value = {}
                return resp

            captured_gist_payloads = []

            def fake_post(url, **kwargs):
                resp = MagicMock()
                resp.status_code = 201
                if 'api.github.com/gists' in url:
                    captured_gist_payloads.append(kwargs.get('json'))
                    resp.json.return_value = {
                        'html_url': 'https://gist.github.com/testuser/rosidl1013',
                        'files': {
                            'ros2.repos': {
                                'raw_url': 'https://gist.githubusercontent.com/testuser/rosidl1013/raw/ros2.repos',
                            },
                        },
                    }
                elif 'buildWithParameters' in url:
                    resp.status_code = 302
                elif '/issues/1013/comments' in url:
                    resp.json.return_value = {
                        'html_url': 'https://github.com/ros2/rosidl/pull/1013#issuecomment-1013',
                    }
                return resp

            with patch.object(mgr.session, 'get', side_effect=fake_get):
                with patch.object(mgr.session, 'post', side_effect=fake_post):
                    res = mgr.launch_ci(
                        session_id='pr-rosidl-1013',
                        pr_url='ros2/rosidl#1013',
                        target_distro='rolling',
                        extra_repos=[
                            'nwn/rosidl_dds:nwn-rosidl-find-package-idl',
                            'ros2/rosidl_python#260',
                            'https://github.com/ros2/rosidl_typesupport/pull/185',
                            'nwn/rosidl_typesupport_fastrtps:nwn-rosidl-find-package-idl',
                        ],
                        comment=True,
                        dry_run=False,
                    )

            self.assertTrue(res['success'])
            self.assertEqual(len(captured_gist_payloads), 1)
            gist_payload = captured_gist_payloads[0]
            parsed_yaml = yaml.safe_load(gist_payload['files']['ros2.repos']['content'])
            repos = parsed_yaml['repositories']

            # Fork overrides must be present and upstream ros2/* duplicates must be removed
            for fork_key in (
                'nwn/rosidl',
                'nwn/rosidl_dds',
                'nwn/rosidl_python',
                'nwn/rosidl_typesupport',
                'nwn/rosidl_typesupport_fastrtps',
            ):
                self.assertIn(fork_key, repos)
                self.assertEqual(repos[fork_key]['version'], 'nwn-rosidl-find-package-idl')
            for upstream_key in (
                'ros2/rosidl',
                'ros2/rosidl_dds',
                'ros2/rosidl_python',
                'ros2/rosidl_typesupport',
                'ros2/rosidl_typesupport_fastrtps',
            ):
                self.assertNotIn(upstream_key, repos)
            self.assertIn('ros2/rclcpp', repos)

            expected_prs = [
                'ros2/rosidl#1013',
                'ros2/rosidl_dds#66',
                'ros2/rosidl_python#260',
                'ros2/rosidl_typesupport#185',
            ]
            self.assertEqual(res['pull_requests'], expected_prs)
            self.assertIn(
                'CI input for PRs ros2/rosidl#1013, ros2/rosidl_dds#66, '
                'ros2/rosidl_python#260, ros2/rosidl_typesupport#185',
                gist_payload['description'],
            )
            self.assertIn(
                'Pull Requests:\n'
                '* ros2/rosidl#1013\n'
                '* ros2/rosidl_dds#66\n'
                '* ros2/rosidl_python#260\n'
                '* ros2/rosidl_typesupport#185\n',
                res['comment_markdown'],
            )

    def test_create_ci_gist_rejects_malformed_extra_repos(self):
        mgr = JenkinsManager(ci_server='https://ci.ros2.org', auth=('testuser', 'testtoken'))

        def fake_get(url, **kwargs):
            resp = MagicMock()
            resp.status_code = 200
            if 'ros2.repos' in url:
                resp.text = "repositories:\n  ros2/rosidl:\n    type: git\n    url: x\n    version: rolling\n"
            else:
                resp.json.return_value = {
                    'head': {'ref': 'branch', 'repo': {'full_name': 'nwn/rosidl'}},
                    'base': {'repo': {'full_name': 'ros2/rosidl'}},
                }
            return resp

        with patch.object(mgr.session, 'get', side_effect=fake_get):
            with self.assertRaises(ValueError):
                mgr.create_ci_gist(
                    repo='ros2/rosidl',
                    pr_num=1013,
                    target_distro='rolling',
                    token='testtoken',
                    extra_repos=['missing-branch-separator'],
                )
            with self.assertRaises(ValueError):
                mgr.create_ci_gist(
                    repo='ros2/rosidl',
                    pr_num=1013,
                    target_distro='rolling',
                    token='testtoken',
                    extra_repos=['https://github.com/ros2/rosidl_dds'],
                )

    def test_detect_session_packages_multi_repo_with_root_package_xml(self):
        import json
        from ros_maintainer_agent_harness.ci import detect_session_packages

        with tempfile.TemporaryDirectory() as temp_dir:
            session_dir = Path(temp_dir) / 'pr-rosidl-1013'
            multi_pkg = session_dir / 'src' / 'rosidl' / 'rosidl_cmake'
            (multi_pkg / 'cmake').mkdir(parents=True)
            (session_dir / 'src' / 'rosidl' / '.git').mkdir(parents=True)
            (multi_pkg / 'package.xml').write_text(
                '<package format="3"><name>rosidl_cmake</name></package>\n',
                encoding='utf-8',
            )
            (multi_pkg / 'cmake' / 'rosidl_generate_interfaces.cmake').write_text('# cmake\n', encoding='utf-8')

            single_repo = session_dir / 'src' / 'rosidl_dds_single'
            (single_repo / '.git').mkdir(parents=True)
            (single_repo / 'package.xml').write_text(
                '<package format="3"><name>rosidl_dds_single</name></package>\n',
                encoding='utf-8',
            )

            (session_dir / 'session.json').write_text(
                json.dumps({
                    'session_id': 'pr-rosidl-1013',
                    'changed_files': ['rosidl_cmake/cmake/rosidl_generate_interfaces.cmake'],
                }),
                encoding='utf-8',
            )

            detected = detect_session_packages(session_dir)
            self.assertEqual(detected, ['rosidl_cmake', 'rosidl_dds_single'])

    def test_refresh_active_runs_for_pr_and_pr_url_matching(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            tracker = CITracker(Path(temp_dir) / 'ci_runs.json')
            full_pr_url = 'https://github.com/ros2/rosidl/pull/1013'
            for job_name, b_num in [('ci_linux', 31039), ('ci_windows', 29878)]:
                tracker.record_run(
                    pr_url=full_pr_url,
                    session_id='pr-rosidl-1013',
                    job_name=job_name,
                    build_num=b_num,
                    job_url=f'https://ci.ros2.org/job/{job_name}/{b_num}/',
                    status='RUNNING',
                )

            # Cross-format matching between full GitHub PR URL and owner/repo#num shorthand
            self.assertEqual(tracker.get_active_runs_count('ros2/rosidl#1013'), 2)
            self.assertIsNotNone(tracker.get_run('ros2/rosidl#1013'))
            self.assertEqual(len(tracker.list_runs(pr_url='ros2/rosidl#1013')), 2)

            mgr = JenkinsManager(ci_server='https://ci.ros2.org', tracker=tracker)
            mock_failed = {
                'success': True,
                'status': 'FAILURE',
                'building': False,
                'result': 'FAILURE',
                'duration_seconds': 95.0,
                'artifacts': [],
            }
            with patch.object(mgr, 'fetch_build_status', return_value=mock_failed):
                updated = mgr.refresh_active_runs_for_pr('ros2/rosidl#1013')

            self.assertEqual(updated, 2)
            self.assertEqual(tracker.get_active_runs_count(full_pr_url), 0)
            self.assertEqual(tracker.get_active_runs_count('ros2/rosidl#1013'), 0)
            self.assertEqual(tracker.get_run('31039').status, 'FAILURE')

    def test_fetch_build_status_and_poll_when_queued(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            tracker = CITracker(Path(temp_dir) / 'ci_runs.json')
            mgr = JenkinsManager(
                ci_server='https://ci.ros2.org',
                tracker=tracker,
                auth=('testuser', 'testtoken'),
            )

            # 1. Untracked queued build via /queue/api/json + nextBuildNumber vs bogus build #99999
            def fake_untracked_get(url, **kwargs):
                resp = MagicMock()
                resp.status_code = 200
                if url.endswith('/job/ci_launcher/20862/api/json') or url.endswith('/job/ci_launcher/99999/api/json'):
                    resp.status_code = 404
                    resp.text = 'Not Found'
                elif '/queue/api/json' in url:
                    resp.json.return_value = {
                        'items': [
                            {'id': 501, 'task': {'name': 'ci_launcher'}, 'why': 'Waiting for next available executor'},
                        ]
                    }
                elif 'tree=nextBuildNumber' in url:
                    resp.json.return_value = {'nextBuildNumber': 20862}
                return resp

            with patch.object(mgr.session, 'get', side_effect=fake_untracked_get):
                queued_st = mgr.fetch_build_status('https://ci.ros2.org/job/ci_launcher/20862/')
                self.assertTrue(queued_st['success'])
                self.assertEqual(queued_st['status'], 'QUEUED')
                self.assertTrue(queued_st.get('queued'))

                missing_st = mgr.fetch_build_status('https://ci.ros2.org/job/ci_launcher/99999/')
                self.assertFalse(missing_st['success'])
                self.assertEqual(missing_st['status'], 'NOT_FOUND')

            # 2. Tracked queued build with queue_item_url that shifts to #20863 and completes during --wait poll
            tracker.record_run(
                pr_url='https://github.com/ros2/rosidl/pull/988',
                session_id='rosidl-perf',
                job_name='ci_launcher',
                build_num=20862,
                job_url='https://ci.ros2.org/job/ci_launcher/20862/',
                status='QUEUED',
                queue_item_url='https://ci.ros2.org/queue/item/777/',
            )
            self.assertEqual(tracker.get_active_runs_count('ros2/rosidl#988'), 1)

            queue_calls = {'count': 0}

            def fake_poll_get(url, **kwargs):
                resp = MagicMock()
                resp.status_code = 200
                if url.endswith('/job/ci_launcher/20862/api/json'):
                    resp.status_code = 404
                elif url.endswith('/queue/item/777/api/json'):
                    queue_calls['count'] += 1
                    if queue_calls['count'] == 1:
                        resp.json.return_value = {'why': 'Waiting for executor', 'executable': {}}
                    else:
                        resp.json.return_value = {
                            'executable': {
                                'number': 20863,
                                'url': 'https://ci.ros2.org/job/ci_launcher/20863/',
                            },
                        }
                elif url.endswith('/job/ci_launcher/20863/api/json'):
                    resp.json.return_value = {
                        'building': False,
                        'result': 'SUCCESS',
                        'duration': 8000,
                        'estimatedDuration': 10000,
                        'artifacts': [],
                        'fullDisplayName': 'ci_launcher #20863',
                    }
                elif url.endswith('/job/ci_launcher/20863/testReport/api/json'):
                    resp.status_code = 404
                return resp

            with patch.object(mgr.session, 'get', side_effect=fake_poll_get):
                poll_res = mgr.poll_job_until_complete(
                    'https://ci.ros2.org/job/ci_launcher/20862/',
                    timeout_seconds=10.0,
                    poll_interval_seconds=0.05,
                )

            self.assertTrue(poll_res['success'])
            self.assertEqual(poll_res['status'], 'SUCCESS')
            self.assertEqual(poll_res['job_url'], 'https://ci.ros2.org/job/ci_launcher/20863')
            shifted_rec = tracker.get_run('20863')
            self.assertIsNotNone(shifted_rec)
            self.assertEqual(shifted_rec.build_num, 20863)

    def test_find_restarted_ci_backfills_missing_launcher_badges_and_shifted_build(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            tracker = CITracker(Path(temp_dir) / 'ci_runs.json')
            tracker.record_run(
                pr_url='https://github.com/ros2/rosidl/pull/988',
                session_id='rosidl-perf',
                job_name='ci_launcher',
                build_num=20862,
                job_url='https://ci.ros2.org/job/ci_launcher/20862/',
                status='QUEUED',
                parameters={
                    'CI_ROS2_REPOS_URL': 'https://gist.githubusercontent.com/wjwwood/gist988hash/raw/ros2.repos',
                },
            )
            mgr = JenkinsManager(
                ci_server='https://ci.ros2.org',
                tracker=tracker,
                auth=('testuser', 'testtoken'),
            )

            initial_comment = (
                "Pull Requests:\n* ros2/rosidl#988\n\n"
                "Gist: https://gist.githubusercontent.com/wjwwood/gist988hash/raw/ros2.repos\n"
                "BUILD args: --packages-above-and-dependencies rosidl_cmake\n"
                "TEST args: --packages-above rosidl_cmake\n"
                "ROS Distro: rolling\n"
                "Job: ci_launcher\n"
                "ci_launcher ran: https://ci.ros2.org/job/ci_launcher/20862/\n"
            )

            def fake_get(url, **kwargs):
                resp = MagicMock()
                resp.status_code = 200
                if 'api.github.com/repos/ros2/rosidl/issues/988/comments' in url:
                    resp.json.return_value = [
                        {
                            'id': 6357221276,
                            'html_url': 'https://github.com/ros2/rosidl/pull/988#issuecomment-6357221276',
                            'body': initial_comment,
                        }
                    ]
                elif '/job/ci_launcher/20862/api/json' in url:
                    # Simulate queue reordering: #20862 belonged to an unrelated nightly/PR gist
                    resp.json.return_value = {
                        'building': False,
                        'result': 'SUCCESS',
                        'actions': [
                            {
                                'parameters': [
                                    {
                                        'name': 'CI_ROS2_REPOS_URL',
                                        'value': 'https://gist.githubusercontent.com/other/othergist/raw/ros2.repos',
                                    }
                                ]
                            }
                        ],
                    }
                elif '/job/ci_launcher/api/json' in url:
                    resp.json.return_value = {
                        'builds': [
                            {'number': 20863, 'result': 'SUCCESS', 'building': False},
                            {'number': 20862, 'result': 'SUCCESS', 'building': False},
                        ]
                    }
                elif '/job/ci_launcher/20863/api/json' in url:
                    resp.json.return_value = {
                        'building': False,
                        'result': 'SUCCESS',
                        'actions': [
                            {
                                'parameters': [
                                    {
                                        'name': 'CI_ROS2_REPOS_URL',
                                        'value': (
                                            'https://gist.githubusercontent.com/wjwwood/gist988hash/raw/ros2.repos'
                                        ),
                                    }
                                ]
                            }
                        ],
                    }
                elif url == 'https://ci.ros2.org/job/ci_launcher/20863/consoleText':
                    resp.text = (
                        "Started by user testuser\n"
                        "* Linux [![Build Status](http://ci.ros2.org/buildStatus/icon?job=ci_linux&build=31201)]"
                        "(http://ci.ros2.org/job/ci_linux/31201/)\n"
                        "* Linux-aarch64 [![Build Status]"
                        "(http://ci.ros2.org/buildStatus/icon?job=ci_linux-aarch64&build=23701)]"
                        "(http://ci.ros2.org/job/ci_linux-aarch64/23701/)\n"
                        "* Linux-rhel [![Build Status]"
                        "(http://ci.ros2.org/buildStatus/icon?job=ci_linux-rhel&build=10901)]"
                        "(http://ci.ros2.org/job/ci_linux-rhel/10901/)\n"
                        "* Windows [![Build Status](http://ci.ros2.org/buildStatus/icon?job=ci_windows&build=29901)]"
                        "(http://ci.ros2.org/job/ci_windows/29901/)\n"
                        "Finished: SUCCESS\n"
                    )
                elif '/api/json?tree=builds' in url:
                    resp.json.return_value = {'builds': []}
                elif '/queue/api/json' in url:
                    resp.json.return_value = {'items': []}
                else:
                    resp.json.return_value = {}
                return resp

            captured_patch = []

            def fake_patch(url, **kwargs):
                captured_patch.append((url, kwargs))
                resp = MagicMock()
                resp.status_code = 200
                return resp

            with patch.object(mgr.session, 'get', side_effect=fake_get):
                with patch.object(mgr.session, 'patch', side_effect=fake_patch):
                    res = mgr.find_restarted_ci(
                        'ros2/rosidl#988',
                        update_comment=True,
                        dry_run=False,
                        session_id='rosidl-perf',
                    )

            self.assertTrue(res['success'])
            self.assertTrue(res['updated_comment'])
            self.assertEqual(res['backfilled_badges'], 4)
            self.assertEqual(res['launcher_build'], 20863)
            self.assertEqual(len(captured_patch), 1)
            patched_body = res['updated_comment_markdown']
            self.assertIn('ci_launcher ran: https://ci.ros2.org/job/ci_launcher/20863/', patched_body)
            self.assertIn('http://ci.ros2.org/job/ci_linux/31201/', patched_body)
            self.assertIn('http://ci.ros2.org/job/ci_linux-aarch64/23701/', patched_body)
            self.assertIn('http://ci.ros2.org/job/ci_linux-rhel/10901/', patched_body)
            self.assertIn('http://ci.ros2.org/job/ci_windows/29901/', patched_body)

            runs = tracker.list_runs(session_id='rosidl-perf')
            self.assertEqual(len(runs), 5)
            self.assertEqual(tracker.get_run('20863').status, 'SUCCESS')
            self.assertIsNotNone(tracker.get_run('31201'))
            self.assertIsNotNone(tracker.get_run('29901'))

    def test_ci_monitor_does_not_resurrect_pruned_session_on_status_refresh(self):
        import json
        from ros_maintainer_agent_harness.workspace import WorkspaceLayout
        from ros_maintainer_agent_harness.worktree import SessionManager

        with tempfile.TemporaryDirectory() as temp_dir:
            ws = WorkspaceLayout(Path(temp_dir) / 'ws')
            ws.initialize()
            tracker = CITracker(ws.ci_runs_path)
            tracker.record_run(
                pr_url='https://github.com/ros2/rosidl/pull/1018',
                session_id='pr-rosidl-1018',
                job_name='ci_windows',
                build_num=30122,
                job_url='http://ci.ros2.org/job/ci_windows/30122/',
                status='RUNNING',
            )

            # Confirm the pruned session directory does not exist
            pruned_dir = ws.sessions_dir / 'pr-rosidl-1018'
            self.assertFalse(pruned_dir.exists())

            mgr = JenkinsManager(ci_server='https://ci.ros2.org', tracker=tracker)
            mock_build = {
                'success': True,
                'status': 'UNSTABLE',
                'building': False,
                'result': 'UNSTABLE',
                'duration_seconds': 3600.0,
                'artifacts': [],
            }
            mock_test = {
                'success': True,
                'total': 100,
                'passed': 99,
                'failed': 1,
                'skipped': 0,
                'failures': [{'name': 'test_flaky_win'}],
            }

            with patch.object(mgr, 'fetch_build_status', return_value=mock_build):
                with patch.object(mgr, 'fetch_test_report', return_value=mock_test):
                    with patch.object(mgr, 'fetch_console_excerpt', return_value='FAILED: test_flaky_win'):
                        service = CIMonitorService(
                            tracker=tracker,
                            jenkins_mgr=mgr,
                            sessions_dir=ws.sessions_dir,
                            audit_log_path=ws.audit_log_path,
                        )
                        completed = service.poll_active_runs_once()

            self.assertEqual(len(completed), 1)
            self.assertEqual(tracker.get_run('30122').status, 'UNSTABLE')
            # Must NOT recreate sessions/pr-rosidl-1018 or resurrect it in list_sessions()
            self.assertFalse(pruned_dir.exists())
            self.assertEqual(SessionManager(ws).list_sessions(), [])
            # Audit log still captures the completion record
            self.assertTrue(ws.audit_log_path.is_file())
            audit_records = [
                json.loads(line)
                for line in ws.audit_log_path.read_text(encoding='utf-8').splitlines()
                if line.strip()
            ]
            self.assertTrue(any(
                r.get('session_id') == 'pr-rosidl-1018'
                and r.get('action') == 'jenkins_ci_completed'
                and r.get('status') == 'UNSTABLE'
                for r in audit_records
            ))

    def test_launch_ci_does_not_scrape_stale_build_when_queue_not_materialized(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            tracker = CITracker(Path(temp_dir) / 'ci_runs.json')
            # Record another concurrent PR that already claimed #21588
            tracker.record_run(
                pr_url='https://github.com/ament/ament_cmake/pull/652',
                session_id='pr-ament_cmake-652',
                job_name='ci_launcher',
                build_num=21588,
                job_url='https://ci.ros2.org/job/ci_launcher/21588/',
                status='SUCCESS',
            )
            mgr = JenkinsManager(
                ci_server='https://ci.ros2.org',
                tracker=tracker,
                auth=('testuser', 'testtoken'),
            )

            seen_urls = []
            queue_materialized = {'ready': False}

            def fake_get(url, **kwargs):
                seen_urls.append(url)
                resp = MagicMock()
                resp.status_code = 200
                if 'ros2.repos' in url:
                    resp.text = (
                        "repositories:\n"
                        "  ros2/rclcpp:\n"
                        "    type: git\n"
                        "    url: https://github.com/ros2/rclcpp.git\n"
                        "    version: rolling\n"
                    )
                elif '/pulls/3083' in url:
                    resp.json.return_value = {
                        'head': {'ref': 'fix', 'repo': {'full_name': 'ros2/rclcpp'}},
                        'base': {'repo': {'full_name': 'ros2/rclcpp'}},
                    }
                elif 'crumbIssuer' in url:
                    resp.json.return_value = {'crumbRequestField': 'Jenkins-Crumb', 'crumb': 'c1'}
                elif '/job/ci_launcher/api/json' in url:
                    resp.json.return_value = {'nextBuildNumber': 21588}
                elif '/queue/item/10753/api/json' in url:
                    if not queue_materialized['ready']:
                        resp.json.return_value = {'why': 'Waiting for executor', 'executable': {}}
                    else:
                        resp.json.return_value = {
                            'executable': {
                                'number': 21589,
                                'url': 'https://ci.ros2.org/job/ci_launcher/21589/',
                            }
                        }
                elif '/job/ci_launcher/21589/api/json' in url:
                    resp.json.return_value = {
                        'building': False,
                        'result': 'SUCCESS',
                        'duration': 5000,
                        'estimatedDuration': 6000,
                        'artifacts': [],
                        'fullDisplayName': 'ci_launcher #21589',
                    }
                elif '/job/ci_launcher/21589/consoleText' in url:
                    resp.text = (
                        "* Linux [![Build Status](http://ci.ros2.org/buildStatus/icon?job=ci_linux&build=32019)]"
                        "(http://ci.ros2.org/job/ci_linux/32019/)\n"
                        "Triggering a new build of ci_linux\n"
                        "Finished: SUCCESS\n"
                    )
                elif '/issues/3083/comments' in url:
                    resp.json.return_value = [{
                        'id': 777,
                        'html_url': 'https://github.com/ros2/rclcpp/pull/3083#issuecomment-777',
                        'body': (
                            "Gist: https://gist.githubusercontent.com/testuser/gist3083hash/raw/ros2.repos\n"
                            "ci_launcher ran: https://ci.ros2.org/queue/item/10753/\n"
                        ),
                    }]
                else:
                    resp.json.return_value = {}
                return resp

            def fake_post(url, **kwargs):
                resp = MagicMock()
                resp.headers = {}
                if 'api.github.com/gists' in url:
                    resp.status_code = 201
                    resp.json.return_value = {
                        'html_url': 'https://gist.github.com/testuser/gist3083hash',
                        'files': {
                            'ros2.repos': {
                                'raw_url': 'https://gist.githubusercontent.com/testuser/gist3083hash/raw/ros2.repos',
                            }
                        },
                    }
                elif 'buildWithParameters' in url:
                    resp.status_code = 201
                    resp.headers = {'Location': 'https://ci.ros2.org/queue/item/10753/'}
                elif '/issues/3083/comments' in url:
                    resp.status_code = 201
                    resp.json.return_value = {'html_url': 'https://github.com/ros2/rclcpp/pull/3083#issuecomment-777'}
                return resp

            with patch('ros_maintainer_agent_harness.ci.time.sleep'):
                with patch.object(mgr.session, 'get', side_effect=fake_get):
                    with patch.object(mgr.session, 'post', side_effect=fake_post):
                        res = mgr.launch_ci(
                            session_id='pr-rclcpp-3083',
                            pr_url='ros2/rclcpp#3083',
                            target_distro='rolling',
                            comment=True,
                            dry_run=False,
                        )

            self.assertTrue(res['success'])
            # Must NEVER scrape speculative #21588 consoleText when queue_item_url did not materialize
            self.assertFalse(any('/job/ci_launcher/21588/consoleText' in u for u in seen_urls))
            self.assertEqual(res['child_jobs'], [])
            self.assertEqual(res['build_num'], 0)
            self.assertEqual(res['job_url'], 'https://ci.ros2.org/queue/item/10753/')
            self.assertEqual(res['queue_item_url'], 'https://ci.ros2.org/queue/item/10753/')
            self.assertEqual(tracker.get_run('https://ci.ros2.org/queue/item/10753/').status, 'QUEUED')
            # Must not collide with pr-ament_cmake-652's #21588 record
            self.assertEqual(tracker.get_run('21588').session_id, 'pr-ament_cmake-652')

            # Once queue item materializes as #21589, fetch_build_status and find_restarted_ci follow it cleanly
            queue_materialized['ready'] = True
            with patch.object(mgr.session, 'get', side_effect=fake_get):
                st = mgr.fetch_build_status('https://ci.ros2.org/queue/item/10753/')
            self.assertTrue(st['success'])
            self.assertEqual(st['status'], 'SUCCESS')
            self.assertEqual(tracker.get_run('21589').session_id, 'pr-rclcpp-3083')

            with patch.object(mgr.session, 'get', side_effect=fake_get):
                with patch.object(mgr.session, 'patch', return_value=MagicMock(status_code=200)):
                    bf = mgr.find_restarted_ci('ros2/rclcpp#3083', update_comment=True, session_id='pr-rclcpp-3083')
            self.assertTrue(bf['updated_comment'])
            self.assertEqual(bf['launcher_build'], 21589)
            self.assertIn('ci_launcher ran: https://ci.ros2.org/job/ci_launcher/21589/', bf['updated_comment_markdown'])
            self.assertIn('http://ci.ros2.org/job/ci_linux/32019/', bf['updated_comment_markdown'])

    def test_launch_ci_rejects_mismatched_ci_ros2_repos_url_and_recovers(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            tracker = CITracker(Path(temp_dir) / 'ci_runs.json')
            mgr = JenkinsManager(
                ci_server='https://ci.ros2.org',
                tracker=tracker,
                auth=('testuser', 'testtoken'),
            )
            scraped_consoles = []

            def fake_get(url, **kwargs):
                resp = MagicMock()
                resp.status_code = 200
                if 'ros2.repos' in url:
                    resp.text = (
                        "repositories:\n"
                        "  ros2/rclcpp:\n"
                        "    type: git\n"
                        "    url: https://github.com/ros2/rclcpp.git\n"
                        "    version: rolling\n"
                    )
                elif '/pulls/3083' in url:
                    resp.json.return_value = {
                        'head': {'ref': 'fix', 'repo': {'full_name': 'ros2/rclcpp'}},
                        'base': {'repo': {'full_name': 'ros2/rclcpp'}},
                    }
                elif 'crumbIssuer' in url:
                    resp.json.return_value = {'crumbRequestField': 'Jenkins-Crumb', 'crumb': 'c1'}
                elif url.endswith('/job/ci_launcher/api/json'):
                    resp.json.return_value = {'nextBuildNumber': 21588}
                elif '/job/ci_launcher/api/json?tree=builds' in url:
                    resp.json.return_value = {
                        'builds': [
                            {'number': 21589, 'result': 'SUCCESS', 'building': False},
                            {'number': 21588, 'result': 'SUCCESS', 'building': False},
                        ]
                    }
                elif '/job/ci_launcher/21588/api/json' in url:
                    # Wrong PR's gist!
                    resp.json.return_value = {
                        'actions': [{
                            'parameters': [{
                                'name': 'CI_ROS2_REPOS_URL',
                                'value': 'https://gist.githubusercontent.com/testuser/wronghumblegist/raw/ros2.repos',
                            }]
                        }]
                    }
                elif '/job/ci_launcher/21589/api/json' in url:
                    resp.json.return_value = {
                        'actions': [{
                            'parameters': [{
                                'name': 'CI_ROS2_REPOS_URL',
                                'value': 'https://gist.githubusercontent.com/testuser/our3083gist/raw/ros2.repos',
                            }]
                        }]
                    }
                elif 'consoleText' in url:
                    scraped_consoles.append(url)
                    resp.text = (
                        "* Linux [![Build Status](http://ci.ros2.org/buildStatus/icon?job=ci_linux&build=32019)]"
                        "(http://ci.ros2.org/job/ci_linux/32019/)\n"
                        "Triggering a new build of ci_linux\n"
                        "Finished: SUCCESS\n"
                    )
                return resp

            def fake_post(url, **kwargs):
                resp = MagicMock()
                resp.headers = {}
                if 'api.github.com/gists' in url:
                    resp.status_code = 201
                    resp.json.return_value = {
                        'html_url': 'https://gist.github.com/testuser/our3083gist',
                        'files': {
                            'ros2.repos': {
                                'raw_url': 'https://gist.githubusercontent.com/testuser/our3083gist/raw/ros2.repos',
                            }
                        },
                    }
                elif 'buildWithParameters' in url:
                    resp.status_code = 302
                return resp

            with patch('ros_maintainer_agent_harness.ci.time.sleep'):
                with patch.object(mgr.session, 'get', side_effect=fake_get):
                    with patch.object(mgr.session, 'post', side_effect=fake_post):
                        res = mgr.launch_ci(
                            session_id='pr-rclcpp-3083',
                            pr_url='ros2/rclcpp#3083',
                            target_distro='rolling',
                            dry_run=False,
                        )

            self.assertEqual(res['build_num'], 21589)
            self.assertEqual(scraped_consoles, ['https://ci.ros2.org/job/ci_launcher/21589/consoleText'])
            self.assertEqual([c['build_num'] for c in res['child_jobs']], [32019])

    def test_extract_child_jobs_filters_skipped_eol_windows_ci(self):
        humble_console = (
            "Started by user wjwwood\n"
            "humble targets an EOL Windows version. Skipping Windows CI\n"
            "* Linux [![Build Status](http://ci.ros2.org/buildStatus/icon?job=ci_linux&build=27901)]"
            "(http://ci.ros2.org/job/ci_linux/27901/)\n"
            "* Linux-aarch64 [![Build Status](http://ci.ros2.org/buildStatus/icon?job=ci_linux-aarch64&build=21901)]"
            "(http://ci.ros2.org/job/ci_linux-aarch64/21901/)\n"
            "* Linux-rhel [![Build Status](http://ci.ros2.org/buildStatus/icon?job=ci_linux-rhel&build=10201)]"
            "(http://ci.ros2.org/job/ci_linux-rhel/10201/)\n"
            "* Windows [![Build Status](http://ci.ros2.org/buildStatus/icon?job=ci_windows&build=30480)]"
            "(http://ci.ros2.org/job/ci_windows/30480/)\n"
            "Triggering a new build of ci_linux\n"
            "Triggering a new build of ci_linux-aarch64\n"
            "Triggering a new build of ci_linux-rhel\n"
            "[parameterized-trigger] Properties file trigger_win_build.properties did not exist.\n"
            "Not triggering due to missing file\n"
            "Finished: SUCCESS\n"
        )
        badges, children = JenkinsManager.extract_child_jobs_from_console(humble_console)
        self.assertEqual(len(badges), 3)
        self.assertEqual([c['job_name'] for c in children], ['ci_linux', 'ci_linux-aarch64', 'ci_linux-rhel'])
        self.assertFalse(any('ci_windows' in b for b in badges))

        # Even if console only has the skip banner before Triggering lines arrive, ci_windows is excluded
        partial_console = (
            "humble targets an EOL Windows version. Skipping Windows CI\n"
            "* Linux [![Build Status](http://ci.ros2.org/buildStatus/icon?job=ci_linux&build=27901)]"
            "(http://ci.ros2.org/job/ci_linux/27901/)\n"
            "* Windows [![Build Status](http://ci.ros2.org/buildStatus/icon?job=ci_windows&build=30480)]"
            "(http://ci.ros2.org/job/ci_windows/30480/)\n"
        )
        badges2, children2 = JenkinsManager.extract_child_jobs_from_console(partial_console)
        self.assertEqual(len(badges2), 1)
        self.assertEqual([c['job_name'] for c in children2], ['ci_linux'])

    def test_ci_tracker_and_approval_manager_cross_process_file_locking(self):
        import os
        import subprocess
        import sys
        from ros_maintainer_agent_harness.approval import ApprovalManager

        with tempfile.TemporaryDirectory() as temp_dir:
            tmp = Path(temp_dir)
            ci_file = tmp / 'ci_runs.json'
            appr_file = tmp / 'approvals.json'
            pkg_src = str(Path(__file__).resolve().parent.parent / 'src')
            env = os.environ.copy()
            existing_pp = env.get('PYTHONPATH', '')
            env['PYTHONPATH'] = f"{pkg_src}{os.pathsep}{existing_pp}" if existing_pp else pkg_src

            worker_code = (
                "import sys\n"
                "from pathlib import Path\n"
                "from ros_maintainer_agent_harness.ci import CITracker\n"
                "from ros_maintainer_agent_harness.approval import ApprovalManager\n"
                "wid = sys.argv[1]\n"
                "ci_t = CITracker(Path(sys.argv[2]))\n"
                "ap_m = ApprovalManager(Path(sys.argv[3]))\n"
                "for i in range(12):\n"
                "    ci_t.record_run(\n"
                "        pr_url=f'https://github.com/ros2/rclcpp/pull/{wid}',\n"
                "        session_id=f'sess-{wid}',\n"
                "        job_name='ci_linux',\n"
                "        build_num=int(wid) * 100 + i,\n"
                "        job_url=f'https://ci.ros2.org/job/ci_linux/{wid}{i:02d}/',\n"
                "    )\n"
                "    ap_m.create_request(f'sess-{wid}', 'git_push', f'repo:{wid}-{i}', 'concurrent test')\n"
            )
            procs = [
                subprocess.Popen([sys.executable, '-c', worker_code, str(w), str(ci_file), str(appr_file)], env=env)
                for w in (1, 2, 3)
            ]
            for p in procs:
                self.assertEqual(p.wait(timeout=30), 0)

            tracker = CITracker(ci_file)
            self.assertEqual(len(tracker.list_runs(limit=100)), 36)
            appr = ApprovalManager(appr_file)
            self.assertEqual(len(appr.list_requests()), 36)

    def test_jenkins_manager_resolves_host_token_from_workspace_state_credentials(self):
        import os
        from ros_maintainer_agent_harness.devcontainer import save_workspace_env_var
        from ros_maintainer_agent_harness.workspace import WorkspaceLayout

        with tempfile.TemporaryDirectory() as temp_dir, tempfile.TemporaryDirectory() as state_tmp:
            ws_root = Path(temp_dir).resolve()
            state_dir = Path(state_tmp).resolve()
            layout = WorkspaceLayout(ws_root)
            layout.initialize()
            clean_env = {
                k: v for k, v in os.environ.items()
                if k in ('HOME', 'USERPROFILE', 'HOMEDRIVE', 'HOMEPATH', 'SYSTEMROOT')
            }
            clean_env['ROS_MAINTAINER_STATE_DIR'] = str(state_dir)
            with patch.dict(os.environ, clean_env, clear=True):
                save_workspace_env_var(ws_root, 'ROS_HOST_GITHUB_TOKEN', 'ghp_stored_host_token_123')

                tracker = CITracker(layout.ci_runs_path)
                mgr = JenkinsManager(ci_server='https://ci.ros2.org', tracker=tracker)
                mock_user = MagicMock(status_code=200)
                mock_user.json.return_value = {'login': 'wjwwood'}
                with patch.object(mgr.session, 'get', return_value=mock_user) as mock_get:
                    auth = mgr._resolve_github_auth()

                self.assertEqual(auth, ('wjwwood', 'ghp_stored_host_token_123'))
                self.assertEqual(
                    mock_get.call_args.kwargs['headers']['Authorization'],
                    'token ghp_stored_host_token_123',
                )

    def test_cancel_job_upgrades_http_to_https_with_crumb_and_cancels_queued_items(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            tracker = CITracker(Path(temp_dir) / 'ci_runs.json')
            tracker.record_run(
                pr_url='https://github.com/ros2/rclcpp/pull/3083',
                session_id='pr-rclcpp-3083',
                job_name='ci_linux-aarch64',
                build_num=24506,
                job_url='http://ci.ros2.org/job/ci_linux-aarch64/24506/',
                status='RUNNING',
            )
            tracker.record_run(
                pr_url='https://github.com/ros2/rclcpp/pull/3083',
                session_id='pr-rclcpp-3083',
                job_name='ci_windows',
                build_num=30480,
                job_url='http://ci.ros2.org/job/ci_windows/30480/',
                status='PENDING',
                parameters={
                    'CI_ROS2_REPOS_URL': 'https://gist.githubusercontent.com/wjwwood/gist3083hash/raw/ros2.repos',
                },
            )
            tracker.record_run(
                pr_url='https://github.com/ros2/rclcpp/pull/3083',
                session_id='pr-rclcpp-3083',
                job_name='ci_launcher',
                build_num=0,
                job_url='https://ci.ros2.org/queue/item/10753/',
                status='QUEUED',
                queue_item_url='https://ci.ros2.org/queue/item/10753/',
            )

            mgr = JenkinsManager(
                ci_server='https://ci.ros2.org',
                tracker=tracker,
                auth=('testuser', 'testtoken'),
            )
            posted = []

            def fake_get(url, **kwargs):
                resp = MagicMock(status_code=200)
                if 'crumbIssuer' in url:
                    resp.json.return_value = {'crumbRequestField': 'Jenkins-Crumb', 'crumb': 'crumb-xyz'}
                elif '/queue/api/json' in url:
                    resp.json.return_value = {
                        'items': [
                            {
                                'id': 10800,
                                'task': {'name': 'ci_windows'},
                                'params': (
                                    'CI_ROS2_REPOS_URL='
                                    'https://gist.githubusercontent.com/other/othergist/raw/ros2.repos'
                                ),
                            },
                            {
                                'id': 10801,
                                'task': {'name': 'ci_windows'},
                                'params': (
                                    'CI_ROS2_REPOS_URL='
                                    'https://gist.githubusercontent.com/wjwwood/gist3083hash/raw/ros2.repos'
                                ),
                            },
                        ]
                    }
                return resp

            def fake_post(url, **kwargs):
                posted.append((url, kwargs))
                resp = MagicMock()
                if url == 'https://ci.ros2.org/job/ci_linux-aarch64/24506/stop':
                    resp.status_code = 302
                elif url == 'https://ci.ros2.org/job/ci_windows/30480/stop':
                    resp.status_code = 404
                elif url in (
                    'https://ci.ros2.org/queue/cancelItem?id=10801',
                    'https://ci.ros2.org/queue/cancelItem?id=10753',
                ):
                    resp.status_code = 204
                else:
                    resp.status_code = 500
                return resp

            with patch.object(mgr.session, 'get', side_effect=fake_get):
                with patch.object(mgr.session, 'post', side_effect=fake_post):
                    # 1. Running http:// build upgrades to https:// with crumb and allow_redirects=False
                    res_run = mgr.cancel_job('http://ci.ros2.org/job/ci_linux-aarch64/24506/')
                    self.assertTrue(res_run['success'])
                    self.assertEqual(res_run['status'], 'CANCELLED')
                    self.assertEqual(tracker.get_run('24506').status, 'CANCELLED')

                    # 2. Queued build returning 404 on /stop cancels matching queue item 10801 (ignoring 10800)
                    res_q = mgr.cancel_job('http://ci.ros2.org/job/ci_windows/30480/')
                    self.assertTrue(res_q['success'])
                    self.assertEqual(res_q['queue_item_id'], 10801)
                    self.assertEqual(tracker.get_run('30480').status, 'CANCELLED')

                    # 3. Direct queue item URL cancels directly via /queue/cancelItem?id=10753
                    res_direct = mgr.cancel_job('https://ci.ros2.org/queue/item/10753/')
                    self.assertTrue(res_direct['success'])
                    self.assertEqual(res_direct['queue_item_id'], 10753)
                    self.assertEqual(tracker.get_run('https://ci.ros2.org/queue/item/10753/').status, 'CANCELLED')

            for post_url, post_kw in posted:
                self.assertTrue(post_url.startswith('https://'), f"Expected https:// URL, got {post_url}")
                self.assertFalse(post_kw.get('allow_redirects', True))
                self.assertEqual(post_kw.get('headers', {}).get('Jenkins-Crumb'), 'crumb-xyz')

    def test_fetch_test_report_reads_pass_count_and_child_reports(self):
        mgr = JenkinsManager(ci_server='https://ci.ros2.org')

        freestyle_resp = MagicMock()
        freestyle_resp.status_code = 200
        freestyle_resp.json.return_value = {
            '_class': 'hudson.tasks.junit.TestResult',
            'empty': False,
            'failCount': 0,
            'passCount': 1858,
            'skipCount': 6,
            'suites': [],
        }
        with patch.object(mgr.session, 'get', return_value=freestyle_resp):
            rep = mgr.fetch_test_report('https://ci.ros2.org/job/ci_linux-aarch64/24695/')
            self.assertTrue(rep['success'])
            self.assertEqual(rep['passed'], 1858)
            self.assertEqual(rep['failed'], 0)
            self.assertEqual(rep['skipped'], 6)
            self.assertEqual(rep['total'], 1864)

        matrix_resp = MagicMock()
        matrix_resp.status_code = 200
        matrix_resp.json.return_value = {
            'failCount': 1,
            'skipCount': 2,
            'childReports': [
                {'result': {'passCount': 10, 'failCount': 1, 'skipCount': 0, 'suites': []}},
                {'result': {'totalCount': 20, 'failCount': 0, 'skipCount': 2, 'suites': []}},
            ],
        }
        with patch.object(mgr.session, 'get', return_value=matrix_resp):
            rep_matrix = mgr.fetch_test_report('https://ci.ros2.org/job/ci_matrix/42/')
            self.assertTrue(rep_matrix['success'])
            self.assertEqual(rep_matrix['passed'], 28)
            self.assertEqual(rep_matrix['failed'], 1)
            self.assertEqual(rep_matrix['skipped'], 2)
            self.assertEqual(rep_matrix['total'], 31)

    def test_fetch_warnings_report_extracts_warnings_ng_diagnostics(self):
        mgr = JenkinsManager(ci_server='https://ci.ros2.org')
        base = 'https://ci.ros2.org/job/ci_linux-aarch64/24695'

        def fake_get(url, **kwargs):
            resp = MagicMock()
            if url in (f'{base}/gcc/api/json', f'{base}/clang/api/json'):
                resp.status_code = 200
                resp.json.return_value = {
                    'totalSize': 1,
                    'newSize': 0,
                    'fixedSize': 0,
                    'qualityGates': {
                        'overallResult': 'WARNING',
                        'resultItems': [{'qualityGate': 'Total (any severity)', 'result': 'UNSTABLE'}],
                    },
                }
            elif url in (f'{base}/gcc/all/api/json', f'{base}/clang/all/api/json'):
                resp.status_code = 200
                resp.json.return_value = {
                    'size': 1,
                    'issues': [{
                        'fileName': 'ws/src/eclipse-cyclonedds/cyclonedds/src/tools/_confgen/_confgen.c',
                        'lineStart': 304,
                        'severity': 'NORMAL',
                        'category': 'discarded-qualifiers',
                        'message': "assignment discards 'const' qualifier from pointer target type",
                    }],
                }
            elif url in (f'{base}/cmake/api/json', f'{base}/clang-tidy/api/json'):
                resp.status_code = 200
                resp.json.return_value = {
                    'totalSize': 0,
                    'newSize': 0,
                    'fixedSize': 0,
                    'qualityGates': {'overallResult': 'SUCCESS', 'resultItems': []},
                }
            else:
                resp.status_code = 404
            return resp

        with patch.object(mgr.session, 'get', side_effect=fake_get):
            rep = mgr.fetch_warnings_report(base)

        self.assertTrue(rep['success'])
        self.assertEqual(rep['total_warnings'], 2)
        self.assertEqual([a['id'] for a in rep['analyzers']], ['gcc', 'clang'])
        self.assertEqual(rep['analyzers'][0]['issues'][0]['line'], 304)
        self.assertEqual(rep['analyzers'][0]['issues'][0]['category'], 'discarded-qualifiers')

    def test_fetch_console_excerpt_filters_runtime_noise_and_supports_tail(self):
        from ros_maintainer_agent_harness.cli import parse_args

        mgr = JenkinsManager(ci_server='https://ci.ros2.org')
        console_lines = [
            f"{i}: [ERROR] [173420000{i}.123] [rosbag2_mock_player]: error: expected simulated test error"
            for i in range(1, 25)
        ] + [
            "[Clang-Tidy] Evaluating quality gates",
            "[Clang-Tidy] -> All quality gates have been passed",
            "Build step 'Record compiler warnings and static analysis results' changed build result to UNSTABLE",
            "INFO: Setting the build status to SUCCESS",
            "Finished: UNSTABLE",
        ]
        mock_resp = MagicMock(status_code=200, text='\n'.join(console_lines))

        with patch.object(mgr.session, 'get', return_value=mock_resp):
            excerpt = mgr.fetch_console_excerpt(
                'https://ci.ros2.org/job/ci_linux-aarch64/24695/',
                max_lines=10,
            )
            tail = mgr.fetch_console_excerpt(
                'https://ci.ros2.org/job/ci_linux-aarch64/24695/',
                max_lines=3,
                tail=True,
            )

        self.assertNotIn('rosbag2_mock_player', excerpt)
        self.assertIn("changed build result to UNSTABLE", excerpt)
        self.assertIn("Finished: UNSTABLE", excerpt)
        self.assertEqual(
            tail.splitlines(),
            [
                "Build step 'Record compiler warnings and static analysis results' changed build result to UNSTABLE",
                "INFO: Setting the build status to SUCCESS",
                "Finished: UNSTABLE",
            ],
        )
        parsed = parse_args([
            'ci', 'summary', 'https://ci.ros2.org/job/ci_linux-aarch64/24695/', '--tail', '--max-lines', '40',
        ])
        self.assertTrue(parsed.tail)
        self.assertEqual(parsed.max_lines, 40)


if __name__ == '__main__':
    unittest.main()
