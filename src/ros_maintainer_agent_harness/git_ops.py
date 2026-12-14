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

import codecs
import errno
import os
from pathlib import Path
import re
import selectors
import signal
import socket
import stat
import subprocess
import time
from typing import Dict, List, Optional, Tuple, Union


def is_live_ssh_auth_sock(sock_path: Optional[Union[str, Path]]) -> bool:
    """Return True if ``sock_path`` exists and is a live SSH agent socket (or Windows named pipe)."""
    if not sock_path:
        return False
    raw = str(sock_path)
    if os.name == 'nt' and raw.startswith('\\\\.\\pipe\\'):
        return Path(raw).exists()
    if not hasattr(socket, 'AF_UNIX'):
        return False
    try:
        p = Path(sock_path)
        st = p.stat()
        if not stat.S_ISSOCK(st.st_mode):
            return False
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.5)
            sock.connect(str(p))
        return True
    except OSError:
        return False


def prepare_git_ssh_env(base_env: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """
    Build a non-interactive environment for host ``git push`` / ``bloom-release`` subprocesses.

    - Probes ``SSH_AUTH_SOCK`` and ``~/.ssh/ssh_auth_sock`` so dead sockets (``Connection refused``)
      are not selected based on ``Path.exists()`` alone.
    - Sets ``GIT_SSH_COMMAND='ssh -o BatchMode=yes'`` (unless ``GIT_SSH_COMMAND`` or ``GIT_SSH`` is
      already set) so OpenSSH fails fast instead of hanging on ``/dev/tty`` passphrase prompts.
    """
    git_env = dict(base_env if base_env is not None else os.environ)
    git_env['GIT_TERMINAL_PROMPT'] = '0'

    current_sock = git_env.get('SSH_AUTH_SOCK')
    default_sock = Path.home() / '.ssh' / 'ssh_auth_sock'
    if current_sock and is_live_ssh_auth_sock(current_sock):
        git_env['SSH_AUTH_SOCK'] = str(current_sock)
    elif is_live_ssh_auth_sock(default_sock):
        git_env['SSH_AUTH_SOCK'] = str(default_sock)
    elif 'SSH_AUTH_SOCK' in git_env:
        git_env.pop('SSH_AUTH_SOCK', None)

    if not git_env.get('GIT_SSH_COMMAND') and not git_env.get('GIT_SSH'):
        git_env['GIT_SSH_COMMAND'] = 'ssh -o BatchMode=yes'

    return git_env


def _append_ssh_auth_hint(err_msg: str) -> str:
    """Append an actionable hint when non-interactive SSH authentication fails."""
    if 'permission denied (publickey)' in err_msg.lower() and 'ssh-add' not in err_msg:
        return (
            f"{err_msg} "
            "(SSH authentication failed in non-interactive BatchMode; ensure ssh-agent is running "
            "on the host and your GitHub SSH key is unlocked via 'ssh-add'.)"
        )
    return err_msg


def git_safe_cmd(repo_dir: Path, *args: str) -> list[str]:
    """Build a git command list with safe.directory configured for repo_dir."""
    return ['git', '-c', f'safe.directory={repo_dir.resolve()}', *args]


def get_repo_remote_url(repo_dir: Path, remote: str = 'origin', push: bool = False) -> Optional[str]:
    """Retrieve the URL for a named Git remote."""
    if not repo_dir.exists():
        return None
    try:
        args = ['remote', 'get-url']
        if push:
            args.append('--push')
        args.extend(['--', remote])
        res = subprocess.run(
            git_safe_cmd(repo_dir, *args),
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            timeout=15,
            env={**os.environ, 'GIT_TERMINAL_PROMPT': '0'},
        )
        if res.returncode == 0:
            return res.stdout.strip()
    except Exception:
        pass
    return None


def is_remote_tracking_writable(repo_dir: Path, remote: str = 'origin') -> bool:
    """
    Check whether the local remote-tracking ref directory (`refs/remotes/<remote>`)
    is writable by the current host user.

    When a repository is cloned or fetched as `root` inside a session container,
    `.git/refs/remotes/<remote>` may be owned by `root:root`, causing `git push <remote>`
    on the host to print `error: update_ref failed for ref 'refs/remotes/...'` after
    pushing to the remote server.
    """
    if not repo_dir.exists():
        return False
    common_dir = repo_dir / '.git'
    try:
        res = subprocess.run(
            git_safe_cmd(repo_dir, 'rev-parse', '--git-common-dir'),
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            timeout=10,
            env={**os.environ, 'GIT_TERMINAL_PROMPT': '0'},
        )
        if res.returncode == 0 and res.stdout.strip():
            cand = Path(res.stdout.strip())
            common_dir = cand if cand.is_absolute() else (repo_dir / cand).resolve()
    except Exception:
        pass

    if not common_dir.exists():
        return True
    if not os.access(common_dir, os.W_OK):
        return False

    packed_refs = common_dir / 'packed-refs'
    if packed_refs.exists() and not os.access(packed_refs, os.W_OK):
        return False

    remote_refs_dir = common_dir / 'refs' / 'remotes' / remote
    check_dir = remote_refs_dir
    while not check_dir.exists() and check_dir != common_dir and check_dir.parent != check_dir:
        check_dir = check_dir.parent
    if check_dir.exists() and not os.access(check_dir, os.W_OK):
        return False

    if remote_refs_dir.is_dir():
        try:
            for item in remote_refs_dir.rglob('*'):
                if not os.access(item, os.W_OK) or (item.stat().st_mode & 0o222) == 0:
                    return False
        except Exception:
            return False

    return True


def strip_harmless_remote_ref_lock_errors(text: str) -> str:
    """
    Strip harmless local remote-tracking ref lock error lines emitted by `git push`
    when `.git/refs/remotes/<remote>` is owned by another user (e.g. container root)
    after the remote push itself succeeded.
    """
    from .audit import redact_credentials

    if not text:
        return ''
    filtered_lines = []
    for line in text.splitlines():
        if re.match(
            r"^error:\s+update_ref failed for ref 'refs/remotes/.*cannot lock ref.*Permission denied",
            line.strip(),
            flags=re.IGNORECASE,
        ):
            continue
        filtered_lines.append(line)
    return redact_credentials('\n'.join(filtered_lines).strip())


def extract_repo_full_name(remote_url: Optional[str]) -> Optional[str]:
    """
    Extract 'owner/repo' from a Git remote URL (HTTPS, SSH, SCP-syntax, git-protocol, or file path).

    Examples:
        - https://github.com/ros2/rclcpp.git -> ros2/rclcpp
        - git@github.com:ros2/rclcpp.git -> ros2/rclcpp
        - ssh://git@github.com/ros2/rclcpp.git -> ros2/rclcpp
        - ssh://git@github.com:22/ros2/rclcpp.git -> ros2/rclcpp
        - git://github.com/ros2/rclcpp.git -> ros2/rclcpp
        - /path/to/ros2/rclcpp.git -> ros2/rclcpp
        - https://github.com/wjwwood/rclcpp -> wjwwood/rclcpp
    """
    if not remote_url:
        return None

    cleaned = remote_url.strip().replace('\\', '/')
    # Strip URL fragments and query parameters
    cleaned = cleaned.split('#')[0].split('?')[0].rstrip('/')
    if cleaned.endswith('.git'):
        cleaned = cleaned[:-4]

    # Match URI scheme format: [scheme]://[user@]host[:port]/.../owner/repo
    m_uri = re.match(r'^[a-zA-Z][a-zA-Z0-9+.-]*://(?:[\w.-]+@)?[\w.-]+(?::\d+)?(?:/.*)?/([^/]+/[^/]+)$', cleaned)
    if m_uri:
        return m_uri.group(1)

    # Match SCP-like SSH format: [user@]host:owner/repo
    m_scp = re.match(r'^(?:[\w.-]+@)?[\w.-]+:([^/]+/[^/]+)$', cleaned)
    if m_scp:
        return m_scp.group(1)

    # Match local path format with at least 2 directory components: .../owner/repo
    m_path = re.match(r'^.+/([^/]+/[^/]+)$', cleaned)
    if m_path:
        return m_path.group(1)

    return None


def get_current_branch(repo_dir: Path) -> Optional[str]:
    """Get the current checked-out Git branch name (returns None on detached HEAD)."""
    if not repo_dir.exists():
        return None
    try:
        res = subprocess.run(
            git_safe_cmd(repo_dir, 'symbolic-ref', '--short', '-q', 'HEAD'),
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            timeout=15,
            env={**os.environ, 'GIT_TERMINAL_PROMPT': '0'},
        )
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    except Exception:
        pass
    return None


def get_current_commit_sha(repo_dir: Path) -> Optional[str]:
    """Get the current commit SHA."""
    if not repo_dir.exists():
        return None
    try:
        res = subprocess.run(
            git_safe_cmd(repo_dir, 'rev-parse', 'HEAD'),
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            timeout=15,
            env={**os.environ, 'GIT_TERMINAL_PROMPT': '0'},
        )
        if res.returncode == 0:
            return res.stdout.strip()
    except Exception:
        pass
    return None


def execute_git_push(
    repo_dir: Path,
    branch: str,
    remote: str = 'origin',
    force_with_lease: bool = False,
    force: bool = False,
    dry_run: bool = False,
) -> Tuple[bool, str]:
    """
    Execute git push with policy-enforced arguments.

    If the target ``branch`` does not exist as a local branch ref (for example,
    when the session worktree is checked out on ``pr-<num>`` while pushing to a
    contributor's PR branch ``<head_ref>``), automatically pushes
    ``HEAD:refs/heads/<branch>``.

    Returns:
        (success: bool, output_or_error_message: str)
    """
    from .audit import redact_credentials

    if not repo_dir.exists():
        return (False, f"Repository directory '{repo_dir}' does not exist.")

    cleaned_branch = (branch or '').strip()
    if not cleaned_branch or ':' in cleaned_branch or cleaned_branch.startswith('-'):
        return (
            False,
            f"Invalid branch name '{branch}': refspec syntax (':') and leading dashes are forbidden.",
        )

    refspec = f'refs/heads/{cleaned_branch}:refs/heads/{cleaned_branch}'
    current_branch = get_current_branch(repo_dir)
    has_local_ref = False
    try:
        chk = subprocess.run(
            git_safe_cmd(repo_dir, 'show-ref', '--verify', '--quiet', f'refs/heads/{cleaned_branch}'),
            cwd=str(repo_dir),
            capture_output=True,
            timeout=10,
            env={**os.environ, 'GIT_TERMINAL_PROMPT': '0'},
        )
        has_local_ref = (chk.returncode == 0)
    except Exception:
        pass
    if not has_local_ref or (
        current_branch and current_branch != cleaned_branch and current_branch.startswith('pr-')
    ):
        refspec = f'HEAD:refs/heads/{cleaned_branch}'

    push_target = remote
    lease_arg = '--force-with-lease'
    if not is_remote_tracking_writable(repo_dir, remote):
        resolved_url = get_repo_remote_url(repo_dir, remote, push=True) or get_repo_remote_url(repo_dir, remote)
        if resolved_url:
            if force_with_lease:
                try:
                    rev_res = subprocess.run(
                        git_safe_cmd(
                            repo_dir, 'rev-parse', '--verify', '--quiet',
                            f'refs/remotes/{remote}/{cleaned_branch}',
                        ),
                        cwd=str(repo_dir),
                        capture_output=True,
                        text=True,
                        timeout=10,
                        env={**os.environ, 'GIT_TERMINAL_PROMPT': '0'},
                    )
                    if rev_res.returncode == 0 and rev_res.stdout.strip():
                        lease_arg = f"--force-with-lease=refs/heads/{cleaned_branch}:{rev_res.stdout.strip()}"
                        push_target = resolved_url
                except Exception:
                    pass
            else:
                push_target = resolved_url

    cmd = git_safe_cmd(repo_dir, 'push')
    if force_with_lease:
        cmd.append(lease_arg)
    elif force:
        cmd.append('--force')
    if dry_run:
        cmd.append('--dry-run')
    cmd.extend(['--', push_target, refspec])

    git_env = prepare_git_ssh_env()

    try:
        res = subprocess.run(
            cmd,
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            timeout=120,
            stdin=subprocess.DEVNULL,
            env=git_env,
        )
    except subprocess.TimeoutExpired:
        return (False, "git push timed out after 120 seconds.")
    except Exception as e:
        return (False, redact_credentials(f"git push failed: {e}"))

    if res.returncode == 0:
        out_clean = strip_harmless_remote_ref_lock_errors(res.stdout)
        err_clean = strip_harmless_remote_ref_lock_errors(res.stderr)
        msg = out_clean or err_clean or f"Successfully pushed {branch} to {remote}."
        return (True, msg)
    else:
        err = redact_credentials(res.stderr.strip() or res.stdout.strip() or "git push failed with unknown error.")
        return (False, _append_ssh_auth_hint(err))


VERSION_TAG_PATTERN = re.compile(r'^v?[0-9]+\.[0-9]+\.[0-9]+(?:[._-][0-9A-Za-z._-]+)?$')


def verify_release_tag(repo_dir: Path, tag: str) -> Tuple[bool, str, Optional[str]]:
    """
    Verify that ``tag`` matches a semantic version tag pattern and exists locally in ``repo_dir``.

    Returns:
        (valid: bool, message: str, tag_commit_sha: Optional[str])
    """
    if not repo_dir.exists():
        return (False, f"Repository directory '{repo_dir}' does not exist.", None)

    cleaned_tag = (tag or '').strip()
    if not cleaned_tag or not VERSION_TAG_PATTERN.match(cleaned_tag):
        return (
            False,
            f"Tag '{cleaned_tag}' does not match expected version tag format (e.g. '3.10.2' or 'v1.2.3').",
            None,
        )

    try:
        res = subprocess.run(
            git_safe_cmd(repo_dir, 'rev-parse', '--verify', '--quiet', f'refs/tags/{cleaned_tag}^{{commit}}'),
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            timeout=15,
            env={**os.environ, 'GIT_TERMINAL_PROMPT': '0'},
        )
        if res.returncode != 0 or not res.stdout.strip():
            return (
                False,
                f"Tag '{cleaned_tag}' does not exist locally in '{repo_dir}'. "
                "Run 'catkin_prepare_release --no-push' first.",
                None,
            )
        return (True, f"Verified local tag '{cleaned_tag}'.", res.stdout.strip())
    except Exception as e:
        return (False, f"Failed to verify local tag '{cleaned_tag}': {e}", None)


def execute_release_push(
    repo_dir: Path,
    target_branch: str,
    tag: str,
    remote: str = 'origin',
    dry_run: bool = False,
) -> Tuple[bool, str]:
    """
    Push a local release commit (referenced by ``refs/tags/<tag>^{commit}``) to
    ``refs/heads/<target_branch>`` and push ``refs/tags/<tag>`` to ``remote``
    (fast-forward only, never force-pushed).
    """
    from .audit import redact_credentials

    valid, msg, tag_commit_sha = verify_release_tag(repo_dir, tag)
    if not valid or not tag_commit_sha:
        return (False, msg)

    cleaned_branch = (target_branch or '').strip()
    if not cleaned_branch or cleaned_branch.startswith('-') or ':' in cleaned_branch or ' ' in cleaned_branch:
        return (False, f"Invalid target branch name: '{target_branch}'.")

    cleaned_tag = tag.strip()
    branch_refspec = f'{tag_commit_sha}:refs/heads/{cleaned_branch}'
    tag_refspec = f'refs/tags/{cleaned_tag}:refs/tags/{cleaned_tag}'

    push_target = remote
    if not is_remote_tracking_writable(repo_dir, remote):
        resolved_url = get_repo_remote_url(repo_dir, remote, push=True) or get_repo_remote_url(repo_dir, remote)
        if resolved_url:
            push_target = resolved_url

    cmd = git_safe_cmd(repo_dir, 'push')
    if dry_run:
        cmd.append('--dry-run')
    cmd.extend(['--', push_target, branch_refspec, tag_refspec])

    git_env = prepare_git_ssh_env()

    try:
        res = subprocess.run(
            cmd,
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            timeout=120,
            stdin=subprocess.DEVNULL,
            env=git_env,
        )
    except subprocess.TimeoutExpired:
        return (False, "git release push timed out after 120 seconds.")
    except Exception as e:
        return (False, redact_credentials(f"git release push failed: {e}"))

    if res.returncode == 0:
        out_clean = strip_harmless_remote_ref_lock_errors(res.stdout)
        err_clean = strip_harmless_remote_ref_lock_errors(res.stderr)
        out = out_clean or err_clean or (
            f"Successfully pushed {cleaned_branch} ({tag_commit_sha[:8]}) and tag {cleaned_tag} to {remote}."
        )
        return (True, out)
    else:
        err = redact_credentials(
            res.stderr.strip() or res.stdout.strip() or "git release push failed with unknown error."
        )
        return (False, _append_ssh_auth_hint(err))


_ANSI_ESCAPE_RE = re.compile(r'\x1b\[[0-9;]*[A-Za-z]')
_BLOOM_MAYBE_CONTINUE_RE = re.compile(r'\[(?:Y/n|y/N)\]\?\s*$')
_UNEXPECTED_CREDENTIAL_PROMPT_RE = re.compile(
    r'(?i)(?:'
    r'enter passphrase[^\n]*:\s*$'
    r'|password(?:\s+for[^\n]*)?:\s*$'
    r'|username(?:\s+for[^\n]*)?:\s*$'
    r'|github username[^\n]*:\s*$'
    r'|enter an access token'
    r'|continue connecting \(yes/no[^\n]*\)\?\s*$'
    r')'
)
_DECLINE_PROMPT_TRIGGERS = (
    '--force',
    'create a new track',
    'enter an access token',
    'create one now',
    'create a fork',
    'try again',
    'enter the address again',
    'resolve the problem with rosdep',
    'continue anyways',
)


def _strip_ansi(text: str) -> str:
    """Strip ANSI CSI escape sequences from terminal output."""
    return _ANSI_ESCAPE_RE.sub('', text)


def _terminate_process(proc: subprocess.Popen, process_group: bool = False) -> None:
    """Terminate a child subprocess (or its POSIX process group), escalating to SIGKILL if needed."""
    if proc.poll() is not None:
        return
    if process_group and os.name != 'nt' and hasattr(os, 'killpg'):
        try:
            pgid = os.getpgid(proc.pid)
        except Exception:
            pgid = proc.pid
        try:
            os.killpg(pgid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            pass
        try:
            proc.wait(timeout=2)
            return
        except Exception:
            pass
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
        try:
            proc.wait(timeout=2)
            return
        except Exception:
            pass
    try:
        proc.terminate()
        proc.wait(timeout=2)
    except Exception:
        try:
            proc.kill()
            proc.wait(timeout=2)
        except Exception:
            pass


DEFAULT_BLOOM_TIMEOUT_SECONDS = 3600
DEFAULT_BLOOM_IDLE_TIMEOUT_SECONDS = 600


def _finalize_pty_output(chunks: List[str], decoder: codecs.IncrementalDecoder) -> str:
    """Flush incremental UTF-8 decoder and normalize PTY CR/LF line endings."""
    tail = decoder.decode(b'', final=True)
    if tail:
        chunks.append(tail)
    return ''.join(chunks).replace('\r\n', '\n').replace('\r', '\n').strip()


def execute_bloom_release(
    cmd: List[str],
    env: Dict[str, str],
    non_interactive: bool = True,
    timeout: int = DEFAULT_BLOOM_TIMEOUT_SECONDS,
    idle_timeout: Optional[int] = DEFAULT_BLOOM_IDLE_TIMEOUT_SECONDS,
) -> Tuple[int, str]:
    """
    Execute ``bloom-release`` safely on the host.

    When ``non_interactive`` is True on POSIX, runs inside a pseudo-terminal (PTY) so
    ``bloom.util.flush_stdin()`` (``termios.tcflush(sys.stdin, TCIFLUSH)``) succeeds on
    unconditional track-update checks (``bloom/commands/release.py``). Benign
    ``maybe_continue`` prompts receive a bare newline to select bloom's computed
    default, dangerous/interactive prompts are explicitly declined, and credential or
    looping prompts abort immediately.
    """
    pty_mod = None
    if non_interactive and os.name != 'nt':
        try:
            import pty as pty_mod  # type: ignore[no-redef]
        except ImportError:
            pty_mod = None

    if not non_interactive or pty_mod is None:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            env=env,
        )
        combined = ((res.stdout or '') + '\n' + (res.stderr or '')).strip()
        return (res.returncode, combined)

    master_fd, slave_fd = pty_mod.openpty()
    proc: Optional[subprocess.Popen] = None
    chunks: List[str] = []
    decoder = codecs.getincrementaldecoder('utf-8')('replace')
    recent_lines: List[str] = []
    pending_line = ''
    total_prompts = 0
    same_prompt_count = 0
    last_prompt_key: Optional[Tuple[str, str]] = None

    try:
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                env=env,
                close_fds=True,
                start_new_session=True,
            )
        finally:
            try:
                os.close(slave_fd)
            except OSError:
                pass

        deadline = time.monotonic() + timeout
        last_activity = time.monotonic()
        with selectors.DefaultSelector() as sel:
            sel.register(master_fd, selectors.EVENT_READ)
            eof = False
            while not eof:
                now = time.monotonic()
                remaining = deadline - now
                if remaining <= 0:
                    _terminate_process(proc, process_group=True)
                    partial = _finalize_pty_output(chunks, decoder)
                    raise subprocess.TimeoutExpired(cmd, timeout, output=partial)

                if (
                    idle_timeout is not None
                    and idle_timeout > 0
                    and (now - last_activity) >= idle_timeout
                    and proc.poll() is None
                ):
                    _terminate_process(proc, process_group=True)
                    chunks.append(
                        f"\n[harness] bloom-release produced no output for "
                        f"{idle_timeout} seconds (idle timeout).\n"
                    )
                    partial = _finalize_pty_output(chunks, decoder)
                    raise subprocess.TimeoutExpired(cmd, idle_timeout, output=partial)

                select_timeout = min(0.2, remaining)
                events = sel.select(timeout=select_timeout)
                if not events:
                    if proc.poll() is not None:
                        # Process exited cleanly; do one final non-blocking drain check.
                        events = sel.select(timeout=0.05)
                        if not events:
                            break
                    else:
                        continue

                for _key, _mask in events:
                    try:
                        data = os.read(master_fd, 4096)
                    except OSError as exc:
                        if exc.errno == errno.EIO:
                            eof = True
                            break
                        raise
                    if not data:
                        eof = True
                        break

                    last_activity = time.monotonic()
                    decoded = decoder.decode(data)
                    if not decoded:
                        continue
                    chunks.append(decoded)
                    norm_chunk = decoded.replace('\r\n', '\n').replace('\r', '\n')
                    for part in norm_chunk.splitlines(keepends=True):
                        if part.endswith('\n'):
                            recent_lines.append(_strip_ansi(pending_line + part[:-1]))
                            if len(recent_lines) > 12:
                                del recent_lines[:-12]
                            pending_line = ''
                        else:
                            pending_line += part

                if pending_line:
                    clean_pending = _strip_ansi(pending_line)
                    if _UNEXPECTED_CREDENTIAL_PROMPT_RE.search(clean_pending):
                        _terminate_process(proc, process_group=True)
                        chunks.append(
                            f"\n[harness] Aborted unexpected interactive credential prompt: "
                            f"{clean_pending.strip()}\n"
                        )
                        return (1, _finalize_pty_output(chunks, decoder))

                    if _BLOOM_MAYBE_CONTINUE_RE.search(clean_pending):
                        prev_line = recent_lines[-1] if recent_lines else ''
                        prompt_key = (prev_line.strip(), clean_pending.strip())
                        if prompt_key == last_prompt_key:
                            same_prompt_count += 1
                        else:
                            last_prompt_key = prompt_key
                            same_prompt_count = 1
                        total_prompts += 1

                        if total_prompts > 50 or same_prompt_count > 3:
                            _terminate_process(proc, process_group=True)
                            chunks.append(
                                f"\n[harness] Aborted repeated interactive prompt loop: "
                                f"{clean_pending.strip()}\n"
                            )
                            return (1, _finalize_pty_output(chunks, decoder))

                        context_text = '\n'.join(recent_lines[-6:] + [clean_pending]).lower()
                        reply = b'n\n' if any(t in context_text for t in _DECLINE_PROMPT_TRIGGERS) else b'\n'
                        view = memoryview(reply)
                        while view:
                            written = os.write(master_fd, view)
                            view = view[written:]
                        pending_line = ''

        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            _terminate_process(proc, process_group=True)
            partial = _finalize_pty_output(chunks, decoder)
            raise subprocess.TimeoutExpired(cmd, timeout, output=partial)

        raw_out = _finalize_pty_output(chunks, decoder)
        return (proc.returncode if proc.returncode is not None else 1, raw_out)
    finally:
        try:
            os.close(master_fd)
        except OSError:
            pass
        if proc is not None and proc.poll() is None:
            _terminate_process(proc, process_group=True)
