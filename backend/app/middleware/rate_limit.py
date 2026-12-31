from __future__ import annotations

import time
from collections import defaultdict, deque
from typing import Deque, Dict, Tuple

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

# Pre-launch gap: no endpoint in this app had any request throttling, which
# left /api/auth/email/login and /register open to credential stuffing and
# left public search/price lookups trivially scrapable. This is a minimal,
# dependency-free, per-process in-memory limiter - good enough for a single
# uvicorn worker at launch. If the app ever runs multiple worker processes
# behind one host, replace the in-memory store with a shared one (e.g.
# Redis) since each worker would otherwise track its own counts.

# (path_prefix, requests_allowed, window_seconds)
RATE_LIMIT_RULES: Tuple[Tuple[str, int, int], ...] = (
    ("/api/auth/email/login", 10, 300),
    ("/api/auth/email/register", 5, 300),
    ("/api/billing/fc27-pass/guest-checkout", 60, 60),
    ("/api/billing/fc27-pass/guest-claim", 120, 60),
    ("/api/players/search", 60, 60),
    ("/api/players/autocomplete", 120, 60),
    # Mints a credential. The token can only ever be issued for the
    # already-authenticated caller and CORS stops a cross-origin page
    # reading the response, so this is not an exfiltration route - but an
    # endpoint that hands out signed tokens should not be unbounded.
    ("/api/v2/companion/session", 20, 300),
)

_hits: Dict[Tuple[str, str], Deque[float]] = defaultdict(deque)


def _client_ip(request: Request) -> str:
    # main.py only trusts configured proxy hosts before rewriting
    # request.client from X-Forwarded-For. In production, set
    # TRUSTED_PROXY_HOSTS to the actual Coolify/proxy hop(s) so the limiter
    # sees the real client without accepting spoofed forwarding headers.
    return request.client.host if request.client else "unknown"


class RateLimitMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        rule = next((r for r in RATE_LIMIT_RULES if path.startswith(r[0])), None)
        if rule is not None:
            _, limit, window = rule
            key = (rule[0], _client_ip(request))
            now = time.monotonic()
            bucket = _hits[key]
            while bucket and now - bucket[0] > window:
                bucket.popleft()
            if len(bucket) >= limit:
                return JSONResponse(
                    status_code=429,
                    content={"detail": "Too many requests, please slow down."},
                    headers={"Retry-After": str(window)},
                )
            bucket.append(now)
        return await call_next(request)
