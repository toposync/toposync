"""A single extra inference can confirm an existing detection on the same image."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import replace

from ..artifact_helpers import uncrop_bbox01
from ..contracts import DetectionObject
from .event_assembler import _bbox_iou


def _contains(region, box):
    left, top, right, bottom = region
    x1, y1, x2, y2 = box
    return left < x1 < x2 < right and top < y1 < y2 < bottom


def detail_region(detections: list[DetectionObject], width: int, height: int, threshold: float):
    """Prioritize one quadrant by total uncertain evidence, with context across each seam."""
    tile_width, tile_height = round(width * .6), round(height * .6)
    if min(tile_width, tile_height) < 2:
        return None
    groups = defaultdict(list)
    for item in detections:
        if item.score >= threshold:
            continue
        x1, y1, x2, y2 = item.bbox01
        left = width - tile_width if x1 + x2 >= 1 else 0
        top = height - tile_height if y1 + y2 >= 1 else 0
        right, bottom = left + tile_width, top + tile_height
        region = (left / width, top / height, right / width, bottom / height)
        if _contains(region, item.bbox01):
            groups[left, top, right, bottom].append(item)
    if not groups:
        return None
    bounds = max(groups, key=lambda key: sum(item.score for item in groups[key]))
    return bounds, {item.label for item in groups[bounds]}


def confirm_scores(
    detections: list[DetectionObject],
    details: list[DetectionObject],
    region: tuple[float, float, float, float],
    *,
    threshold: float,
    iou_threshold: float,
) -> list[DetectionObject]:
    """Require a unique match both ways. Keep the original box, mask and source anchors."""
    matches = defaultdict(list)
    for detail in details:
        if detail.score < threshold or not _contains((0, 0, 1, 1), detail.bbox01):
            continue
        box = uncrop_bbox01(detail.bbox01, region)
        indices = []
        for index, original in enumerate(detections):
            if original.label != detail.label:
                continue
            overlap = _bbox_iou(original.bbox01, box)
            if overlap > 0 and overlap >= iou_threshold:
                indices.append(index)
        if len(indices) == 1:
            matches[indices[0]].append(detail.score)
    confirmed = detections.copy()
    for index, scores in matches.items():
        item = detections[index]
        if len(scores) == 1 and item.score < threshold and _contains(region, item.bbox01):
            confirmed[index] = replace(item, score=scores[0], metadata={**item.metadata, "initial_score": item.score})
    return confirmed
