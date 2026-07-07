# Project 5: Mixtape Bug Hunt — Submission

## Part 1: Codebase Map

Mixtape is a Flask + SQLAlchemy social music app. It follows a strict **three-layer
architecture**: `models` (data) → `routes` (HTTP glue) → `services` (business logic).
The database is SQLite (`mixtape.db`), configured in the app factory.

### The files and what each one does

**`app.py` — application factory + DB handle.**
Creates the single `db = SQLAlchemy()` object that every other module imports, and
defines `create_app(config=None)`. The factory reads config from env vars
(`DATABASE_URL`, `SECRET_KEY`), registers the four route blueprints under URL prefixes
(`/songs`, `/playlists`, `/users`, `/feed`), and calls `db.create_all()`. Tests inject
an in-memory SQLite URI through the `config` argument.

**`models.py` — the data model (5 entities + 3 association tables).**
Every primary key is a UUID string (`generate_uuid`). All timestamps default to
timezone-aware UTC (`datetime.now(timezone.utc)`).

- **`User`** — username, email, plus two denormalized streak fields cached directly on
  the row: `listening_streak` (int) and `last_listened_at` (datetime). Streaks are *not*
  recomputed from history; they are maintained incrementally on each listen.
- **`Song`** — title, artist, album, genre, `shared_by` (FK to the User who shared it),
  `shared_at`, `share_note`. `shared_by` is the key to the whole notification system:
  the song "belongs" to its sharer, and interactions notify that person.
- **`ListeningEvent`** — an append-only log row (`user_id`, `song_id`, `listened_at`).
  The feed reads from this table; streaks are derived from it but cached on `User`.
- **`Rating`** — `user_id`, `song_id`, `score` (1–5), with a `UniqueConstraint` on
  `(user_id, song_id)` so a user has at most one rating per song (re-rating updates it).
- **`Playlist`** — name, `created_by`, `is_collaborative`.
- **`Notification`** — `user_id` (recipient), `notification_type` string, `body` text,
  `read` flag. This is a generic notification table; the *type* string
  (`song_added_to_playlist`, `song_rated`) distinguishes events.

Association tables:
- **`friendships`** — self-referential many-to-many on User. Seeded **bidirectionally**
  (two rows per friendship), so `user.friends` only returns explicitly-added directions.
- **`song_tags`** — many-to-many Song↔Tag.
- **`playlist_entries`** — the important one. It's a Song↔Playlist join table that carries
  extra columns: **`position`** (explicit 1-based ordering), `added_by`, and `added_at`.
  So song order in a playlist is stored data, not insertion order — retrieval must
  `ORDER BY position`.

**`routes/` — thin HTTP layer (Flask blueprints).**
Each route does three things and nothing more: parse the request, call one service
function, and format the JSON response. Business logic never lives here. The consistent
error pattern is: services raise `ValueError`, routes catch it and map it to a 400/404.

- `routes/songs.py` — `GET /songs/search`, `GET /songs/<id>`, `POST /songs/<id>/rate`,
  `POST /songs/<id>/listen`.
- `routes/playlists.py` — create, get metadata, `GET /<id>/songs`, `POST /<id>/songs`.
- `routes/users.py` — get user, `GET /<id>/streak`, notifications list, mark-read.
- `routes/feed.py` — `GET /<id>/listening-now`, `GET /<id>/activity`.

**`services/` — where all business logic (and all five bugs) live.**
- `streak_service.py` — `record_listening_event` (writes the event + updates streak) and
  the pure `update_listening_streak(user, now)` that holds the streak state machine.
- `feed_service.py` — `get_friends_listening_now` (recency-filtered) and
  `get_activity_feed` (last N, unfiltered).
- `search_service.py` — `search_songs` (title/artist `ILIKE`) and `get_song`.
- `notification_service.py` — `create_notification` helper, `add_to_playlist`,
  `rate_song`, plus notification retrieval (`get_notifications`, `mark_as_read`).
- `playlist_service.py` — `create_playlist`, `get_playlist_songs`, `get_playlist`,
  `get_user_playlists`.

**`seed_data.py`** — drops & recreates the DB and loads 5 users, 25 songs (deliberately
grouped into 0-tag / 1-tag / 3+-tag sets to expose the search bug), 3 playlists,
recent + old listening events, cached streaks, and one sample notification.

**`tests/`** — pytest, one file per buggy service (streaks, search, playlists). Each uses
an in-memory SQLite fixture. Several tests are written to the *correct* behavior and
currently **fail** — they document the intended fix (e.g. `test_streak_increments_on_sunday`,
`test_playlist_returns_all_songs` asserting `== 5`).

### Data flow trace #1 — adding a song to a playlist triggers a notification

This is the cross-file flow the brief asks about:

1. Client sends `POST /playlists/<playlist_id>/songs` with `{song_id, added_by}`.
2. `routes/playlists.py::add_song` parses the body, validates both fields are present,
   and calls `add_to_playlist(playlist_id, song_id, added_by)`.
3. `notification_service.py::add_to_playlist` loads the Song, adder User, and Playlist
   (raising `ValueError` → 404/400 if any is missing), appends the song to
   `playlist.songs` if not already present, and commits.
4. It then checks `if song.shared_by != added_by_user_id:` — i.e. *don't notify yourself*.
   If someone else added your song, it calls `create_notification(...)` with type
   `song_added_to_playlist`, addressed to `song.shared_by` (the original sharer).
5. `create_notification` inserts a `Notification` row and commits.
6. Later, the sharer calls `GET /users/<id>/notifications` →
   `notification_service.get_notifications` returns the rows newest-first.

