"""GitHub REST client: disk cache, rate-limit awareness, bounded retries.

The unauthenticated limit is 60 requests/hour, so the cache is not an
optimisation here, it is what makes repeated runs possible at all. Responses are
keyed by URL and commit shas never change, so a cache hit is always correct.
"""
import hashlib
import json
import random
import time
import urllib.error
import urllib.request
from pathlib import Path

API = "https://api.github.com"
RETRY_STATUS = (403, 429, 500, 502, 503, 504)


class RateLimited(RuntimeError):
    """Raised when the hourly quota is spent and waiting would exceed the budget."""


class GitHub:
    def __init__(self, token=None, cache_dir="cache/github", max_retries=4, max_wait=30.0):
        self.token = token
        self.cache = Path(cache_dir)
        self.cache.mkdir(parents=True, exist_ok=True)
        self.max_retries = max_retries
        self.max_wait = max_wait
        self.stats = {"hits": 0, "requests": 0, "retries": 0, "remaining": None}

    def _cache_path(self, url):
        return self.cache / f"{hashlib.sha256(url.encode()).hexdigest()}.json"

    def get(self, path):
        """GET an API path. Returns parsed JSON, or None for 404.

        Retries throttling and server errors with exponential backoff and jitter;
        a retry is safe because GET is idempotent.
        """
        url = f"{API}{path}"
        cached = self._cache_path(url)
        if cached.exists():
            self.stats["hits"] += 1
            return json.loads(cached.read_text())

        headers = {"Accept": "application/vnd.github+json", "User-Agent": "code-archaeology"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"

        for attempt in range(self.max_retries):
            try:
                self.stats["requests"] += 1
                with urllib.request.urlopen(
                        urllib.request.Request(url, headers=headers), timeout=30) as resp:
                    self.stats["remaining"] = resp.headers.get("X-RateLimit-Remaining")
                    payload = json.loads(resp.read())
                cached.write_text(json.dumps(payload))
                return payload
            except urllib.error.HTTPError as err:
                if err.code == 404:
                    cached.write_text("null")
                    return None
                if err.code not in RETRY_STATUS or attempt == self.max_retries - 1:
                    raise
                wait = min(self.max_wait, 2 ** attempt) + random.uniform(0, 1)
                if err.headers.get("X-RateLimit-Remaining") == "0":
                    raise RateLimited("hourly GitHub quota exhausted; set GITHUB_TOKEN") from err
                self.stats["retries"] += 1
                time.sleep(wait)
            except urllib.error.URLError:
                if attempt == self.max_retries - 1:
                    raise
                self.stats["retries"] += 1
                time.sleep(min(self.max_wait, 2 ** attempt) + random.uniform(0, 1))
        return None

    def pull_for_commit(self, repo, sha):
        """The pull request a commit landed in, or None if it was pushed directly."""
        pulls = self.get(f"/repos/{repo}/commits/{sha}/pulls") or []
        return pulls[0] if pulls else None

    def pull_comments(self, repo, number):
        """Review comments on a pull request. These are untrusted text."""
        return self.get(f"/repos/{repo}/pulls/{number}/comments") or []
