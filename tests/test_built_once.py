"""`@built_once` (canopy_sdk/testing/built_once.py): built once, and still nothing passes from test to test."""
import types

import pytest
from django.contrib.auth import get_user_model
from django.db import transaction
from django.test import Client

from canopy_sdk.testing import built_once as machinery
from tests.fixtures.accounts import user_named
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db
User = get_user_model()
_built = {"world": 0, "extra": 0}


@built_once
def world(db):
    _built["world"] += 1
    owner = user_named("jj")
    client = Client()
    client.force_login(owner)
    return {"owner": owner, "client": client, "names": ["jj"]}


@built_once
def extra(world):
    _built["extra"] += 1
    return {"boss": world["owner"], "guest": user_named("guest")}


@pytest.mark.parametrize("turn", range(4))
def test_what_a_test_changes_the_next_one_never_sees(world, turn):
    assert User.objects.get().first_name == "" == world["owner"].first_name
    assert world["names"] == ["jj"] and world["client"].session["_auth_user_id"] == str(world["owner"].pk)
    world["owner"].first_name = "changed"
    world["owner"].save()
    world["names"].append("more")
    world["client"].logout()
    user_named("another")


@pytest.mark.parametrize("turn", range(3))
def test_a_world_already_open_is_used_again(world, turn, request, django_db_blocker):
    built = _built["world"]
    machinery._open(request.node, django_db_blocker)
    assert _built["world"] == built


@pytest.mark.parametrize("turn", range(2))
def test_rows_of_a_fixture_the_test_does_not_name_are_not_there(world, turn):
    assert not User.objects.filter(username="guest").exists()


@pytest.mark.parametrize("turn", range(2))
def test_two_fixtures_that_name_one_row_give_one_object(world, extra, turn):
    assert extra["boss"] is world["owner"] and User.objects.filter(username="guest").exists()


def test_a_test_with_none_of_them_starts_empty():
    assert not User.objects.exists()


def test_the_products_durable_transactions_run_over_it(world):
    with transaction.atomic(durable=True):
        user_named("durable")


@pytest.mark.django_db(transaction=True)
def test_a_test_that_commits_has_its_own(world):
    assert not transaction.get_connection().in_atomic_block and User.objects.count() == 1


def test_a_fixture_that_yields_is_refused():
    with pytest.raises(TypeError, match="must return"):
        @built_once
        def w():
            yield


# ---- switches ------------------------------------------------------------------------------------

@pytest.fixture
def flavour(settings):
    settings.CANOPY_BUILT_ONCE_FLAVOUR = "salt"
    return "salt"


@built_once
def seasoned(flavour, client):
    from django.conf import settings

    user = user_named(settings.CANOPY_BUILT_ONCE_FLAVOUR)
    client.force_login(user)
    return user


@pytest.mark.parametrize("turn", range(2))
def test_a_switch_is_on_for_the_world_and_for_the_test(seasoned, client, settings, turn):
    assert seasoned.username == settings.CANOPY_BUILT_ONCE_FLAVOUR == "salt"
    assert client.session["_auth_user_id"] == str(seasoned.pk)


def test_a_switch_is_off_again_after(world, settings):
    assert not hasattr(settings, "CANOPY_BUILT_ONCE_FLAVOUR")


@pytest.mark.parametrize("asks", ["monkeypatch", "settings", "tmp_path"])
def test_what_one_test_owns_is_refused(request, django_db_blocker, asks):
    with pytest.raises(pytest.UsageError, match=asks):
        with machinery._switched_on(request.node, [asks], django_db_blocker):
            pass


@pytest.fixture
def by_marker(request, settings):
    settings.CANOPY_BUILT_ONCE_FLAVOUR = "sweet" if request.node.get_closest_marker("filterwarnings") else "sour"


@built_once
def marked(by_marker):
    from django.conf import settings

    return user_named(settings.CANOPY_BUILT_ONCE_FLAVOUR)


