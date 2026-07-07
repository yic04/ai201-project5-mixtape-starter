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

**`services/` — where all business logic lives.**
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
  = call `create_notification` with a new type string. Notifications are fired from the
  service that performs the interaction (e.g. `add_to_playlist`), always addressed to the
  song's `shared_by` owner and skipped when the actor is the owner.
- **Timezone-aware UTC everywhere**, but with defensive back-fill: `update_listening_streak`
  re-attaches `tzinfo=timezone.utc` to naive datetimes read back from SQLite (which drops
  tz info on round-trip).
- **`.to_dict()` on every model** is the single serialization boundary between the DB and
  JSON responses.

---

## Part 2: Root Cause Analyses

All **five** issues were fixed, each as its own `fix:` commit on `bugfix/mixtape`.
Baseline suite: **10/13 passing** (3 failures pinning bugs #1 and #5). After the fixes
plus two new regression suites: **19/19 passing**.

Every entry below covers the five required fields: **reproduction steps**, **navigation
strategy**, **root cause**, **fix**, and **side-effect check**.

---

### Issue #1 — "My listening streak keeps resetting" (`streak_service.py`)

**Reproduction.** Seed a user, call `update_listening_streak` on a Saturday (streak → 1),
then again on the following Sunday. Expected streak = 2 (consecutive days); actual = 1.
The seed script even sets `darius.last_listened_at = yesterday`, so `GET /users/<id>/streak`
after a listen the next day drops the streak instead of growing it. Captured by the
pre-existing `test_streak_increments_on_sunday`, which failed at baseline (`assert 1 == 2`).

**Navigation strategy.** Route `GET /users/<id>/streak` → `streak_service.get_streak`,
which just reads the cached `User.listening_streak`. So the value must be *written* wrong,
not read wrong. I followed the write path: `POST /songs/<id>/listen` →
`record_listening_event` → `update_listening_streak(user, now)`. Reading that function's
branch ladder, the increment branch stood out:
`elif days_since_last == 1 and today.weekday() != 6:`. The `and` clause has nothing to do
with the "consecutive day" rule the docstring describes — that was the moment it was clearly
the culprit. `weekday() == 6` is Sunday.

**Root cause.** The increment condition is *too narrow*. When exactly one day has passed
(`days_since_last == 1`) **and today is Sunday** (`weekday() == 6`), the `and` short-circuits
to false, so control falls through to the `else: user.listening_streak = 1` reset branch.
Mechanism of the reported symptom: any user who listens every day has their streak silently
reset to 1 every Sunday — i.e. it "keeps resetting" once a week, exactly the complaint.
The bug only manifests on Sundays, which is why it looked intermittent.

**Fix** (`c68a1fc`). Remove the spurious `and today.weekday() != 6` clause so the increment
branch fires for *any* exactly-one-day gap. Correct behavior requires this because "consecutive
calendar days" is defined purely by the one-day gap; the day of week is irrelevant, so any
weekday condition can only ever be wrong.

**Side-effect check.** The three neighboring branches share the same state
(`listening_streak`, `last_listened_at`), so I re-checked each: new-user (streak = 1),
same-day (no change / no double count), and skipped-day (reset to 1). Ran the full
`test_streaks.py` — all 5 pass, confirming I didn't turn the *legitimate* reset branch into
a no-op. I specifically verified `test_streak_resets_after_skipped_day` still resets, since
my change touched the boundary between the increment and reset branches.

---

### Issue #2 — "Friends Listening Now shows people from yesterday" (`feed_service.py`)

**Reproduction.** With the seed data (3 friends listened in the last ~30 min, 8 events
1–14 days ago), call `GET /feed/<user_id>/listening-now`. Expected: only the handful from
the last few minutes. Actual: friends whose most recent listen was many hours ago also
appear. New `test_feed.py::test_listening_now_excludes_hours_old_events` reproduces it: a
friend who listened 5 hours ago wrongly shows up.

**Navigation strategy.** Route `GET /<id>/listening-now` → `get_friends_listening_now`. The
query itself looked correct (filter friends, filter `listened_at >= cutoff`, order desc,
dedupe per friend). Since the *shape* was right, I looked at the one input that defines
"now": `cutoff = now - RECENT_THRESHOLD`. Jumping to the module constant,
`RECENT_THRESHOLD = timedelta(hours=24)` was the tell — a 24-hour "now" window is exactly
"anyone since yesterday." I confirmed intent by cross-referencing the seed comment: recent
events are placed "within the past 30 minutes."

**Root cause.** The recency threshold is *too wide*. `hours=24` means the cutoff is 24 hours
ago, so `ListeningEvent.listened_at >= cutoff` admits anything in the last day. The
dedup-per-friend logic then still surfaces those stale friends (just their newest stale
event). The mechanism is entirely in the constant's magnitude — the query logic is fine.

**Fix** (`17e38b2`). Set `RECENT_THRESHOLD = timedelta(minutes=30)`, matching the seed's
notion of "recent." Correct behavior requires a short window because "listening *now*" is a
real-time concept; a day-long window changes the feature's meaning from "currently playing"
to "listened recently."

**Side-effect check.** The same module has `get_activity_feed`, which *deliberately* is not
recency-filtered (its docstring says so). I confirmed my change touches only the constant
used by `get_friends_listening_now` and left `get_activity_feed` untouched — and added
`test_activity_feed_is_not_recency_filtered` asserting the 5-hour-old friend still appears
there. That check goes beyond "it ran": it proves I narrowed the *right* feed and didn't
accidentally hide older activity everywhere.

---

### Issue #3 — "The same song keeps showing up twice in search" (`search_service.py`)

**Reproduction.** Share a song with 3 tags (the seed's `song_data_multi_tags` exist for
this), then `GET /songs/search?q=<title>`. Expected 1 result; the join produces 3 rows for
that song. Verified empirically (see below).

**Navigation strategy.** Route `GET /songs/search` → `search_songs`. Reading the query, the
`outerjoin(song_tags, ...)` immediately looked suspicious: nothing after the join *uses*
`song_tags` (tags are loaded separately via the `Song.tags` relationship, `lazy="subquery"`),
and there was no `.distinct()`. That's the classic join-fan-out shape. But when I ran
`test_search.py` it **passed** — no duplicates. Rather than trust that, I isolated the query:
I ran the exact join two ways against a 3-tag song — via the legacy `db.session.query(Song).all()`
(returned **1**) and via a 2.0-style `select(...)` (returned **3**). That confirmed the
duplication is real at the SQL level and only *masked* by a specific ORM behavior.

**Root cause.** The `outerjoin` on the `song_tags` association fans the result out to one
row per tag, so a song with N tags yields N identical `Song` rows. It only appeared fixed
because SQLAlchemy's **legacy `Query.all()` implicitly deduplicates entity rows by identity**
— a behavior that is deprecated and does *not* apply to 2.0-style `select()`. So the code was
one API-migration away from the reported "same song twice (or three times)." The bug
manifests specifically for **multi-tag songs**; 0- and 1-tag songs never fan out, which is why
it looked selective.

**Fix** (`0f91cfa`). Add `.distinct()` to the query so uniqueness is guaranteed by the SQL
itself, not by a deprecated ORM convenience. I chose the minimal `.distinct()` over deleting
the (unnecessary) join to stay conservative, but noted the join is redundant. Correct
behavior requires this because search results must be a set of songs regardless of how many
tags each has — the tag count must not leak into result cardinality.

**Side-effect check.** `.distinct()` on a single-entity `Song` query can't drop legitimately
distinct songs, but I verified the three tag-count classes explicitly: 0-tag, 1-tag, and
3-tag songs each return exactly once (`test_search_no_duplicates_no_tag_song`,
`_single_tag_song`, `_multi_tag_song`), and a non-matching query still returns `[]`
(`test_search_returns_empty_for_no_match`). I also re-ran the 2.0-`select()` probe *with*
`.distinct()` — it now returns 1, confirming the fix holds even under the stricter API.

---

### Issue #4 — "Notified when a friend added my song to a playlist but not when they rated it" (`notification_service.py`)

**Reproduction.** As user A, share a song. As user B, `POST /songs/<song_id>/rate` with a
score. Expected: A receives a notification. Actual: `GET /users/A/notifications` is empty.
Meanwhile `POST /playlists/<id>/songs` *does* notify A. New
`test_notifications.py::test_rating_notifies_sharer` reproduces it (`assert 0 == 1`).

**Navigation strategy.** Both flows live in `notification_service.py`, so I read them
side-by-side. `add_to_playlist` ends with the notify block:
`if song.shared_by != added_by_user_id: create_notification(...type="song_added_to_playlist")`.
`rate_song` builds/updates the `Rating`, commits, and `return rating` — with **no**
`create_notification` call anywhere. The asymmetry between two functions in the same file
that should behave analogously was the confirming moment: this is an omission, not a wrong
value.

**Root cause.** `rate_song` never calls `create_notification`. There is no faulty condition
to fix — the notification code path simply does not exist for ratings, so the sharer is never
told. This is why the symptom is "playlist works, rating doesn't": only one of the two
interaction handlers was wired to the notification system.

**Fix** (`d3759b0`). After the rating commit, mirror the established `add_to_playlist`
pattern: `if song.shared_by != user_id: create_notification(user_id=song.shared_by,
notification_type="song_rated", body=f"{rater.username} rated your song '{song.title}'
{score}/5.")`. Correct behavior requires the same `shared_by != actor` guard so a user
rating their *own* song isn't notified — matching how playlist-adds already suppress
self-notification.

**Side-effect check.** Two concerns: (1) does the new notification disturb the existing
`song_added_to_playlist` type or the retrieval/ordering in `get_notifications`? I added
`test_rating_and_playlist_notifications_coexist`, which stores both types and asserts both
are returned newest-first. (2) Does the self-notify guard actually work?
`test_self_rating_does_not_notify` confirms a self-rating yields zero notifications.
**Bonus finding:** my first version of that side-effect test called the real
`add_to_playlist`, which raised an `IntegrityError` — appending via the `playlist.songs`
relationship doesn't populate the `NOT NULL` `position`/`added_by` columns on
`playlist_entries`. That's a genuine *separate* latent bug in `add_to_playlist`, unrelated
to my #4 change and outside the five in-scope issues, so I left it unfixed but documented it
here (and routed the coexistence test around it). This is exactly the kind of adjacent code
path a side-effect check is meant to probe.

---

### Issue #5 — "The last song in a playlist never shows up" (`playlist_service.py`)

**Reproduction.** Create a playlist with 5 songs (positions 1–5) and call
`GET /playlists/<id>/songs`. Expected 5 songs; actual 4 — "Track 5" is missing. Captured by
the pre-existing `test_playlist_returns_all_songs` (`assert len == 5`, was returning 4) and
`test_playlist_returns_songs_in_order`, both failing at baseline.

**Navigation strategy.** Route `GET /<id>/songs` → `get_playlist_songs`. The query is
correct — it joins `playlist_entries`, filters by playlist, and `ORDER BY position ASC`. The
bug wasn't in the data retrieval, so I looked at the return statement itself:
`return [song.to_dict() for song in songs[:-1]]`. The `[:-1]` slice on an
already-correct, ordered list was the smoking gun — it drops the last element, and because
the list is position-ordered, "last element" is always the final playlist song.

**Root cause.** The list comprehension slices `songs[:-1]`, discarding the highest-`position`
entry. Since the query returns songs in ascending position order, the dropped element is
deterministically the *last* song in the playlist — matching the report exactly. The
docstring and the `Note: returns all songs` comment confirm the slice contradicts intent.

**Fix** (`213c902`). Iterate the full list: `return [song.to_dict() for song in songs]`.
Correct behavior requires returning every row the query produced; the slice was an
unconditional truncation with no purpose.

**Side-effect check.** The obvious risk is an off-by-one in the other direction (returning a
phantom song, or breaking empty playlists). I verified all three `test_playlists.py` cases:
5-song playlist returns exactly `["Track 1".."Track 5"]` in order, and — importantly —
`test_empty_playlist_returns_empty_list` still returns `[]` without error (an empty list has
no last element to (not) drop, and my change keeps it empty). That confirms the fix is a pure
"stop truncating," not a new boundary bug.

---

## Part 3: Regression Tests (stretch)

Bugs #1, #3, and #5 already had failing tests that pin the correct behavior. Bugs #2 and #4
had **no** coverage, so I added two suites:

- **`tests/test_feed.py`** — `test_listening_now_excludes_hours_old_events` seeds one friend
  who listened 10 min ago and one who listened 5 hours ago and asserts only the recent friend
  appears. Against the buggy 24-hour threshold the 5-hour-old friend is included, so the test
  fails; against the 30-minute fix it passes. `test_activity_feed_is_not_recency_filtered`
  guards that the unfiltered activity feed still shows both.
- **`tests/test_notifications.py`** — `test_rating_notifies_sharer` rates a song as another
  user and asserts the sharer gets a `song_rated` notification (returns empty → fails against
  buggy code). `test_self_rating_does_not_notify` and
  `test_rating_and_playlist_notifications_coexist` guard the self-notify suppression and
  type coexistence.

I verified rigor by reintroducing each bug and re-running: **both new suites fail against the
buggy code and pass against the fixed code**, so they would have caught these bugs before they
shipped.

---

## Part 4: Commit History

Branch `bugfix/mixtape`, one `fix:` commit per bug (conventional format), plus test and doc
commits:

```
655e103 test: add regression tests for feed recency and rating notifications
7e0c580 docs: add codebase map and bug-fix write-ups for Project 5
d3759b0 fix: notify the song's sharer when their song is rated            (#4)
17e38b2 fix: limit Friends Listening Now to genuinely recent listens      (#2)
0f91cfa fix: prevent duplicate search results for multi-tag songs         (#3)
213c902 fix: include the last song when returning playlist songs          (#5)
c68a1fc fix: increment listening streak on Sunday consecutive-day listens (#1)
```

Each fix is isolated to its own commit and service file; no fixes are bundled together.

---

## Part 5: AI Usage

I used **Claude Code** (Opus 4.8) as a navigation and verification partner. Specific uses:

1. **Codebase mapping / call-chain tracing.** I asked it to read `models.py`, the routes,
   and the services and trace the two example call chains end-to-end (listen → streak,
   playlist-add → notification). This produced the Part 1 map and, crucially, located all
   five root causes by *following routes into services* rather than guessing — e.g. it
   traced `GET /users/<id>/streak` to the cached read and then to the `update_listening_streak`
   write path where the `weekday() != 6` clause lived.

2. **Empirical verification of the search bug — where I had to course-correct.** The AI's
   first pass reported the `outerjoin` as the likely duplicate cause. But when we ran
   `test_search.py` it **passed**, contradicting that. Instead of accepting either "it's fine"
   or "it's broken," I had it run the exact query two ways — legacy `Query.all()` (1 row) vs
   2.0-style `select()` (3 rows) — which proved the duplication is real but *masked* by
   deprecated ORM dedup. That empirical check changed the write-up from "adds duplicates" to
   the more accurate "latent bug hidden by legacy behavior," and justified `.distinct()` as
   the fix.

3. **Verifying, not trusting, each fix.** Every fix was checked against tests or a driven
   end-to-end script, not just eyeballed. This is also where the AI's plan was *incomplete*
   and I had to correct course: my drafted side-effect test for #4 called the real
   `add_to_playlist`, which blew up with an `IntegrityError`. That wasn't my bug — it exposed
   a *separate* pre-existing defect (the `songs` relationship append doesn't set the
   `NOT NULL` `position`/`added_by` columns). I confirmed it by reading `models.py`'s
   `playlist_entries` definition, decided it was out of scope, documented it, and rewrote the
   test to avoid the broken path.

Honest summary of the collaboration: the AI was strong at fast, systematic tracing and at
generating verification scaffolding, but I did not take its conclusions at face value —
the search-bug reproduction and the `add_to_playlist` discovery both came from insisting on
running the code and reconciling contradictions between "the test passes" and "the code looks
wrong," rather than accepting the first explanation.
