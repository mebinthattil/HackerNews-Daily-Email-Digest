"""Tests for the Groq free-tier handling in src/summarize.py + src/groq_limits.py.

Free tier from 2026-12-14: 10 requests/min and 100 requests/day per model. No
test touches the network or really sleeps: the Groq client is a scripted fake and
all time goes through ``FakeClock``.
"""

import json
import os
import sys
import threading
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

# These need the `worker` extra (groq, httpx); skip cleanly without it.
pytest.importorskip("groq")
pytest.importorskip("httpx")

import httpx  # noqa: E402

# summarize.py builds a module-level Groq client, which needs *a* key to import.
os.environ.setdefault("GROQ_API", "test-key")

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

import groq  # noqa: E402

import groq_limits  # noqa: E402
import summarize  # noqa: E402

pytestmark = pytest.mark.unit

PRIMARY = "openai/gpt-oss-120b"
FALLBACK = "openai/gpt-oss-20b"
# 2026-12-14 12:00:00 UTC
T0 = datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc).timestamp()


# --------------------------------------------------------------------------- #
# fakes
# --------------------------------------------------------------------------- #

class FakeClock:
    def __init__(self, start=T0):
        self.t = start
        self.sleeps = []

    def time(self):
        return self.t

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.t += seconds


class FakeGroq:
    """Scripted stand-in for ``groq.Groq``.

    ``script`` is a list (or callable(call_no, model) -> outcome) of outcomes:
    an Exception is raised, a str becomes the completion text.
    """

    def __init__(self, clock, script):
        self.clock = clock
        self.script = script
        self.calls = []  # (clock time, model, text length)
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, model, messages, **kwargs):
        text = messages[-1]["content"]
        self.calls.append((self.clock.time(), model, len(text)))
        n = len(self.calls)
        outcome = self.script(n, model) if callable(self.script) else self.script[n - 1]
        if isinstance(outcome, Exception):
            raise outcome
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=outcome))],
            usage="usage",
        )

    @property
    def models(self):
        return [m for _, m, _ in self.calls]

    @property
    def times(self):
        return [t for t, _, _ in self.calls]


def status_error(cls, status, message="boom", headers=None, body=None):
    request = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    response = httpx.Response(status, headers=headers or {}, request=request)
    return cls(message, response=response, body=body)


def rate_limit(message="rate limited", headers=None):
    return status_error(groq.RateLimitError, 429, message, headers)


def daily_429():
    return rate_limit(
        "Rate limit reached for model `x` on requests per day (RPD): Limit 100, "
        "Used 100, Requested 1. Please try again in 14m24s.",
        {"retry-after": "864"},
    )


