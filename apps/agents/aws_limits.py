"""What an agent's AWS keys may do, when its request named the AWS actions it will call.

`limits_for` turns the actions a request names into its limits, stored on the request (`AgentAwsRoleRequest.limits`)
and read by the approver; `session_policy` turns those stored limits into the STS session policy, for every signer
(`aws_sealed.sts_request`). A session policy only takes rights away: the keys can do what the role allows AND the policy
lists. No limits, no policy: the keys then carry the whole role.

What each action is limited to:
* the ARNs its `on` gives (or an EC2 instance id, whose ARN is certain): AWS refuses it on anything else;
* a name, or nothing: the action is allowed on anything (`Resource: *`), because a name does not say which ARN AWS checks;
* an action AWS cannot limit to one thing (most Describe and List calls): anything, whatever `on` says.
`exact` says which, and the approver and the asker both read it. Which things an action can be limited to is
`aws_actions.json`, from AWS's reference (`scripts/refresh_aws_actions.py`): ARNs that would make AWS refuse the approved
call itself are refused here, before anybody is asked.
"""
from __future__ import annotations

import difflib
import json
import re
import unicodedata
from fnmatch import fnmatchcase
from functools import lru_cache
from pathlib import Path

from . import aws_grants

#: AWS's limit for a session policy, in characters. AWS packs it with the session's tags too, and that may still be
#: too large (`PackedPolicyTooLarge`): the signer then makes no keys.
MAX_POLICY = 2048

_BETWEEN = re.compile(r"[\s,;()\[\]{}<>'\"`]+")
#: One ARN, its service named outright. No `${`: IAM reads that as a variable, not as text. No address in it, and no
#: longer than a person can read past.
_ARN = re.compile(r"(?=.{1,400}$)arn:aws:[a-z0-9-]+:[a-z0-9*?-]*:(?:[0-9*?]*|aws):(?!.*(?:\$\{|://))[!-~]+", re.ASCII)
_INSTANCE_ID = re.compile(r"i-[0-9a-f]{8,17}")
_INSTANCE = "arn:aws:ec2:*:*:instance/*"

#: Actions that need one of these kinds, though AWS's reference marks none as required.
_ONE_OF = {"ssm:SendCommand": ("instance", "managed-instance"),
           "ssm:StartSession": ("instance", "managed-instance", "task")}
#: What AWS checks too, though its reference does not say so: a launch from most images makes a volume.
_ALSO = {"ec2:RunInstances": ("volume",)}
#: Kinds of which a call has one: AWS's reference marks each as required, one row per kind.
_ALTERNATIVES = {"dynamodb": ({"stream", "table"},), "iam": ({"group", "policy", "role", "user"},),
                 "route53": ({"healthcheck", "healthchecksource", "hostedzone"},), "ssm": ({"instance", "managed-instance"},),
                 "rds": ({"cluster", "db"},),
                 "elasticloadbalancing": tuple({f"{kind}/{of}" for of in ("app", "net", "gwy")} for kind in (
                     "listener", "listener-rule"))}
#: Kinds marked as required that AWS checks only when the call makes one.
_NOT_ALWAYS = {"rds:DeleteDBCluster": ("cluster-snapshot",)}
#: API calls AWS checks under another name, where its reference lists several and the likely one is not first.
_CHECKED_AS = {"s3:ListObjects": "s3:ListBucket", "s3:ListObjectsV2": "s3:ListBucket", "s3:DeleteObjects": "s3:DeleteObject",
               "s3:HeadObject": "s3:GetObject", "s3:CopyObject": "s3:GetObject and s3:PutObject"}
#: Calls that may hand a role over by AWS's reference, but usually do not. Stacks have their own rule (`check_stacks`).
_SELDOM_A_ROLE = ("*:Remove*", "cloudformation:*", "rds:Create*", "rds:Modify*", "rds:Restore*", "secretsmanager:*", "sns:*",
                  "ssm:SendCommand", "ssm:*Document", "ssm:UpdateServiceSetting")
