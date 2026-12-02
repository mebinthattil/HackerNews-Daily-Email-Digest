"""Budget prioritisation in digest_generator + clean rendering of missing summaries.

With the free tier at 100 requests/day a digest can need more requests than we
have; post summaries must win over comment summaries, and the digest must still
render when a summary is None.
"""

import os
import sys
from datetime import datetime, timezone

import pytest

# These need the `worker` extra (groq, bs4, readability); skip cleanly without it.
for _mod in ("groq", "bs4", "readability"):
    pytest.importorskip(_mod)

os.environ.setdefault("GROQ_API", "test-key")
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import digest_generator  # noqa: E402
import groq_limits  # noqa: E402
import summarize  # noqa: E402

pytestmark = pytest.mark.unit

T0 = datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc).timestamp()


class _Clock:
    def __init__(self):
        self.t = T0

    def time(self):
        return self.t

    def sleep(self, s):
        self.t += s


@pytest.fixture
def pipeline(tmp_path, monkeypatch):
    """digest_generator wired to a fake HN API + a summarize() that spends budget."""
    limiter = groq_limits.GroqLimiter(
        rpm=10, rpd=100, state_path=str(tmp_path / "s.json"), clock=_Clock()
    )
    monkeypatch.setattr(summarize, "limiter", limiter)
    monkeypatch.setattr(summarize, "FALLBACK_MODELS", [])  # one model -> budget = 95

    calls = []

    def fake_summarize(text, prompt_mode="post", model=summarize.DEFAULT_MODEL):
        if limiter.remaining(model) == 0:
            return None
        limiter.record_request(model)
        calls.append(prompt_mode)
        return f"{prompt_mode} summary"

    monkeypatch.setattr(summarize, "summarize", fake_summarize)
    monkeypatch.setattr(digest_generator.scrape, "scrape_site", lambda url: "page text")

    def install(count, with_comments=True):
        ids = list(range(1, count + 1))
        monkeypatch.setattr(digest_generator, "top_stories", lambda n=10: ids[:n])
        monkeypatch.setattr(
            digest_generator,
            "get_story_data",
            lambda i: {
                "title": f"Story {i}", "url": f"https://example.com/{i}",
                "kids": [1000 + i] if with_comments else [], "score": 1, "by": "u",
            },
        )
        monkeypatch.setattr(digest_generator.requests, "get", lambda url: _Resp(url))

    return type("P", (), {"limiter": limiter, "calls": calls, "install": staticmethod(install)})


class _Resp:
    def __init__(self, url):
        self.url = url

    def json(self):
        return {"text": "a comment"}


def test_full_budget_summarizes_posts_and_comments(pipeline):
    pipeline.install(10)
    data = digest_generator.generate_digest(10)
    assert len(data) == 10
    assert all(d["post_summary"] and d["comment_summary"] for d in data.values())
    assert len(pipeline.calls) == 20


def test_post_summaries_win_when_budget_is_tight(pipeline):
    pipeline.limiter.daily_cap = 12  # budget for 12 requests, 10 stories need 20
    pipeline.install(10)
    data = digest_generator.generate_digest(10)
    # every story got its post summary ...
    assert all(d["post_summary"] for d in data.values())
    assert pipeline.calls.count("post") == 10
    # ... and only the surplus (12 - 10 = 2) went to comment summaries
    assert pipeline.calls.count("comments") == 2
    assert sum(1 for d in data.values() if d["comment_summary"]) == 2
    assert pipeline.limiter.remaining(summarize.DEFAULT_MODEL) == 0


def test_comment_summaries_skipped_entirely_when_budget_only_covers_posts(pipeline, caplog):
    pipeline.limiter.daily_cap = 10
    pipeline.install(10)
    with caplog.at_level("WARNING"):
        data = digest_generator.generate_digest(10)
    assert pipeline.calls == ["post"] * 10
    assert all(d["comment_summary"] is None for d in data.values())
    assert "Skipping comment summary" in caplog.text
    assert "skipped to stay within the Groq daily budget" in caplog.text


def test_digest_is_still_generated_when_budget_is_zero(pipeline):
    pipeline.limiter.daily_cap = 1
    pipeline.limiter.mark_exhausted(summarize.DEFAULT_MODEL)
    pipeline.install(3)
    data = digest_generator.generate_digest(3)
    assert len(data) == 3
    assert all(d["post_summary"] is None and d["comment_summary"] is None for d in data.values())


def test_budget_is_logged_at_start_and_end(pipeline, caplog):
    pipeline.install(2)
    with caplog.at_level("INFO"):
        digest_generator.generate_digest(2)
    assert "Groq daily budget at start of run: 95 requests left" in caplog.text
    assert "Groq daily budget at end of run: 91 requests left" in caplog.text


@pytest.mark.parametrize(
    "budget,stories_left,ok",
    [(5, 4, True), (4, 4, False), (1, 0, True), (0, 0, False)],
)
def test_comment_summary_affordable(budget, stories_left, ok):
    assert digest_generator.comment_summary_affordable(budget, stories_left) is ok


def test_digest_template_renders_cleanly_with_missing_summaries():
    """None summaries must not render the word 'None' or leave empty boxes."""
    from flask import render_template
    from main import app

    articles = [
        {"title": "T", "url": "https://e.com", "comments_url": "https://n.ycombinator.com/item?id=1",
         "points": 1, "author": "a", "comments_count": 0,
         "post_summary": None, "comment_summary": None},
        {"title": "U", "url": "https://e.com/2", "comments_url": "https://n.ycombinator.com/item?id=2",
         "points": 1, "author": "a", "comments_count": 1,
         "post_summary": "A **real** summary", "comment_summary": None},
    ]
    with app.app_context():
        html = render_template("digest.html", articles=articles, date="December 14, 2026",
                               unsubscribe_url=None)
    assert "None" not in html
    assert html.count("No summary available for this story.") == 1
    assert html.count("No discussion summary available for this story.") == 2
    assert "<strong>real</strong>" in html
