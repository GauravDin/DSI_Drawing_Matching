"""Read positioned labels and drawing evidence from a final-assembly PDF."""

from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
import csv
from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha256
import io
import math
import os
from pathlib import Path
import re
import shutil
import subprocess

import cv2
import numpy as np
import pymupdf as pdf

from recipe import node_key
from vector_labels import vector_labels


BOX = tuple[float, float, float, float]
POINT = tuple[float, float]
UNIT = {"mm": Decimal(1), "cm": Decimal(10), "m": Decimal(1000), "in": Decimal("25.4"), '"': Decimal("25.4")}
DIMENSION = re.compile(
    r"\s*(?P<ref>\()?\s*(?P<value>\d+(?:[.,]\d+)?)\s*(?P<unit>mm|cm|m|in|\")?"
    r"\s*(?P<tolerance>(?:±|\+/-|[+-])\s*\d+(?:[.,]\d+)?"
    r"(?:\s*[/\s]\s*[+-]\s*\d+(?:[.,]\d+)?)?)?\s*(?P<close>\))?\s*",
    re.I,
)


def parse_dimension(text, fallback_unit=None):
    match = DIMENSION.fullmatch(text.strip())
    if not match or bool(match["ref"]) != bool(match["close"]):
        return None
    number = Decimal(match["value"].replace(",", "."))
    if number <= 0:
        return None
    unit = (match["unit"] or fallback_unit or "").lower()
    return {
        "value_mm": str(number * UNIT[unit]) if unit in UNIT else None,
        "unit": unit or None, "tolerance": match["tolerance"],
        "reference": bool(match["ref"]),
    }


@dataclass
class DrawingIndex:
    pages: list[dict]
    evidence: dict[str, dict]
    anchors: dict[str, tuple[int, POINT]]
    spans: dict[tuple[str, str], list[str]]
    identity: dict
    notes: list[str]


def center(box):
    x, y, r, b = box
    return (x + r) / 2, (y + b) / 2


def evidence_id(page, box, text):
    return sha256(repr((page, tuple(round(v, 5) for v in box), text)).encode()).hexdigest()[:20]


def evidence(text, page, box, source, kind, **extra):
    return dict(id=evidence_id(page, box, text), text=text, page=page, box=box, source=source, kind=kind, **extra)


def inspect_pdf(data):
    try:
        with pdf.open(stream=data, filetype="pdf") as document:
            if not document.is_pdf or document.needs_pass or not len(document):
                raise ValueError("Choose a readable PDF without password protection.")
            if len(document) > 80:
                raise ValueError("The FA drawing limit is 80 pages.")
    except (RuntimeError, pdf.FileDataError) as error:
        raise ValueError("The drawing could not be opened as a PDF.") from error


def tokens_from_pdf(page):
    data = page.get_text("dict", flags=pdf.TEXTFLAGS_DICT & ~pdf.TEXT_PRESERVE_IMAGES)
    for block in data["blocks"]:
        for line in block.get("lines", ()):
            text = "".join(span["text"] for span in line["spans"]).strip()
            if text:
                yield text, pdf.Rect(line["bbox"]), tuple(line["dir"]), "PDF text", 100.0


def find_tesseract():
    custom = os.environ.get("TESSERACT_CMD")
    if custom:
        return custom if Path(custom).is_file() else shutil.which(custom)
    return shutil.which("tesseract") or next(
        (str(path) for path in [Path(os.environ.get("ProgramFiles", "C:/Program Files")) /
                                "Tesseract-OCR" / "tesseract.exe"] if path.is_file()), None
    )