#: What a call needs of the key its data is under, when that is a customer-managed KMS key. AWS's reference does not say.
_KEY_NEEDS = {**dict.fromkeys(("secretsmanager:GetSecretValue", "secretsmanager:BatchGetSecretValue", "s3:GetObject",
                               "s3:GetObjectVersion", "ssm:GetParameter", "ssm:GetParameters", "ssm:GetParametersByPath",
                               "ssm:GetParameterHistory"), ("kms:Decrypt",)),
              **dict.fromkeys(("secretsmanager:CreateSecret", "secretsmanager:PutSecretValue", "secretsmanager:UpdateSecret",
                               "s3:PutObject"), ("kms:GenerateDataKey", "kms:Decrypt")),
              "ssm:PutParameter": ("kms:Encrypt", "kms:GenerateDataKey")}
#: Calls that make CloudFormation change a stack's resources, with the caller's keys unless the stack has its own role.
_STACK_CHANGES = tuple(f"cloudformation:{call}" for call in ("CreateStack", "UpdateStack", "DeleteStack", "ExecuteChangeSet",
                                                             "RollbackStack", "ContinueUpdateRollback"))
#: Every call after which CloudFormation acts, with a role of the stack's own when it has one. That role is not the keys',
#: so no session policy reaches it.
_CLOUDFORMATION_ACTS = (*_STACK_CHANGES, *(f"cloudformation:{call}" for call in (
    "CancelUpdateStack", "ExecuteStackRefactor", "CreateStackInstances", "UpdateStackInstances", "DeleteStackInstances",
    "UpdateStackSet")))
#: What else some calls usually need: (any of these calls, what, when).
_USUALLY_TOO = (
    (("ssm:SendCommand",), ("ssm:GetCommandInvocation",), "to read what the command printed"),
    (("rds:CreateDBSnapshot", "rds:CreateDBClusterSnapshot", "rds:CopyDBSnapshot", "rds:CopyDBClusterSnapshot"),
     ("rds:AddTagsToResource",), "on the snapshot, when it is given tags"))
#: Calls whose effect ends with what they are called on. Any other may set something off (a command, a task, a role) that
#: has its own rights and not these limits, so the approver is told, an action canopy does not know included.
_READS = tuple(f"*:{verb}*" for verb in ("Get", "BatchGet", "List", "Describe", "Head", "Lookup", "Filter", "Search", "Query",
                                         "Scan", "Select", "View", "StartQuery", "StopQuery"))
_CONTAINED = (*_READS, "*:Stop*", "*:Terminate*", "*:Delete*", "*:Reboot*", "*:Cancel*", "*:Untag*",
              "logs:Create*", "logs:Put*Events", "logs:PutRetentionPolicy", "logs:Tag*", "rds:CreateDB*Snapshot",
              "secretsmanager:CreateSecret", "secretsmanager:PutSecretValue", "secretsmanager:TagResource",
              "secretsmanager:UpdateSecret")
#: Not contained, whatever the line above says: a secret or a login that opens something else, or who may do what.
_NOT_CONTAINED = ("secretsmanager:GetSecretValue", "secretsmanager:BatchGetSecretValue", "ssm:GetParameter*", "*:Get*Token",
                  "*:Get*Credential*", "*:Get*Password*", "*:Get*AccessDetails*", "lambda:GetFunction*", "iam:Delete*", "*:*Policy",
                  *_CLOUDFORMATION_ACTS)
_NOT_POLICY = ("*:Get*Policy", "*:List*Policy", "*:Describe*Policy", "logs:*RetentionPolicy")


class LimitError(ValueError):
    """A request whose limits cannot be made. `error` is the refusal's code; the message says what to do."""

    def __init__(self, error: str, message: str):
        super().__init__(message)
        self.error = error


