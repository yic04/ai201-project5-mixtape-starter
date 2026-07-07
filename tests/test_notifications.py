"""
tests/test_notifications.py — Mixtape

Regression tests for rating notifications (Issue #4).

Against the buggy code, rate_song saved the Rating but never called
create_notification, so the song's sharer was never told their song was
rated. test_rating_notifies_sharer pins the intended behavior; it fails
against the buggy code because get_notifications returns an empty list.
"""

import pytest
from app import create_app, db
from models import User, Song
from services.notification_service import rate_song, create_notification, get_notifications


@pytest.fixture
def app():
    app = create_app({"TESTING": True, "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:"})
    with app.app_context():
        db.create_all()
        yield app
        db.drop_all()


@pytest.fixture
def seed(app):
    """A sharer who owns a song, and a separate rater."""
    with app.app_context():
        sharer = User(username="sharer", email="sharer@example.com")
        rater = User(username="rater", email="rater@example.com")
        db.session.add_all([sharer, rater])
        db.session.flush()

        song = Song(title="Golden Hour", artist="Solange K", shared_by=sharer.id)
        db.session.add(song)
        db.session.commit()
        yield {"sharer": sharer.id, "rater": rater.id, "song": song.id}


def test_rating_notifies_sharer(app, seed):
    """
    When someone rates a song, its sharer gets a 'song_rated' notification.
    Buggy code created no notification here.
    """
    with app.app_context():
        rate_song(seed["rater"], seed["song"], 4)
        notifs = get_notifications(seed["sharer"])
        assert len(notifs) == 1
        assert notifs[0]["type"] == "song_rated"
        assert "rated" in notifs[0]["body"].lower()


def test_self_rating_does_not_notify(app, seed):
    """Rating your own song must not create a notification for yourself."""
    with app.app_context():
        rate_song(seed["sharer"], seed["song"], 5)
        assert get_notifications(seed["sharer"]) == []


def test_rating_and_playlist_notifications_coexist(app, seed):
    """
    Side-effect guard: adding the 'song_rated' notification type must not
    disturb the existing 'song_added_to_playlist' type. Both should be
    stored and returned by get_notifications, newest-first.

    (The playlist notification is created directly here rather than via
    add_to_playlist, which has an unrelated pre-existing bug — see the
    submission doc's side-effect check for Issue #4.)
    """
    with app.app_context():
        create_notification(
            seed["sharer"], "song_added_to_playlist",
            "rater added your song 'Golden Hour' to the playlist 'Mix'.",
        )
        rate_song(seed["rater"], seed["song"], 4)

        notifs = get_notifications(seed["sharer"])
        types = {n["type"] for n in notifs}
        assert types == {"song_added_to_playlist", "song_rated"}
        # newest-first ordering preserved across types
        assert notifs[0]["type"] == "song_rated"
