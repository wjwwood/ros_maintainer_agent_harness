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

import datetime
from pathlib import Path
from typing import Any, Dict, Optional


class TimelineLogger:
    """Manages session timeline.md and global audit.jsonl logging."""

    def __init__(
        self,
        session_id: str,
        session_dir: Path,
        audit_log_path: Optional[Path] = None,
        create_session_dir: bool = True,
    ):
        self.session_id = session_id
        self.session_dir = session_dir
        self.timeline_path = session_dir / 'timeline.md'
        self.audit_log_path = audit_log_path
        self.create_session_dir = create_session_dir

    def _can_write_timeline(self) -> bool:
        """Return True if writing to timeline.md is allowed without resurrecting a pruned session."""
        if self.create_session_dir:
            return True
        try:
            return self.session_dir.is_dir()
        except Exception:
            return False

    def init_timeline(self, topic: Optional[str] = None) -> None:
        """Initialize the timeline.md file if not already present."""
        if not self._can_write_timeline():
            return
        if not self.timeline_path.exists():
            self.session_dir.mkdir(parents=True, exist_ok=True)
            header = f"# Session Timeline: {self.session_id}"
            if topic:
                header += f" ({topic})"
            header += "\n\n"
            with open(self.timeline_path, 'w', encoding='utf-8') as f:
                f.write(header)
                f.write(f"- **[{self._current_time_str()}]** Session initialized.\n")

    def log_status(self, message: str, milestone: Optional[str] = None) -> str:
        """
        Record a status update or milestone note to timeline.md.
        """
        from .audit import redact_credentials

        time_str = self._current_time_str()
        safe_msg = redact_credentials(message.strip())

        if milestone:
            safe_milestone = redact_credentials(milestone.strip())
            entry = f"- **[{time_str}]** 🏆 **Milestone**: {safe_milestone} — {safe_msg}\n"
        else:
            entry = f"- **[{time_str}]** **Status**: {safe_msg}\n"

        if self._can_write_timeline():
            self.init_timeline()
            with open(self.timeline_path, 'a', encoding='utf-8') as f:
                f.write(entry)

        return entry.strip()

    def log_milestone(self, milestone: str, message: str) -> str:
        """Convenience method to log a milestone to timeline.md."""
        return self.log_status(message=message, milestone=milestone)

    def log_action(
        self,
        action: str,
        target: str,
        reason: str,
        status: str = "APPROVED",
        details: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Record a policy-guarded action to both timeline.md and audit.jsonl.
        """
        from .audit import append_audit_record, redact_credentials, redact_sensitive_data

        now = datetime.datetime.now(datetime.timezone.utc)
        iso_timestamp = now.isoformat()
        time_str = now.strftime('%H:%M:%S')

        safe_target = redact_credentials(target)
        safe_reason = redact_credentials(reason.strip())
        safe_details = redact_sensitive_data(details or {})

        # 1. Append to timeline.md (skipping pruned sessions when create_session_dir=False)
        if self._can_write_timeline():
            self.init_timeline()
            timeline_entry = f"- **[{time_str}]** **Action ({action})**: `{safe_target}` [{status}] — *{safe_reason}*\n"
            with open(self.timeline_path, 'a', encoding='utf-8') as f:
                f.write(timeline_entry)

        # 2. Append to audit.jsonl
        record = {
            "timestamp": iso_timestamp,
            "session_id": self.session_id,
            "action": action,
            "status": status,
            "target": safe_target,
            "reason": safe_reason,
            "details": safe_details,
        }

        if self.audit_log_path:
            record = append_audit_record(self.audit_log_path, record)

        return record

    def _current_time_str(self) -> str:
        return datetime.datetime.now(datetime.timezone.utc).strftime('%H:%M:%S')