@lru_cache(maxsize=1)
def _reference() -> dict:
    return json.loads(Path(__file__).with_name("aws_actions.json").read_text(encoding="utf-8"))


def _known(action: str) -> tuple[str, dict[str, bool] | None, dict[str, str]]:
    """(the action as AWS spells it, the kinds of thing it can be limited to and whether AWS always checks each, the ARN
    of each kind). The kinds are None for an action the reference does not have."""
    service, name = action.split(":", 1)
    service = service.lower()
    entry = _reference().get(service)
    if entry is None:
        return f"{service}:{name}", None, {}
    spelled = next((each for each in entry["actions"] if each.lower() == name.lower()), None)
    if spelled is None:
        if newer := next((each for each in entry["newer"] if each.lower() == name.lower()), None):
            return f"{service}:{newer}", None, {}
        raise LimitError("no_such_action", _no_such_action(service, name, entry))
    kinds = {kind.rstrip("!"): kind.endswith("!") for kind in entry["actions"][spelled].split()}
    return f"{service}:{spelled}", kinds, {kind: arn for kind, arn in entry["arns"].items() if kind in kinds}


def _no_such_action(service: str, name: str, entry: dict) -> str:
    call = next((each for each in entry["calls"] if each.lower() == name.lower()), "")
    checked = [f"{service}:{each}" for each in entry["calls"].get(call, "").split()[:3]]
    if instead := _CHECKED_AS.get(f"{service}:{call}") or " or ".join(checked):
        return f"{service}:{call} is an API call, not an action: AWS checks it as {instead}. Name that."
    by_lower = {each.lower(): each for each in (*entry["actions"], *entry["newer"])}
    near = [f"{service}:{by_lower[each]}" for each in difflib.get_close_matches(name.lower(), by_lower, 3, 0.75)]
    return (f"AWS has no action {service}:{name}" + (f". Did you mean {' or '.join(near)}?" if near else
            ", so it would allow nothing. Look its name up in AWS's Service Authorization Reference."))


def _overlap(a: str, b: str) -> bool:
    """Can one ARN match both patterns (`*` anything, `?` one character)?"""
    reach = {0}
    for i in range(len(a) + 1):
        for j in range(len(b)):                       # `*` in b may stand for nothing
            if j in reach and b[j] == "*":
                reach.add(j + 1)
        if i == len(a):
            return len(b) in reach
        if a[i] == "*":
            reach = {k for j in reach for k in range(j, len(b) + 1)}
            continue
        reach = {k for j in reach if j < len(b) for k in ((j,) if b[j] == "*" else (j + 1,))
                 if b[j] in ("*", "?") or a[i] in ("?", b[j])}
    return False


def _is_a(arn: str, shape: str) -> bool:
    if shape == "arn:aws:s3:::*" and "/" in arn:
        return False                                  # an object is not its bucket
    return any(all(_overlap(one, other) for one, other in zip(each.split(":", 5), shape.split(":", 5), strict=True))
               for each in _as_aws_checks(arn))


def _as_aws_checks(arn: str) -> list[str]:
    """`arn`, and the longer ARN of that same thing where AWS checks the call against that one."""
    service, rest = arn.split(":", 5)[2], arn.split(":", 5)[5]
    if service == "secretsmanager" and rest.startswith("secret:") and not rest.endswith("*"):
        return [arn, arn + "-??????"]                 # AWS ends a secret's ARN with six characters of its own
    if service == "logs" and re.fullmatch(r"log-group:[^:]*[^:*]", rest):
        return [arn, arn + ":*"]
    if service == "ecs" and re.fullmatch(r"task-definition/[^:]*[^:*]", rest):
        return [arn, arn + ":*"]                      # the revision
    return [arn]


def _shapes(arns: dict[str, str], kinds) -> str:
    return "; ".join(f"{kind} ({arns[kind]})" for kind in kinds)


_ODD_KEY = (" If an object's key has a space, a bracket, a comma, a quote or an accented letter, put ? in its place: ? stands "
            "for any one character.")
