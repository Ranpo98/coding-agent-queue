"""Confirmation cards: decisions waiting for the operator.

A separate module that the host calls; the queue loop itself does not create or read cards. Each card is one JSON file,
<state folder>/confirmation_cards/<id>.json. add() writes a card and asks each topic only once; answer() writes the
answer back to the same file; from_review() turns the open questions in a reviewer answer into cards.

A card holds a question, its choices and, once answered, the answer with who gave it and through which source:
    {"id": "review_topic_1", "from": "lead", "at": "2030-01-01T10:00:00+00:00", "question": "Accept the parser change?",
     "choices": ["accept", "hold", "revise"], "topic": "parser change", "answer": null}
Optional fields: "detail" (context) and "recommend" (index of the recommended choice).
Once answered: {"choice": "hold", "other": "", "at": "...", "by": "operator", "source": "..."}, where "by" is the
actor (operator, lead, queue or unknown) and "other" is free text given instead of or with a choice.
"""
import re
import uuid
from datetime import datetime
from pathlib import Path

from common import TZ, atomic_json, now, read_json
import protected_paths

import actor


class Confirm:
    def __init__(self, directory):
        self.folder = Path(directory) / "confirmation_cards"

    def cards(self):
        rows = []
        for path in sorted(self.folder.glob("*.json")) if self.folder.is_dir() else []:
            card = read_json(path, None)
            if isinstance(card, dict) and card.get("question"):
                rows.append({**card, "id": card.get("id") or path.stem})
        open_ = sorted((c for c in rows if not c.get("answer")), key=lambda c: c.get("at") or "")
        answered = sorted((c for c in rows if c.get("answer")), key=lambda c: c["answer"].get("at") or "", reverse=True)
        return open_ + answered

    def card(self, card_id):
        if not re.fullmatch(r"[\w\-.]+", card_id or ""):
            raise LookupError("There is no such card")
        card = read_json(self.folder / (card_id + ".json"), None)
        if not isinstance(card, dict):
            raise LookupError("There is no such card")
        return card

    def answer(self, card_id, choice="", other="", *, source=""):
        card = self.card(card_id)
        choice, other = str(choice or "").strip()[:200], str(other or "").strip()[:2000]
        if not choice and not other:
            raise ValueError("Choose an answer or write your own view")
        if choice and choice not in (card.get("choices") or []):
            raise ValueError("There is no such answer")
        card["answer"] = {"choice": choice, "other": other, "at": now(), "by": actor.who(),
                          "source": str(source or "unknown")}
        atomic_json(self.folder / (card_id + ".json"), card)
        return card

    def add(self, card):
        """A new question (e.g. from a review). One card per topic: a topic already asked is not asked again.
        Returns the new card's id, the id of an open card already asking that topic, or None when that topic
        was already answered."""
        topic = (card.get("topic") or "").strip()
        for existing in self.cards():
            if topic and (existing.get("topic") or "").strip() == topic:
                return None if existing.get("answer") else existing["id"]
        protected_paths.refuse_protected_target(self.folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        card_id = card.get("id") or (datetime.now(TZ).strftime("%m%d-%H%M%S-") + uuid.uuid4().hex[:4])
        card = {"from": "worker", "at": now(), "answer": None, **card, "id": card_id}
        atomic_json(self.folder / (card_id + ".json"), card)
        return card_id


def from_review(directory, answer, label=""):
    """Cards for the open questions in a reviewer answer (the dict codex_tasks returns). label, e.g. the reviewed task,
    is prefixed to each card's detail. A question needs at least two choices; at most three are kept.
    Returns the ids of new cards and of open cards that already ask the same topic."""
    asked = []
    for q in (answer or {}).get("questions") or []:
        choices = [str(c) for c in (q.get("choices") or []) if str(c).strip()][:3]
        if not q.get("question") or len(choices) < 2:
            continue
        recommend = q.get("recommend")
        card_id = Confirm(directory).add(
            {"from": "Codex review", "question": q["question"], "detail": f"{label}: {q.get('where', '')}".strip(": "),
             "choices": choices, "recommend": recommend if isinstance(recommend, int) and 0 <= recommend < len(choices) else None,
             "topic": q.get("topic") or q["question"][:20]})
        if card_id:
            asked.append(card_id)
    return asked
