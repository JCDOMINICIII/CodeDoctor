"""
Limits how often one visitor can use the AI and run code, so
nobody can use up the shared Gemini quota or the server.

Counts are kept in memory: they reset when the server
restarts, and only work with a single server process.
"""

import ipaddress
import math
import threading
import time

from fastapi import HTTPException, Request


MINUTE = 60
DAY = 24 * 60 * 60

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


class UsageLimit:
    """FastAPI dependency: allow the request or raise a 429."""

    def __init__(self, per_minute: int, per_day: int, what: str):
        self.per_minute = per_minute
        self.per_day = per_day
        self.what = what

        # visitor -> times of their requests in the last day
        self.requests = {}
        self.lock = threading.Lock()

    def __call__(self, request: Request) -> None:

        visitor = visitor_id(request)
        now = time.monotonic()

        with self.lock:
            # Forget visitors who have been away for a day.
            if len(self.requests) > 1000:
                for key in [
                    k for k, v in self.requests.items() if now - v[-1] >= DAY
                ]:
                    del self.requests[key]

            times = [t for t in self.requests.get(visitor, []) if now - t < DAY]

            if len(times) >= self.per_day:
                wait = times[-self.per_day] + DAY - now
                reason = f"{self.per_day} {self.what} a day"

            elif (
                len(times) >= self.per_minute
                and now - times[-self.per_minute] < MINUTE
            ):
                wait = times[-self.per_minute] + MINUTE - now
                reason = f"{self.per_minute} {self.what} a minute"

            else:
                self.requests[visitor] = times + [now]
                return

        wait = max(1, math.ceil(wait))

        raise HTTPException(
            status_code=429,
            detail=(
                f"You've reached the limit of {reason}. "
                f"Please try again in {_describe_wait(wait)}."
            ),
            headers={"Retry-After": str(wait)},
        )


limit_ai_usage = UsageLimit(5, 50, "AI requests")
limit_runs = UsageLimit(10, 300, "code runs")