_OR_A_NAME = ("Or say it by name, with no ARN: the keys are then limited to the action but not to one target, and the "
              "approver reads that")


def _alternatives(action: str) -> tuple[set[str], ...]:
    return _ALTERNATIVES.get(action.split(":")[0], ())


def _limit(action: str, on: str) -> dict:
    action, kinds, arns = _known(action)
    on = on.strip()
    out = {"action": action, "on": on, "resources": ["*"], "exact": False}
    if kinds == {}:
        return out | {"no_target": True}
    if kinds is None:
        out["unknown"] = True
    words = [word for word in _BETWEEN.split(on) if word]
    if any(_INSTANCE_ID.fullmatch(word.lower()) for word in words) and _INSTANCE in arns.values():
        # Certain: an instance's id is its own in every region, and the keys reach only the role's account.
        words = [_INSTANCE[:-1] + word.lower() if _INSTANCE_ID.fullmatch(word.lower()) else word for word in words]
    given = [word for word in words if word.lower().startswith("arn:")]
    if not given:
        return out
    odd = _ODD_KEY if any(arn.startswith("arn:aws:s3:") for arn in given) else ""
    if len(given) != len(words):
        raise LimitError("on_is_mixed", f"{action}: give only ARNs, one or several with commas, and nothing else beside them."
                                        f"{odd} {_OR_A_NAME}.")
    if bad := next((arn for arn in given if not _ARN.fullmatch(arn)), None):
        raise LimitError("not_an_arn", f"{action}: {bad[:200]} is not a whole ARN (arn:aws:<service>:<region>:<account>:<what>)."
                                       f"{odd} {_OR_A_NAME}.")
    resources = [each for arn in given for each in _as_aws_checks(arn)]
    if kinds is not None:
        if stray := next((arn for arn in given if not any(_is_a(arn, shape) for shape in arns.values())), None):
            raise LimitError("wrong_target", f"{action} does not act on {stray[:200]}, so AWS would refuse the call itself. It "
                                             f"acts on: {_shapes(arns, arns)}. {_OR_A_NAME}.")
        have = {kind for kind, shape in arns.items() if any(_is_a(arn, shape) for arn in given)}
        if action == "ssm:SendCommand" and "document" not in have:
            # Which command runs is not a reach: it still runs only where the instance's ARN says.
            resources.append("arn:aws:ssm:*:*:document/*")
            have.add("document")
            out["with"] = "any command document"
        if action == "ecs:ExecuteCommand" and "task" in have:
            # The cluster a task's ARN names; any, where it names none for certain. The task is still held to its ARN.
            tasks = [re.fullmatch(r"(.+):task/([^/*?]+)/.+", arn) for arn in given if ":task/" in arn]
            clusters = [f"{m[1]}:cluster/{m[2]}" for m in tasks if m]
            if not all(tasks) and "cluster" not in have:
                clusters.append("arn:aws:ecs:*:*:cluster/*")
            if any(each not in resources for each in clusters):
                out["with"] = "its cluster" if all(tasks) or "cluster" in have else "any cluster"
            resources += clusters
            have.add("cluster")
        for same in _alternatives(action):
            have |= same if have & same else set()
        have.update(_NOT_ALWAYS.get(action, ()))
        missing = [kind for kind in kinds if (kinds[kind] or kind in _ALSO.get(action, ())) and kind not in have]
        if action in _ONE_OF and not have & set(_ONE_OF[action]):
            missing += _ONE_OF[action][:1]
        if missing:
            raise LimitError("say_on_what", f"AWS also checks {action} against another thing, so give an ARN for each: "
                                            f"{_shapes(arns, missing)}. Put * where it does not exist yet. {_OR_A_NAME}.")
    return out | {"resources": list(dict.fromkeys(resources)), "exact": True}


