"""Decides when a source that keeps returning nothing deserves a Telegram message."""

from __future__ import annotations

# Scans between reminders while a source stays down. At the default 3-hour
# poll interval this is one reminder every 3 days.
REMIND_EVERY = 24


def health_message(
    source: str,
    *,
    prev_streak: int,
    streak: int,
    threshold: int,
    last_error: str = "",
) -> str | None:
    """Message to send after a scan, or None.

    `prev_streak` and `streak` are the consecutive failed scans before and after
    the scan that just finished. `threshold` 0 disables the alerts.
    """
    if threshold <= 0:
        return None
    if streak == 0:
        if prev_streak >= threshold:
            return f"✅ deal-hunter: {source} is returning listings again after {prev_streak} failed scans."
        return None
    if streak < threshold or (streak - threshold) % REMIND_EVERY:
        return None
    reason = f"\nLast error: {last_error[:300]}" if last_error else "\nNo error was raised, the source returned no listings."
    return f"⚠️ deal-hunter: {source} has returned nothing for {streak} scans in a row.{reason}"
