"""What a finding affects and what has to change to fix it are two things (`apps/brain/places.py`): the finding is on the
list of the second, owned or not, whoever it is about sees that, and nobody reads more than they could."""
from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone

from apps.agents.models import AgentProject
from apps.brain import attention, emit, findings, places, to_task
from apps.brain.models import BrainOutput, BrainRun, KnowledgeAssertion, LearningGroup, LearningGroupMember
from apps.products import services as products
from apps.products.models import Product, ProductArea
from apps.workspaces.models import Workspace
from apps.workspaces.models import WorkspaceMembership as M
from tests.fixtures.accounts import logged_in as _client
from tests.fixtures.brain_world import member, user
from tests.test_brain_shared_findings import OUTPUTS, SAY, _emit, _get, _listed, _post, _run, _session
from tests.test_brain_shared_findings import w as world

w = world                                                           # the fixture, under the name the helpers know

pytestmark = pytest.mark.django_db
AREA, REPO = "area:shop/reports", "repo:shop"


@pytest.fixture
def shop(w):
    """A product of the workspace, which nobody owns, and somebody who could."""
    keeper = user("keeper")
    member(keeper, w["connect"])
    p = Product.objects.create(slug="shop", name="Shop", workspace=w["connect"], repos=["acme/shop"],
                               description="Where orders are taken")
    for key, name, about in (("reports", "Reports", "Weekly exports and the figures in them"),
                             ("sign-in", "Sign-in", "Signing in and passwords")):
        ProductArea.objects.create(product=p, key=key, name=name, description=about)
    return {"product": p, "keeper": keeper}


def _found(w, project="water", title="The weekly export stops on a site with no visits", kind="task", **kw):
    BrainRun.objects.update(state=BrainRun.DONE)
    _session(w, w["alice"], w[project])
    return _emit(_run(w, "project-learning", w[project]), title, kind, SAY, **kw)


def _on(who, thing, ws="connect"):
    r = _client(who).get(f"/api/w/{ws}/brain/outputs/", {"on": thing})
    assert r.status_code == 200, r.content
    return sorted(o["id"] for o in r.json())


# ---- the shortlist ------------------------------------------------------------------------------------------------

def test_the_shortlist_puts_the_right_place_first_and_holds_every_kind(w, shop):
    _session(w, w["alice"], w["water"], loads=[(w["tester"], "plan-a-test")])
    run = _run(w, "project-learning", w["water"])
    _emit(run, "t", "task")
    got = [p.object for p in places.near(run, "the weekly export leaves a site's figures out of the report")]
    assert set(got[:2]) == {AREA, REPO}
    objects = {p.object for p in places.near(run, "shop roads tester plan ada sign-in", limit=50)}
    assert objects >= {REPO, "area:shop/sign-in", f"project:{w['roads'].pk}", "agent:ada", f"skill:{w['tester'].pk}/plan-a-test"}
    assert f"project:{w['water'].pk}" not in objects                # its own subject is not somewhere else
    assert places.near(run, "zebra crossing", limit=5) == [] or all(p.touched for p in places.near(run, "zebra crossing"))


def test_within_a_product_every_live_area_is_listed_and_the_shortlist_is_short(w, shop):
    run = _run(w, "project-learning", w["water"])
    for n in range(30):
        ProductArea.objects.create(product=shop["product"], key=f"part-{n}", name=f"Export part {n}")
    ProductArea.objects.create(product=shop["product"], key="gone", name="Export gone", status=ProductArea.RETIRED)
    assert len(places.near(run, "export")) == places.SHORTLIST
    inside = [p.object for p in places.near(run, "passwords", within="shop")]
    assert len(inside) == 32 and inside[0] == "area:shop/sign-in" and "area:shop/gone" not in inside


def test_the_shortlist_names_nothing_a_run_may_not_name(w, shop):
    AgentProject.objects.filter(pk=w["roads"].pk).update(learning_people_only=True)
    AgentProject.objects.filter(pk=w["tester"].pk).update(visibility=AgentProject.PERSONAL)
    other = Workspace.objects.create(slug="acme", display_name="Acme", created_by=w["jj"])
    Product.objects.create(slug="till", name="Till", workspace=other, repos=["till"], description="export report")
    objects = {p.object for p in places.near(_run(w, "project-learning", w["water"]), "roads tester till export report", limit=50)}
    assert objects.isdisjoint({f"project:{w['roads'].pk}", f"project:{w['tester'].pk}", "repo:till"})