def _together(same: list[dict]) -> dict:
    """One action named several times, as the one limit AWS makes of it: it checks each target by itself, so any of them
    goes with any other, and one that is on anything makes the rest so."""
    if len(same) == 1:
        return same[0]
    on = ", ".join(each["on"] for each in same if each["on"])
    if not all(each["exact"] for each in same):
        return next(each for each in same if not each["exact"]) | {"on": on, "partly": any(each["exact"] for each in same)}
    given = list(dict.fromkeys(resource for each in same for resource in each["resources"]))
    beside = {each["with"] for each in same if each.get("with")}
    beside = sorted(beside - ({"its cluster"} if "any cluster" in beside else set()))
    return same[0] | {"on": on, "resources": given} | ({"with": " and ".join(beside)} if beside else {})


def limits_for(actions: list[tuple[str, str]], *, stack_has_role: bool = False) -> list[dict]:
    """The limits a request that names `actions` (an AWS action, and what on or "") is stored with, in one order whatever
    order they were named in; [] when it names none. LimitError when AWS could not honour them. `stack_has_role`, the
    asker's word that the stack it changes has its own role, is kept beside them for the approver: never in the policy."""
    named: dict[str, list[dict]] = {}
    for action, on in actions:
        limit = _limit(action, on)
        if limit not in named.setdefault(limit["action"].lower(), []):     # AWS ignores case
            named[limit["action"].lower()].append(limit)
    limits = [_together(sorted(each, key=lambda one: one["on"])) for _, each in sorted(named.items())]
    if stack_has_role:
        limits = [each | {"stack_role": True} if each["action"] in _CLOUDFORMATION_ACTS else each for each in limits]
    if limits and (size := len(session_policy(limits))) > MAX_POLICY:
        raise LimitError("limits_too_long", f"AWS takes at most {MAX_POLICY} characters of limits and these need {size}. Ask "
                                            "for fewer: split the work into two requests, or cover several things of one "
                                            "kind with one ARN that ends in *.")
    return limits


def session_policy(limits: list[dict]) -> str:
    """The STS session policy (`AssumeRole`'s `Policy`) for a request's stored `limits`; "" when it has none. The one
    place it is built. Actions that share the same targets share a statement."""
    if not limits:
        return ""
    by_target: dict[tuple[str, ...], list[str]] = {}
    for limit in limits:
        actions = by_target.setdefault(tuple(limit["resources"]), [])
        if limit["action"] not in actions:
            actions.append(limit["action"])
    return json.dumps({"Version": "2012-10-17", "Statement": [
        {"Effect": "Allow", "Action": actions, "Resource": list(resources)} for resources, actions in by_target.items()]},
        separators=(",", ":"))


def _quoted(on: str) -> str:
    """The asker's own words for a target, plainly a quotation: no quotes, links or line breaks of theirs."""
    plain = "".join(c if unicodedata.category(c) in ("Lu", "Ll", "Lo", "Mn", "Mc", "Nd") or c in " -_./:,=*#@()+" else " "
                    for c in re.sub(r"\w+://\S*", " ", on))
    words = " ".join(plain.split())
    return f"“{words[:80]}{'…' if len(words) > 80 else ''}”" if words else ""


def says(limit: dict) -> str:
    """One limit in words, for the approver and the asker."""
    action = limit["action"]
    if limit["exact"]:
        given = list(dict.fromkeys(word for word in _BETWEEN.split(limit["on"]) if word))
        given.sort(key=lambda word: ("*" not in word and "?" not in word, len(word)))    # the widest is read first
        pattern = "*" in given[0] or "?" in given[0]
        out = (f"{action}, on everything that matches {' or '.join(given)} (* stands for anything, ? for one character)" if pattern
               else f"{action}, only on {' and '.join(given)}") + (f", with {limit['with']}" if limit.get("with") else "")
    else:
        out = f"{action}, on anything in the account"
        if limit.get("no_target"):
            out += ": AWS cannot limit this action to one thing"
        elif quoted := _quoted(limit["on"]):
            out += (f": the agent says it is for {quoted}, but gave {'an ARN for only part of it' if limit.get('partly') else 'no ARN'}"
                    ", so AWS will not hold it to that")
    if limit.get("unknown"):
        out += " (canopy does not know this action's name; if it is misspelled it allows nothing)"
    if action in _CLOUDFORMATION_ACTS:
        out += (". CloudFormation then acts with the stack's own role, which this list does not limit" if limit.get("stack_role")
                else ". If the stack has a role of its own, CloudFormation acts with that one, which this list does not limit")
    return out


