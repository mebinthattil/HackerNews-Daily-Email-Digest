"""Client-side rate limiting and daily budgeting for Groq's free tier.

Since 2026-12-14 the GroqCloud free tier allows **10 requests/minute and 100
requests/day per model**; over-limit requests get HTTP 429. This module keeps us
under those limits instead of discovering them via 429s:

* ``GroqLimiter.wait_for_slot`` -- paces calls (min spacing ``60/RPM + 0.5 s``,
  i.e. 6.5 s at 10 RPM), thread-safe.
* ``GroqLimiter`` per-model daily counters -- stop a little *below* the real cap
  (95 of 100) and reset at UTC midnight. The counters, the "exhausted" flags and
  the last-request timestamp are persisted to a small JSON file so a rerun /
  restart on the same day does not blow the quota.
* ``classify_rate_limit`` -- decides whether a 429 is a per-minute limit (sleep
  and retry) or a daily one (do NOT sleep; fall back to another model).

Everything time-related goes through an injectable clock so tests never sleep.

Python 3.8 compatible on purpose (the daily-digest workflow runs on 3.8).

Note on the headers (https://console.groq.com/docs/rate-limits): the
``x-ratelimit-*-requests`` family *always* refers to requests-per-DAY and the
``x-ratelimit-*-tokens`` family to tokens-per-MINUTE; ``retry-after`` (seconds)
is only sent on a 429. So ``x-ratelimit-reset-requests`` is deliberately NOT used
as a sleep time for a per-minute 429 -- it is the daily reset.
"""

import json
import os
import random
import re
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Dict, Iterable, List, Mapping, Optional

from logger import setup_logger

logger = setup_logger(__name__)

DEFAULT_RPM = 10
DEFAULT_RPD = 100
# Extra seconds added on top of 60/RPM so that jitter / clock rounding can never
# put an 11th request inside one minute.
RPM_SPACING_MARGIN_S = 0.5
# Stop at this percentage of the daily cap (100 -> 95) to leave headroom for
# retries that Groq counts and for anyone else using the same key.
RPD_SAFETY_PERCENT = 95
# A 429 asking us to wait longer than this is a daily limit, not a per-minute one.
DAILY_WAIT_THRESHOLD_S = 600.0

# llama-3.3-70b-versatile (and llama-3.1-8b-instant) were shut down for free /
# developer-tier usage on 2026-08-16 per https://console.groq.com/docs/deprecations
# so they are intentionally not in the default fallback chain.
DEFAULT_FALLBACK_MODELS = "openai/gpt-oss-20b"

# <repo>/.cache/groq_usage.json -- anchored to this file (the workflow does
# `cd src`), outside static/ (which is served publicly) and never under /tmp.
DEFAULT_STATE_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".cache", "groq_usage.json"
)

STATE_VERSION = 1


# --------------------------------------------------------------------------- #
# env parsing
# --------------------------------------------------------------------------- #