# ---- whose list it is on ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("fix_in", [AREA, REPO, "repo:acme/Shop.git"])
def test_a_product_s_fix_is_on_the_product_s_list_though_nobody_owns_it(w, shop, fix_in):
    out = _found(w, fix_in=fix_in)
    assert _on(w["editor"], "product:shop") == [out.pk] == _listed(w["editor"], w["water"])
    got = _get(w["editor"], out)["fix_in"]
    assert got["list"] == {"object": "product:shop", "workspace": "connect", "name": "Shop", "url": "/w/connect/products/shop"}
    assert (got["said"], got["url"]) == (False, "/w/connect/products/shop")
    assert got["name"] == ("Shop: Reports" if fix_in == AREA else "shop")


@pytest.mark.parametrize("thing", ["product:shop", AREA, REPO, "agent:ada", "project"])
def test_anything_lists_what_has_to_change_in_it_what_names_it_and_nothing_else(w, shop, thing):
    thing = f"project:{w['roads'].pk}" if thing == "project" else thing
    named = AREA if thing == "product:shop" else thing
    _session(w, w["alice"], w["water"])
    run = _run(w, "project-learning", w["water"])
    fixed, other = _emit(run, "fixed there", "task", fix_in=named), _emit(run, "another", "task", fix_in="area:shop/sign-in")
    names = _emit(run, "names it", "task", SAY)
    BrainOutput.objects.filter(pk=names.pk).update(body={"facts": [{"predicate": "about", "object": named}]})
    assert _on(w["editor"], thing) == sorted([fixed.pk, names.pk] + [other.pk] * (thing == "product:shop"))


def test_an_agent_lists_what_is_about_it_to_those_who_may_read_that(w):
    out = BrainOutput.objects.create(
        capability=_run(w, "system-learning").capability, workspace=w["connect"], kind="finding", title="t", key="k",
        subject_type="agent", subject=str(w["ada"].pk), body={"fix_belongs": {"repo": "acme/Shop", "agent": "ada"}})
    assert _on(w["jj"], "agent:ada") == _on(w["jj"], "repo:shop") == [out.pk]
    assert _on(w["editor"], "agent:ada") == []


@pytest.mark.parametrize("thing", ["product:none", "agent:nobody", "project:999999", "person:1", "nonsense", "repo:", "area:till/x"])
def test_a_thing_the_reader_may_not_open_is_refused(w, shop, thing):
    other = Workspace.objects.create(slug="acme", display_name="Acme", created_by=w["jj"])
    Product.objects.create(slug="till", name="Till", workspace=other)
    assert _client(w["editor"]).get("/api/w/connect/brain/outputs/", {"on": thing}).status_code == 422


def test_a_project_or_a_specialty_s_skill_can_be_what_has_to_change(w):
    _session(w, w["alice"], w["water"], loads=[(w["tester"], "plan-a-test")])
    run = _run(w, "project-learning", w["water"])
    a = _emit(run, "one", "task", fix_in=f"project:{w['roads'].pk}")
    b = _emit(run, "two", "task", fix_in=f"skill:{w['tester'].pk}/plan-a-test")
    c = _emit(run, "three", "task", fix_in="agent:ada")
    assert _listed(w["editor"], w["roads"]) == [a.pk] and _listed(w["editor"], w["tester"]) == [b.pk]
    assert _get(w["editor"], c)["fix_in"] == {"type": "agent", "object": "agent:ada", "name": "ada", "url": "/w/connect/agents/ada",
                                              "list": {"object": "agent:ada", "workspace": "connect", "name": w["ada"].display_name,
                                                       "url": "/w/connect/agents/ada"}, "said": False}
    own = _emit(run, "four", "task", fix_in=f"project:{w['water'].pk}")
    assert own.fix_in == "" and _get(w["editor"], own)["fix_in"] is None


