"""
DISHA Platform - In-Memory Rate Limiting & Abuse Prevention
Disaster Intelligence and Situational Hazard Awareness Platform

Protects critical auth endpoints against brute-force attacks and credential stuffing
using an asynchronous in-memory sliding window rate limiter.
"""

import time
import threading
from collections import OrderedDict
from typing import Dict, List
from fastapi import HTTPException, Request, status


class SlidingWindowRateLimiter:
    def __init__(self, max_keys: int = 5000):
        # Maps (action, client_ip) -> List[timestamps] (bounded LRU)
        self._records: "OrderedDict[str, List[float]]" = OrderedDict()
        self._lock = threading.Lock()
        self._max_keys = max_keys

    def _cleanup(self, key: str, window_seconds: float, now: float):
        timestamps = self._records.get(key)
        if not timestamps:
            return
        active = [ts for ts in timestamps if now - ts < window_seconds]
        if active:
            self._records[key] = active
        else:
            del self._records[key]

    def check_rate_limit(
        self,
        request: Request,
        action: str,
        max_requests: int,
        window_seconds: int = 60,
    ):
        """
        Enforces a rate limit for the client IP on the specified action.
        Raises HTTP 429 if the request count exceeds max_requests within window_seconds.
        """
        client_ip = request.client.host if request.client else "unknown_ip"
        # Check X-Forwarded-For header for reverse proxies / Cloudflare / Vercel
        forwarded = request.headers.get("x-forwarded-for")
        if forwarded:
            client_ip = forwarded.split(",")[0].strip()

        key = f"{action}:{client_ip}"
        now = time.time()

        with self._lock:
            self._cleanup(key, float(window_seconds), now)
            timestamps = self._records.get(key, [])

            if len(timestamps) >= max_requests:
                oldest_timestamp = timestamps[0]
                retry_after = int(window_seconds - (now - oldest_timestamp)) + 1
                self._records.move_to_end(key)
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail=f"Too many requests for {action}. Please wait {retry_after} seconds before trying again.",
                    headers={"Retry-After": str(max(1, retry_after))},
                )

            timestamps.append(now)
            self._records[key] = timestamps
            self._records.move_to_end(key)
            while len(self._records) > self._max_keys:
                self._records.popitem(last=False)


# Global rate limiter instance
rate_limiter = SlidingWindowRateLimiter()


def limit_rate(action: str, max_requests: int, window_seconds: int = 60):
    """
    FastAPI dependency factory for rate limiting.
    """
    async def dependency(request: Request):
        rate_limiter.check_rate_limit(
            request=request,
            action=action,
            max_requests=max_requests,
            window_seconds=window_seconds,
        )

    return dependency