def cloudformation_acts(limits: list[dict]) -> str:
    """Whose rights CloudFormation has once it is called: "" when no named action makes it act, "said" when the asker says
    the stack has its own role, else "maybe"."""
    acts = [each for each in limits if each["action"] in _CLOUDFORMATION_ACTS]
    return "" if not acts else "said" if any(each.get("stack_role") for each in acts) else "maybe"


def _like(action: str, patterns: tuple[str, ...]) -> bool:
    return any(fnmatchcase(action.lower(), pattern.lower()) for pattern in patterns)


def reaches_further(limits: list[dict]) -> list[str]:
    """The named actions that may set something off, or open something, that has its own rights: these limits do not
    follow it."""
    return [each["action"] for each in limits
            if (_like(each["action"], _NOT_CONTAINED) and not _like(each["action"], _NOT_POLICY))
            or not _like(each["action"], _CONTAINED)]


def loosely_held(limits: list[dict]) -> list[str]:
    """The named actions that are more than reading and not held to things named one by one, and how loosely, for a title."""
    out = []
    for each in limits:
        if _like(each["action"], _READS) and not _like(each["action"], _NOT_CONTAINED):
            continue
        if not each["exact"] or re.search(r"[*?]", each["on"]):
            out.append(short(each["action"]) + (" by a pattern" if each["exact"] else " on anything"))
    return out


def short(action: str) -> str:
    return action if len(action) <= 50 else action[:49] + "…"


def _may_also_need(limit: dict) -> list[str]:
    """The kinds AWS checks an exact limit's action against only for some calls, and which it was not given: a hint for
    the asker, never part of the limits."""
    action = limit["action"]
    if not limit["exact"] or action == "ssm:SendCommand":
        return []
    _, _, arns = _known(action)
    have = {kind for kind, shape in arns.items() if any(_is_a(arn, shape) for arn in limit["resources"])}
    for same in _alternatives(action):
        have |= same if have & same else set()
    kinds = [kind for kind in arns if kind not in _ONE_OF.get(action, ()) and "accesspoint" not in kind and kind not in have]
    return kinds if len(kinds) <= 5 else [*kinds[:5], "and others"]


def check_stacks(limits: list[dict]) -> None:
    """Refuse a stack change whose keys could change nothing in the stack: it would fail half way, and may leave the stack
    in rollback. Naming anything another service would change says the asker has thought of it."""
    stack = next((each["action"] for each in limits if each["action"] in _STACK_CHANGES), None)
    if stack and not any(not each["action"].startswith("cloudformation:") and not _like(each["action"], _READS) for each in limits):
        raise LimitError("stack_needs_more", f"{stack} changes each thing in the stack with these same keys, which could change "
                         "none of them, so it would stop half way and may leave the stack in rollback. Also name the actions "
                         "that change what is in it (ecs:UpdateService, iam:PassRole, ...), or name no actions to ask for the "
                         "whole role (canopy aws request --whole-role). If the stack has its own service role, say so with "
                         "stack_has_role (--stack-has-role).")


