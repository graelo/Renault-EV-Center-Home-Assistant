"""Notification action identifiers shared by configuration and delivery."""
from __future__ import annotations

import re


def notify_action(value: str) -> str | None:
    """Return the service name of a legacy notify action (with or without its domain)."""
    action = value.strip().removeprefix("notify.")
    # notify.send_message is a generic action that requires a notify entity target.
    return action if action != "send_message" and re.fullmatch(r"[a-z0-9_]+", action) else None
