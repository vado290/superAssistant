"""The single open card per project and its items (plan section 4).

An item is created once and never edited in place: upgrading replaces it with a
new item id, so a click on an old item is always recognisable as stale. Draft
answers are kept per task and question id, so they survive upgrades.
"""
from __future__ import annotations

import re
import uuid
from typing import Any, Callable

from psycopg.types.json import Jsonb

from assistant_kernel.core.db import event, one

ITEM_KINDS = ("questions", "next_step", "decision")


def dependency(item: dict[str, Any] | None) -> bool:
    """A parked task keeps its cursor, including legacy waits. It owes no human answer."""
    return bool(item and item["kind"] == "questions" and item["content"].get("wait_for_receipt"))


def actionable(card: dict[str, Any] | None) -> list[dict[str, Any]]:
    return [item for item in (card or {}).get("items", []) if not dependency(item)]


def text_answer(card, channel_id, reference_id, text):
    """Match a displayed, immutable question item. No free-text approval or secret forms."""
    items = actionable(card)
    quoted = reference_id is not None
    prefix = re.match(r"^(?:答复|回答|answer|reply)\s*[:：]\s*", text.strip(), re.I)
    raw = text.strip()[prefix.end():].strip() if prefix else text.strip()
    if not quoted and len(items) != 1:
        return None
    shown = ((card or {}).get("display") or {}).get("messages", {})
    candidates = [i for i in items if (where := shown.get(i["item_id"]))
                  and where.get("channel_id") == channel_id and where.get("message_id")
                  and (not quoted or where["message_id"] == reference_id)]
    if len(candidates) != 1:
        return None
    item = candidates[0]
    content = item["content"]
    qs = content.get("questions", [])
    if (item["kind"] != "questions" or item["target"]["kind"] != "task" or not qs
            or content.get("model_setup_only") or content.get("wait_for_receipt")
            or any("credential" in q or "model_setup" in q or q.get("id") == "operation_limit"
                   or q.get("handoff") in ("internal", "design_review") for q in qs)):
        return None
    if not quoted and (len(qs) != 1 or not (prefix or raw in (qs[0].get("options") or []))):
        return None
    if not raw or raw.casefold().strip("。.!！") in {"好的", "好", "确认", "批准", "ok", "okay", "approve"}:
        return None
    if len(qs) == 1:
        answers = {qs[0]["id"]: raw}
    else:
        # One numbered answer per line. An incomplete reply only updates the existing draft.
        answers = {}
        for line in raw.splitlines():
            match = re.fullmatch(r"\s*([1-9][0-9]{0,2})[.、:：)]\s*(.+)", line)
            if not match or int(match[1]) > len(qs):
                return None
            key = qs[int(match[1]) - 1]["id"]
            if key in answers or not match[2].strip():
                return None
            answers[key] = match[2].strip()
    if any(q.get("single_choice") and q.get("options") and q["id"] in answers
           and answers[q["id"]] not in q["options"] for q in qs):
        return None
    return item, answers


def waits_for_external_receipt(item: dict[str, Any]) -> bool:
    content = item["content"]
    return dependency(item) and (content.get("receipt_requirement") or {}).get("kind", "external") in (
        "external", "internal")


def internal_wait(item):
    return bool(item and waits_for_external_receipt(item)
                and (item["content"].get("receipt_requirement") or {}).get("kind") == "internal")


class StaleItem(Exception):
    """The clicked item no longer exists on the project's open card."""


def new_item(*, target_kind: str, target_id: str | None, kind: str, origin: str,
             content: dict[str, Any], deliver_to: str | None = None) -> dict[str, Any]:
    if kind not in ITEM_KINDS:
        raise ValueError(f"unknown card item kind {kind}")
    from datetime import datetime, timezone
    return {"item_id": str(uuid.uuid4()), "target": {"kind": target_kind, "id": target_id},
            "kind": kind, "origin": origin, "deliver_to": deliver_to, "content": content,
            "created_at": datetime.now(timezone.utc).isoformat()}


async def open_card(c, project_id: str) -> dict[str, Any] | None:
    return await one(c, "SELECT * FROM core.interactions WHERE project_id=%s AND status='open' FOR UPDATE",
                     (project_id,))


async def _write(c, card: dict[str, Any], items: list[dict[str, Any]], **changes: Any) -> dict[str, Any]:
    closing = not items
    fields = {"items": items, **changes}
    sets = ", ".join(f"{name}=%s" for name in fields)
    values = [Jsonb(value) if name in ("items", "drafts", "supplements") else value
              for name, value in fields.items()]
    row = await one(
        c, f"""UPDATE core.interactions SET {sets}, revision=revision+1, updated_at=now(),
                status=CASE WHEN %s THEN 'closed' ELSE 'open' END,
                closed_at=CASE WHEN %s THEN now() END
               WHERE interaction_id=%s RETURNING *""",
        (*values, closing, closing, card["interaction_id"]))
    await event(c, card["project_id"], "card_revised", interaction_id=card["interaction_id"],
                revision=row["revision"], items=[i["item_id"] for i in items])
    return row


