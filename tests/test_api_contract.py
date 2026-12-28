"""The /api/v1 contract: fail on changes that would break an existing client.

The snapshot (tests/api_contract_v1.json) is the OpenAPI schema clients were
built against. Additions pass (new endpoints, new optional params, new response
fields). Breaking changes fail: a removed endpoint, method, parameter or
response field; a changed field definition; a field that stops being required;
a new required parameter.

After an intended additive change, refresh the snapshot:

    UPDATE_API_CONTRACT=1 .venv/bin/pytest tests/test_api_contract.py

A breaking change needs a new SCHEMA_VERSION (and a new snapshot), not an edit.
"""
import json
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from podracer.config import Config
from podracer.db import get_connection, init_db
from podracer.web.app import create_app

SNAPSHOT = Path(__file__).parent / "api_contract_v1.json"


def _current_schema(tmp_path) -> dict:
    db_path = str(tmp_path / "contract.db")
    conn = get_connection(db_path)
    init_db(conn)
    conn.close()
    with TestClient(create_app(Config(db_path=db_path))) as client:
        return client.get("/api/v1/openapi.json").json()


def _params(op: dict) -> dict[str, dict]:
    return {p["name"]: p for p in op.get("parameters", [])}


def contract_breaks(old: dict, new: dict) -> list[str]:
    """Every way `new` breaks a client written against `old`."""
    breaks: list[str] = []
    for path, methods in old.get("paths", {}).items():
        new_methods = new.get("paths", {}).get(path)
        if new_methods is None:
            breaks.append(f"removed path {path}")
            continue
        for method, op in methods.items():
            new_op = new_methods.get(method)
            if new_op is None:
                breaks.append(f"removed {method.upper()} {path}")
                continue
            old_params, new_params = _params(op), _params(new_op)
            breaks += [f"removed param {n} from {method.upper()} {path}" for n in old_params if n not in new_params]
            breaks += [
                f"new required param {n} on {method.upper()} {path}"
                for n, p in new_params.items()
                if p.get("required") and n not in old_params
            ]
    old_schemas = old.get("components", {}).get("schemas", {})
    new_schemas = new.get("components", {}).get("schemas", {})
    for name, schema in old_schemas.items():
        new_schema = new_schemas.get(name)
        if new_schema is None:
            breaks.append(f"removed schema {name}")
            continue
        new_props = new_schema.get("properties", {})
        for prop, definition in schema.get("properties", {}).items():
            if prop not in new_props:
                breaks.append(f"removed field {name}.{prop}")
            elif new_props[prop] != definition:
                breaks.append(f"changed field {name}.{prop}: {definition} -> {new_props[prop]}")
        breaks += [
            f"field {name}.{r} no longer required"
            for r in set(schema.get("required", [])) - set(new_schema.get("required", []))
        ]
    return breaks


def test_api_contract_has_no_breaking_changes(tmp_path):
    current = _current_schema(tmp_path)
    if os.environ.get("UPDATE_API_CONTRACT"):
        SNAPSHOT.write_text(json.dumps(current, indent=2, sort_keys=True) + "\n")
        pytest.skip("snapshot refreshed")
    snapshot = json.loads(SNAPSHOT.read_text())
    breaks = contract_breaks(snapshot, current)
    assert not breaks, "breaking /api/v1 changes:\n" + "\n".join(breaks)


def test_checker_flags_breaks_and_allows_additions():
    old = {
        "paths": {"/a": {"get": {"parameters": [{"name": "q", "required": False}]}}},
        "components": {"schemas": {"Ep": {"properties": {"id": {"type": "integer"}}, "required": ["id"]}}},
    }
    added = {
        "paths": {
            "/a": {"get": {"parameters": [{"name": "q"}, {"name": "since", "required": False}]}},
            "/b": {"get": {}},
        },
        "components": {
            "schemas": {
                "Ep": {"properties": {"id": {"type": "integer"}, "url": {"type": "string"}}, "required": ["id"]},
            },
        },
    }
    assert contract_breaks(old, added) == []

    broken = {
        "paths": {"/a": {"get": {"parameters": [{"name": "must", "required": True}]}}},
        "components": {"schemas": {"Ep": {"properties": {"id": {"type": "string"}}}}},
    }
    assert sorted(contract_breaks(old, broken)) == sorted([
        "removed param q from GET /a",
        "new required param must on GET /a",
        "changed field Ep.id: {'type': 'integer'} -> {'type': 'string'}",
        "field Ep.id no longer required",
    ])