@pytest.mark.parametrize("bad", ["area:shop/none", "agent:nobody", "project:999999", "person:1", "nonsense", "skill:1/x"])
def test_a_place_that_is_no_such_thing_is_refused_whole(w, shop, bad):
    _session(w, w["alice"], w["water"])
    with pytest.raises(emit.EmitRefusedError, match="Nothing was written"):
        _emit(_run(w, "project-learning", w["water"]), "t", "task", fix_in=bad)
    assert not BrainOutput.objects.exists()


def test_what_is_not_open_to_everyone_there_takes_nothing_off_a_list(w, shop):
    out = _found(w, fix_in=f"project:{w['roads'].pk}")
    roads = AgentProject.objects.filter(pk=w["roads"].pk)
    for change in ({"status": AgentProject.DONE}, {"visibility": AgentProject.PERSONAL}, {"learning_people_only": True}):
        roads.update(**change)
        assert places.homes([out]) == {}, change
        roads.update(status=AgentProject.ACTIVE, visibility=AgentProject.WORKSPACE, learning_people_only=False)
    assert places.homes([out])[out.pk].project == w["roads"]


def test_a_product_of_another_workspace_lists_it_and_leaves_it_where_it_was(w, shop):
    out = _found(w, fix_in=AREA)
    below = Workspace.objects.create(slug="shops", display_name="Shops", created_by=w["jj"], parent=w["connect"])
    member(w["editor"], below)
    Product.objects.update(workspace=below)
    assert places.homes([out]) == {}
    assert _get(w["editor"], out)["fix_in"]["list"] is None and _on(w["editor"], "product:shop") == [out.pk]


def test_what_a_project_keeps_to_its_people_goes_on_nobody_else_s_list(w, shop):
    out = _found(w, fix_in=AREA)
    AgentProject.objects.filter(pk=w["water"].pk).update(learning_people_only=True)
    assert places.homes([out]) == {}
    assert _on(shop["keeper"], "product:shop") == []
    assert _client(shop["keeper"]).get(f"{OUTPUTS}{out.pk}").status_code == 404
    group = LearningGroup.objects.create(workspace=w["connect"], handle="both", name="Both", created_by=w["jj"])
    for p in ("water", "roads"):
        LearningGroupMember.objects.create(group=group, project=w[p])
    BrainOutput.objects.filter(pk=out.pk).update(subject_type="group", subject=str(group.pk))
    out.refresh_from_db()
    assert places.homes([out]) == {}
    AgentProject.objects.filter(pk=w["water"].pk).update(learning_people_only=False)
    assert places.homes([out])[out.pk].object == "product:shop"


def test_its_task_goes_on_the_list_it_is_on_where_that_is_a_project_s(w, shop):
    out = _found(w, fix_in=f"project:{w['roads'].pk}")
    task = to_task.file(out, by=w["editor"])
    assert task.project_id == w["roads"].pk
    assert _get(w["editor"], out)["task"]["key"] == task.key
    out = places.put(out, AREA, by=w["jj"])
    assert _get(w["editor"], out)["task"] is None                   # neither its subject's nor its home's any more
    other = _found(w, title="two", fix_in=AREA)                     # a product has no task list
    assert _get(w["editor"], other)["may_add_task"] is False
    with pytest.raises(to_task.NotATaskError):
        to_task.file(other, by=w["editor"])


def test_its_question_is_put_to_whoever_owns_what_has_to_change_or_to_nobody(w, shop):
    out = _found(w)
    assert attention.asked(out, {}) == w["editor"].pk
    out = places.put(out, AREA, by=w["jj"])
    assert attention.asked(out, {}) is None
    products.edit_product(shop["product"], owner=shop["keeper"].email)
    assert attention.asked(out, {}) == shop["keeper"].pk
    assert attention.asked(places.put(out, "agent:ada", by=w["jj"]), {}) == w["ada"].owner_id


# ---- who says so --------------------------------------------------------------------------------------------------

