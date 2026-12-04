"""History-only cleanup boundary: real random PG, signed protocol, fake Doris; not L2."""
import json
from verify_real_cleanup_fixtures import database, verify

if __name__ == "__main__":
    with database() as (sessions, signer):
        checks = verify(sessions, signer, history_only=True)
    print(json.dumps({"level": "real_pg_history_cleanup_fake_doris", "passed": checks,
                      "real_l2_qualified": False}))
