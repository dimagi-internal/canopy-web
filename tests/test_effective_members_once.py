"""`effective_memberships` is read once per workspace per request, and sees a write made inside it."""
import pytest

pytestmark = pytest.mark.django_db


def test_a_request_reads_a_workspaces_effective_members_once_and_sees_its_own_writes():
    """`effective_memberships` is asked of one workspace from several legs of a session read
    (`audience`: its members, the agent's owners; `Agent.admin_user_ids`). Inside a request
    scope it is read once (prod: 8 membership and 5 workspace reads on one detail), and a
    write to the members in the same scope is seen at once."""
    from django.contrib.auth import get_user_model
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from apps.workspaces import request_memo
    from apps.workspaces import services as wsvc
    from apps.workspaces.models import Workspace, WorkspaceMembership

    users = get_user_model().objects
    jj = users.create_user(username="eff-jj", email="effjj@x.org")
    top = Workspace.objects.create(slug="eff-top", display_name="T", created_by=jj)
    mid = Workspace.objects.create(slug="eff-mid", display_name="M", created_by=jj, parent=top)
    WorkspaceMembership.objects.create(workspace=top, user=jj, role=WorkspaceMembership.OWNER)
    ed = users.create_user(username="eff-ed", email="effed@x.org")
    WorkspaceMembership.objects.create(workspace=mid, user=ed, role=WorkspaceMembership.EDITOR)
    outside = {m.user_id: m.role for m in wsvc.effective_memberships("eff-mid")}
    with request_memo.scope():
        with CaptureQueriesContext(connection) as ctx:
            first = {m.user_id: m.role for m in wsvc.effective_memberships("eff-mid")}
            reads = len(ctx.captured_queries)
            assert wsvc.member_user_ids("eff-mid") == set(first)
            assert wsvc.owner_user_ids(mid) == {jj.pk}
            assert len(ctx.captured_queries) == reads, [q["sql"][:80] for q in ctx.captured_queries[reads:]]
        assert first == outside == {jj.pk: WorkspaceMembership.OWNER, ed.pk: WorkspaceMembership.EDITOR}
        late = users.create_user(username="eff-late", email="efflate@x.org")
        WorkspaceMembership.objects.create(workspace=mid, user=late, role=WorkspaceMembership.VIEWER)
        assert late.pk in wsvc.member_user_ids("eff-mid")
    with pytest.raises(Workspace.DoesNotExist):
        wsvc.effective_memberships("eff-none")
