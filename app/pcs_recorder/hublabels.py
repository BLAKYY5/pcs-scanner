"""A recording labelled Wildcard by hand after its scan: the team hub is told (coach, 5 Dec 2026, answer 101: "yes
remove"; hub 0.11+ `PUT /api/scans/<id>/label {"label": "wildcard" | null}`, hub PR #109).

The hub then leaves that recording's games out of every page (nothing deleted there); "Not Wildcard" (any other label,
or back to automatic) brings them back with `null`. Only a change to or from Wildcard is told, and only for a
recording that was scanned (its results may be on the hub).

- The scan's id on the hub: `GET /api/scans` (the player's own rows: kind "scan", same recording name, same uploader).
  Not there (results not sent yet): asked again later, for up to KEEP_S.
- An older hub without the route (404 / 405 on the PUT): nothing to do, quietly. 404 is also the answer for a scan
  that isn't this player's: the same.
- Retries as the other hub calls: no answer or a hub error = 1, 2, 4, 8 min, then every 15 min; a refused key or a
  "wait" answer is known by pcs_recorder.hub without asking (tried again later). Never while Apex runs or a scan runs:
  it runs in the recorder's upload round (`Recorder._upload_round`).
- Waiting changes are kept in `hub-labels.json` (recording name -> label), never the key.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path

from .settings import APP_DIR

log = logging.getLogger("pcs.hublabels")
FILE = APP_DIR / "hub-labels.json"
BACKOFF = (60, 120, 240, 480, 900)
KEEP_S = 7 * 86400          # a change the hub never could take (results never sent) is dropped after this
LABELS = ("wildcard",)
_lock = threading.Lock()


def told(old: str | None, new: str | None) -> tuple[bool, str | None]:
    """(the hub must be told, the label to send) for a label change set by hand."""
    old, new = old or None, new or None
    if old == new or "wildcard" not in (old, new):
        return False, None
    return True, ("wildcard" if new == "wildcard" else None)


def load() -> dict:
    try:
        d = json.loads(FILE.read_text(encoding="utf-8"))
        return {k: v for k, v in d.items() if isinstance(v, dict)} if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(d: dict) -> None:
    FILE.parent.mkdir(parents=True, exist_ok=True)
    FILE.write_text(json.dumps(d, indent=1), encoding="utf-8")


def queue(video: str, label: str | None, now: float | None = None) -> None:
    """Remember to tell the hub (the latest change wins)."""
    now = time.time() if now is None else now
    with _lock:
        d = load()
        d[Path(video).stem] = {"label": label, "since": now, "fails": 0, "next": 0.0}
        _save(d)


def pending() -> dict:
    return load()


def scan_id(url: str, player: str, recording: str, request=None) -> int | None:
    """The newest scan file of this player's recording on the hub, or None."""
    from . import hub
    request = request or hub.request
    r = request(url, "GET", "/api/scans?limit=2000")
    hub._check(r)
    rows = r.json() if callable(getattr(r, "json", None)) else []
    me = (player or "").strip().lower()
    ids = [x.get("id") for x in rows or [] if isinstance(x, dict) and x.get("kind") == "scan"
           and x.get("recording") == recording and str(x.get("uploader") or "").strip().lower() == me
           and isinstance(x.get("id"), int)]
    return max(ids) if ids else None


def send(url: str, player: str, recording: str, label: str | None, request=None) -> str:
    """-> 'done' (the hub took it), 'old' (no such route: older hub, or not this player's scan), 'missing' (no scan
    of it on the hub yet). Raises hub.HubError when the hub can't be reached or answers an error."""
    from . import hub
    request = request or hub.request
    sid = scan_id(url, player, recording, request)
    if sid is None:
        return "missing"
    r = request(url, "PUT", f"/api/scans/{sid}/label", json={"label": label})
    if r.status_code in (404, 405):
        return "old"
    hub._check(r)
    return "done"


def tick(url: str, player: str, now: float | None = None, send_fn=None) -> list[str]:
    """Tells the hub the changes that are due. -> the recordings it took (or that need nothing)."""
    from . import hub
    now = time.time() if now is None else now
    send_fn = send_fn or send
    with _lock:
        d = load()
    if not d or not url:
        return []
    done, changed = [], False
    for rec, e in sorted(d.items(), key=lambda kv: kv[1].get("since") or 0):
        since = e.get("since")
        if isinstance(since, (int, float)) and now - since > KEEP_S:
            done.append(rec)
            log.info("hub label of %s dropped: the hub never had its results", rec)
            continue
        if now < float(e.get("next") or 0):
            continue
        try:
            res = send_fn(url, player, rec, e.get("label"))
        except hub.HubError as ex:
            if ex.kind in ("network", "http"):
                e["fails"] = int(e.get("fails") or 0) + 1
                e["next"] = now + BACKOFF[min(e["fails"], len(BACKOFF)) - 1]
                changed = True
            log.info("hub label of %s not sent: %s", rec, ex)
            break                                   # the hub is out of reach: the others wait too
        if res == "missing":
            e["fails"] = int(e.get("fails") or 0) + 1
            e["next"] = now + BACKOFF[-1]
            changed = True
            continue
        log.info("hub label of %s: %s (%s)", rec, e.get("label"), res)
        done.append(rec)
    if done or changed:
        with _lock:
            cur = load()
            for rec in done:
                if rec in cur and cur[rec].get("since") == d[rec].get("since"):     # not changed meanwhile
                    del cur[rec]
            for rec, e in d.items():
                if rec in cur and rec not in done and cur[rec].get("since") == e.get("since"):
                    cur[rec] = e
            _save(cur)
    return done