def run_ocr(executable, pixels, angle, pdf_inverse, origin, bounds):
    height, width = pixels.shape
    affine = cv2.getRotationMatrix2D((width / 2, height / 2), angle, 1)
    corners = np.array([[0, 0], [width, 0], [width, height], [0, height]]) @ affine[:, :2].T + affine[:, 2]
    left, top = corners.min(axis=0)
    affine[:, 2] -= [left, top]
    size = tuple(np.ceil(np.ptp(corners, axis=0)).astype(int))
    rotated = cv2.warpAffine(pixels, affine, size, borderValue=255)
    result = subprocess.run(
        [executable, "stdin", "stdout", "--psm", "11", "tsv"], input=cv2.imencode(".png", rotated)[1].tobytes(),
        capture_output=True, check=True, timeout=15, env={**os.environ, "OMP_THREAD_LIMIT": "1"},
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    groups = {}
    for word in csv.DictReader(io.StringIO(result.stdout.decode("utf-8", errors="replace")), delimiter="\t", quoting=csv.QUOTE_NONE):
        if word["level"] != "5" or not word["text"] or float(word["conf"]) < 34:
            continue
        key = tuple(word[field] for field in ("block_num", "par_num", "line_num"))
        groups.setdefault(key, []).append(word)
    inverse = cv2.invertAffineTransform(affine)
    reading = tuple((pdf.Point(*inverse[:, 0]) * pdf_inverse) - (pdf.Point(0, 0) * pdf_inverse))
    for words in groups.values():
        # Keep neighbouring fragments together so that a split suffix cannot
        # become an independent, shorter connector ID.
        runs = []
        for word in words:
            previous = runs[-1][-1] if runs else None
            if previous and int(word["left"]) - int(previous["left"]) - int(previous["width"]) <= (
                .9 * max(int(word["height"]), int(previous["height"]))
            ):
                runs[-1].append(word)
            else:
                runs.append([word])
        for run in runs:
            x, y, r, b = zip(*[(int(w["left"]), int(w["top"]), int(w["left"]) + int(w["width"]),
                                int(w["top"]) + int(w["height"])) for w in run])
            polygon = np.array([[min(x), min(y)], [max(r), min(y)], [max(r), max(b)], [min(x), max(b)]])
            original = polygon @ inverse[:, :2].T + inverse[:, 2] + origin
            coords = [pdf.Point(*point) * pdf_inverse for point in original]
            rect = pdf.Rect(min(v.x for v in coords), min(v.y for v in coords),
                            max(v.x for v in coords), max(v.y for v in coords)) & bounds
            if not rect.is_empty:
                yield " ".join(w["text"] for w in run), rect, reading, "OCR", min(float(w["conf"]) for w in run)


def positioned_ocr(page, executable, rotate):
    bounds = page.rect
    # Overlap tiles so a label on a tile boundary is still read as a whole.
    tile = 310
    step = int(tile * 0.87)
    matrix = pdf.Matrix(5.5, 5.5).prerotate(rotate)
    matrix_inverse = ~matrix
    with ThreadPoolExecutor(max_workers=4) as pool:
        for y in range(0, math.ceil(bounds.height), step):
            for x in range(0, math.ceil(bounds.width), step):
                area = pdf.Rect(x, y, x + tile, y + tile) & bounds
                if min(area.width, area.height) < 25:
                    continue
                pix = page.get_pixmap(matrix=matrix, clip=area, alpha=False)
                rgb = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width, 3)
                gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
                jobs = [(gray, 0), (gray, 90)]
                # Isolate chromatic drafting ink from the background. A second
                # pass keeps the full grayscale image for other styles.
                ink = ((rgb.max(axis=2) >= 150) & (rgb.min(axis=2) < 100)).astype("uint8")
                _, labels, stats, _ = cv2.connectedComponentsWithStats(ink)
                keep = ((stats[:, 4] >= 5) & (stats[:, 4] < 2500) &
                        (stats[:, 2] < 115) & (stats[:, 3] < 115))
                keep[0] = False
                if keep.sum() > 6:
                    colored = np.where(keep[labels], 0, 255).astype("uint8")
                    jobs.extend((colored, angle) for angle in (0, -20, 20, -45, 45, -70, 70, 90))
                else:
                    jobs.extend((gray, angle) for angle in (-20, 20, -45, 45, -70, 70))
                futures = [pool.submit(lambda image, angle: list(run_ocr(
                    executable, image, angle, matrix_inverse, (pix.x, pix.y), bounds)), image, angle)
                    for image, angle in jobs]
                for future in futures:
                    yield from future.result()


def normalized(rect, page):
    return tuple(round(value / (page.width if i % 2 == 0 else page.height), 8) for i, value in enumerate(rect))


