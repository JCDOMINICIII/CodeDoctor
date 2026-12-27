"""
Limits how often one visitor can use the AI, so nobody
can use up the shared Gemini quota.

Counts are kept in memory: they reset when the server
restarts, and only work with a single server process.
"""

import ipaddress
import math
import threading
import time

from fastapi import HTTPException, Request


MAX_PER_MINUTE = 5
MAX_PER_DAY = 50

MINUTE = 60
DAY = 24 * 60 * 60

# visitor -> times of their AI requests in the last day
_requests = {}
_lock = threading.Lock()


def visitor_id(request: Request) -> str:
    # Set by Cloudflare, which sits in front of Render and
    # rejects visitors who send this header themselves.
    # X-Forwarded-For is not used because it can be faked.
    address = request.headers.get("cf-connecting-ip")

    if not address:
        address = request.client.host if request.client else "unknown"

    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return address

    if ip.version == 6:
        # One home connection owns a whole /64 of addresses.
        return str(ipaddress.ip_network(f"{ip}/64", strict=False))

    return str(ip)


def _describe_wait(seconds: int) -> str:
    if seconds < 2 * MINUTE:
        return f"{seconds} second{'' if seconds == 1 else 's'}"

    if seconds < 2 * 60 * MINUTE:
        return f"{math.ceil(seconds / MINUTE)} minutes"

    return f"{math.ceil(seconds / (60 * MINUTE))} hours"


def limit_ai_usage(request: Request) -> None:
    """FastAPI dependency: allow the request or raise a 429."""

    visitor = visitor_id(request)
    now = time.monotonic()

    with _lock:
        # Forget visitors who have been away for a day.
        if len(_requests) > 1000:
            for key in [k for k, v in _requests.items() if now - v[-1] >= DAY]:
                del _requests[key]

        times = [t for t in _requests.get(visitor, []) if now - t < DAY]

        if len(times) >= MAX_PER_DAY:
            wait = times[-MAX_PER_DAY] + DAY - now
            reason = f"the limit of {MAX_PER_DAY} AI requests a day"

        elif (
            len(times) >= MAX_PER_MINUTE
            and now - times[-MAX_PER_MINUTE] < MINUTE
        ):
            wait = times[-MAX_PER_MINUTE] + MINUTE - now
            reason = f"the limit of {MAX_PER_MINUTE} AI requests a minute"

        else:
            _requests[visitor] = times + [now]
            return

    wait = max(1, math.ceil(wait))

    raise HTTPException(
        status_code=429,
        detail=(
            f"You've reached {reason}. "
            f"Please try again in {_describe_wait(wait)}."
        ),
        headers={"Retry-After": str(wait)},
    )
