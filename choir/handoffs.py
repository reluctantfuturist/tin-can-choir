"""Small, read-only indexes over durable mail. Sizes are UTF-8 bytes."""
from __future__ import annotations

import json

INLINE_BYTES = 8192
PAGE_BYTES = 6000


def reply_page(rows, offset=0):
    """Keep first-seen order. Only group copies of the same assignment update."""
    groups = {}
    for row in rows:
        parent = row["parent"]
        kind = row.get("kind")
        group = parent if kind in (None, "notice") and parent else row["id"]
        key = (row["sender"], row.get("recipient"), group, kind, row["body"])
        if key in groups:
            groups[key]["copies"] = groups[key].get("copies", 1) + 1
            continue
        item = dict(id=row["id"], assignment=parent, sender=row["sender"],
                    preview=row["body"][:120])
        if kind:
            item["kind"] = kind
        if "recipient" in row:
            item["recipient"] = row["recipient"]
        if row.get("goal"):
            item["goal"] = row["goal"]
        groups[key] = item

    page = []
    size = 0
    for item in list(groups.values())[offset:]:
        cost = len(json.dumps(item, ensure_ascii=False).encode()) + 2
        if page and size + cost > PAGE_BYTES:
            break
        page.append(item)
        size += cost
    end = offset + len(page)
    return dict(total=len(groups), updates=page, next_offset=end if end < len(groups) else None)


def turn_page(store, agent, messages, offset=0):
    """Link replies to the nearest brief addressed to this agent."""
    def rows():
        for msg in messages:
            goal = store.original_for(msg["id"], agent) if msg["parent"] else None
            yield dict(msg, goal=goal.id if goal else None)
    return reply_page(rows(), offset)
