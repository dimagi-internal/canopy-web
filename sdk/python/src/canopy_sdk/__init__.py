"""dimagi-canopy — the Python half of the canopy SDK.

The import name is ``canopy_sdk`` and it is FIXED: the distribution name
(``dimagi-canopy``) may still change, and a rename must only ever touch a host's
requirements line, never its code.

Modules:

* ``canopy_sdk.contract`` — the host grant contract, defined once.
* ``canopy_sdk.host`` — what a host site runs (signing, the token endpoint, the
  MCP-side DPoP verifier).
* ``canopy_sdk.consumer`` — canopy's side (verifying, redeeming, signing proofs).
* ``canopy_sdk.django`` — optional Django wiring for the host half.
* ``canopy_sdk.conformance`` — checks against a live host, plus pytest fixtures.
* ``canopy_sdk.agent_tasks`` — call a canopy agent inline and get a
  schema-validated result back (``AgentTasks``).
* ``canopy_sdk.agent_definition`` — a stored agent's definition: the manifest root
  both sides compute and the file policy canopy-web enforces.
* ``canopy_sdk.ondemand`` — optional (``ondemand`` extra): run a dedicated
  capability on a stopped-when-idle EC2 instance.
"""
# Before the imports: `fetch` names it in its User-Agent.
__version__ = "0.55.1"

from .agent_tasks import AgentTasks  # noqa: E402
from .contract import CONTRACT_VERSION  # noqa: E402

__all__ = ["CONTRACT_VERSION", "AgentTasks", "__version__"]