def also_needs(role: str, limits: list[dict]) -> list[str]:
    """What the named calls usually need besides, and the limits do not allow: advice for the asker, never added to the
    limits. Nothing the role can never do."""
    named = {each["action"] for each in limits}
    out = []

    def advise(needs: tuple[str, ...], when: str, calls: list[str]) -> None:
        missing = [each for each in needs if each not in named and aws_grants.refused(role, [(each, "")]) is None]
        if calls and missing:
            out.append(f"{' and '.join(missing)} {when} ({', '.join(calls)})")

    def passes_role(action: str) -> bool:
        service, name = action.split(":", 1)
        return (name in _reference().get(service, {}).get("passes_role", ()) and not _like(action, _READS)
                and not _like(action, _SELDOM_A_ROLE))
    advise(("iam:PassRole",), "on the role, when the call gives a task, function or machine a role, or a new version that has one",
           [each["action"] for each in limits if passes_role(each["action"])])
    if calls := [each["action"] for each in limits if each["action"] in _STACK_CHANGES and not each.get("stack_role")]:
        # Said whatever else is named: nobody can tell from here what the update changes.
        out.append(f"every action CloudFormation will take on each thing it changes in the stack, because it uses these same keys "
                   f"and stops half way at the first one missing ({', '.join(calls)}; a new image needs "
                   "ecs:RegisterTaskDefinition, ecs:DescribeServices and iam:PassRole besides ecs:UpdateService; if unsure, ask "
                   "for the whole role)")
    advise(("iam:PassRole",), "on the stack's role, when the call gives it (--role-arn)",
           [each["action"] for each in limits if each["action"] == "cloudformation:CreateChangeSet"
            or each.get("stack_role") and each["action"].split(":")[1] in _reference()["cloudformation"]["passes_role"]])
    for calls, needs, when in _USUALLY_TOO:
        advise(needs, when, [each["action"] for each in limits if each["action"] in calls])
    if {"s3:GetObject", "s3:PutObject"} <= named:
        advise(("s3:GetObjectTagging", "s3:PutObjectTagging"), "when an object that has tags is copied", ["s3:GetObject", "s3:PutObject"])
    for needs in dict.fromkeys(_KEY_NEEDS.values()):
        advise(needs, "on the KMS key, when the data is under a customer-managed key",
               [each["action"] for each in limits if _KEY_NEEDS.get(each["action"]) == needs])
    for each in limits:
        if each["action"] == "lambda:InvokeFunction" and each["exact"]:
            allowed = each["resources"]
            out += [f"the ARN {arn}:* too, when the function is called by a version or an alias (lambda:InvokeFunction)"
                    for arn in allowed if re.fullmatch(r"[^*]+:function:[^:*]+", arn)
                    and not any(other.startswith(arn + ":") for other in allowed)]
    return out


def tell_asker(role: str, limits: list[dict]) -> str:
    """What the request's answer says its keys will do."""
    besides = also_needs(role, limits)
    if not limits:
        return f"These keys carry everything {role} can do. Name the AWS actions you will call to limit them."
    also = [f"{each['action']} ({', '.join(kinds)})" for each in limits if (kinds := _may_also_need(each))]
    loose = [each["action"] for each in limits if not each["exact"] and not each.get("no_target")]
    return ("These keys can make only the calls listed, each on what it says; AWS refuses every other call, reads "
            "included (it says 'no session policy allows'). Need another call? Make a new request naming it."
            + (f" Not held to one target, because no ARN was given: {', '.join(dict.fromkeys(loose))}. To hold them to it, "
               "withdraw this and ask again with the ARN." if loose else "")
            + (f" For some calls AWS checks more kinds of thing, and then refuses these unless you name their ARNs too: "
               f"{'; '.join(also)}." if also else "")
            + (f" Often needed too, and not listed: {'; '.join(besides)}." if besides else ""))


def grant_words(grant) -> str:
    """The grant's limits in one line, for whoever compares two grants."""
    return "; ".join(says(each) for each in grant.limits) or f"everything {grant.role} can do"


__all__ = ["LimitError", "MAX_POLICY", "also_needs", "check_stacks", "cloudformation_acts", "grant_words", "limits_for", "loosely_held", "reaches_further", "says", "session_policy",
           "short", "tell_asker"]
