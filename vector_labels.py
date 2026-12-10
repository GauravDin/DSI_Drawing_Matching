"""Recover outlined labels using glyph shapes learned on the current sheet."""

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
import csv
from dataclasses import dataclass
import io
import os
import re
import subprocess

import cv2
import numpy as np
import pymupdf as pdf

from recipe import node_key


@dataclass
class Stroke:
    order: int
    points: np.ndarray
    box: pdf.Rect
    style: tuple
    width: float


def strokes_on_page(paths):
    for order, path in enumerate(paths):
        box = path["rect"]
        # A single glyph occupies a compact region. Include zero-width strokes
        # because character stems and underscores may have no extent on one axis.
        if not 0 < max(box.width, box.height) <= 40 or len(path["items"]) > 80:
            continue
        if not path["items"] or any(item[0] != "l" for item in path["items"]):
            continue
        width = path["width"] or 0
        yield Stroke(order, np.array([[complex(*a), complex(*b)] for _, a, b in path["items"]]),
                     box, (path["type"], path["color"], path["fill"], round(width, 2)), width)


def shape(stroke):
    points = stroke.points.flatten()
    centered = points - points.mean()
    return centered / np.linalg.norm(centered)


def prefix_seeds(tokens, vocabulary, groups):
    seeds = defaultdict(list)
    for text, rect, direction, source, confidence in tokens:
        key = node_key(text)
        if source != "OCR" or confidence < 65 or key not in vocabulary or not re.match(r"[A-Z0-9]", key):
            continue
        tangent = complex(*direction)
        leading = min((complex(*p) / tangent).real for p in (rect.tl, rect.tr, rect.bl, rect.br))
        expanded = rect + (-2, -2, 2, 2)
        for group in groups.values():
            for stroke in group:
                if not expanded.contains(stroke.box):
                    continue
                aligned = stroke.points / tangent
                height = np.ptp(aligned.imag)
                if 2 <= height <= 18 and aligned.real.min() - leading <= height * .9:
                    seeds[key[0]].append((stroke, tangent))
    return seeds


def outlined_runs(paths, tokens, vocabulary):
    groups = defaultdict(list)
    for stroke in strokes_on_page(paths):
        groups[stroke.style].append(stroke)
    chosen = {}
    for prefix, seeds in prefix_seeds(tokens, vocabulary, groups).items():
        seen = set()
        for seed, tangent in seeds:
            group_key = seed.style, len(seed.points)
            if len(seed.points) < 4:
                continue
            # Use a shape that was independently seen at multiple OCR labels.
            template = shape(seed)
            if not any(other.order != seed.order and other.style == seed.style
                       and len(other.points) == len(seed.points)
                       and abs(np.vdot(template, shape(other))) > .996
                       and (abs(np.vdot(template, shape(other)) * tangent / direction - 1) < .16)
                       for other, direction in seeds):
                continue
            fingerprint = group_key, tuple(np.round(abs(np.diff(template)), 2))
            if fingerprint in seen:
                continue
            seen.add(fingerprint)
            for head in groups[seed.style]:
                if len(head.points) != len(seed.points):
                    continue
                rotation = np.vdot(template, shape(head))
                if abs(rotation) < .996:
                    continue
                direction = tangent * rotation / abs(rotation)
                run = follow_strokes(head, direction, paths)
                if run:
                    chosen.setdefault(head.order, (run, direction, prefix))
    return chosen.values()


def follow_strokes(head, direction, paths):
    origin = head.points.mean()
    first = (head.points - origin) / direction
    top, bottom = first.imag.min(), first.imag.max()
    height = bottom - top
    right = first.real.max()
    run = [head]
    # CAD exports generally paint the strokes of one text run consecutively.
    # The local baseline and inter-glyph gap delimit the run.
    for order in range(head.order + 1, len(paths)):
        path = paths[order]
        if (path["type"], path["color"], path["fill"], round(path["width"] or 0, 2)) != head.style:
            break
        stroke = next(strokes_on_page([path]), None)
        if stroke is None:
            break
        stroke.order = order
        coords = (stroke.points - origin) / direction
        left = coords.real.min()
        if (coords.imag.min() < top - .45 * height or coords.imag.max() > bottom + .45 * height
                or np.ptp(coords.real) > 1.8 * height or left < first.real.min() - .2 * height
                or left - right > 1.55 * height or right - left > 1.3 * height):
            break
        run.append(stroke)
        right = max(right, coords.real.max())
        if len(run) >= 32:
            return None
    return run if len(run) >= 2 else None


def run_image(run, direction):
    origin = run[0].points.mean()
    coords = [(stroke.points - origin) / direction for stroke in run]
    all_points = np.concatenate(coords)
    scale = 52 / np.ptp(coords[0].imag)
    left, top = all_points.real.min(), all_points.imag.min()
    width, height = np.ceil([np.ptp(all_points.real) * scale, np.ptp(all_points.imag) * scale]).astype(int)
    image = np.full((height + 24, width + 24), 255, np.uint8)
    for stroke, points in zip(run, coords):
        xy = np.round(np.stack(((points.real - left) * scale + 12, (points.imag - top) * scale + 12), axis=-1))
        for a, b in xy.astype(int):
            cv2.line(image, a, b, 0, max(1, round(stroke.width * scale)), cv2.LINE_AA)
    return image


def read_run(executable, run, direction, prefix):
    image = run_image(run, direction)
    result = subprocess.run(
        [executable, "stdin", "stdout", "--psm", "7", "-c", "load_system_dawg=0",
         "-c", "load_freq_dawg=0", "-c", "tessedit_char_whitelist=ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-", "tsv"],
        input=cv2.imencode(".png", image)[1].tobytes(), capture_output=True, check=True,
        timeout=10, env={**os.environ, "OMP_THREAD_LIMIT": "1"},
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    rows = csv.DictReader(io.StringIO(result.stdout.decode("utf-8", errors="replace")),
                          delimiter="\t", quoting=csv.QUOTE_NONE)
    words = [row for row in rows if row["level"] == "5" and row["text"]]
    key = node_key("".join(word["text"] for word in words))
    confidence = min((float(word["conf"]) for word in words), default=0)
    box = pdf.Rect(run[0].box)
    for stroke in run:
        pad = stroke.width / 2
        box |= stroke.box + (-pad, -pad, pad, pad)
    return key if key.startswith(prefix) else "", box, (direction.real, direction.imag), confidence


def vector_labels(paths, tokens, vocabulary, executable):
    runs = list(outlined_runs(paths, tokens, vocabulary))
    with ThreadPoolExecutor(max_workers=4) as pool:
        for key, box, direction, confidence in pool.map(lambda args: read_run(executable, *args), runs[:400]):
            if key:
                yield key, box, direction, "Vector OCR", confidence
