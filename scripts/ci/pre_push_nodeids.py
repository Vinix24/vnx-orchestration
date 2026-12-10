"""pytest plug-in of pre_push_check.py: puts the exact node id on every junit testcase.

With ``VNX_PRE_PUSH_ONLY`` (a JSON list of node ids) only those tests run, so an id that does not
exist on the base is absent from the result instead of a pytest usage error.
"""

import json
import os
from pathlib import Path


def pytest_collection_modifyitems(items):
    only = os.environ.get("VNX_PRE_PUSH_ONLY")
    if only:
        wanted = set(json.loads(Path(only).read_text(encoding="utf-8")))
        items[:] = [item for item in items if item.nodeid in wanted]
    for item in items:
        item.user_properties.append(("vnx_nodeid", item.nodeid))