def test_somebody_says_where_it_belongs_and_no_run_changes_it(w, shop):
    out = _found(w, key="k")
    r = _post(w["editor"], out, "home", fix_in=AREA, why="it is the export's own code")
    assert r.status_code == 200, r.content
    assert r.json()["fix_in"]["list"]["object"] == "product:shop" and r.json()["fix_in"]["said"] is True
    assert _post(w["editor"], out, "home", fix_in="").json()["fix_in"] is None
    again = _found(w, title="again", key="k", fix_in=AREA)
    assert again.pk == out.pk and again.title == "again" and again.fix_in == ""
    assert _post(w["editor"], out, "home", fix_in="area:shop/none").status_code == 422
    stranger = user("stranger")
    member(stranger, Workspace.objects.create(slug="acme", display_name="Acme", created_by=w["jj"]), M.OWNER)
    assert _post(stranger, out, "home", fix_in=AREA).status_code == 404


def test_a_later_run_says_it_first_or_better_and_a_merge_is_undone_whole(w, shop):
    a = _found(w, key="k")
    assert _found(w, title="again", key="k", fix_in=REPO).fix_in == REPO
    assert _found(w, title="and again", key="k", fix_in=AREA).fix_in == AREA
    BrainRun.objects.update(state=BrainRun.DONE)
    b = _emit(_run(w, "team-learning", w["water"]), "two", "risk", SAY)
    a.refresh_from_db()
    kept = findings.merge(b, a, by=w["jj"])
    assert kept.fix_in == AREA
    assert findings.split(kept, a, by=w["jj"]).fix_in == ""


def test_only_a_project_s_finding_has_a_list(w, shop):
    _session(w, w["alice"], w["water"])
    out = _emit(_run(w, "system-learning"), "t", "finding", judged={
        "confidence": .8, "basis": "seen", "stakes": "low", "route": "digest",
        "prediction": {"claim": "it stops", "check_by": (timezone.now() + timedelta(days=30)).date().isoformat()}}, fix_in=REPO)
    assert places.homes([out]) == {}
    assert _post(w["jj"], out, "home", fix_in=AREA).status_code == 422


def test_the_graph_holds_where_it_belongs(w, shop, django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks(execute=True):
        out = _found(w, kind="risk", fix_in=AREA)

    def held():
        return set(KnowledgeAssertion.objects.filter(origin=f"output:{out.pk}", predicate="belongs_to", superseded_at__isnull=True)
                   .values_list("object__type", "object__key", "basis"))
    assert held() == {("area", "shop/reports", KnowledgeAssertion.INFERRED)}
    with django_capture_on_commit_callbacks(execute=True):
        places.put(out, f"project:{w['roads'].pk}", by=w["jj"])
    assert held() == {("project", str(w["roads"].pk), KnowledgeAssertion.ATTESTED)}


# ---- the same problem, found about two projects -------------------------------------------------------------------

def test_two_projects_findings_of_one_problem_name_each_other_and_stay_two(w, shop):
    a = _found(w, fix_in=AREA)
    b = _found(w, "roads", title="Weekly export stops when a site has no visits", fix_in=REPO)
    c = _found(w, "roads", title="Passwords expire too early", fix_in=REPO)
    BrainOutput.objects.filter(pk=c.pk).update(body={"summary": "People sign in twice a day"})
    assert _get(w["editor"], a)["also_found"] == [{"id": b.pk, "title": b.title, "about": "Roads"}]
    assert [x["id"] for x in _get(w["editor"], b)["also_found"]] == [a.pk]
    assert _get(w["editor"], c)["also_found"] == []
    a.refresh_from_db()
    assert a.status == "open" and a.merged_into_id is None
    AgentProject.objects.filter(pk=w["roads"].pk).update(visibility=AgentProject.PERSONAL, owner_user=w["jj"])
    assert _get(w["editor"], a)["also_found"] == []                 # told only of what they read


# ---- who owns a product ------------------------------------------------------------------------------------------

def test_a_product_is_owned_by_a_member_of_its_workspace_or_by_nobody(w, shop):
    c, at, keeper = _client(w["jj"]), "/api/products/shop", shop["keeper"].email

    def say(owner, who=c):
        return who.patch(at, {"owner": owner}, content_type="application/json").status_code
    assert c.get(f"{at}/problems").json()["owner"] == ""
    assert say(keeper) == 200 and c.get(f"{at}/problems").json()["owner"] == keeper
    assert say(user("stranger").email) == 422 == say("nobody@example.com")
    assert say("", _client(w["editor"])) == 403
    assert say("") == 200 and c.get(f"{at}/problems").json()["owner"] == ""
