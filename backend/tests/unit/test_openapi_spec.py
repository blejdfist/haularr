import json

from app.openapi import SPEC_PATH, spec


def test_committed_spec_is_current():
    assert json.loads(SPEC_PATH.read_text()) == spec(), (
        "frontend/openapi.json is out of date, run `pnpm gen:spec`"
    )
