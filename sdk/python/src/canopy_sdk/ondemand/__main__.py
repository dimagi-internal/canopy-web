"""``python -m canopy_sdk.ondemand wake-on-visit`` writes a waker's CloudFormation template to stdout."""
import sys

from .wake import wake_on_visit_template

if sys.argv[1:] != ["wake-on-visit"]:
    sys.exit("usage: python -m canopy_sdk.ondemand wake-on-visit > waker.yaml")
sys.stdout.write(wake_on_visit_template())
