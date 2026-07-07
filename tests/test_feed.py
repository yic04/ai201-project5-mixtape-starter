"""
tests/test_feed.py — Mixtape

Regression tests for the "Friends Listening Now" feed (Issue #2).

Against the buggy code (RECENT_THRESHOLD = 24 hours), a friend who last
listened several hours ago would still appear in "listening now."
test_listening_now_excludes_hours_old_events pins the intended behavior:
only listens inside a short recency window count as "now."
"""

import pytest
from datetime import datetime, timedelta, timezone
from app import create_app, db
from models import User, Song, ListeningEvent, friendships
from services.feed_service import get_friends_listening_now, get_activity_feed


@pytest.fixture
def app():
    app = create_app({"TESTING": True, "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:"})
    with app.app_context():
        db.create_all()
        yield app
        db.drop_all()


@pytest.fixture
def seed_feed(app):
    """One user with two friends: one listened 10 min ago, one 5 hours ago."""
    with app.app_context():
        me = User(username="me", email="me@example.com")
        recent = User(username="recent", email="recent@example.com")
        stale = User(username="stale", email="stale@example.com")
        db.session.add_all([me, recent, stale])
        db.session.flush()

        # me -> recent, me -> stale (directional, as seeded in the app)
        for friend in (recent, stale):
            db.session.execute(
                friendships.insert().values(user_id=me.id, friend_id=friend.id)
            )

        song = Song(title="Track", artist="Artist", shared_by=me.id)
        db.session.add(song)
        db.session.flush()

        now = datetime.now(timezone.utc)
        db.session.add(ListeningEvent(
            user_id=recent.id, song_id=song.id, listened_at=now - timedelta(minutes=10)
        ))
        db.session.add(ListeningEvent(
            user_id=stale.id, song_id=song.id, listened_at=now - timedelta(hours=5)
        ))
        db.session.commit()
        yield {"me": me.id}


def test_listening_now_includes_recent_friend(app, seed_feed):
    """A friend who listened minutes ago appears in the feed."""
    with app.app_context():
        feed = get_friends_listening_now(seed_feed["me"])
        names = [e["friend"]["username"] for e in feed]
        assert "recent" in names


def test_listening_now_excludes_hours_old_events(app, seed_feed):
    """
    A friend whose last listen was 5 hours ago must NOT appear.
    The buggy 24-hour threshold would incorrectly include them.
    """
    with app.app_context():
        feed = get_friends_listening_now(seed_feed["me"])
        names = [e["friend"]["username"] for e in feed]
        assert "stale" not in names
        assert names == ["recent"]


def test_activity_feed_is_not_recency_filtered(app, seed_feed):
    """
    The activity feed is intentionally unfiltered by recency, so the
    5-hours-ago friend still shows there — confirming the fix to
    listening-now did not narrow the activity feed too.
    """
    with app.app_context():
        feed = get_activity_feed(seed_feed["me"])
        names = {e["friend"]["username"] for e in feed}
        assert names == {"recent", "stale"}
