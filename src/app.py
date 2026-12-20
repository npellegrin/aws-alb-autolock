"""Locks an ALB when a new entry appears in an RSS/Atom feed.

Two Lambda functions share this module:
  - poll_handler: reads the feed every minute and locks, never unlocks;
  - unlock_handler: invoked by a human, the only one able to unlock.

The lock is a priority 1 rule on every listener answering 503 to all requests.
Unlike a security group change, it also applies to open keep-alive connections.
"""

import hashlib
import json
import logging
import os
import re
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

import boto3

log = logging.getLogger()
log.setLevel(logging.INFO)

ALB_ARN = os.environ["ALB_ARN"]
FEED_URL = os.environ["FEED_URL"]
TABLE_NAME = os.environ["TABLE_NAME"]
TOPIC_ARN = os.environ["TOPIC_ARN"]
ENTRY_FILTER = os.environ.get("ENTRY_FILTER", "")
DRY_RUN = os.environ.get("MODE", "ENFORCE") == "DRY_RUN"
UNLOCK_FUNCTION = os.environ.get("UNLOCK_FUNCTION", "")

LOCK_TAG = {"Key": "rss-alb-lock", "Value": "locked"}
MAX_FEED_BYTES = 10 * 1024 * 1024
MAX_SEEN = 5000
MAX_TAGGED_RESOURCES = 20  # describe_tags API limit per call
MAX_LOCK_PAGE_BYTES = 1024  # ALB fixed-response limit
LOCK_PAGE = Path(__file__).with_name("lock_page.html").read_text(encoding="utf-8")
if len(LOCK_PAGE.encode()) > MAX_LOCK_PAGE_BYTES:
    # Fail at startup rather than when the lock is needed.
    raise ValueError(f"lock_page.html exceeds the ALB limit of {MAX_LOCK_PAGE_BYTES} bytes")

elbv2 = boto3.client("elbv2")
sns = boto3.client("sns")
table = boto3.resource("dynamodb").Table(TABLE_NAME)


# --- RSS / Atom feed ---

def fetch_feed():
    request = urllib.request.Request(FEED_URL, headers={"User-Agent": "rss-alb-lock/1.0"})
    with urllib.request.urlopen(request, timeout=15) as response:
        if not response.geturl().startswith("https://"):
            raise ValueError("Feed redirects to a non-HTTPS URL")
        body = response.read(MAX_FEED_BYTES + 1)
    if len(body) > MAX_FEED_BYTES:
        raise ValueError("Feed too large")
    return body


def parse_feed(body):
    """Return [{id, title, link, text}] from RSS 0.9x/1.0/2.0 or Atom."""
    if b"<!ENTITY" in body:
        raise ValueError("XML entities are not allowed")
    root = ET.fromstring(body)
    root_name = _local_name(root)
    # Catches e.g. an XHTML error page served with a 200 status.
    if root_name not in ("rss", "RDF", "feed"):
        raise ValueError(f"Not an RSS/Atom feed: <{root_name}>")
    return [_parse_entry(node) for node in root.iter() if _local_name(node) in ("item", "entry")]


def _parse_entry(node):
    fields = {}
    for child in node:
        name = _local_name(child)
        value = "".join(child.itertext()).strip()
        if name == "link" and not value:  # Atom stores the URL in an attribute
            if child.get("rel", "alternate") != "alternate":
                continue
            value = child.get("href", "")
        if value:
            fields.setdefault(name, value)

    title = fields.get("title", "(untitled)")
    link = fields.get("link", "")
    key = fields.get("guid") or fields.get("id") or link or title
    return make_entry(key, title, link, " ".join(fields.values()))


def _local_name(node):
    """Return the tag name without its XML namespace."""
    return node.tag.rsplit("}", 1)[-1] if isinstance(node.tag, str) else ""


def make_entry(key, title, link, text):
    return {
        "id": hashlib.sha256(key.encode()).hexdigest()[:24],
        "title": title[:300],
        "link": link[:1000],
        "text": text,
    }


def matches_filter(entry):
    return not ENTRY_FILTER or re.search(ENTRY_FILTER, entry["text"], re.IGNORECASE)


# --- State: a single DynamoDB item with optimistic locking ---

def load_state():
    item = table.get_item(Key={"pk": "state"}, ConsistentRead=True).get("Item")
    return item or {"pk": "state", "version": 0, "feed_url": None, "seen": [], "pending": []}