def vector_context(paths):
    lines, symbols = [], []
    for path in paths:
        # Keep compact closed outlines as potential symbol geometry. Wire
        # hatching and filled glyphs are not connector bodies or leaders.
        rect = path["rect"]
        if path["type"] == "s" and 2 < rect.width < 35 and 2 < rect.height < 35:
            if path["closePath"] or any(item[0] == "re" for item in path["items"]):
                symbols.append(rect)
        if path["type"] == "s":
            for item in path["items"]:
                if item[0] == "l" and 2 <= abs(item[2] - item[1]) <= 370:
                    lines.append((tuple(item[1]), tuple(item[2])))
    return np.asarray(lines, dtype=float).reshape(-1, 2, 2), symbols


def placement_anchor(rect, lines, symbols):
    if not len(lines):
        return None
    point = np.array(center(rect))
    distance = np.linalg.norm(lines - point, axis=2)
    sources, ends = np.where((distance < max(5, min(10, rect.height + 3))) & (distance[:, ::-1] >= 5))
    anchors = []
    for index, side in zip(sources, ends):
        tip = lines[index, 1 - side]
        if any(symbol.contains(pdf.Point(*tip)) for symbol in symbols):
            anchors.append(tip)
    if anchors and all(np.linalg.norm(anchor - anchors[0]) <= 1.5 for anchor in anchors):
        return tuple(anchors[0])
    return None


def shared_identity(lines, harness):
    records = set()
    marker = re.compile(r"(?<![\w-])([A-Z0-9][A-Z0-9_-]{3,})\s*/\s*([A-Z0-9]{1,4})(?![\w/-])", re.I)
    for text, *_ in lines:
        for part, rev in marker.findall(text):
            if any(char.isdigit() for char in part) and any(char.isalpha() for char in part):
                records.add((node_key(part), node_key(rev)))
    target = (node_key(harness.part), node_key(harness.revision))
    return {"found": target in records, "multiple": len(records) > 1,
            "markings": [f"{part}/{rev}" for part, rev in sorted(records)],
            "mismatch": any(part == target[0] for part, _ in records) and target not in records}


def local_variants(tokens, identity):
    parts = {mark.rsplit("/", 1)[0] for mark in identity["markings"]}
    variants = []
    for text, rect, direction, source, _ in tokens:
        if source != "PDF text":
            continue
        codes = re.split(r"\s*[,;/|]\s*", text.strip().upper())
        if not all(re.fullmatch(r"[A-Z][A-Z0-9_-]*\d", code) for code in codes):
            continue
        # A printed shorthand is meaningful only when it resolves to one
        # part number among the full drawing markings.
        matched = [{part for part in parts if part.startswith(code)} for code in codes]
        if all(len(options) == 1 for options in matched):
            variants.append((text, rect, direction, set.union(*matched)))
    return variants


def nearby_annotation(rect, direction, annotations, distance=20):
    point = np.array(center(rect))
    tangent = np.asarray(direction)
    norm = np.linalg.norm(tangent)
    if norm == 0:
        return None
    tangent = tangent / norm
    options = []
    for annotation in annotations:
        _, box, line, *_ = annotation
        axis = np.asarray(line)
        if abs(axis @ tangent) < .87:
            continue
        offset = point - np.array(center(box))
        across = abs(offset @ np.array([-axis[1], axis[0]]))
        corners = np.array([tuple(box.tl), tuple(box.tr), tuple(box.bl), tuple(box.br)])
        beyond = max(0, abs(offset @ axis) - np.ptp(corners @ axis) / 2)
        if across <= distance and beyond <= distance:
            options.append((math.hypot(across, beyond), annotation))
    options.sort(key=lambda option: option[0])
    return options[0][1] if options and (len(options) == 1 or options[1][0] - options[0][0] > 2) else None


