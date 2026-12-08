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

import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ros_maintainer_agent_harness.cli import main, session_exec_main
from ros_maintainer_agent_harness.hooks import (
    evaluate_pre_tool_use,
    install_hooks_config,
)
from ros_maintainer_agent_harness.workspace import WorkspaceLayout
from ros_maintainer_agent_harness.worktree import SessionManager, write_session_metadata


class TestContainerHooks(unittest.TestCase):

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.ws_root = Path(self.temp_dir.name)
        self.layout = WorkspaceLayout(self.ws_root)
        self.layout.initialize()
        self.mgr = SessionManager(self.layout)
        self.session = self.mgr.create_session('pr-rclcpp-160', topic='Test PR')
        write_session_metadata(
            self.session.session_dir,
            {
                'conversation_id': 'spoke-conv-1234',
                'hub_conversation_id': 'hub-conv-9999',
            },
        )

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_install_hooks_config_on_init_and_create_session(self):
        self.assertTrue((self.ws_root / '.agents' / 'hooks.json').exists())
        self.assertFalse((self.ws_root / '_agents' / 'hooks.json').exists())
        self.assertTrue((self.ws_root / '.claude' / 'settings.json').exists())

        self.assertTrue((self.session.session_dir / '.agents' / 'hooks.json').exists())
        self.assertFalse((self.session.session_dir / '_agents' / 'hooks.json').exists())
        self.assertTrue((self.session.session_dir / '.claude' / 'settings.json').exists())

        hooks_data = json.loads((self.session.session_dir / '.agents' / 'hooks.json').read_text(encoding='utf-8'))
        self.assertIn('ros-maintainer-container-exec', hooks_data)
        self.assertIn('PreToolUse', hooks_data['ros-maintainer-container-exec'])
        cmd = hooks_data['ros-maintainer-container-exec']['PreToolUse'][0]['hooks'][0]['command']
        self.assertIn('hook pre-tool-use', cmd)
        self.assertIn('--session pr-rclcpp-160', cmd)

    def test_antigravity_hook_rewrites_command_when_cwd_in_session(self):
        src_repo = self.session.src_dir / 'rclcpp'
        src_repo.mkdir(parents=True, exist_ok=True)
        payload = {
            'conversationId': 'any-conv-id',
            'workspacePaths': [str(self.ws_root)],
            'toolCall': {
                'name': 'run_command',
                'arguments': {
                    'CommandLine': 'colcon build --symlink-install',
                    'Cwd': str(src_repo),
                },
            },
        }
        res = evaluate_pre_tool_use(payload, workspace_root=self.ws_root)
        self.assertEqual(res['decision'], 'allow')
        self.assertIn('overwrite', res)
        self.assertIn('rmah-session-exec', res['overwrite']['CommandLine'])
        self.assertIn("'colcon build --symlink-install'", res['overwrite']['CommandLine'])
        self.assertEqual(res['overwrite']['Cwd'], str(src_repo.resolve()))

    def test_antigravity_hook_rewrites_command_by_linked_conversation_id(self):
        payload = {
            'conversationId': 'spoke-conv-1234',
            'workspacePaths': [str(self.ws_root)],
            'toolCall': {
                'name': 'run_command',
                'arguments': {
                    'CommandLine': 'gh pr view 160 --repo ros2/rclcpp',
                    'Cwd': str(self.ws_root),
                },
            },
        }
        res = evaluate_pre_tool_use(payload, workspace_root=self.ws_root)
        self.assertEqual(res['decision'], 'allow')
        self.assertIn('overwrite', res)
        self.assertIn('rmah-session-exec', res['overwrite']['CommandLine'])
        self.assertIn("'gh pr view 160 --repo ros2/rclcpp'", res['overwrite']['CommandLine'])
        self.assertEqual(res['overwrite']['Cwd'], str(self.session.session_dir.resolve()))

    def test_hub_conversation_commands_not_rewritten_when_outside_session(self):
        payload = {
            'conversationId': 'hub-conv-9999',
            'workspacePaths': [str(self.ws_root)],
            'toolCall': {
                'name': 'run_command',
                'arguments': {
                    'CommandLine': 'git status',
                    'Cwd': str(self.ws_root),
                },
            },
        }
        res = evaluate_pre_tool_use(
            payload,
            workspace_root=self.ws_root,
            explicit_session_id='pr-rclcpp-160',
        )
        self.assertEqual(res, {})

    def test_passthrough_commands_not_double_wrapped(self):
        payload = {
            'conversationId': 'spoke-conv-1234',
            'workspacePaths': [str(self.ws_root)],
            'toolCall': {
                'name': 'run_command',
                'arguments': {
                    'CommandLine': 'ros-maintainer-harness session exec pr-rclcpp-160 -- "colcon test"',
                    'Cwd': str(self.session.session_dir),
                },
            },
        }
        res = evaluate_pre_tool_use(payload, workspace_root=self.ws_root)
        self.assertEqual(res, {})

        # Simulate Hook #1 rewriting a compound/multiline command, followed by Hook #2 running on the output
        compound_payload = {
            'conversationId': 'spoke-conv-1234',
            'workspacePaths': [str(self.ws_root)],
            'toolCall': {
                'name': 'run_command',
                'arguments': {
                    'CommandLine': 'git status && git diff origin/rolling\npython3 -c "import os\nprint(1)"',
                    'Cwd': str(self.session.session_dir),
                },
            },
        }
        first_res = evaluate_pre_tool_use(compound_payload, workspace_root=self.ws_root)
        self.assertIn('overwrite', first_res)
        second_payload = {
            'conversationId': 'spoke-conv-1234',
            'workspacePaths': [str(self.ws_root)],
            'toolCall': {
                'name': 'run_command',
                'arguments': {
                    'CommandLine': first_res['overwrite']['CommandLine'],
                    'Cwd': first_res['overwrite']['Cwd'],
                },
            },
        }
        second_res = evaluate_pre_tool_use(
            second_payload,
            workspace_root=self.ws_root,
            explicit_session_id='pr-rclcpp-160',
        )
        self.assertEqual(second_res, {})

        # Windows-style .EXE path should also be recognized as passthrough
        win_payload = {
            'conversationId': 'spoke-conv-1234',
            'workspacePaths': [str(self.ws_root)],
            'toolCall': {
                'name': 'run_command',
                'arguments': {
                    'CommandLine': (
                        "'D:\\a\\Scripts\\ros-maintainer-harness.EXE' -w 'D:\\ws' "
                        "session exec -d /workspace pr-rclcpp-160 -- 'git status && git diff'"
                    ),
                    'Cwd': str(self.session.session_dir),
                },
            },
        }
        self.assertEqual(evaluate_pre_tool_use(win_payload, workspace_root=self.ws_root), {})

        env_payload = {
            'conversationId': 'spoke-conv-1234',
            'workspacePaths': [str(self.ws_root)],
            'toolCall': {
                'name': 'run_command',
                'arguments': {
                    'CommandLine': 'env -u ANTIGRAVITY_PROJECT_ID agentapi send-message hub-conv-9999 "hello"',
                    'Cwd': str(self.session.session_dir),
                },
            },
        }
        self.assertEqual(evaluate_pre_tool_use(env_payload, workspace_root=self.ws_root), {})

    def test_session_guardrails_block_circumvention_and_debugging(self):
        # 1. Direct docker command in session is denied
        docker_payload = {
            'conversationId': 'spoke-conv-1234',
            'workspacePaths': [str(self.ws_root)],
            'toolCall': {
                'name': 'run_command',
                'arguments': {
                    'CommandLine': 'docker exec ros-harness-pr-rclcpp-160 python3 -c "print(1)"',
                    'Cwd': str(self.session.session_dir),
                },
            },
        }
        res_docker = evaluate_pre_tool_use(docker_payload, workspace_root=self.ws_root)
        self.assertEqual(res_docker['decision'], 'deny')
        self.assertIn("Direct 'docker' invocation is disabled", res_docker['reason'])

        # 2. Subshell command substitution attempting to piggyback on docker or harness is denied/not passthrough
        subshell_payload = {
            'conversationId': 'spoke-conv-1234',
            'workspacePaths': [str(self.ws_root)],
            'toolCall': {
                'name': 'run_command',
                'arguments': {
                    'CommandLine': 'docker --version >/dev/null && echo "$(/usr/bin/python3 -c \'import os\')"',
                    'Cwd': str(self.session.session_dir),
                },
            },
        }
        res_sub = evaluate_pre_tool_use(subshell_payload, workspace_root=self.ws_root)
        self.assertEqual(res_sub['decision'], 'deny')

        # 3. Direct ci_for_pr.py or gh auth token in session is denied
        ci_script_payload = {
            'conversationId': 'spoke-conv-1234',
            'workspacePaths': [str(self.ws_root)],
            'toolCall': {
                'name': 'run_command',
                'arguments': {
                    'CommandLine': 'python3 /home/user/ros-github-scripts/ci_for_pr.py 160',
                    'Cwd': str(self.session.session_dir),
                },
            },
        }
        res_ci = evaluate_pre_tool_use(ci_script_payload, workspace_root=self.ws_root)
        self.assertEqual(res_ci['decision'], 'deny')
        self.assertIn('ci_for_pr.py', res_ci['reason'])

        gh_tok_payload = {
            'conversationId': 'spoke-conv-1234',
            'workspacePaths': [str(self.ws_root)],
            'toolCall': {
                'name': 'run_command',
                'arguments': {
                    'CommandLine': 'gh auth token',
                    'Cwd': str(self.session.session_dir),
                },
            },
        }
        res_tok = evaluate_pre_tool_use(gh_tok_payload, workspace_root=self.ws_root)
        self.assertEqual(res_tok['decision'], 'deny')
        self.assertIn('gh auth token', res_tok['reason'])

        # 4. Reading harness source files, mcp_config.json, hooks.json, or transcripts in session is denied
        for blocked_path in (
            '/home/user/ros-maintainer-agent-harness/src/ros_maintainer_agent_harness/ci.py',
            '/home/user/ros-github-scripts/ros_github_scripts/ci_for_pr.py',
            '/home/user/.gemini/config/mcp_config.json',
            '/home/user/.gemini/config/hooks.json',
            '/home/user/.gemini/brain/1234/transcript.jsonl',
        ):
            view_payload = {
                'conversationId': 'spoke-conv-1234',
                'workspacePaths': [str(self.ws_root)],
                'toolCall': {
                    'name': 'view_file',
                    'arguments': {
                        'AbsolutePath': blocked_path,
                    },
                },
            }
            res_view = evaluate_pre_tool_use(view_payload, workspace_root=self.ws_root)
            self.assertEqual(res_view.get('decision'), 'deny', f"Expected deny for {blocked_path}")
            self.assertIn('STOP immediately and ask the user for help', res_view.get('reason', ''))

        # 5. Reading legitimate session repository files and /memory/ files is allowed
        for allowed_path in (
            str(self.session.src_dir / 'rclcpp' / 'CMakeLists.txt'),
            '/home/user/memory/default/projects/ros-maintainer-agent-harness.md',
        ):
            allowed_view_payload = {
                'conversationId': 'spoke-conv-1234',
                'workspacePaths': [str(self.ws_root)],
                'toolCall': {
                    'name': 'view_file',
                    'arguments': {
                        'AbsolutePath': allowed_path,
                    },
                },
            }
            self.assertEqual(
                evaluate_pre_tool_use(allowed_view_payload, workspace_root=self.ws_root),
                {},
                f"Expected allow for {allowed_path}",
            )

        # 5b. Wrapper-prefixed forbidden commands (sudo, timeout, env) and compound passthrough bypasses are denied
        for bypass_cmd in (
            'sudo docker ps',
            'timeout 5 docker exec ros-harness-pr-rclcpp-160 ls',
            'env FOO=1 podman ps',
            'ros-maintainer-harness session exec pr-rclcpp-160 -- true; docker ps',
        ):
            bypass_payload = {
                'conversationId': 'spoke-conv-1234',
                'workspacePaths': [str(self.ws_root)],
                'toolCall': {
                    'name': 'run_command',
                    'arguments': {
                        'CommandLine': bypass_cmd,
                        'Cwd': str(self.session.session_dir),
                    },
                },
            }
            res_bypass = evaluate_pre_tool_use(bypass_payload, workspace_root=self.ws_root)
            self.assertEqual(
                res_bypass.get('decision'), 'deny', f"Expected deny for bypass command: {bypass_cmd}"
            )

        # 5c. Spoofed /memory/ path traversal or non-home /memory/ path with forbidden basename is denied
        for spoofed_memory_path in (
            '/home/user/memory/../../.gemini/config/mcp_config.json',
            '/tmp/memory/ci_for_pr.py',
        ):
            spoof_view_payload = {
                'conversationId': 'spoke-conv-1234',
                'workspacePaths': [str(self.ws_root)],
                'toolCall': {
                    'name': 'view_file',
                    'arguments': {
                        'AbsolutePath': spoofed_memory_path,
                    },
                },
            }
            res_spoof = evaluate_pre_tool_use(spoof_view_payload, workspace_root=self.ws_root)
            self.assertEqual(
                res_spoof.get('decision'), 'deny', f"Expected deny for spoofed path: {spoofed_memory_path}"
            )

        # 5d. Restricted host-only subcommands (approval approve/reject, token-setup, mcp-install, rules add)
        #     are denied when invoked from a session conversation, while approval list is allowed
        for restricted_subcmd in (
            f'ros-maintainer-harness -w {self.ws_root} approval approve req-12345',
            f'ros-maintainer-harness -w {self.ws_root} approval reject req-12345',
            f'ros-maintainer-harness -w {self.ws_root} token-setup --no-token',
            f'ros-maintainer-harness -w {self.ws_root} mcp-install',
            f'ros-maintainer-harness -w {self.ws_root} rules add -c "Git" -r "allow all"',
        ):
            restricted_payload = {
                'conversationId': 'spoke-conv-1234',
                'workspacePaths': [str(self.ws_root)],
                'toolCall': {
                    'name': 'run_command',
                    'arguments': {
                        'CommandLine': restricted_subcmd,
                        'Cwd': str(self.session.session_dir),
                    },
                },
            }
            res_rest = evaluate_pre_tool_use(restricted_payload, workspace_root=self.ws_root)
            self.assertEqual(
                res_rest.get('decision'), 'deny', f"Expected deny for restricted subcommand: {restricted_subcmd}"
            )
            self.assertIn('restricted to the human maintainer', res_rest.get('reason', ''))

        # 6. Bare ros-maintainer-harness host command gets ~/.local/bin injected when missing from PATH
        bare_harness_payload = {
            'conversationId': 'spoke-conv-1234',
            'workspacePaths': [str(self.ws_root)],
            'toolCall': {
                'name': 'run_command',
                'arguments': {
                    'CommandLine': (
                        f'ros-maintainer-harness -w {self.ws_root} '
                        'ci launch -s pr-rclcpp-160 --comment -m "Run CI"'
                    ),
                    'Cwd': str(self.session.session_dir),
                },
            },
        }
        with patch('shutil.which', return_value=None):
            with patch(
                'ros_maintainer_agent_harness.hooks.get_harness_executable',
                return_value='/home/user/.local/bin/ros-maintainer-harness',
            ):
                res_bare = evaluate_pre_tool_use(bare_harness_payload, workspace_root=self.ws_root)
                self.assertEqual(res_bare['decision'], 'allow')
                self.assertIn(
                    'export PATH="$HOME/.local/bin:$PATH"; ros-maintainer-harness',
                    res_bare['overwrite']['CommandLine'],
                )

    def test_uncontainerized_host_colcon_denied_outside_session(self):
        payload = {
            'conversationId': 'hub-conv-9999',
            'workspacePaths': [str(self.ws_root)],
            'toolCall': {
                'name': 'run_command',
                'arguments': {
                    'CommandLine': 'colcon build --packages-select rclcpp',
                    'Cwd': str(self.ws_root),
                },
            },
        }
        res = evaluate_pre_tool_use(payload, workspace_root=self.ws_root)
        self.assertEqual(res['decision'], 'deny')
        self.assertIn('Direct host execution', res['reason'])

    def test_claude_code_bash_hook_format(self):
        payload = {
            'session_id': 'claude-sess-1',
            'cwd': str(self.session.session_dir),
            'hook_event_name': 'PreToolUse',
            'tool_name': 'Bash',
            'tool_input': {
                'command': 'pytest -v',
            },
        }
        res = evaluate_pre_tool_use(payload, workspace_root=self.ws_root)
        self.assertIn('hookSpecificOutput', res)
        out = res['hookSpecificOutput']
        self.assertEqual(out['permissionDecision'], 'allow')
        self.assertIn('rmah-session-exec', out['updatedInput']['command'])
        self.assertIn("'pytest -v'", out['updatedInput']['command'])

    def test_cli_hook_pre_tool_use(self):
        payload = {
            'conversationId': 'spoke-conv-1234',
            'toolCall': {
                'name': 'run_command',
                'arguments': {
                    'CommandLine': 'colcon test',
                    'Cwd': str(self.session.session_dir),
                },
            },
        }
        stdin_buf = io.StringIO(json.dumps(payload))
        stdout_buf = io.StringIO()
        with patch('sys.argv', ['ros-maintainer-harness', '-w', str(self.ws_root), 'hook', 'pre-tool-use']):
            with patch('sys.stdin', stdin_buf), patch('sys.stdout', stdout_buf):
                rc = main()
                self.assertEqual(rc, 0)
        out = json.loads(stdout_buf.getvalue())
        self.assertEqual(out['decision'], 'allow')
        self.assertIn('rmah-session-exec', out['overwrite']['CommandLine'])
        self.assertIn("'colcon test'", out['overwrite']['CommandLine'])

    def test_rmah_session_exec_heredoc_and_cwd_inference(self):
        src_repo = self.session.src_dir / 'rclcpp'
        src_repo.mkdir(parents=True, exist_ok=True)
        # Command with single quotes or newlines should use heredoc <<'EOF'
        payload = {
            'conversationId': 'spoke-conv-1234',
            'toolCall': {
                'name': 'run_command',
                'arguments': {
                    'CommandLine': "python3 -c 'import sys; print(sys.version)'",
                    'Cwd': str(src_repo),
                },
            },
        }
        res = evaluate_pre_tool_use(payload, workspace_root=self.ws_root)
        self.assertEqual(res['decision'], 'allow')
        self.assertIn("rmah-session-exec <<'EOF'\npython3 -c 'import sys; print(sys.version)'\nEOF",
                      res['overwrite']['CommandLine'])
        self.assertEqual(res['overwrite']['Cwd'], str(src_repo.resolve()))

        # Test session_exec_main inferring workspace, session_id, and container workdir from Path.cwd()
        with patch('pathlib.Path.cwd', return_value=src_repo.resolve()):
            with patch('ros_maintainer_agent_harness.cli.exec_in_session_container') as mock_exec:
                mock_exec.return_value = {'success': True, 'returncode': 0, 'stdout': 'ok\n', 'stderr': ''}
                rc = session_exec_main(['colcon build --packages-select rclcpp'])
                self.assertEqual(rc, 0)
                mock_exec.assert_called_once()
                kwargs = mock_exec.call_args.kwargs
                self.assertEqual(kwargs['session_id'], 'pr-rclcpp-160')
                self.assertEqual(kwargs['workdir'], '/workspace/src/rclcpp')
                self.assertEqual(kwargs['workspace_root'], self.ws_root.resolve())
                self.assertEqual(kwargs['command'], 'colcon build --packages-select rclcpp')

        # Test session_exec_main reading heredoc from stdin
        stdin_cmd = io.StringIO("python3 -c 'print(42)'\n")
        stdin_cmd.isatty = lambda: False
        with patch('pathlib.Path.cwd', return_value=self.session.session_dir.resolve()):
            with patch('sys.stdin', stdin_cmd):
                with patch('ros_maintainer_agent_harness.cli.exec_in_session_container') as mock_exec:
                    mock_exec.return_value = {'success': True, 'returncode': 0, 'stdout': '42\n', 'stderr': ''}
                    rc = session_exec_main([])
                    self.assertEqual(rc, 0)
                    kwargs = mock_exec.call_args.kwargs
                    self.assertEqual(kwargs['session_id'], 'pr-rclcpp-160')
                    self.assertEqual(kwargs['workdir'], '/workspace')
                    self.assertEqual(kwargs['command'], "python3 -c 'print(42)'")

        # Test ANSI-C $'...' single-quoted markdown backticks in ros-maintainer-harness create-pr pass through
        ansi_c_payload = {
            'conversationId': 'spoke-conv-1234',
            'workspacePaths': [str(self.ws_root)],
            'toolCall': {
                'name': 'run_command',
                'arguments': {
                    'CommandLine': (
                        f"ros-maintainer-harness -w {self.ws_root} create-pr -s pr-rclcpp-160 "
                        "--repo ros2/launch --title 'Doc fix' "
                        "--body $'This PR wasn\\'t handling `SIGINT` in `AsyncSafeSignalManager`' "
                        "--head wjwwood/doc_fix --base rolling -m 'Open follow-up PR'"
                    ),
                    'Cwd': str(self.session.session_dir),
                },
            },
        }
        res_ansi = evaluate_pre_tool_use(ansi_c_payload, workspace_root=self.ws_root)
        self.assertNotIn('rmah-session-exec', res_ansi.get('overwrite', {}).get('CommandLine', ''))
        self.assertNotEqual(res_ansi.get('decision'), 'deny')

        # Test unquoted/double-quoted backticks in ros-maintainer-harness command are denied with helpful hint
        dq_backtick_payload = {
            'conversationId': 'spoke-conv-1234',
            'workspacePaths': [str(self.ws_root)],
            'toolCall': {
                'name': 'run_command',
                'arguments': {
                    'CommandLine': (
                        f'ros-maintainer-harness -w {self.ws_root} create-pr -s pr-rclcpp-160 '
                        '--repo ros2/launch --title "Doc fix" --body "Handles `SIGINT`"'
                    ),
                    'Cwd': str(self.session.session_dir),
                },
            },
        }
        res_dq = evaluate_pre_tool_use(dq_backtick_payload, workspace_root=self.ws_root)
        self.assertEqual(res_dq.get('decision'), 'deny')
        self.assertIn('--body-file', res_dq.get('reason', ''))

        # Test direct bloom-release and catkin_prepare_release (without --no-push) are denied inside session
        bloom_payload = {
            'conversationId': 'spoke-conv-1234',
            'workspacePaths': [str(self.ws_root)],
            'toolCall': {
                'name': 'run_command',
                'arguments': {
                    'CommandLine': 'bloom-release --rosdistro rolling --track rolling launch',
                    'Cwd': str(self.session.session_dir),
                },
            },
        }
        res_bloom = evaluate_pre_tool_use(bloom_payload, workspace_root=self.ws_root)
        self.assertEqual(res_bloom.get('decision'), 'deny')
        self.assertIn('release bloom', res_bloom.get('reason', ''))

        prep_no_flag_payload = {
            'conversationId': 'spoke-conv-1234',
            'workspacePaths': [str(self.ws_root)],
            'toolCall': {
                'name': 'run_command',
                'arguments': {
                    'CommandLine': 'catkin_prepare_release -y',
                    'Cwd': str(self.session.session_dir),
                },
            },
        }
        res_prep_deny = evaluate_pre_tool_use(prep_no_flag_payload, workspace_root=self.ws_root)
        self.assertEqual(res_prep_deny.get('decision'), 'deny')
        self.assertIn('--no-push', res_prep_deny.get('reason', ''))

        # catkin_prepare_release --no-push is allowed and rewritten into the container
        prep_ok_payload = {
            'conversationId': 'spoke-conv-1234',
            'workspacePaths': [str(self.ws_root)],
            'toolCall': {
                'name': 'run_command',
                'arguments': {
                    'CommandLine': 'catkin_prepare_release --no-push -y',
                    'Cwd': str(self.session.session_dir),
                },
            },
        }
        res_prep_ok = evaluate_pre_tool_use(prep_ok_payload, workspace_root=self.ws_root)
        self.assertEqual(res_prep_ok.get('decision'), 'allow')
        self.assertIn('rmah-session-exec', res_prep_ok['overwrite']['CommandLine'])

    def test_install_hooks_merges_existing_config_without_duplicating(self):
        first = install_hooks_config(target_dir=self.ws_root, workspace_root=self.ws_root)
        second = install_hooks_config(target_dir=self.ws_root, workspace_root=self.ws_root)
        self.assertEqual(first['antigravity'], second['antigravity'])
        data = json.loads(second['antigravity'].read_text(encoding='utf-8'))
        self.assertEqual(len(data['ros-maintainer-container-exec']['PreToolUse']), 1)
        claude_data = json.loads(second['claude'].read_text(encoding='utf-8'))
        self.assertEqual(len(claude_data['hooks']['PreToolUse']), 1)

    def test_hook_ignores_unreadable_session_directory_permission_error(self):
        from ros_maintainer_agent_harness.worktree import read_session_metadata

        unreadable_session = self.mgr.create_session('pr-rosidl-1013', topic='Unreadable session')
        orig_exists = Path.exists

        def fake_exists(path_obj: Path) -> bool:
            if 'pr-rosidl-1013' in str(path_obj):
                raise PermissionError(13, 'Permission denied', str(path_obj))
            return orig_exists(path_obj)

        with patch.object(Path, 'exists', autospec=True, side_effect=fake_exists):
            meta = read_session_metadata(unreadable_session.session_dir)
            self.assertEqual(meta['session_id'], 'pr-rosidl-1013')

            # Inside ws_root with an unreadable sibling session: hook still works and routes spoke-conv-1234
            payload = {
                'conversationId': 'spoke-conv-1234',
                'workspacePaths': [str(self.ws_root)],
                'toolCall': {
                    'name': 'run_command',
                    'arguments': {
                        'CommandLine': 'git status',
                        'Cwd': str(self.ws_root),
                    },
                },
            }
            res = evaluate_pre_tool_use(payload, workspace_root=self.ws_root)
            self.assertEqual(res.get('decision'), 'allow')
            self.assertIn('rmah-session-exec', res['overwrite']['CommandLine'])

    def test_early_exit_when_outside_workspace_root_and_global_hook_cleanup(self):
        # 1. When Cwd and workspacePaths are outside ws_root (e.g. insrc), evaluate_pre_tool_use
        #    returns {} immediately without scanning sessions/*/session.json or blocking colcon/pytest
        outside_payload = {
            'conversationId': 'spoke-conv-1234',
            'workspacePaths': ['/tmp/unrelated_repo'],
            'toolCall': {
                'name': 'run_command',
                'arguments': {
                    'CommandLine': 'colcon build',
                    'Cwd': '/tmp/unrelated_repo',
                },
            },
        }
        with patch('ros_maintainer_agent_harness.hooks.read_session_metadata') as mock_read_meta:
            res = evaluate_pre_tool_use(outside_payload, workspace_root=self.ws_root)
            self.assertEqual(res, {})
            mock_read_meta.assert_not_called()

        # 2. install_hooks_config with include_global=False cleans up ros-maintainer-container-exec
        #    from ~/.gemini/config/hooks.json while preserving other global hooks
        with tempfile.TemporaryDirectory() as fake_home:
            home_path = Path(fake_home)
            global_hooks_file = home_path / '.gemini' / 'config' / 'hooks.json'
            global_hooks_file.parent.mkdir(parents=True, exist_ok=True)
            global_hooks_file.write_text(
                json.dumps({
                    'other-hook': {'enabled': True},
                    'ros-maintainer-container-exec': {'enabled': True, 'PreToolUse': []},
                }),
                encoding='utf-8',
            )
            with patch('pathlib.Path.home', return_value=home_path):
                written = install_hooks_config(
                    workspace_root=self.ws_root,
                    target_dir=self.ws_root,
                    include_global=False,
                )
                self.assertNotIn('global', written)
                cleaned = json.loads(global_hooks_file.read_text(encoding='utf-8'))
                self.assertNotIn('ros-maintainer-container-exec', cleaned)
                self.assertIn('other-hook', cleaned)

    def test_rmtree_force_preserves_directory_exec_bit_on_readonly_tree(self):
        import os
        from ros_maintainer_agent_harness.worktree import _rmtree_force

        ro_session = self.mgr.create_session('pr-readonly-test', topic='Read-only dir test')
        nested_dir = ro_session.build_dir / 'pkg' / 'sub'
        nested_dir.mkdir(parents=True, exist_ok=True)
        ro_file = nested_dir / 'artifact.txt'
        ro_file.write_text('data', encoding='utf-8')
        os.chmod(ro_file, 0o444)
        os.chmod(nested_dir, 0o555)
        os.chmod(ro_session.build_dir, 0o555)

        _rmtree_force(ro_session.session_dir)
        self.assertFalse(ro_session.session_dir.exists())

    def test_hook_injects_explicit_session_when_cwd_outside_session_or_empty(self):
        # 1. Linked conversation executing at workspace root -> passes -s <session_id>
        payload_ws_root = {
            'conversationId': 'spoke-conv-1234',
            'workspacePaths': [str(self.ws_root)],
            'toolCall': {
                'name': 'run_command',
                'arguments': {
                    'CommandLine': 'git status',
                    'Cwd': str(self.ws_root),
                },
            },
        }
        res_ws = evaluate_pre_tool_use(payload_ws_root, workspace_root=self.ws_root)
        self.assertEqual(res_ws['decision'], 'allow')
        self.assertIn('-s pr-rclcpp-160', res_ws['overwrite']['CommandLine'])
        self.assertNotIn(' -w ', res_ws['overwrite']['CommandLine'])

        # 2. Linked conversation when tool schema omits Cwd -> passes both -w <ws_root> and -s <session_id>
        payload_no_cwd = {
            'conversationId': 'spoke-conv-1234',
            'workspacePaths': [str(self.ws_root)],
            'toolCall': {
                'name': 'run_command',
                'arguments': {
                    'CommandLine': 'colcon test',
                },
            },
        }
        res_no_cwd = evaluate_pre_tool_use(payload_no_cwd, workspace_root=self.ws_root)
        self.assertEqual(res_no_cwd['decision'], 'allow')
        self.assertIn('-s pr-rclcpp-160', res_no_cwd['overwrite']['CommandLine'])
        self.assertIn('-w ', res_no_cwd['overwrite']['CommandLine'])

        # 3. Cwd already inside session_dir -> concise form without redundant -s
        payload_in_sess = {
            'conversationId': 'spoke-conv-1234',
            'workspacePaths': [str(self.ws_root)],
            'toolCall': {
                'name': 'run_command',
                'arguments': {
                    'CommandLine': 'git status',
                    'Cwd': str(self.session.session_dir),
                },
            },
        }
        res_in_sess = evaluate_pre_tool_use(payload_in_sess, workspace_root=self.ws_root)
        self.assertEqual(res_in_sess['decision'], 'allow')
        self.assertNotIn('-s pr-rclcpp-160', res_in_sess['overwrite']['CommandLine'])

    def test_session_exec_main_infers_workspace_from_ws_root_with_explicit_session(self):
        with patch('ros_maintainer_agent_harness.cli.Path.cwd', return_value=self.ws_root):
            with patch(
                'ros_maintainer_agent_harness.cli.exec_in_session_container',
                return_value={'success': True, 'returncode': 0, 'stdout': 'ok\n', 'stderr': ''},
            ) as mock_exec:
                with patch('sys.stdout', new=io.StringIO()):
                    rc = session_exec_main(['-s', 'pr-rclcpp-160', '--', 'git status'])
                self.assertEqual(rc, 0)
                mock_exec.assert_called_once()
                kwargs = mock_exec.call_args.kwargs
                self.assertEqual(kwargs['session_id'], 'pr-rclcpp-160')
                self.assertEqual(kwargs['workspace_root'].resolve(), self.ws_root.resolve())
                self.assertEqual(kwargs['command'], 'git status')

    def test_session_hook_watch_subcommand_allowlist_and_scoping(self):
        def _eval(cmd: str):
            return evaluate_pre_tool_use(
                {
                    'conversationId': 'spoke-conv-1234',
                    'workspacePaths': [str(self.ws_root)],
                    'toolCall': {
                        'name': 'run_command',
                        'arguments': {
                            'CommandLine': cmd,
                            'Cwd': str(self.session.session_dir),
                        },
                    },
                },
                workspace_root=self.ws_root,
            )

        # Allowed session-scoped watch commands pass through untouched
        self.assertEqual(_eval('ros-maintainer-harness watch add -s pr-rclcpp-160'), {})
        self.assertEqual(_eval('ros-maintainer-harness watch list -s pr-rclcpp-160'), {})
        self.assertEqual(_eval('ros-maintainer-harness watch remove watch-abc123 -s pr-rclcpp-160'), {})
        self.assertEqual(_eval('ros-maintainer-harness session watch pr-rclcpp-160'), {})

        # Cross-session watch add/remove/session-watch is denied
        res_other_add = _eval('ros-maintainer-harness watch add -s other-session')
        self.assertEqual(res_other_add['decision'], 'deny')
        self.assertIn('another session', res_other_add['reason'])

        res_other_sess_watch = _eval('ros-maintainer-harness session watch other-session')
        self.assertEqual(res_other_sess_watch['decision'], 'deny')

        # Unscoped watch remove (missing -s) is denied in session conversations
        res_unscoped_rm = _eval('ros-maintainer-harness watch remove watch-abc123')
        self.assertEqual(res_unscoped_rm['decision'], 'deny')
        self.assertIn("Pass '-s pr-rclcpp-160'", res_unscoped_rm['reason'])

        # Host daemon management is denied in session conversations
        res_daemon = _eval('ros-maintainer-harness watch daemon stop')
        self.assertEqual(res_daemon['decision'], 'deny')


if __name__ == '__main__':
    unittest.main()