def env_int(name: str, default: int, minimum: int = 1) -> int:
    """Read a positive int from the environment; bad/missing values -> default."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        logger.warning(f"Ignoring invalid {name}={raw!r}; using default {default}.")
        return default
    if value < minimum:
        logger.warning(f"Ignoring {name}={value} (< {minimum}); using default {default}.")
        return default
    return value


def parse_model_list(raw: Optional[str]) -> List[str]:
    """'a, b,,c' -> ['a', 'b', 'c'] (order kept, duplicates dropped)."""
    models = []  # type: List[str]
    for part in (raw or "").split(","):
        part = part.strip()
        if part and part not in models:
            models.append(part)
    return models


# --------------------------------------------------------------------------- #
# clock
# --------------------------------------------------------------------------- #

class SystemClock:
    """Real wall clock. Tests substitute an object with the same two methods."""

    def time(self) -> float:
        return time.time()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


# --------------------------------------------------------------------------- #
# 429 classification
# --------------------------------------------------------------------------- #

_DURATION_PART = re.compile(r"(\d+(?:\.\d+)?)(ms|h|m|s)")
_TRY_AGAIN_IN = re.compile(r"try again in\s+((?:\d+(?:\.\d+)?(?:ms|h|m|s))+)", re.IGNORECASE)
_DAILY_TEXT = re.compile(
    r"per day|\((?:RPD|TPD|ASD)\)|requests/day|tokens/day", re.IGNORECASE
)
_UNIT_SECONDS = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0}


def parse_duration(value: Optional[str]) -> Optional[float]:
    """Parse '7' / '2.5' (seconds) or Go-style '2m59.56s', '1h2m', '150ms'."""
    if value is None:
        return None
    value = str(value).strip()
    if not value:
        return None
    try:
        return float(value)
    except ValueError:
        pass
    parts = _DURATION_PART.findall(value)
    if not parts or "".join(n + u for n, u in parts) != value:
        return None
    return sum(float(n) * _UNIT_SECONDS[u] for n, u in parts)


@dataclass
class RateLimitInfo:
    daily: bool          # True -> do not sleep/retry this model today
    wait: Optional[float]  # server-suggested wait in seconds (None if unknown)
    reason: str          # human-readable, for logs
    # True when ``wait`` comes from retry-after / the error text (it is the wait
    # for *this* limit); False when it is only a token-window hint, which must not
    # shorten the backoff for a request-window 429.
    authoritative: bool = True


def classify_rate_limit(message: str, headers: Optional[Mapping[str, str]]) -> RateLimitInfo:
    """Work out whether a 429 is per-minute (retry) or per-day (give up on model).

    Daily if ANY of these holds:
      * the error text says "per day" / (RPD) / (TPD);
      * ``x-ratelimit-remaining-requests`` is 0 (that header is the daily counter);
      * the suggested wait (``retry-after`` header, else "try again in 14m24s" in
        the text, else ``x-ratelimit-reset-tokens``) exceeds 10 minutes.

    The error-text format is not documented by Groq, so the text match is a
    heuristic backed by the header checks.
    """
    hdr = {str(k).lower(): v for k, v in (headers or {}).items()}
    message = message or ""

    wait = parse_duration(hdr.get("retry-after"))
    wait_source = "retry-after"
    authoritative = True
    if wait is None:
        match = _TRY_AGAIN_IN.search(message)
        if match:
            wait = parse_duration(match.group(1))
            wait_source = "error text"
    if wait is None:
        # Tokens-per-minute reset: a per-minute quantity, but it says nothing
        # about the request window, so callers should only use it as a floor.
        wait = parse_duration(hdr.get("x-ratelimit-reset-tokens"))
        wait_source = "x-ratelimit-reset-tokens"
        authoritative = wait is None

    remaining_requests = None
    try:
        if hdr.get("x-ratelimit-remaining-requests") is not None:
            remaining_requests = float(hdr["x-ratelimit-remaining-requests"])
    except (TypeError, ValueError):
        pass

    if _DAILY_TEXT.search(message):
        return RateLimitInfo(True, wait, "error text reports a per-day limit")
    if remaining_requests is not None and remaining_requests <= 0:
        reset = hdr.get("x-ratelimit-reset-requests")
        return RateLimitInfo(
            True, wait, "x-ratelimit-remaining-requests=0 (daily quota used up"
            + (f", resets in {reset}" if reset else "") + ")"
        )
    if wait is not None and wait > DAILY_WAIT_THRESHOLD_S:
        return RateLimitInfo(
            True, wait, f"{wait_source} asks for {wait:.0f}s (> {DAILY_WAIT_THRESHOLD_S:.0f}s)"
        )
    if wait is not None:
        return RateLimitInfo(
            False, wait, f"per-minute limit, server asks for {wait:.1f}s ({wait_source})", authoritative
        )
    return RateLimitInfo(False, None, "per-minute limit, no wait hint from server")


def backoff_delay(attempt: int, rng: Callable[[], float] = random.random) -> float:
    """Exponential backoff with jitter: 5, 10, 20, 40, 60, 60 ... s (+0-25%)."""
    base = min(60.0, 5.0 * (2 ** attempt))
    return base * (1.0 + 0.25 * rng())


# --------------------------------------------------------------------------- #
# limiter
# --------------------------------------------------------------------------- #

class GroqLimiter:
    """Pacing + per-model daily budget, persisted to a JSON file."""

    def __init__(
        self,
        rpm: int = DEFAULT_RPM,
        rpd: int = DEFAULT_RPD,
        state_path: Optional[str] = None,
        clock: Optional[object] = None,
        rng: Callable[[], float] = random.random,
    ):
        self.rpm = max(1, int(rpm))
        self.rpd = max(1, int(rpd))
        self.min_spacing = 60.0 / self.rpm + RPM_SPACING_MARGIN_S
        self.daily_cap = max(1, self.rpd * RPD_SAFETY_PERCENT // 100)
        self.state_path = state_path or DEFAULT_STATE_PATH
        self.clock = clock if clock is not None else SystemClock()
        self.rng = rng
        self._lock = threading.RLock()
        self._unavailable = {}  # type: Dict[str, str]  # model -> reason (this process only)
        self._io_warned = False
        self._state = self._fresh_state()
        self._load()

    @classmethod
    def from_env(cls) -> "GroqLimiter":
        return cls(
            rpm=env_int("GROQ_RPM", DEFAULT_RPM),
            rpd=env_int("GROQ_RPD", DEFAULT_RPD),
            state_path=os.getenv("GROQ_STATE_PATH") or None,
        )

    # -- time ----------------------------------------------------------------

    def sleep(self, seconds: float) -> None:
        self.clock.sleep(seconds)

    def _today(self) -> str:
        return datetime.fromtimestamp(self.clock.time(), timezone.utc).strftime("%Y-%m-%d")

    # -- persistence ---------------------------------------------------------

    def _fresh_state(self, last_request_at: Optional[float] = None) -> dict:
        return {
            "version": STATE_VERSION,
            "date": self._today(),
            "last_request_at": last_request_at,
            "models": {},
        }

    def _load(self) -> None:
        try:
            with open(self.state_path, "r") as fh:
                data = json.load(fh)
            models = {}
            for name, entry in dict(data["models"]).items():
                models[str(name)] = {
                    "used": max(0, int(entry.get("used", 0))),
                    "exhausted": bool(entry.get("exhausted", False)),
                }
            last = data.get("last_request_at")
            state = {
                "version": STATE_VERSION,
                "date": str(data["date"]),
                "last_request_at": float(last) if last is not None else None,
                "models": models,
            }
        except FileNotFoundError:
            return
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            logger.warning(f"Ignoring unreadable Groq usage state {self.state_path}: {exc}")
            return
        now = self.clock.time()
        if state["last_request_at"] is not None and state["last_request_at"] > now:
            # State written under a skewed clock; never wait on a timestamp from the future.
            state["last_request_at"] = now
        if state["date"] != self._today():
            logger.info(
                f"Groq usage state is from {state['date']} (UTC), today is {self._today()}: "
                "daily counters reset."
            )
            state = self._fresh_state(last_request_at=state["last_request_at"])
        self._state = state

    def _save(self) -> None:
        directory = os.path.dirname(self.state_path) or "."
        tmp_path = None
        try:
            os.makedirs(directory, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=".groq_usage.", suffix=".tmp")
            with os.fdopen(fd, "w") as fh:
                json.dump(self._state, fh, indent=2, sort_keys=True)
            os.replace(tmp_path, self.state_path)
            tmp_path = None
        except OSError as exc:
            if not self._io_warned:
                self._io_warned = True
                logger.warning(
                    f"Could not persist Groq usage to {self.state_path}: {exc}. "
                    "Continuing with in-memory counters only."
                )
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def _roll_day(self) -> None:
        """Reset counters when the UTC date changed (also mid-run)."""
        if self._state["date"] != self._today():
            logger.info("UTC day rolled over: Groq daily counters reset.")
            self._state = self._fresh_state(last_request_at=self._state.get("last_request_at"))
            self._unavailable.clear()
            self._save()

    # -- pacing --------------------------------------------------------------

    def wait_for_slot(self) -> float:
        """Block until a request may be sent; returns the seconds slept.

        The slot is *reserved* under the lock and the sleep happens outside it,
        so concurrent callers queue up ``min_spacing`` apart without serialising
        on the lock. The previous slot is also persisted, so a quick restart
        keeps the spacing.
        """
        with self._lock:
            now = self.clock.time()
            last = self._state.get("last_request_at")
            slot = now if last is None else max(now, last + self.min_spacing)
            self._state["last_request_at"] = slot
        delay = slot - now
        if delay > 0:
            logger.info(f"Groq pacing: waiting {delay:.1f}s (limit {self.rpm} RPM).")
            self.clock.sleep(delay)
        return max(0.0, delay)

    # -- budget --------------------------------------------------------------

    def _entry(self, model: str) -> dict:
        return self._state["models"].setdefault(model, {"used": 0, "exhausted": False})

    def used(self, model: str) -> int:
        with self._lock:
            self._roll_day()
            return self._state["models"].get(model, {}).get("used", 0)

    def remaining(self, model: str) -> int:
        """Requests we are still willing to send to ``model`` today."""
        with self._lock:
            self._roll_day()
            if model in self._unavailable:
                return 0
            entry = self._state["models"].get(model, {"used": 0, "exhausted": False})
            if entry["exhausted"]:
                return 0
            return max(0, self.daily_cap - entry["used"])

    def total_remaining(self, models: Iterable[str]) -> int:
        return sum(self.remaining(m) for m in models)

    def unavailable_reason(self, model: str) -> Optional[str]:
        """None if ``model`` may be called now, else why not."""
        with self._lock:
            self._roll_day()
            if model in self._unavailable:
                return "unavailable (%s)" % self._unavailable[model]
            entry = self._state["models"].get(model, {"used": 0, "exhausted": False})
            if entry["exhausted"]:
                return "daily limit exhausted (reported by Groq)"
            if entry["used"] >= self.daily_cap:
                return "local daily budget used up (%d/%d)" % (entry["used"], self.daily_cap)
            return None

    def record_request(self, model: str) -> None:
        """Count one request about to be sent (retries and 413 halvings count)."""
        with self._lock:
            self._roll_day()
            self._entry(model)["used"] += 1
            self._save()

    def mark_exhausted(self, model: str) -> None:
        """Groq said the daily limit is hit: stop using ``model`` until UTC midnight."""
        with self._lock:
            self._roll_day()
            self._entry(model)["exhausted"] = True
            self._save()

    def mark_unavailable(self, model: str, reason: str) -> None:
        """Model id rejected (unknown / decommissioned): skip for this process."""
        with self._lock:
            self._unavailable[model] = reason

    def snapshot(self, models: Iterable[str]) -> str:
        parts = []
        for m in models:
            why = self.unavailable_reason(m)
            parts.append(
                "%s: %d left (%d/%d used)%s"
                % (m, self.remaining(m), self.used(m), self.daily_cap, "" if why is None else " [%s]" % why)
            )
        return "; ".join(parts)
