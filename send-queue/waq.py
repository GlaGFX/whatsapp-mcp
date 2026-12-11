#!/usr/bin/env python3
"""WhatsApp scheduled-send queue.

Every message here was approved by Chris (text, recipient and time) before it
was queued. The runner sends each one at most once, never early:

  pending/  approved, waiting for send_at
  sending/  claimed by a run; anything left here after a crash is moved to
            held/ instead of being retried, because it may already have gone
  sent/     delivered (bridge confirmed)
  failed/   the bridge answered with an error; not retried automatically
  held/     needs a human: missed its slot by more than MAX_LATE, or a crash
            happened mid-send

Usage:
  waq add --to 447700900123 --at "2026-10-20 09:00" --text "..."  (or --file msg.txt)
  waq list [--all]
  waq cancel <id>
  waq release <id>     put a held message back in pending, to send on the next run
  waq run              send whatever is due (the systemd timer calls this every minute)
"""

import argparse
import fcntl
import json
import os
import sys
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta
from pathlib import Path

QUEUE = Path(__file__).resolve().parent
STATES = ("pending", "sending", "sent", "failed", "held")
BRIDGE_URL = os.environ.get("WHATSAPP_API_URL", "http://localhost:8080/api")
TOKEN_FILE = Path.home() / "whatsapp-mcp/whatsapp-bridge/store/.bridge-token"
MAX_LATE = timedelta(hours=6)
LOG = QUEUE / "queue.log"


def now() -> datetime:
    return datetime.now().astimezone()


def log(line: str) -> None:
    with LOG.open("a") as f:
        f.write(f"{now().isoformat(timespec='seconds')} {line}\n")


def parse_time(value: str) -> datetime:
    dt = datetime.fromisoformat(value.strip().replace(" ", "T", 1))
    return dt if dt.tzinfo else dt.astimezone()  # naive = this machine's local time


def normalise_recipient(value: str) -> str:
    value = value.strip()
    if "@" in value:
        return value
    digits = "".join(ch for ch in value if ch.isdigit())
    if digits.startswith("0"):
        digits = "44" + digits[1:]  # UK local format
    if len(digits) < 10:
        sys.exit(f"recipient looks wrong: {value!r}")
    return digits


def load(path: Path) -> dict:
    return json.loads(path.read_text())


def move(path: Path, state: str, **updates) -> Path:
    item = load(path)
    item.update(updates)
    target = QUEUE / state / path.name
    target.write_text(json.dumps(item, indent=1, ensure_ascii=False))
    path.unlink()
    return target


def find(item_id: str) -> Path:
    for state in STATES:
        for p in (QUEUE / state).glob(f"{item_id}*.json"):
            return p
    sys.exit(f"no queued message with id {item_id}")


def cmd_add(args) -> None:
    text = Path(args.file).read_text() if args.file else args.text
    if not text or not text.strip():
        sys.exit("message text is empty")
    send_at = parse_time(args.at)
    if send_at < now() - timedelta(minutes=1):
        sys.exit(f"send time {send_at.isoformat()} is in the past")
    item_id = uuid.uuid4().hex[:8]
    item = {
        "id": item_id,
        "to": normalise_recipient(args.to),
        "label": args.label or "",
        "send_at": send_at.isoformat(timespec="minutes"),
        "text": text.strip(),
        "queued_at": now().isoformat(timespec="seconds"),
    }
    (QUEUE / "pending" / f"{item_id}.json").write_text(json.dumps(item, indent=1, ensure_ascii=False))
    log(f"queued {item_id} to={item['to']} at={item['send_at']} label={item['label']!r}")
    print(f"queued {item_id}: {item['label'] or item['to']} at {item['send_at']}")


def cmd_list(args) -> None:
    states = STATES if args.all else ("pending", "sending", "held", "failed")
    for state in states:
        for p in sorted((QUEUE / state).glob("*.json")):
            it = load(p)
            preview = it["text"].replace("\n", " ")[:60]
            extra = it.get("error") or it.get("sent_at") or ""
            print(f"{state:8} {it['id']}  {it['send_at']}  {it['label'] or it['to']:<24} {preview!r} {extra}")