def save_state(state):
    """Fail if the state was modified since it was loaded."""
    previous = state["version"]
    state["version"] = previous + 1
    table.put_item(
        Item=state,
        ConditionExpression="attribute_not_exists(pk) OR version = :v",
        ExpressionAttributeValues={":v": previous},
    )


# --- ALB lock ---

def listener_arns():
    pages = elbv2.get_paginator("describe_listeners").paginate(LoadBalancerArn=ALB_ARN)
    return [item["ListenerArn"] for page in pages for item in page["Listeners"]]


def custom_rules(listener_arn):
    pages = elbv2.get_paginator("describe_rules").paginate(ListenerArn=listener_arn)
    return [rule for page in pages for rule in page["Rules"] if not rule["IsDefault"]]


def lock_rule_arns(rules):
    arns = [rule["RuleArn"] for rule in rules]
    found = set()
    for i in range(0, len(arns), MAX_TAGGED_RESOURCES):
        page = elbv2.describe_tags(ResourceArns=arns[i:i + MAX_TAGGED_RESOURCES])
        found.update(d["ResourceArn"] for d in page["TagDescriptions"] if LOCK_TAG in d["Tags"])
    return found


def lock_listener(listener_arn):
    """Return True if a lock rule was created, False if already locked."""
    rules = custom_rules(listener_arn)
    arn_by_priority = {int(rule["Priority"]): rule["RuleArn"] for rule in rules}
    if arn_by_priority.get(1) in lock_rule_arns(rules):
        return False

    free_first_priority(arn_by_priority)
    elbv2.create_rule(
        ListenerArn=listener_arn,
        Priority=1,
        Conditions=[{"Field": "path-pattern", "PathPatternConfig": {"Values": ["*"]}}],
        Actions=[{
            "Type": "fixed-response",
            "FixedResponseConfig": {
                "StatusCode": "503",
                "ContentType": "text/html",
                "MessageBody": LOCK_PAGE,
            },
        }],
        Tags=[LOCK_TAG],
    )
    return True


def free_first_priority(arn_by_priority):
    """Shift contiguous rules down by one; their relative order, hence routing, is kept."""
    moves, priority = [], 1
    while priority in arn_by_priority:
        moves.append({"RuleArn": arn_by_priority[priority], "Priority": priority + 1})
        priority += 1
    if not moves:
        return
    try:
        elbv2.set_rule_priorities(RulePriorities=moves)
    except elbv2.exceptions.PriorityInUseException:
        # Fallback: one at a time from the bottom, each into a free slot.
        for move in reversed(moves):
            elbv2.set_rule_priorities(RulePriorities=[move])


def lock_alb():
    """Lock every listener and return how many were locked; one failure does not stop the others."""
    listeners = listener_arns()
    if not listeners:
        raise RuntimeError("No listener found on the ALB")

    created, errors = 0, []
    for arn in listeners:
        try:
            created += lock_listener(arn)
        except Exception as exc:
            log.exception("Failed to lock %s", arn)
            errors.append(f"{arn}: {exc}")
    if errors:
        raise RuntimeError("Incomplete lock\n" + "\n".join(errors))
    return created


def unlock_alb():
    removed = 0
    for listener in listener_arns():
        for arn in lock_rule_arns(custom_rules(listener)):
            elbv2.delete_rule(RuleArn=arn)
            removed += 1
    return removed


# --- Notifications ---

def notify(subject, body):
    # SNS subjects are limited to 100 ASCII characters.
    subject = subject.encode("ascii", "replace").decode()[:100]
    sns.publish(TopicArn=TOPIC_ARN, Subject=subject, Message=body)


def describe(entries):
    return "\n".join(f"- {e['title']}\n  {e['link']}" for e in entries)


# --- Poll Lambda: watch and lock ---

def poll_handler(event, _context):
    """The optional event {"test_entry": "text"} simulates a new entry."""
    test_entry = (event or {}).get("test_entry")
    state = load_state()

    # Re-apply a pending lock BEFORE reading the feed, so that a feed outage
    # cannot prevent recovery from a failed or bypassed lock.
    if state["pending"]:
        enforce_lock(state)

    if test_entry:
        new = [make_test_entry(test_entry)]
    else:
        entries = parse_feed(fetch_feed())
        if state["feed_url"] != FEED_URL:
            return save_baseline(state, entries)
        unseen = mark_seen(state, entries)
        if not unseen:
            return {"new": 0, "pending": len(state["pending"])}
        new = [e for e in unseen if matches_filter(e)]

    if DRY_RUN:
        if new:
            notify("[DRY RUN] ALB not locked: new RSS entry",
                   f"In ENFORCE mode, this ALB would have been locked:\n{ALB_ARN}\n\n{describe(new)}")
        save_state(state)
        return {"new": len(new), "dry_run": True}

    add_pending(state, new)
    # Saved before locking: if the lock fails, pending entries trigger a retry.
    save_state(state)
    if new:
        enforce_lock(state)
    return {"new": len(new), "pending": len(state["pending"])}


