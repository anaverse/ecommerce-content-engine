"""The two operations the HTTP endpoint exposes, wired to the pipeline and the review queue."""
from __future__ import annotations

from dataclasses import asdict
from pathlib import Path

from . import brief as briefs
from . import pipeline, review_queue
from .config import Config
from .data import Product, Review


def handlers(cfg: Config, products: list[Product], reviews: list[Review], out_dir: str | Path,
             complete: pipeline.Complete | None = None) -> dict:
    def draft(body: dict) -> dict:
        description = body["description"]
        if not isinstance(description, str):
            raise ValueError("description must be text.")
        b = briefs.parse(description, name=body.get("name"), tags=body.get("tags") or [])
        # Everything that shapes the draft goes into the key: a retitled or re-tagged task is new work.
        inputs = {"name": body.get("name"), "tags": sorted(body.get("tags") or []), "brief": asdict(b),
                  "description": description}
        key = review_queue.request_key(body.get("task_id"), body.get("event_id"), inputs)
        owner = None
        if key:
            owner, done = review_queue.reserve(out_dir, key)   # before the model is called
            if done is not None:
                return {**done, "duplicate": True}
            # A previous owner may have moved its draft into the queue and crashed before recording it.
            saved = review_queue.draft_for_request(out_dir, key)
            if saved is not None:
                # Returns what was recorded: the superseded flag (no copy) if a newer edit has won.
                final = review_queue.complete_request(out_dir, key, owner, review_queue.response_for(saved))
                return {**final, "duplicate": True}
        if not key:   # nothing to fence: no task and no event
            result = pipeline.run(cfg, b, products, reviews, complete=complete)
            return review_queue.response_for(review_queue.save(result, description, out_dir))
        staged = None
        try:
            result = pipeline.run(cfg, b, products, reviews, complete=complete)
            staged = review_queue.stage(result, description, out_dir, task_id=body.get("task_id"), request=key)
            # Fenced: the draft reaches the review queue only if this worker still owns the request.
            # The response comes from the same write: if a newer edit of the task finished first,
            # this completion is superseded and reports no copy for the dispatcher to post.
            _, response = review_queue.publish(out_dir, staged, key, owner)
        except review_queue.LostReservation:
            raise   # another worker owns it now; publish() already discarded this copy
        except BaseException:
            if staged is not None:
                review_queue.discard(staged)
            review_queue.release(out_dir, key, owner)
            raise
        return response

    def decide(body: dict) -> dict:
        task_id = body["task_id"]
        path = review_queue.draft_for_task(out_dir, task_id)
        if not path:
            raise ValueError(f"No draft found for task {task_id}.")
        # A caller that names the draft it reviewed gets an error, not a silent decision on a newer one.
        expected = body.get("draft_file")
        if expected and expected != path.name:
            raise ValueError(f"Task {task_id} has a newer draft ({path.name}); review that one instead.")
        replacement = review_queue.decide(path, body["decision"], body.get("reason"), body.get("note", ""))
        meta, _ = review_queue.read(path)
        return {
            "task_id": task_id,
            "status": meta["status"],
            "draft_file": path.name,
            # On a rejection, a new task with this brief gets a fresh draft that avoids the same mistake.
            "replacement_name": f"[REDO] {meta['title']}" if replacement else None,
            "replacement_brief": replacement.read_text() if replacement else None,
        }

    return {"/draft": draft, "/decide": decide}
