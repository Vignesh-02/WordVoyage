# WordVoyage

WordVoyage is a production-oriented Bluesky bot that posts a daily "beautiful or untranslatable word" with:
- meaning
- etymology
- usage example
- a clean image card

## Recommended Stack

Use **plain Python** for v1.

Why:
- Lower complexity, faster shipping.
- Your workload is scheduled jobs, not a public API server.
- Easier ops for GitHub Actions + Postgres.

Use FastAPI later only if you need:
- admin dashboard API
- manual trigger endpoints
- moderation/review workflows

Django is not recommended for v1 because it is heavier than needed.

## Project Structure

```text
wordVoyage/
├── .github/
│   └── workflows/
│       └── wordvoyage.yml
├── docs/
│   └── architecture.md
├── sql/
│   └── schema.sql
├── src/
│   └── wordvoyage/
│       ├── __init__.py
│       ├── config.py
│       ├── main.py
│       ├── scheduler.py
│       ├── generate/
│       │   └── claude_writer.py
│       ├── render/
│       │   └── card_renderer.py
│       ├── publish/
│       │   └── bluesky_client.py
│       ├── storage/
│       │   ├── db.py
│       │   └── repositories.py
│       └── jobs/
│           ├── main_reveal.py
│           ├── deep_dive.py
│           └── quiz.py
└── tests/
    ├── test_scheduler.py
    └── test_validation.py
```

## Data Layer

PostgreSQL schema is in [sql/schema.sql](/Users/vignesh/dev/ai-projects/wordVoyage/sql/schema.sql).

## Job Flow Diagram

Architecture and flow diagram are in [docs/architecture.md](/Users/vignesh/dev/ai-projects/wordVoyage/docs/architecture.md).

## Local Dry-Run

1. Create and activate a virtual environment.
2. Install dependencies with `pip install -e .`.
3. Copy `.env.example` to `.env`.
4. Set `DRY_RUN=true`, `POSTING_ENABLED=false`, and `FORCE_SLOT=main_reveal`.
   - Optional: set `CARD_THEME=auto|orbital|sunset|minimal`
   - `ALLOW_CURATED_FALLBACK=false
   ` keeps generation Claude-first strict.
   - `DEEP_DIVE_WITH_IMAGE=false` and `QUIZ_WITH_IMAGE=false` post text-only replies.
   - Set `DATABASE_URL` to enable DB-backed no-repeat enforcement.
5. Run `python -m wordvoyage.main`.

## One Main Post per Day

Before generating a word, the main job checks the saved live `main_reveal`
reference in `artifacts/<date>/thread_state.json`. Dates use America/New_York.
If today's main post already exists, a live run exits without generating,
claiming a word, or replacing the existing artifacts. `FORCE_SLOT=main_reveal`
selects the job but does not bypass this check. Synthetic dry-run references do
not prevent the first live post.

For an intentional additional post, set `ALLOW_EXTRA_DAILY_POST=true`, run once,
then reset it to `false`. Extra posts are saved in
`artifacts/<date>/extra-posts/<run-id>/`; the original thread reference and context
remain unchanged, so scheduled quizzes/deep dives continue replying to the
original main post. Dry runs after a live post are saved in
`artifacts/<date>/previews/<run-id>/`. Dry runs never claim words in the database.

A local file lock prevents simultaneous main jobs using the same output
directory (macOS/Linux). This is a local-artifact guard, not a check of your live
Bluesky feed: retain the output directory across runs. Deleting it, switching
directories/machines, or posting manually is outside this guard's coverage.

Immediately before sending a live post, the job writes
`artifacts/<date>/main_reveal_publish_pending.json`. A timeout or crash leaves
this marker in place and blocks further live attempts, even with the override,
because Bluesky may already have accepted the post. Check the account and the
recorded run directory first. If the post exists, recover its URI/CID in that
run's `thread_state.json` before clearing the marker. If it definitely was not
published, clear the marker and retry. Successful publishing plus saving the
post reference clears the marker automatically. Corrupt thread state also stops
the job for inspection instead of assuming nothing was posted.

## Daily Language Rotation

Generation follows an eight-day calendar cycle: Spanish → Japanese → Brazilian
Portuguese → French → Korean → Italian → German → English (words with foreign
origins). The fixed anchor is October 6, 2026 (Spanish). Selection uses the job's
local date in America/New_York, so retries and restarts on that date keep the same
language. Missed days do not pause the cycle.

Claude is instructed to use the selected language. A mismatched language label
is rejected and retried up to the existing generation-attempt limit (three by
default); exhaustion fails the job rather than accepting another language.
Validation checks the declared language, not the linguistic correctness of the
word or examples. Editorial verification is still needed.

The main job logs the scheduled language and saves `target_language` in its
intended-post artifact. Existing duplicate checks remain in place. The prompt
also discourages close variants and repetitive word families/themes, but these
are guidance rather than enforced semantic checks. No prefixes are banned.

Run offline tests with `python -m pytest -q` (install `pytest` first).

## No-Repeat Enforcement

- `main_reveal` now loads previously used words and their languages from Postgres
  and local artifacts.
- The prompt lists every past word in today's language (matched loosely, so
  labels like "English with Greek origins" count as English). Words in other
  languages are left out of the prompt so the list stays complete as history grows.
- Before live posting, it claims `(word, language)` in `words` table via unique constraint.
- If duplicate is detected, it regenerates automatically.
- Duplicate retries explicitly explain the rejection to Claude. Rejected words
  are placed first in the next prompt's exclusion list (capped at 500 words),
  with case-insensitive deduplication. The full history across all languages is
  still checked in Python, and the database uniqueness check remains in place.
- Each duplicate candidate is printed by name and appended to
  `artifacts/<YYYY-MM-DD>/main_reveal/duplicate_rejections.jsonl`, including its
  language, model, attempt number, rejection reason, and UTC timestamps. Repeated
  runs append to the log; retry feedback is scoped to the current run. The job
  stops after 20 duplicate candidates without publishing one.

Output artifacts are written to `artifacts/<YYYY-MM-DD>/main_reveal/`:
- rendered card image (`.png`)
- intended post log (`intended_post_main_reveal.json`)

Thread state is tracked at `artifacts/<YYYY-MM-DD>/thread_state.json`:
- `main_reveal` is stored as thread root
- `deep_dive` and `quiz` automatically reply to that root URI/CID
