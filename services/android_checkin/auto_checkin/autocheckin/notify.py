"""Check-in notifications (no third-party deps). No built-in push client, no push URL / key here --
everything goes through the executor `notify.owner_push` (gideon.notifyclient.push_cli: request_id, 24 h dedup,
receipts). Severity and routing per category in config/notify.toml: checkin.failed / phone.offline (urgent),
checkin.ok (routine)."""
import sys
from pathlib import Path

REPO_SRC = str(Path(__file__).resolve().parents[4] / "src")


def push(title: str, body: str, category: str, files=()) -> dict:
    """Send one notification. Returns {"code": 200, ...} on success / {"code": -1, "message": ...} on failure; never
    raises (a notify failure must not break the check-in). files = this run's screenshots (local paths): the executor
    snapshots + hashes them into the notification context so the system bot can tell they belong to this run."""
    try:
        if REPO_SRC not in sys.path:
            sys.path.insert(0, REPO_SRC)
        from gideon import notifyclient
        r = notifyclient.push_cli(title, str(body), category, **({"evidence_files": [str(f) for f in files]} if files else {}))
    except Exception as e:
        return {"code": -1, "message": type(e).__name__}
    if r.get("ok"):
        return {"code": 200, "request_id": r.get("request_id")}
    return {"code": -1, "message": r.get("reason") or r.get("status"), "request_id": r.get("request_id")}
