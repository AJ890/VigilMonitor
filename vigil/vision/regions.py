"""Box geometry shared by the vision modules, and choosing which parts of a frame the AI looks at.

A box is (x, y, w, h), normalised to the full frame with the origin at the top left.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Iterable, Sequence

import cv2
import numpy as np

if TYPE_CHECKING:
    from ..media.worker import Frame

Box = tuple[float, float, float, float]
FULL: Box = (0.0, 0.0, 1.0, 1.0)

MIN_SIDE = 224  # px; the network input is 416, so small distant objects are enlarged almost 2x
MERGE_SIDE = 320  # px; two areas that fit in a region this big share one inference
MARGIN = 0.35  # context around what moved, as a share of its size


def intersection(a: Sequence[float], b: Sequence[float]) -> float:
    w = min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0])
    h = min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1])
    return w * h if w > 0 and h > 0 else 0.0


def iou(a: Sequence[float], b: Sequence[float]) -> float:
    inter = intersection(a, b)
    return inter / (a[2] * a[3] + b[2] * b[3] - inter) if inter else 0.0


def covered(inner: Sequence[float], outer: Sequence[float]) -> float:
    """Share of `inner` that lies inside `outer`."""
    area = inner[2] * inner[3]
    return intersection(inner, outer) / area if area > 0 else 0.0


def union(a: Sequence[float], b: Sequence[float]) -> Box:
    x, y = min(a[0], b[0]), min(a[1], b[1])
    return x, y, max(a[0] + a[2], b[0] + b[2]) - x, max(a[1] + a[3], b[1] + b[3]) - y


def clip(box: Sequence[float]) -> Box:
    x0, y0 = min(max(box[0], 0.0), 1.0), min(max(box[1], 0.0), 1.0)
    x1, y1 = min(max(box[0] + box[2], 0.0), 1.0), min(max(box[1] + box[3], 0.0), 1.0)
    return x0, y0, x1 - x0, y1 - y0


def plan_regions(boxes: Iterable[Sequence[float]], width: int, height: int, limit: int, full: bool = False) -> list[Box]:
    """At most `limit` square-ish regions that together cover every box. `full` makes one of them the whole frame.

    Every region costs the same inference time whatever its size, so nearby areas are merged as long as
    the result still gives the network enough detail.
    """
    groups = [clip(b) for b in boxes]
    room = max(limit - (1 if full else 0), 0)
    if not room:
        return [FULL] if full or groups else []
    while len(groups) > 1:
        side, i, j = min((_side(union(groups[i], groups[j]), width, height), i, j)
                         for i in range(len(groups)) for j in range(i))
        if side > MERGE_SIDE and len(groups) <= room:
            break
        groups[j] = union(groups[j], groups.pop(i))  # j < i
    regions = [FULL] if full else []
    for g in groups:
        r = _square(g, width, height)
        if r[2] * r[3] > 0.7:
            r = FULL
        if r not in regions:
            regions.append(r)
    return regions


def _side(box: Box, width: int, height: int) -> float:
    return max(max(box[2] * width, box[3] * height) * (1 + 2 * MARGIN), MIN_SIDE)


def _square(box: Box, width: int, height: int) -> Box:
    side = _side(box, width, height)
    w, h = min(side / width, 1.0), min(side / height, 1.0)
    x = min(max(box[0] + box[2] / 2 - w / 2, 0.0), 1.0 - w)
    y = min(max(box[1] + box[3] / 2 - h / 2, 0.0), 1.0 - h)
    return x, y, w, h


def crop_bgr(frame: "Frame", region: Sequence[float]) -> tuple[np.ndarray, Box]:
    """Convert only `region` of an I420 frame to BGR. Returns the pixels and the box they really cover
    (chroma is subsampled, so edges are rounded outwards to even pixels)."""
    w, h = frame.width, frame.height
    x0, y0 = int(region[0] * w) & ~1, int(region[1] * h) & ~1
    x1 = min(max(x0 + 2, (int(np.ceil((region[0] + region[2]) * w)) + 1) & ~1), w & ~1)
    y1 = min(max(y0 + 2, (int(np.ceil((region[1] + region[3]) * h)) + 1) & ~1), h & ~1)
    x0, y0 = min(x0, x1 - 2), min(y0, y1 - 2)
    cw, ch = x1 - x0, y1 - y0
    flat = frame.yuv.reshape(-1)
    half = (h // 2, w // 2)
    quarter = half[0] * half[1]
    chroma = np.s_[y0 // 2:y1 // 2, x0 // 2:x1 // 2]
    planes = (flat[:w * h].reshape(h, w)[y0:y1, x0:x1],
              flat[w * h:w * h + quarter].reshape(half)[chroma],
              flat[w * h + quarter:w * h + 2 * quarter].reshape(half)[chroma])
    i420 = np.concatenate([p.ravel() for p in planes]).reshape(ch * 3 // 2, cw)
    return cv2.cvtColor(i420, cv2.COLOR_YUV2BGR_I420), (x0 / w, y0 / h, cw / w, ch / h)