def connector_candidates(tokens, vector_tokens, page, number, harness, lines, symbols, identity):
    variants = local_variants(tokens, identity)
    exact_vectors = [token for token in vector_tokens if node_key(token[0]) in harness.connectors]
    outlined_keys = {node_key(token[0]) for token in exact_vectors}
    grouped = defaultdict(list)
    for token in [*exact_vectors, *tokens]:
        text, rect, direction, source, confidence = token
        key = node_key(text)
        if key not in harness.connectors:
            continue
        box = normalized(rect & page, page)
        if box[0] >= box[2] or box[1] >= box[3]:
            continue
        if source == "OCR" and (
            confidence < (80 if key in outlined_keys else 58) or any(
                node_key(other) != key and intersect(box, normalized(bounds & page, page)) >= .45
                for other, bounds, *_ in vector_tokens
                if node_key(other) in outlined_keys or re.fullmatch(re.escape(key) + r"(?:[_-]\w+|[A-Z])", other)
            )
        ):
            continue
        grouped[key].append(token)
    for key, occurrences in grouped.items():
        accepted = []
        housing = harness.connectors[key].housing
        housing_labels = [token for token in tokens if housing and token[4] >= 90
                          and re.search(rf"(?<![\w-]){re.escape(housing)}(?![\w-])", token[0], re.I)]
        for text, rect, direction, source, confidence in sorted(
            occurrences, key=lambda token: ({"PDF text": 0, "Vector OCR": 1, "OCR": 2}[token[3]], -token[4])
        ):
            box = normalized(rect & page, page)
            if any(intersect(box, other) >= .45 for other in accepted):
                continue
            accepted.append(box)
            local = nearby_annotation(rect, direction, variants)
            candidate = evidence(text, number, box, source, "connector", key=key, confidence=confidence)
            candidate["variant"] = "unknown" if identity["multiple"] or not identity["found"] else "applicable"
            if local:
                label, bounds, _, parts = local
                candidate["variant"] = "applicable" if node_key(harness.part) in parts else "other"
                candidate["variant_label"] = label
                candidate["variant_box"] = normalized(bounds & page, page)
            anchor = placement_anchor(rect, lines, symbols) if source != "OCR" else None
            candidate["anchor"] = anchor
            if anchor:
                candidate["endpoint"] = (anchor[0] / page.width, anchor[1] / page.height)
            support = nearby_annotation(rect, direction, housing_labels)
            if support:
                candidate["housing_label"] = support[0]
                candidate["housing_box"] = normalized(support[1] & page, page)
            yield candidate


def housing_evidence(tokens, bounds, number, harness):
    # Shared housing part numbers cannot identify a particular connector.
    owners = defaultdict(list)
    for key, connector in harness.connectors.items():
        if connector.housing:
            owners[node_key(connector.housing)].append(key)
    for text, rect, _, source, _ in tokens:
        keys = owners.get(node_key(text), [])
        if source == "PDF text" and len(keys) == 1:
            yield evidence(text, number, normalized(rect & bounds, bounds), source, "housing", key=keys[0])


def draw_dimension_ends(item, space, lines, points):
    """Recognize a straight dimension line with two extension strokes."""
    if not len(lines) or len(points) < 2:
        return None
    point = np.array(center(item["box"])) * space
    direction = np.array(item["direction"])
    norm = np.linalg.norm(direction)
    if norm == 0:
        return None
    tangent = direction / norm
    normal = np.array([-tangent[1], tangent[0]])
    relative = lines - point
    along = relative @ tangent
    across = relative @ normal
    possible = lines[(along.min(axis=1) < 0) & (along.max(axis=1) > 0) &
                     (abs(across[:, 0] - across[:, 1]) <= 1.2) & (abs(across[:, 0]) < 9)]
    matches = set()
    for segment in possible:
        endpoints = []
        for tip in segment:
            offsets = lines - tip
            x = offsets @ tangent
            y = offsets @ normal
            extension = (abs(x).max(axis=1) < 2) & (y.min(axis=1) < 1.8) & (y.max(axis=1) > -1.8)
            ends = lines[extension].reshape(-1, 2)
            candidates = [key for key, coord in points.items()
                          if len(ends) and np.min(np.linalg.norm(ends - coord, axis=1)) < 2.2]
            if len(candidates) != 1:
                break
            endpoints.append(candidates[0])
        if len(endpoints) == 2 and endpoints[0] != endpoints[1]:
            matches.add(tuple(sorted(endpoints)))
    return next(iter(matches)) if len(matches) == 1 else None


