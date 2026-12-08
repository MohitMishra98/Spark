"""
Dynamic tool-call policy inspection for HITL approval gates.
"""

from __future__ import annotations

import re
from typing import Optional

from app.sandbox.models import ToolCallRequest

_DANGEROUS_COMMAND_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(r"\brm\s+-[a-zA-Z]*[rf][a-zA-Z]*\s+(/|~|\$HOME|\.\.)(?=\s|$|/)"),
        "Destructive recursive removal targeting system or parent directory.",
    ),
    (
        re.compile(r"\b(mkfs|dd\s+if=|fdisk|parted|shutdown|reboot|halt)\b"),
        "System-level disk or power management command.",
    ),
    (
        re.compile(r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:"),
        "Potential fork-bomb shell pattern detected.",
    ),
]


def requires_human_approval(tool_call: ToolCallRequest) -> Optional[str]:
    """
    Return a human-readable risk reason if the tool call requires HITL approval,
    or None if it can execute autonomously inside the isolated sandbox.
    """
    if tool_call.tool_name != "execute_command":
        return None
    command = str(tool_call.args.get("command", ""))
    for pattern, reason in _DANGEROUS_COMMAND_PATTERNS:
        if pattern.search(command):
            return reason
    return None
