"""Review uncovered PDF pages and CAD layouts in short, read-only Pi sessions."""
import base64
import json

from pv_topology.interfaces.compute import calculate
from pv_topology.workflow.fact_sources import render_review_view
from pv_topology.workspace.fact_sources import persist_view, source_coverage

from .pi_runtime import review_originals
from .review_json import parse_review


def _render_batch(requests, *, context, task_id, cache):
    units = context.units()
    batch: list[tuple[dict, bytes]] = []
    size = 0
    for request in requests[:8]:
        unit = units[request["unit_id"]]
        view, image = render_review_view(context, unit, bbox=request["bbox"], task_id=task_id,
                                         scale=request["scale"] if "page" in unit else 2, cache=cache)
        if not view["can_cite"]:
            raise ValueError("Original requires a smaller crop")
        if batch and size + len(image) > 6 * 1024 * 1024:
            break
        size += len(image)
        batch.append((view, image))
    return batch


async def review_missing_pages(root, context, task_id, settings, budget, audit):
    coverage = source_coverage(root, context, task_id)
    pending = coverage["next_views"]
    observations = []
    while pending:
        batch = await calculate("render_batch", _render_batch, pending, context=context, task_id=task_id, cached=True)
        locations = {str(i): [view["unit_id"], view["bbox"]] for i, (view, _) in enumerate(batch, 1)}
        images = [dict(type="image", mimeType="image/png", data=base64.b64encode(data).decode())
                  for _, data in batch]
        prompt = (
            "逐幅看原图。每图限20字，图名或可见内容，注明组串走线、接入表或放大处。"
            "目录中列名不算接线。"
            "只返回JSON对象，键必须为下列附图的序号字符串，每个值为该图观察文字。"
            "附图按所列顺序排列，位置为单元及原图范围。" + json.dumps(locations, ensure_ascii=False)
        )
        answer = await review_originals(settings, prompt, role="reviewer", images=images, budget=budget, audit=audit)
        notes = parse_review(answer)
        if not (isinstance(notes, dict) and notes.keys() == locations.keys()
                and all(isinstance(note, str) and note.strip() for note in notes.values())):
            raise ValueError("每幅原图都需独立观察，未登记本批。可重新 survey 或逐幅 view。")
        for i, (view, _) in enumerate(batch, 1):
            saved = persist_view(root, context, task_id, view)
            unit = view["unit_id"]
            # The outer survey is a lead tool. Model calls are charged to the isolated reviewer.
            budget.after_tool_call("lead", "drawing_facts", dict(saved, action="view", unit_bbox=context.units()[unit]["bbox"]))
            note = dict(unit_id=unit, observation=notes[str(i)])
            if view["bbox"] != context.units()[unit]["bbox"]:
                note["bbox"] = view["bbox"]
            observations.append(note)
            if audit:
                audit.record("reviewer", "original_view", view_id=saved["view_id"], unit_id=unit, bbox=view["bbox"])
        pending = pending[len(batch):]
    result = source_coverage(root, context, task_id) if observations else coverage
    # The next survey recomputes the batch. Keep a locator for individual follow-up.
    if len(result["next_views"]) > 1:
        result["next_views"] = result["next_views"][:1]
        result["has_more"] = True
    return {**result, "observations": observations}