def index_pdf(data, harness, ocr=True):
    found, raw_geometry, pages, notes = {}, {}, [], []
    tesseract = find_tesseract() if ocr else None
    if ocr and not tesseract:
        notes.append("Tesseract is unavailable. Outlined labels can be marked directly on the drawing.")
    with pdf.open(stream=data, filetype="pdf") as doc:
        native = []
        for page in doc:
            native.append((page.rotation, list(tokens_from_pdf(page))))
        identity = shared_identity((token for _, tokens in native for token in tokens), harness)
        for index, (original_rotation, tokens) in enumerate(native, 1):
            page = doc[index - 1]
            page.set_rotation(0)
            directions = Counter(round(math.degrees(math.atan2(dy, dx)) / 90) * 90
                                 for text, _, (dx, dy), _source, _confidence in tokens if len(text) > 4)
            rotate = -directions.most_common(1)[0][0] if directions else original_rotation
            pages.append(dict(width=page.rect.width, height=page.rect.height, rotation=rotate % 360))
            paths = page.get_drawings()
            lines, symbols = vector_context(paths)
            raw_geometry[index] = lines, symbols
            exact = {node_key(text) for text, *_ in tokens} & harness.connectors.keys()
            outlined = []
            if tesseract and (len(exact) < len(harness.connectors) or not tokens):
                try:
                    tokens.extend(positioned_ocr(page, tesseract, rotate))
                except (OSError, subprocess.SubprocessError, ValueError, cv2.error):
                    notes.append(f"OCR was incomplete on page {index}. You can mark missing annotations on the PDF.")
                try:
                    outlined.extend(vector_labels(paths, tokens, harness.connectors, tesseract))
                except (OSError, subprocess.SubprocessError, ValueError, cv2.error):
                    notes.append(f"Outlined label recognition was incomplete on page {index}.")
            units = "mm" if any(re.search(r"\ball dimensions\s+(?:are\s+)?in\s+mm\b", text, re.I)
                                for text, *_ in tokens) else None
            connectors = list(connector_candidates(tokens, outlined, page.rect, index, harness, lines, symbols, identity))
            found.update((item["id"], item) for item in connectors)
            items = []
            for text, rect, direction, source, confidence in tokens:
                key = node_key(text)
                box = normalized(rect & page.rect, page.rect)
                if box[0] >= box[2] or box[1] >= box[3]:
                    continue
                if key in harness.connectors:
                    continue
                if key in harness.names:
                    items.append(evidence(text, index, box, source, "node", key=key, confidence=confidence))
                elif parsed := parse_dimension(text, units):
                    items.append(evidence(text, index, box, source, "dimension", direction=direction,
                                          confidence=confidence, **parsed))
            groups = {}
            # Prefer original text over OCR where they describe the same glyphs.
            for item in sorted(items, key=lambda item: (item["source"] != "PDF text", -item["confidence"])):
                key = (item["kind"], item.get("key", node_key(item["text"])))
                existing = groups.setdefault(key, [])
                if any(intersect(item["box"], other["box"]) >= 0.5 for other in existing):
                    continue
                existing.append(item)
                found[item["id"]] = item
            found.update((item["id"], item) for item in housing_evidence(tokens, page.rect, index, harness))
    anchors, spans = {}, {}
    if identity["found"] and not identity["multiple"]:
        for key in harness.connectors:
            candidates = [e for e in found.values() if e.get("key") == key and e["kind"] == "connector"]
            if len(candidates) == 1 and candidates[0]["anchor"] and candidates[0]["source"] == "PDF text":
                item = candidates[0]
                anchors[key] = (item["page"], item["anchor"])
        edges = {tuple(sorted((b.start, b.end))) for b in harness.branches if not b.condition}
        for item in found.values():
            if item["kind"] != "dimension" or not item["value_mm"] or item["source"] != "PDF text":
                continue
            page = pages[item["page"] - 1]
            points = {key: point for key, (number, point) in anchors.items() if number == item["page"]}
            span = draw_dimension_ends(item, (page["width"], page["height"]), raw_geometry[item["page"]][0], points)
            if span in edges and not item["reference"]:
                spans.setdefault(span, []).append(item["id"])
    return DrawingIndex(pages, found, anchors, spans, identity, notes)


def intersect(a, b):
    overlap = max(0, min(a[2], b[2]) - max(a[0], b[0])) * max(0, min(a[3], b[3]) - max(a[1], b[1]))
    return overlap / max(1e-12, min((a[2] - a[0]) * (a[3] - a[1]), (b[2] - b[0]) * (b[3] - b[1])))