async def add_item(c, project_id: str, item: dict[str, Any]) -> dict[str, Any]:
    card = await open_card(c, project_id)
    if card is None:
        card = await one(c, "INSERT INTO core.interactions(project_id, items) VALUES (%s, '[]') RETURNING *",
                         (project_id,))
    return await _write(c, card, card["items"] + [item])


async def remove_items(c, project_id: str, keep: Callable[[dict[str, Any]], bool]) -> dict[str, Any] | None:
    card = await open_card(c, project_id)
    if card is None:
        return None
    items = [item for item in card["items"] if keep(item)]
    if len(items) == len(card["items"]):
        return card
    return await _write(c, card, items)


def task_item(card: dict[str, Any] | None, task_id: str) -> dict[str, Any] | None:
    if card is None:
        return None
    return next((i for i in card["items"] if i["target"] == {"kind": "task", "id": str(task_id)}), None)


async def take_item(c, project_id: str, item_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Remove a clicked item from the card; raise StaleItem when it is no longer there."""
    card = await open_card(c, project_id)
    item = next((i for i in (card or {}).get("items", []) if i["item_id"] == item_id), None)
    if item is None:
        raise StaleItem("this card item was replaced or already handled")
    card = await _write(c, card, [i for i in card["items"] if i["item_id"] != item_id])
    return card, item


RECORD_TEXT = 4000   # long texts (instructions, messages) in the card record; question texts are kept whole


def _record(value: Any) -> Any:
    if isinstance(value, str):
        return value if len(value) <= RECORD_TEXT else value[:RECORD_TEXT] + "…"
    if isinstance(value, dict):
        return {k: (v if k == "text" else _record(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [_record(v) for v in value]
    return value


async def replace_task_item(c, project_id: str, task_id: str, item: dict[str, Any]) -> dict[str, Any]:
    """The task's item on the card (every task item goes through here). The whole item is recorded as a
    `card_item_shown` event, so what was asked and proposed stays readable after the item leaves the card."""
    card = await open_card(c, project_id)
    target = {"kind": "task", "id": str(task_id)}
    old = next((i["item_id"] for i in (card or {}).get("items", []) if i["target"] == target), None)
    items = [i for i in (card or {}).get("items", []) if i["target"] != target]
    row = await add_item(c, project_id, item) if card is None else await _write(c, card, items + [item])
    await event(c, project_id, "card_item_shown", task_id=str(task_id), interaction_id=row["interaction_id"],
                item_id=item["item_id"], item_kind=item["kind"], origin=item["origin"], deliver_to=item["deliver_to"],
                replaces=old, content=_record(item["content"]))
    return row


async def save_draft(c, project_id: str, task_id: str, answers: dict[str, Any]) -> None:
    card = await open_card(c, project_id)
    if card is None:
        raise StaleItem("no open card")
    drafts = dict(card["drafts"])
    drafts[str(task_id)] = {**drafts.get(str(task_id), {}), **answers}
    await c.execute("UPDATE core.interactions SET drafts=%s, updated_at=now() WHERE interaction_id=%s",
                    (Jsonb(drafts), card["interaction_id"]))


async def add_supplement(c, project_id: str, task_id: str, message_id: str) -> None:
    """Show new user input on the card next to the task's item (display only)."""
    card = await open_card(c, project_id)
    if card is None:
        return
    supplements = dict(card["supplements"])
    supplements[str(task_id)] = supplements.get(str(task_id), []) + [str(message_id)]
    await c.execute("UPDATE core.interactions SET supplements=%s, updated_at=now() WHERE interaction_id=%s",
                    (Jsonb(supplements), card["interaction_id"]))


async def set_display(c, interaction_id, display: dict[str, Any]) -> None:
    """Record where a channel shows this card's items (gateway bookkeeping; not task state)."""
    await c.execute("UPDATE core.interactions SET display=%s WHERE interaction_id=%s",
                    (Jsonb(display), interaction_id))


async def clear_task_extras(c, project_id: str, task_id: str) -> None:
    card = await open_card(c, project_id)
    if card is None:
        return
    drafts = {k: v for k, v in card["drafts"].items() if k != str(task_id)}
    supplements = {k: v for k, v in card["supplements"].items() if k != str(task_id)}
    await c.execute("UPDATE core.interactions SET drafts=%s, supplements=%s WHERE interaction_id=%s",
                    (Jsonb(drafts), Jsonb(supplements), card["interaction_id"]))