def cmd_cancel(args) -> None:
    p = find(args.id)
    if p.parent.name not in ("pending", "held"):
        sys.exit(f"{args.id} is {p.parent.name}; only pending or held messages can be cancelled")
    p.unlink()
    log(f"cancelled {args.id}")
    print(f"cancelled {args.id}")


def cmd_release(args) -> None:
    p = find(args.id)
    if p.parent.name != "held":
        sys.exit(f"{args.id} is {p.parent.name}, not held")
    move(p, "pending", send_at=now().isoformat(timespec="minutes"), released_at=now().isoformat(timespec="seconds"))
    log(f"released {args.id}")
    print(f"released {args.id}; it goes on the next run")


def send(item: dict) -> tuple[str, str]:
    """Return ('sent'|'failed'|'unsent', detail). 'unsent' = bridge unreachable, safe to retry."""
    try:
        token = TOKEN_FILE.read_text().strip()
    except OSError as e:
        return "unsent", f"no bridge token: {e}"
    body = json.dumps({"recipient": item["to"], "message": item["text"]}).encode()
    req = urllib.request.Request(
        f"{BRIDGE_URL}/send", data=body, method="POST",
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            reply = json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        return "failed", f"HTTP {e.code}: {e.read()[:200]!r}"
    except urllib.error.URLError as e:
        if isinstance(e.reason, ConnectionRefusedError):
            return "unsent", "bridge not running"
        return "failed", f"uncertain, not retried: {e.reason}"
    except TimeoutError:
        return "failed", "timed out after the request was sent; check WhatsApp before resending"
    if reply.get("success"):
        return "sent", reply.get("message", "")
    return "failed", reply.get("message", "bridge reported failure")


def cmd_run(_args) -> None:
    with (QUEUE / ".lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return  # another run is in progress
        for p in (QUEUE / "sending").glob("*.json"):
            move(p, "held", error="interrupted mid-send; check WhatsApp before releasing")
            log(f"held {p.stem}: interrupted mid-send")
        for p in sorted((QUEUE / "pending").glob("*.json")):
            item = load(p)
            due = parse_time(item["send_at"])
            if due > now():
                continue
            if now() - due > MAX_LATE:
                move(p, "held", error=f"missed its slot by more than {MAX_LATE}; release to send anyway")
                log(f"held {item['id']}: too late")
                continue
            claimed = move(p, "sending")
            outcome, detail = send(item)
            if outcome == "unsent":
                move(claimed, "pending")
                log(f"waiting {item['id']}: {detail}")
                break  # bridge is down; try again next minute
            stamp = now().isoformat(timespec="seconds")
            if outcome == "sent":
                move(claimed, "sent", sent_at=stamp, bridge=detail)
            else:
                move(claimed, "failed", failed_at=stamp, error=detail)
            log(f"{outcome} {item['id']} to={item['to']} {detail}")


def main() -> None:
    for state in STATES:
        (QUEUE / state).mkdir(exist_ok=True)
    ap = argparse.ArgumentParser(prog="waq", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add")
    a.add_argument("--to", required=True)
    a.add_argument("--at", required=True, help='local time, e.g. "2026-10-20 09:00"')
    a.add_argument("--label")
    g = a.add_mutually_exclusive_group(required=True)
    g.add_argument("--text")
    g.add_argument("--file")
    a.set_defaults(fn=cmd_add)
    ls = sub.add_parser("list")
    ls.add_argument("--all", action="store_true")
    ls.set_defaults(fn=cmd_list)
    c = sub.add_parser("cancel")
    c.add_argument("id")
    c.set_defaults(fn=cmd_cancel)
    r = sub.add_parser("release")
    r.add_argument("id")
    r.set_defaults(fn=cmd_release)
    sub.add_parser("run").set_defaults(fn=cmd_run)
    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