### Data flow trace #2 — recording a listen updates the cached streak

1. `POST /songs/<id>/listen` with `{user_id}` → `routes/songs.py::listen`.
2. `streak_service.record_listening_event` loads the user, appends a `ListeningEvent`
   row for *now*, then calls `update_listening_streak(user, now)`.
3. `update_listening_streak` compares `now.date()` to `user.last_listened_at.date()`:
   same day → no change; exactly one day gap → increment; larger gap → reset to 1. It
   writes the result back onto the `User` row (the cached `listening_streak` /
   `last_listened_at`), and `record_listening_event` commits.

### Patterns I noticed

- **Route → single service call.** Every endpoint delegates immediately; routes are pure
  glue. Errors flow via `ValueError` raised in services and translated to HTTP codes.
- **One shared `db` object** imported everywhere from `app.py` (avoids circular-import
  pain via `from app import db`). `notification_service` even imports `Playlist` and
  `get_playlist_songs` *inside* a function to dodge a circular import.
- **Cache-on-write vs. read-from-log.** Streaks are cached on `User` and updated on write;
  the feed is computed on read from `ListeningEvent`. Two different consistency strategies
  for two different access patterns.
- **The type-string notification pattern.** A single `Notification` table serves all
  notification kinds, discriminated by `notification_type`. Adding a new notification kind
  = call `create_notification` with a new type string (this is exactly the shape of the
  Issue #4 fix).
- **Timezone-aware UTC everywhere**, but with defensive back-fill: `update_listening_streak`
  re-attaches `tzinfo=timezone.utc` to naive datetimes read back from SQLite (which drops
  tz info on round-trip).
- **`.to_dict()` on every model** is the single serialization boundary between the DB and
  JSON responses.

---

## Part 2: The Five Issues — all fixed

Each fix is its own commit on branch `bugfix/mixtape`, conventional-commit format.
Full suite: **13/13 tests pass** (was 10/13 at baseline). Fixes with no existing test
(#2, #4) were verified with end-to-end scripts driving the service directly.

| # | Issue | File | Root cause | Verification |
|---|-------|------|-----------|--------------|
| 1 | Streak keeps resetting | `streak_service.py` | `and today.weekday() != 6` reset the streak whenever the consecutive day landed on a Sunday. | `test_streak_increments_on_sunday` (was failing) |
| 2 | "Listening Now" shows people from yesterday | `feed_service.py` | `RECENT_THRESHOLD = timedelta(hours=24)` — "now" should be minutes. | E2E: 10-min-ago shows, 5-hr-ago excluded |
| 3 | Same song shows up twice in search | `search_service.py` | `outerjoin(song_tags)` fans out one row per tag; no `.distinct()`. | `test_search_no_duplicates_*` |
| 4 | No notification when a friend *rates* my song | `notification_service.py` | `rate_song` saved the rating but never called `create_notification`. | E2E: rating notifies sharer, self-rate doesn't |
| 5 | Last song in a playlist never shows up | `playlist_service.py` | `songs[:-1]` slice dropped the final song. | `test_playlist_returns_all_songs` (was failing) |

### Fix detail

**#1 — Sunday streak reset.** `update_listening_streak` incremented only when
`days_since_last == 1 and today.weekday() != 6`. `weekday() == 6` is Sunday, so a
Saturday→Sunday listen fell through to the `else` branch and reset the streak to 1.
Anyone who listened daily lost their streak every single week. Fix: drop the spurious
Sunday guard so any exactly-one-day gap increments.

**#2 — stale "Listening Now".** The feed's recency window was a full 24 hours, so it
listed friends who had listened any time yesterday. The seed data deliberately splits
events into "past 30 min" (should show) and "hours-to-days ago" (should not). Fix: narrow
`RECENT_THRESHOLD` to 30 minutes. `get_activity_feed` is intentionally *unfiltered* and
was left unchanged.

**#3 — duplicate search results (latent bug).** The `outerjoin(song_tags)` produces one
row per tag, so a 3-tag song yields 3 rows. This was *masked* by SQLAlchemy's legacy
`Query.all()`, which implicitly dedupes entities — so the tests passed at baseline. But
the underlying SQL is wrong: a 2.0-style `select()` over the same query returns 3 rows
(verified empirically). Fix: add `.distinct()` so correctness no longer depends on a
deprecated implicit behavior. (The join itself is unnecessary — tags load via the
`lazy="subquery"` relationship — but `.distinct()` is the minimal, safe fix.)

**#4 — missing rating notification.** `add_to_playlist` notifies `song.shared_by`, but
`rate_song` never did. Fix: after committing the rating, call `create_notification` with
type `song_rated` addressed to the sharer, guarded by `song.shared_by != user_id` so you
never get notified about rating your own song — the exact pattern `add_to_playlist` uses.

**#5 — dropped last playlist song.** `get_playlist_songs` returned
`[... for song in songs[:-1]]`; the `[:-1]` silently discarded the final (highest-
`position`) song of every playlist. Fix: iterate the full list.

### Cross-cutting observation

Bugs #1 and #3 share a root-cause pattern the brief hinted at: **a condition that is
subtly narrower/wider than intended** (an extra `weekday()` clause; a missing `distinct()`).
Bugs #2 and #5 are the same shape too — an off-by-one-ish boundary (`hours=24` vs minutes;
`[:-1]` vs full list). Four of five are boundary/scope errors in otherwise-correct logic,
which is why they read as plausible on a first pass and only surface when you trace the
actual values through.
