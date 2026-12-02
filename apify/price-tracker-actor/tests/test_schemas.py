"""Sanity checks tying the Actor definition files to the code.

The platform validates these files against Apify's official schemas at
publish time; these tests keep the code and the schemas from drifting
apart (mode enum, per-run cap, event names, file references).
"""

from __future__ import annotations

import json
from pathlib import Path

from src import main

ACTOR_ROOT = Path(__file__).resolve().parent.parent


def _load(name: str) -> dict:
    return json.loads((ACTOR_ROOT / ".actor" / name).read_text())


def test_actor_json_references_exist():
    actor = _load("actor.json")
    assert actor["name"] == "price-tracker"
    for key in ("inputSchema", "outputSchema"):
        assert (ACTOR_ROOT / ".actor" / actor[key]).exists(), key
    assert (ACTOR_ROOT / ".actor" / actor["storages"]["dataset"]).exists()
    assert (ACTOR_ROOT / actor["dockerfile"].replace("../", "")).exists()


def test_input_schema_matches_code():
    schema = _load("input_schema.json")
    assert schema["schemaVersion"] == 1
    assert schema["required"] == ["items"]
    items = schema["properties"]["items"]
    assert items["editor"] == "schemaBased"
    assert items["maxItems"] == main.MAX_ITEMS_PER_RUN
    mode_enum = items["items"]["properties"]["mode"]["enum"]
    assert mode_enum == list(main.MODES)
    condition_enum = items["items"]["properties"]["condition"]["enum"]
    assert condition_enum == list(main.CONDITIONS)


def test_prefill_items_validate():
    schema = _load("input_schema.json")
    for item in schema["properties"]["items"]["prefill"]:
        mode, payload = main._validate_item(item)
        assert mode is not None, f"prefill item does not validate: {item}"
        assert isinstance(payload, dict)


def test_event_names_match_scope():
    assert main.EVENTS == {
        "check_price": "product-checked",
        "best_price": "best-price-comparison",
        "affiliate_link": "affiliate-link",
    }
