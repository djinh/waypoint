"""What the clients need of the contract (openapi.json, a copy of docs/api/openapi.yaml).

Standard library only, unlike schema.py: an MCP server starts with every agent session, and the validator, which
only the daemon needs, takes longer to load than all of Waypoint's own modules together.
"""

from __future__ import annotations

import json
import os
from functools import lru_cache


@lru_cache(maxsize=1)
def spec() -> dict:
    with open(os.path.join(os.path.dirname(__file__), "openapi.json"), encoding="utf-8") as f:
        return json.load(f)


def limits() -> dict[str, int]:
    """The length limits of the free-text fields, from the contract, for help texts."""
    c = spec()["components"]["schemas"]
    q = c["Question"]["properties"]
    create = c["ItemCreate"]["properties"]
    return {
        "title": c["Title"]["maxLength"],
        "label": c["Label"]["maxLength"],
        "note": c["Note"]["maxLength"],
        "question": q["text"]["maxLength"],
        "option": q["options"]["items"]["maxLength"],
        "options": q["options"]["maxItems"],
        "recommendation": q["recommendation"]["oneOf"][0]["maxLength"],
        "url": c["Link"]["properties"]["url"]["maxLength"],
        "links": create["links"]["maxItems"],
        "waits_on": create["waits_on"]["maxItems"],
    }