def make_test_entry(text):
    key = f"test:{text}:{datetime.now(timezone.utc).isoformat()}"
    return make_entry(key, f"[TEST] {text}", "", text)


def save_baseline(state, entries):
    """First run or new feed: existing entries are the reference and do not lock."""
    state["feed_url"] = FEED_URL
    state["seen"] = list(dict.fromkeys(e["id"] for e in entries))
    save_state(state)
    log.info("Initial baseline: %d entries", len(entries))
    return {"baseline": len(entries)}


def mark_seen(state, entries):
    """Add the feed entries to the seen list and return the unseen ones."""
    current = {e["id"]: e for e in entries}
    seen = set(state["seen"])
    older = [entry_id for entry_id in state["seen"] if entry_id not in current]
    state["seen"] = older[-MAX_SEEN:] + list(current)
    return [entry for entry_id, entry in current.items() if entry_id not in seen]


def add_pending(state, entries):
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    state["pending"] += [
        {"id": e["id"], "title": e["title"], "link": e["link"], "at": now, "notified": False}
        for e in entries
    ]


def enforce_lock(state):
    try:
        created = lock_alb()
    except Exception as exc:
        notify("ALB lock FAILED - manual action required",
               f"{ALB_ARN}\n\n{exc}\n\nRetrying in one minute.\n\n{describe(state['pending'])}")
        raise

    fresh = [e for e in state["pending"] if not e["notified"]]
    if fresh:
        notify("ALB LOCKED: new vulnerability published",
               f"The ALB now answers 503 to all requests:\n{ALB_ARN}\n\n"
               f"{describe(fresh)}\n\n"
               "Once the patch is applied, a human must unlock it by invoking\n"
               f"the function {UNLOCK_FUNCTION}:\n"
               "https://github.com/npellegrin/aws-alb-autolock#unlocking")
        for entry in fresh:
            entry["notified"] = True
        save_state(state)
    elif created:
        notify("ALB RE-LOCKED: lock was missing while a CVE is pending",
               f"{created} listener(s) without a lock on {ALB_ARN}.\n"
               f"To unlock, use the function {UNLOCK_FUNCTION}.\n\n"
               f"{describe(state['pending'])}")


# --- Unlock Lambda: human action ---

def unlock_handler(event, _context):
    """{} lists the pending entries without changing anything.

    {"acknowledge": ["id", ...], "operator": "name", "reason": "patch X"} unlocks.
    Every pending entry must be acknowledged, so that a CVE published in the
    meantime cannot be overlooked.
    """
    event = event or {}
    state = load_state()
    pending = [{k: e[k] for k in ("id", "title", "link", "at")} for e in state["pending"]]
    if "acknowledge" not in event:
        return {"status": "PENDING" if pending else "NOTHING_PENDING", "pending": pending}

    operator = str(event.get("operator") or "").strip()
    reason = str(event.get("reason") or "").strip()
    if not operator or not reason:
        return {"status": "REFUSED", "message": "operator and reason are required",
                "pending": pending}
    acknowledged = set(event["acknowledge"])
    missing = [e for e in pending if e["id"] not in acknowledged]
    if missing:
        return {"status": "REFUSED", "message": "Unacknowledged entries", "pending": missing}

    # The conditional write fails if a CVE arrives right now. If it arrives just
    # after, the poll function locks again within a minute.
    state["pending"] = []
    save_state(state)
    removed = unlock_alb()
    log.info(json.dumps({"action": "unlock", "operator": operator, "reason": reason,
                         "entries": pending, "rules_removed": removed}, ensure_ascii=False))
    notify("ALB unlocked",
           f"{ALB_ARN}\nBy: {operator}\nReason: {reason}\n\n{describe(pending)}")
    return {"status": "UNLOCKED", "rules_removed": removed, "acknowledged": pending}
