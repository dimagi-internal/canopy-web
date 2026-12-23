"""Kind: run an app's job (`jobs.py`), with what it may use while it runs.

Filed only by the app's own action (`jobs.request`). What it unlocks (AWS roles, a project's locked
vault) is more than the app's roles say, so the bar is an owner of the workspace or a superuser, with a
passkey; never an agent. The person who pressed Start may approve it when they are an owner: the passkey is
the deliberate second step, not a second person.
"""
from __future__ import annotations

from apps.agents.credentials import workspace_vaults
from apps.agents.models import Agent, VaultSecret
from apps.approvals.kinds import Described, ExecError, Kind, KindError, register
from apps.approvals.kinds.agent_aws_role import duration_words, is_agent_login
from apps.common.schemas import StrictModel
from apps.workspaces import permissions as perms

SLUG = "app.job"


class Params(StrictModel):
    run: int


def _run(pk: int):
    from .models import AppJobRun  # noqa: PLC0415 — loaded from AppConfig.ready's import chain

    run = (AppJobRun.objects.select_related("installation__workspace", "record", "requested_by")
           .filter(pk=pk).first())
    if run is None:
        raise KindError(f"there is no app job run {pk}")
    return run


@register
class AppJob(Kind):
    slug = SLUG
    label = "Run an app's job"
    params_model = Params
    needs = "an owner of the app's workspace, or a canopy superuser who is a member of it, with a passkey confirmation"
    does = ("Runs the job the app names, on a canopy machine with no AI model, and lets that job alone use the "
            "AWS roles and the locked vault named here until it ends.")
    step_up = True
    own_route = True

    def describe(self, p: Params) -> Described:
        from . import jobs, services  # noqa: PLC0415 — both import approvals, which holds this registry

        run = _run(p.run)
        inst, spec = run.installation, run.spec
        lasts = duration_words(run.minutes)
        what = services.fill(spec["summary"], run.record.data if run.record else {})
        plan = [f"The app {inst.name} says this is for: {what}",
                f"canopy runs the job {spec['job']} from the main branch of {spec['repo']}, as {spec['agent']}, "
                f"on a cloud machine with no AI model, for up to {lasts} from your approval"]
        app = f"{inst.workspace_id}/{inst.key}"
        for names, until in ((spec["aws"]["while_approved"], f"for {lasts}"),
                             (spec["aws"]["until_done"],
                              f"until it has cleared up, at most {jobs.CLEANUP_HOURS} hours after that")):
            for name in names:
                entry = jobs.aws_role(name, app=app, repo=spec["repo"], job=spec["job"]) or {}
                plan.append(f"It may use the AWS role {name} {until}: {entry.get('summary') or 'no longer available'}")
        if spec["vault_project"]:
            agent = Agent.objects.filter(slug=spec["agent"], workspace_id=inst.workspace_id).first()
            vaults = jobs._vaults(inst.workspace_id, spec["vault_project"], agent) if agent else []
            names = sorted(VaultSecret.objects.filter(vault__in=vaults).values_list("name", flat=True))
            plan.append(f"It opens the locked vault of the project {spec['vault_project']} until it has cleared up: "
                        + (", ".join(names) if names else "nothing is saved there yet"))
        plan += ["Stop in the app ends it early", "Approving needs your passkey"]
        return Described(workspace=inst.workspace_id, title=f"{inst.name}: {what} for {lasts}"[:300],
                         summary=f"{what}, for {lasts} from your approval.", plan=plan,
                         scopes=[f"workspace:{inst.workspace_id}", f"app:{app}"])

    def may_approve(self, user, p: Params, d: Described) -> bool:
        if not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", True):
            return False
        return not is_agent_login(user) and (bool(user.is_superuser) or perms.can(user, d.workspace, perms.OWN))

    def lapsed(self, p: Params) -> str | None:
        from . import jobs  # noqa: PLC0415 — as above

        run = _run(p.run)
        if run.status != run.WAITING:
            return "it is no longer waiting"
        return None if jobs.wanted(run, run.record) else "it was cancelled in the app"

    def execute(self, user, p: Params, request) -> dict:
        from . import jobs  # noqa: PLC0415 — as above

        try:
            run = jobs.approve(p.run, request.pk, user)
        except jobs.JobRefused as exc:
            raise ExecError(str(exc)) from exc
        return {"run": run.pk, "turn": str(run.turn_id or ""), "access_until": run.access_until.isoformat()}

    def closed(self, p: Params, request) -> None:
        from . import jobs  # noqa: PLC0415 — as above

        jobs.closed(p.run)


def register_vaults() -> None:
    from . import jobs  # noqa: PLC0415 — models: the app registry is not ready at module load

    workspace_vaults.on_job_vaults(jobs.vaults_for_turn)
