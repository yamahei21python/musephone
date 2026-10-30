#!/usr/bin/env python3
"""Retry-After aware backoff, ported from kaiwa's server/lib/retry.js.

Two pieces, both pure and testable:

* ``retry_after_seconds()`` parses the header in either of the two forms
  RFC 9110 allows (delay-seconds and HTTP-date).
* ``backoff_delay()`` gives 1 s, 2 s, 4 s, 8 s ... for attempts 0..n.

Why this exists: the token keeper used to mint again on a fixed interval
no matter what the queue said, so a 429 turned into a steady stream of
rejected requests. Honouring Retry-After is the difference between
"backs off" and "keeps knocking".
"""
import email.utils
import time

# 429 is the one that matters (quota). 5xx are included because the queue
# returns 502/503 while it is starting up or has no API key configured.
RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})


def retry_after_seconds(value, now=None):
    """Seconds to wait from a ``Retry-After`` header value, or None.

    Returns None when the header is absent or unparseable, so callers can
    fall back to their own schedule.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return max(0.0, float(text))
    except ValueError:
        pass
    try:
        when = email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if when is None or when.tzinfo is None:
        return None
    base = time.time() if now is None else now
    return max(0.0, when.timestamp() - base)


def backoff_delay(attempt, base=1.0, cap=8.0):
    """1s, 2s, 4s, 8s (capped) for attempt 0, 1, 2, 3."""
    return min(cap, base * (2 ** max(0, int(attempt))))


def wait_for(status, headers=None, attempt=0, cap=60.0):
    """Delay to use after a failed request: Retry-After wins, else backoff.

    Returns 0.0 for statuses that are not worth retrying.
    """
    if status not in RETRYABLE_STATUS:
        return 0.0
    hint = None
    if headers is not None:
        try:
            hint = retry_after_seconds(headers.get("Retry-After"))
        except AttributeError:
            hint = None
    if hint is None:
        hint = backoff_delay(attempt)
    return min(cap, hint)