def too_large():
    return status_error(groq.APIStatusError, 413, "Request too large")


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A fresh limiter + scripted client wired into the summarize module."""
    clock = FakeClock()
    state_path = str(tmp_path / "groq_usage.json")
    limiter = groq_limits.GroqLimiter(
        rpm=10, rpd=100, state_path=state_path, clock=clock, rng=lambda: 0.0
    )
    monkeypatch.setattr(summarize, "limiter", limiter)
    monkeypatch.setattr(summarize, "FALLBACK_MODELS", [FALLBACK])

    def install(script):
        fake = FakeGroq(clock, script)
        monkeypatch.setattr(summarize, "client", fake)
        return fake

    return SimpleNamespace(clock=clock, limiter=limiter, state_path=state_path, install=install)


def backoff_sleeps(clock, min_spacing=6.5):
    """Sleeps that are not plain pacing (pacing sleeps are <= min_spacing)."""
    return [s for s in clock.sleeps if s > min_spacing + 1e-9]


# --------------------------------------------------------------------------- #
# pacing
# --------------------------------------------------------------------------- #

def test_defaults_are_10_rpm_100_rpd_with_margins():
    limiter = groq_limits.GroqLimiter(state_path=os.devnull, clock=FakeClock())
    assert limiter.min_spacing == pytest.approx(6.5)
    assert limiter.daily_cap == 95


def test_calls_are_spaced_at_least_6_seconds_apart(env):
    fake = env.install(["a", "b", "c", "d"])
    for _ in range(4):
        assert summarize.summarize("some text") is not None
    gaps = [b - a for a, b in zip(fake.times, fake.times[1:])]
    assert len(gaps) == 3
    assert all(g >= 6.0 for g in gaps)
    assert all(g == pytest.approx(6.5) for g in gaps)


def test_first_call_does_not_wait(env):
    fake = env.install(["a"])
    summarize.summarize("text")
    assert env.clock.sleeps == []
    assert fake.times == [T0]


def test_spacing_survives_a_restart(env):
    fake = env.install(["a", "b"])
    summarize.summarize("text")
    # "restart": brand-new limiter loading the persisted state, 1 s later
    env.clock.t += 1.0
    env.limiter = groq_limits.GroqLimiter(
        rpm=10, rpd=100, state_path=env.state_path, clock=env.clock, rng=lambda: 0.0
    )
    summarize.limiter = env.limiter
    summarize.summarize("text")
    assert fake.times[1] - fake.times[0] == pytest.approx(6.5)


def test_future_timestamp_in_state_does_not_block_forever(env):
    with open(env.state_path, "w") as fh:
        json.dump({"version": 1, "date": "2026-12-14", "last_request_at": T0 + 99999, "models": {}}, fh)
    limiter = groq_limits.GroqLimiter(state_path=env.state_path, clock=env.clock)
    assert limiter.wait_for_slot() <= limiter.min_spacing


def test_concurrent_callers_queue_up_min_spacing_apart(env):
    delays = []
    lock = threading.Lock()

    def worker():
        d = env.limiter.wait_for_slot()
        with lock:
            delays.append(d)

    # Time is frozen by a clock whose sleep is a no-op, as when all threads
    # arrive within the same instant.
    env.limiter.clock = SimpleNamespace(time=lambda: T0, sleep=lambda s: None)
    threads = [threading.Thread(target=worker) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(delays) == pytest.approx([0.0, 6.5, 13.0, 19.5, 26.0])


# --------------------------------------------------------------------------- #
# 429 handling
# --------------------------------------------------------------------------- #

def test_retry_after_header_is_honoured(env):
    fake = env.install([rate_limit(headers={"retry-after": "20"}), "ok"])
    assert summarize.summarize("text") == "ok"
    assert fake.models == [PRIMARY, PRIMARY]
    assert fake.times[1] - fake.times[0] >= 20.0
    assert backoff_sleeps(env.clock) == [pytest.approx(20.0)]
    assert env.limiter.remaining(PRIMARY) == 95 - 2  # both requests counted


def test_exponential_backoff_without_headers(env):
    fake = env.install([rate_limit(), rate_limit(), rate_limit(), "ok"])
    assert summarize.summarize("text") == "ok"
    gaps = [b - a for a, b in zip(fake.times, fake.times[1:])]
    # Backoff is 5s, 10s, 20s (rng pinned to 0 -> no jitter). The first 5s is
    # lifted to 6.5s because the pacing floor still applies after a backoff.
    assert backoff_sleeps(env.clock) == pytest.approx([10.0, 20.0])
    assert gaps == pytest.approx([6.5, 10.0, 20.0])


def test_backoff_has_jitter():
    assert groq_limits.backoff_delay(0, rng=lambda: 0.0) == 5.0
    assert groq_limits.backoff_delay(0, rng=lambda: 1.0) == pytest.approx(6.25)
    assert groq_limits.backoff_delay(10, rng=lambda: 0.0) == 60.0  # capped


def test_per_minute_retries_are_bounded_then_fall_back_then_give_up(env):
    fake = env.install(lambda n, model: rate_limit())  # per-minute 429 forever
    assert summarize.summarize("text") is None
    per_model = summarize.MAX_RATE_LIMIT_RETRIES + 1
    assert fake.models == [PRIMARY] * per_model + [FALLBACK] * per_model


def test_total_backoff_is_capped(env, monkeypatch):
    monkeypatch.setattr(summarize, "MAX_TOTAL_WAIT_S", 12.0)
    fake = env.install(lambda n, model: rate_limit(headers={"retry-after": "8"}))
    assert summarize.summarize("text") is None
    # one 8s wait fits in 12s, the second would not -> give up on each model
    assert fake.models == [PRIMARY, PRIMARY, FALLBACK, FALLBACK]


def test_not_a_429_message_substring_match(env):
    # An unrelated error whose text merely contains "429" must not be retried.
    fake = env.install([status_error(groq.BadRequestError, 400, "request id 4291 invalid")])
    assert summarize.summarize("text") is None
    assert len(fake.calls) == 1


# --------------------------------------------------------------------------- #
# daily exhaustion / fallback
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    "error",
    [
        daily_429(),
        rate_limit("Rate limit exceeded", {"retry-after": "3600"}),
        rate_limit("Rate limit exceeded", {"x-ratelimit-remaining-requests": "0", "retry-after": "5"}),
        rate_limit("Limit reached on tokens per day (TPD)"),
    ],
    ids=["message+retry-after", "retry-after>10min", "remaining-requests=0", "tpd-message"],
)
def test_daily_exhaustion_falls_back_without_sleeping(env, error):
    fake = env.install([error, "from fallback"])
    assert summarize.summarize("text") == "from fallback"
    assert fake.models == [PRIMARY, FALLBACK]
    assert backoff_sleeps(env.clock) == []          # no 429-driven sleep at all
    assert env.limiter.remaining(PRIMARY) == 0      # marked exhausted for the day
    assert env.limiter.remaining(FALLBACK) == 94


def test_exhausted_model_is_skipped_on_later_calls_and_persisted(env):
    fake = env.install([daily_429(), "one", "two"])
    summarize.summarize("a")
    summarize.summarize("b")
    assert fake.models == [PRIMARY, FALLBACK, FALLBACK]
    # a restarted process the same day still knows the primary is exhausted
    reloaded = groq_limits.GroqLimiter(state_path=env.state_path, clock=env.clock)
    assert reloaded.remaining(PRIMARY) == 0
    assert reloaded.remaining(FALLBACK) == 93


def test_all_models_exhausted_returns_none_and_stops_calling(env):
    fake = env.install(lambda n, model: daily_429())
    assert summarize.summarize("text") is None
    assert fake.models == [PRIMARY, FALLBACK]
    assert backoff_sleeps(env.clock) == []
    assert summarize.remaining_budget() == 0
    assert summarize.summarize("text") is None
    assert len(fake.calls) == 2  # nothing sent once everything is exhausted


def test_local_daily_cap_is_95_of_100(env, monkeypatch):
    fake = env.install(lambda n, model: "ok")
    monkeypatch.setattr(summarize, "FALLBACK_MODELS", [])  # single model
    assert env.limiter.daily_cap == 95
    for _ in range(95):
        assert summarize.summarize("text") == "ok"
    assert summarize.remaining_budget() == 0
    assert summarize.summarize("text") is None
    assert len(fake.calls) == 95


def test_unknown_model_is_skipped(env):
    fake = env.install([status_error(groq.NotFoundError, 404, "model not found"), "ok"])
    assert summarize.summarize("text") == "ok"
    assert fake.models == [PRIMARY, FALLBACK]


def test_transient_server_error_is_retried_then_succeeds(env):
    fake = env.install([status_error(groq.InternalServerError, 503, "overloaded"), "ok"])
    assert summarize.summarize("text") == "ok"
    assert fake.models == [PRIMARY, PRIMARY]


def test_summarize_keeps_signature_and_none_contract(env):
    fake = env.install(["ok"])
    assert summarize.summarize("", "post") is None
    assert summarize.summarize(None, "comments") is None
    assert summarize.summarize("text", prompt_mode="comments", model=FALLBACK) == "ok"
    assert fake.models == [FALLBACK]


# --------------------------------------------------------------------------- #
# 413 handling
# --------------------------------------------------------------------------- #

def test_413_truncation_depth_is_capped(env):
    fake = env.install(lambda n, model: too_large())
    assert summarize.summarize("x" * 8000) is None
    assert [length for _, _, length in fake.calls] == [8000, 4000, 2000, 1000]
    assert len(fake.calls) == 1 + summarize.MAX_TRUNCATIONS
    assert env.limiter.used(PRIMARY) == 4  # every halving counted against the quota


def test_413_then_success_after_halving(env):
    fake = env.install([too_large(), too_large(), "fits now"])
    assert summarize.summarize("x" * 8000) == "fits now"
    assert [length for _, _, length in fake.calls] == [8000, 4000, 2000]
    assert fake.models == [PRIMARY] * 3


# --------------------------------------------------------------------------- #
# persisted counter / day rollover
# --------------------------------------------------------------------------- #

def test_counter_persists_across_instances_same_day(env):
    env.limiter.record_request(PRIMARY)
    env.limiter.record_request(PRIMARY)
    again = groq_limits.GroqLimiter(state_path=env.state_path, clock=env.clock)
    assert again.used(PRIMARY) == 2
    assert again.remaining(PRIMARY) == 93
    data = json.load(open(env.state_path))
    assert data["date"] == "2026-12-14"
    assert data["models"][PRIMARY]["used"] == 2


def test_persisted_counter_resets_at_day_rollover(env):
    with open(env.state_path, "w") as fh:
        json.dump(
            {
                "version": 1,
                "date": "2026-12-13",  # yesterday (UTC)
                "last_request_at": T0 - 86400,
                "models": {PRIMARY: {"used": 95, "exhausted": True}},
            },
            fh,
        )
    limiter = groq_limits.GroqLimiter(state_path=env.state_path, clock=env.clock)
    assert limiter.used(PRIMARY) == 0
    assert limiter.remaining(PRIMARY) == 95
    assert limiter.unavailable_reason(PRIMARY) is None


def test_counter_resets_at_utc_midnight_mid_run(env):
    for _ in range(5):
        env.limiter.record_request(PRIMARY)
    env.limiter.mark_exhausted(FALLBACK)
    assert env.limiter.remaining(PRIMARY) == 90
    midnight = datetime(2026, 12, 15, 0, 0, 1, tzinfo=timezone.utc).timestamp()
    env.clock.t = midnight
    assert env.limiter.remaining(PRIMARY) == 95
    assert env.limiter.remaining(FALLBACK) == 95
    assert json.load(open(env.state_path))["date"] == "2026-12-15"


def test_unreadable_state_file_is_ignored(env):
    with open(env.state_path, "w") as fh:
        fh.write("{not json")
    limiter = groq_limits.GroqLimiter(state_path=env.state_path, clock=env.clock)
    assert limiter.remaining(PRIMARY) == 95


def test_unwritable_state_path_is_not_fatal(tmp_path, monkeypatch):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    limiter = groq_limits.GroqLimiter(
        state_path=str(blocker / "sub" / "state.json"), clock=FakeClock()
    )
    limiter.record_request(PRIMARY)  # makedirs fails (parent is a file) -> warn, keep going
    assert limiter.used(PRIMARY) == 1


def test_no_stray_temp_files_left_behind(env):
    for _ in range(3):
        env.limiter.record_request(PRIMARY)
    assert os.listdir(os.path.dirname(env.state_path)) == ["groq_usage.json"]


def test_from_env_reads_rpm_rpd_and_state_path(tmp_path, monkeypatch):
    monkeypatch.setenv("GROQ_RPM", "20")
    monkeypatch.setenv("GROQ_RPD", "50")
    monkeypatch.setenv("GROQ_STATE_PATH", str(tmp_path / "s.json"))
    limiter = groq_limits.GroqLimiter.from_env()
    assert limiter.min_spacing == pytest.approx(3.5)
    assert limiter.daily_cap == 47
    assert limiter.state_path == str(tmp_path / "s.json")


def test_from_env_ignores_garbage(monkeypatch):
    monkeypatch.setenv("GROQ_RPM", "fast")
    monkeypatch.setenv("GROQ_RPD", "-3")
    limiter = groq_limits.GroqLimiter.from_env()
    assert (limiter.rpm, limiter.rpd) == (10, 100)


def test_parse_model_list():
    assert groq_limits.parse_model_list(" a, b ,,a,c ") == ["a", "b", "c"]
    assert groq_limits.parse_model_list("") == []
    assert groq_limits.parse_model_list(None) == []


def test_default_fallback_excludes_deprecated_llama():
    assert groq_limits.DEFAULT_FALLBACK_MODELS == "openai/gpt-oss-20b"


# --------------------------------------------------------------------------- #
# classification helpers
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    "value,expected",
    [("7", 7.0), ("2.5", 2.5), ("2m59.56s", 179.56), ("1h2m", 3720.0), ("150ms", 0.15),
     ("7.66s", 7.66), ("", None), (None, None), ("soon", None), ("5 minutes", None)],
)
def test_parse_duration(value, expected):
    result = groq_limits.parse_duration(value)
    assert result == (pytest.approx(expected) if expected is not None else None)


def test_classify_per_minute_uses_retry_after():
    info = groq_limits.classify_rate_limit(
        "Rate limit reached on requests per minute (RPM). Please try again in 6s.",
        {"Retry-After": "6", "x-ratelimit-remaining-requests": "42", "x-ratelimit-reset-requests": "14m0s"},
    )
    assert not info.daily and info.wait == 6.0


def test_classify_uses_try_again_text_when_no_header():
    info = groq_limits.classify_rate_limit("... Please try again in 14m24.5s. Need more?", {})
    assert info.daily and info.wait == pytest.approx(864.5)
    info = groq_limits.classify_rate_limit("... Please try again in 6.5s.", {})
    assert not info.daily and info.wait == pytest.approx(6.5)


def test_reset_requests_header_is_not_used_as_a_wait():
    # x-ratelimit-reset-requests is the *daily* reset: must never become a sleep.
    info = groq_limits.classify_rate_limit("slow down", {"x-ratelimit-reset-requests": "2m59.56s"})
    assert info.wait is None and not info.daily


def test_reset_tokens_header_is_used_as_a_wait():
    info = groq_limits.classify_rate_limit("slow down", {"x-ratelimit-reset-tokens": "7.66s"})
    assert info.wait == pytest.approx(7.66) and not info.daily


def test_token_window_hint_never_shortens_the_backoff(env):
    # Only x-ratelimit-reset-tokens (0.5s) is present: don't retry after 0.5s.
    fake = env.install([rate_limit(headers={"x-ratelimit-reset-tokens": "0.5s"}), "ok"])
    assert summarize.summarize("text") == "ok"
    # The 429-driven sleep is the 5s backoff (rng pinned to 0), not the 0.5s hint.
    # (Pacing alone would also space the calls 6.5s apart, so look at the sleep.)
    assert env.clock.sleeps[0] == pytest.approx(5.0)


def test_classify_without_any_hint_is_per_minute():
    info = groq_limits.classify_rate_limit("", None)
    assert not info.daily and info.wait is None
