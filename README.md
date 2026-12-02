# HackerNews Daily Digest

Top 10 HackerNews stories, summarized by AI with community sentiment. Delivered daily at 6 AM IST, straight to your inbox!

**Subscribe here:** [hn.mebin.in](https://hn.mebin.in)

## How it works

1. GitHub Actions runs daily at 6 AM IST
2. Scrapes top 10 stories + comments from HN API
3. Summarizes each using Groq
4. Sends digest email via Mailgun

## Groq rate limits (free tier)

Since **2026-12-14** the GroqCloud free tier allows **10 requests/minute and 100 requests/day per model** (Whisper: 30 audio-min/hour, 2 h/day). Over-limit requests get HTTP 429 ([Groq Error Codes](https://console.groq.com/docs/errors), [Rate Limits](https://console.groq.com/docs/rate-limits)). Keys and models keep working, so `src/summarize.py` + `src/groq_limits.py` stay under the limits instead of tripping them:

- **Pacing:** calls are spaced `60/GROQ_RPM + 0.5 s` apart (6.5 s at the default 10 RPM), thread-safe. A 10-story digest (up to 20 calls) takes ~2 minutes.
- **Daily budget:** a per-model request counter, reset at UTC midnight, stops at 95% of `GROQ_RPD` (95 of 100). Every request sent counts, including retries and 413 re-tries with shorter text. The counter is persisted to `GROQ_STATE_PATH` (default `<repo>/.cache/groq_usage.json`, git-ignored) so a rerun the same day knows what is spent.
- **429 handling:** bounded retries (5 per model) honouring `Retry-After` (else exponential backoff with jitter). A *daily* limit (error text says "per day", `x-ratelimit-remaining-requests` is 0, or the suggested wait is over 10 minutes) is never slept on: the model is marked exhausted for the day.
- **Fallback:** when a model is exhausted the next one in `GROQ_FALLBACK_MODELS` is used (default `openai/gpt-oss-20b`; limits are per model). If every model is exhausted, `summarize()` returns `None`.
- **Prioritisation:** post summaries come before comment summaries. Once the remaining budget only covers the remaining stories' post summaries, comment summaries are skipped and a warning is logged. Missing summaries render as "No summary available" and the digest is still sent. One model's 95 usable requests/day cover ~47 stories at 2 requests each.
- **413 (payload too large):** the text is halved at most 3 times, then given up on.
- Remaining daily budget is logged at the start and end of each run.

| Variable | Default | Meaning |
|---|---|---|
| `GROQ_RPM` | `10` | Requests per minute |
| `GROQ_RPD` | `100` | Requests per day, per model (we stop at 95%) |
| `GROQ_FALLBACK_MODELS` | `openai/gpt-oss-20b` | Ordered, comma-separated models tried after `openai/gpt-oss-120b` |
| `GROQ_STATE_PATH` | `<repo>/.cache/groq_usage.json` | Where the daily counters are persisted |

All are optional. `llama-3.3-70b-versatile` is deliberately not a default fallback: Groq shut it down for free/developer-tier use on 2026-08-16 ([deprecations](https://console.groq.com/docs/deprecations)). A fallback id Groq rejects as unknown is skipped.

**Persistence:** the digest runs in GitHub Actions on a fresh runner, so the workflow restores/saves `.cache/groq_usage.json` with `actions/cache` (best effort); the web container never calls Groq. If the file is lost, the counter starts at zero and the 429 handling above is the backstop. Groq does not document whether its daily window resets at UTC midnight or rolls, so a daily 429 from Groq always wins over the local counter.

Run the tests with `uv run --extra worker --extra dev pytest`.

## Dev Resources
- [HN API](https://github.com/HackerNews/API)
- [Article on the API](https://medium.com/chris-opperwall/using-the-hacker-news-api-9904e9ab2bc1)
- [Groq Chat Completions](https://console.groq.com/docs/api-reference#chat-create)
- [Groq Error Codes](https://console.groq.com/docs/errors)
- [Mailgun - Python SDK](https://github.com/mailgun/mailgun-python?tab=readme-ov-file#mailgun-python-sdk)
- [Mailgun - Mail lists](https://documentation.mailgun.com/docs/mailgun/user-manual/sending-messages/mailing-lists)

## License

[MIT](LICENSE)