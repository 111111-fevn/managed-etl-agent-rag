"""Real PostgreSQL preparation contract; creates only a new owned schema, no Run."""
import json
import sys
from pathlib import Path
from verify_issue23_managed_l2 import prepare_schema

runtime = Path(sys.argv[1])
first = prepare_schema(runtime)
second = prepare_schema(runtime)
assert first["schema"] == second["schema"]
request = json.loads((runtime / "history-schema-request.json").read_text())
assert request["schema"] == first["schema"]
assert request["command_public_key"]
from sqlalchemy import create_engine, text
engine = create_engine(request["database_url"], hide_parameters=True)
with engine.connect() as db:
    assert db.scalar(text("select current_schema()")) == first["schema"]
    assert db.scalar(text("select count(*) from managed_commands")) == 0
    assert db.scalar(text("select count(*) from execution_runs")) == 0
engine.dispose()
print(json.dumps({"passed": True, "schema": first["schema"], "reused": second["reused"], "managed_commands": 0, "runs": 0, "real_l2_qualified": False}))
