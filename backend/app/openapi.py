"""Dump the OpenAPI spec the frontend client is generated from."""

import json
from pathlib import Path
from typing import Any

from app.main import create_app
from app.settings import Settings

SPEC_PATH = Path(__file__).resolve().parents[2] / "frontend" / "openapi.json"


def spec() -> dict[str, Any]:
    app = create_app(Settings(static_dir=Path("/nonexistent")))
    schema = app.openapi()
    schema["info"]["version"] = "0"  # the real version comes from git
    return schema


if __name__ == "__main__":
    SPEC_PATH.write_text(json.dumps(spec(), indent=2) + "\n")
