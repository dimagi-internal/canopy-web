"""What a finding affects and what has to change to fix it are two things (`apps/brain/places.py`): the finding is on the
list of whoever looks after the second, whoever it is about sees that, and nobody reads more than they could."""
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
    """A product of the workspace, run from its own project, with somebody else leading it."""
    keeper = user("keeper")
    member(keeper, w["connect"])
    home = AgentProject.objects.create(agent=w["ada"], ext_id="P8", name="Shop upkeep", handle="shop-upkeep",
                                       workspace=w["connect"], status=AgentProject.ACTIVE, owner_user=keeper)
    p = Product.objects.create(slug="shop", name="Shop", workspace=w["connect"], repos=["acme/shop"], project=home,
                               description="Where orders are taken")
    for key, name, about in (("reports", "Reports", "Weekly exports and the figures in them"),
                             ("sign-in", "Sign-in", "Signing in and passwords")):
        ProductArea.objects.create(product=p, key=key, name=name, description=about)
    return {"product": p, "home": home, "keeper": keeper}


def _found(w, project="water", title="The weekly export stops on a site with no visits", kind="task", **kw):
    BrainRun.objects.update(state=BrainRun.DONE)
    _session(w, w["alice"], w[project])
    return _emit(_run(w, "project-learning", w[project]), title, kind, SAY, **kw)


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
def test_a_product_s_fix_is_on_the_list_of_the_project_it_is_run_from(w, shop, fix_in):
    out = _found(w, fix_in=fix_in)
    assert _listed(w["editor"], shop["home"]) == [out.pk] == _listed(w["editor"], w["water"])
    got = _get(w["editor"], out)["fix_in"]
    assert (got["list"]["handle"], got["said"]) == ("shop-upkeep", False)
    assert got["name"] == ("Shop: Reports" if fix_in == AREA else "shop")


def test_a_project_or_a_specialty_s_skill_can_be_what_has_to_change(w):
    _session(w, w["alice"], w["water"], loads=[(w["tester"], "plan-a-test")])
    run = _run(w, "project-learning", w["water"])
    a = _emit(run, "one", "task", fix_in=f"project:{w['roads'].pk}")
    b = _emit(run, "two", "task", fix_in=f"skill:{w['tester'].pk}/plan-a-test")
    c = _emit(run, "three", "task", fix_in="agent:ada")
    assert _listed(w["editor"], w["roads"]) == [a.pk] and _listed(w["editor"], w["tester"]) == [b.pk]
    assert _get(w["editor"], c)["fix_in"] == {"type": "agent", "object": "agent:ada", "name": "ada", "url": "",
                                              "list": None, "said": False}
    own = _emit(run, "four", "task", fix_in=f"project:{w['water'].pk}")
    assert own.fix_in == "" and _get(w["editor"], own)["fix_in"] is None


@pytest.mark.parametrize("bad", ["area:shop/none", "agent:nobody", "project:999999", "person:1", "nonsense", "skill:1/x"])
def test_a_place_that_is_no_such_thing_is_refused_whole(w, shop, bad):
    _session(w, w["alice"], w["water"])
    with pytest.raises(emit.EmitRefusedError, match="Nothing was written"):
        _emit(_run(w, "project-learning", w["water"]), "t", "task", fix_in=bad)
    assert not BrainOutput.objects.exists()


def test_with_nobody_to_look_after_it_a_finding_stays_where_it_was(w, shop):
    out = _found(w, fix_in=AREA)
    for change in ({"status": AgentProject.DONE}, {"visibility": AgentProject.PERSONAL}, {"learning_people_only": True}):
        AgentProject.objects.filter(pk=shop["home"].pk).update(**change)
        assert places.homes([out]) == {}, change
        assert _get(w["editor"], out)["fix_in"]["list"] is None
        AgentProject.objects.filter(pk=shop["home"].pk).update(
            status=AgentProject.ACTIVE, visibility=AgentProject.WORKSPACE, learning_people_only=False)
    assert places.homes([out])
    Product.objects.update(project=None)
    assert places.homes([out]) == {}


def test_what_a_project_keeps_to_its_people_goes_on_nobody_else_s_list(w, shop):
    out = _found(w, fix_in=AREA)
    AgentProject.objects.filter(pk=w["water"].pk).update(learning_people_only=True)
    assert places.homes([out]) == {}
    assert _listed(shop["keeper"], shop["home"]) == []
    assert _client(shop["keeper"]).get(f"{OUTPUTS}{out.pk}").status_code == 404
    group = LearningGroup.objects.create(workspace=w["connect"], handle="both", name="Both", created_by=w["jj"])
    for p in ("water", "roads"):
        LearningGroupMember.objects.create(group=group, project=w[p])
    BrainOutput.objects.filter(pk=out.pk).update(subject_type="group", subject=str(group.pk))
    out.refresh_from_db()
    assert places.homes([out]) == {}
    AgentProject.objects.filter(pk=w["water"].pk).update(learning_people_only=False)
    assert places.homes([out]) == {out.pk: shop["home"]}


def test_its_task_goes_on_the_list_it_is_on(w, shop):
    out = _found(w, fix_in=AREA)
    task = to_task.file(out, by=w["editor"])
    assert task.project_id == shop["home"].pk
    assert _get(w["editor"], out)["task"]["key"] == task.key
    Product.objects.update(project=None)
    assert _get(w["editor"], out)["task"] is None                   # neither its subject's nor its home's any more


def test_its_question_is_put_to_whoever_leads_the_project_that_fixes_it(w, shop):
    out = _found(w)
    assert attention.asked(out, {}) == w["editor"].pk
    out = places.put(out, AREA, by=w["jj"])
    assert attention.asked(out, {}) == shop["keeper"].pk


# ---- who says so --------------------------------------------------------------------------------------------------

def test_somebody_says_where_it_belongs_and_no_run_changes_it(w, shop):
    out = _found(w, key="k")
    r = _post(w["editor"], out, "home", fix_in=AREA, why="it is the export's own code")
    assert r.status_code == 200, r.content
    assert r.json()["fix_in"]["list"]["handle"] == "shop-upkeep" and r.json()["fix_in"]["said"] is True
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


# ---- the project a product is run from ----------------------------------------------------------------------------

def test_a_product_is_run_from_an_open_project_of_its_own_workspace(w, shop):
    p, c = shop["product"], _client(w["jj"])
    at = "/api/products/shop"
    assert products.edit_product(p, project="").project is None
    r = c.patch(at, {"project": "shop-upkeep"}, content_type="application/json")
    assert r.status_code == 200, r.content
    assert c.get(f"{at}/problems").json()["project"] == {"handle": "shop-upkeep", "name": "Shop upkeep"}
    assert c.patch(at, {"project": "nowhere"}, content_type="application/json").status_code == 422
    AgentProject.objects.filter(pk=w["roads"].pk).update(visibility=AgentProject.PERSONAL)
    assert c.patch(at, {"project": "roads"}, content_type="application/json").status_code == 422
    assert _client(w["editor"]).patch(at, {"project": ""}, content_type="application/json").status_code == 403