@pytest.mark.parametrize("taste", ["sour", pytest.param("sweet", marks=pytest.mark.filterwarnings("default")), "sour"])
def test_a_world_built_for_a_test_with_other_markers_is_not_this_ones(marked, taste):
    assert marked.username == User.objects.get().username == taste


# ---- a world built on another --------------------------------------------------------------------

@built_once
def renamed(world):
    world["owner"].first_name = "Renamed"
    world["owner"].save()
    return world["owner"]


@pytest.mark.parametrize("turn", range(2))
def test_a_world_may_change_the_one_beneath(world, renamed, turn):
    assert renamed is world["owner"] and User.objects.get().first_name == "Renamed"


@pytest.mark.parametrize("turn", range(2))
def test_and_the_one_beneath_is_as_it_was_without_it(world, turn):
    assert world["owner"].first_name == User.objects.get().first_name == ""


def test_a_switch_that_gives_each_test_its_own_thing_is_refused(world):
    machinery._worlds.current = {**machinery._worlds.current, _own_thing: 1}
    machinery._worlds.switched[_own_thing] = {"thing": object()}
    with pytest.raises(pytest.UsageError, match="`thing` gave the shared world one thing and this test another"):
        _own_thing(thing=object())


_own_thing = built_once(lambda thing: thing)._get_wrapped_function()


def test_what_a_copy_would_share_is_refused():
    class Holds:
        owner = [1]

    class Empty:
        pass

    held = [1]
    for value in (Holds, {"w": Holds}, lambda: held):
        with pytest.raises(pytest.UsageError, match="every test would share it"):
            machinery._refuse_what_a_copy_would_share(_own_thing, value)
    machinery._refuse_what_a_copy_would_share(_own_thing, [Client, Empty(), lambda: "plain", {"a": held}])


@pytest.mark.parametrize("asks, marked", [(["world"], True), (["client"], False), (["world", "transactional_db"], False)])
def test_a_test_that_asks_for_a_world_needs_no_django_db_mark(request, world, client, asks, marked):
    """Its database then opens before anything else a test does; a test with only a `client` gets none."""
    added = []
    item = types.SimpleNamespace(fixturenames=asks, _fixtureinfo=request.node._fixtureinfo, add_marker=added.append,
                                 get_closest_marker=lambda name: None)
    machinery.pytest_collection_modifyitems([item])
    assert added == ([pytest.mark.django_db] if marked else [])


class TestAnAutouseFixtureThatAsksForTheWorld:
    @pytest.fixture(autouse=True)
    def renamed_by_hand(self, world):
        User.objects.filter(pk=world["owner"].pk).update(first_name="June")

    @pytest.mark.parametrize("turn", range(2))
    def test_comes_after_it_in_each_test(self, world, extra, turn):
        world["owner"].refresh_from_db()
        assert world["owner"].first_name == "June"
        assert extra["boss"] is world["owner"]


@pytest.fixture(scope="class")
def own_rows(django_db_setup, django_db_blocker):
    with django_db_blocker.unblock():
        outer = transaction.atomic()
        outer.__enter__()
        try:
            yield user_named("jj")   # the shared world's name too: the two may not be there at once
        finally:
            transaction.set_rollback(True)
            outer.__exit__(None, None, None)


def test_a_world_is_open(world):
    """Outside the class below, whose rows stay until its last test and would meet this world's in another order."""
    assert User.objects.count() == 1


class TestAClassWithRowsOfItsOwn:
    """A class-wide fixture that opens its own transaction meets a world open before it, and one opened over it."""

    def test_its_own_rows_are_alone(self, own_rows, db):
        assert User.objects.get() == own_rows

    def test_a_world_over_them(self, own_rows, db, neighbour):
        assert set(User.objects.values_list("username", flat=True)) == {own_rows.username, neighbour.username}


@built_once
def neighbour(db):
    return user_named("neighbour")


def test_after_that_class_nothing_is_left():
    assert User.objects.count() == 0
    assert not transaction.get_connection().needs_rollback
