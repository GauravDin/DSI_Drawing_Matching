"""Loopback API for importing, reviewing, and reopening connector recipes."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from decimal import Decimal
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock, RLock
from typing import Literal

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from pdf_evidence import DrawingIndex, center, evidence, index_pdf, inspect_pdf, intersect, parse_dimension
from recipe import Dimension, Harness, graph_routes, node_key, read_dsi, route_dimensions

ROOT = Path(__file__).resolve().parent
LIMIT = 80 * 1024 * 1024
HOST = "127.0.0.1"


def state_path(state_dir=None):
    return Path(state_dir or os.environ.get("RECIPE_STATE", ROOT / ".pdf-recipes")).resolve()


def server_identity(state_dir=None):
    scope = f"{ROOT}\n{state_path(state_dir)}"
    return {"service": "Harness Recipe", "workspace": sha256(scope.encode("utf-8")).hexdigest()}


class Review(BaseModel):
    action: Literal["connector", "dimension", "reject", "clear"]
    candidate: str | None = None
    connector: str | None = None
    start: str | None = None
    end: str | None = None
    page: int | None = None
    box: tuple[float, float, float, float] | None = None
    text: str = Field(default="", max_length=80)
    unit: Literal["mm", "cm", "m", "in"] | None = None
    trace: list[tuple[float, float]] = Field(default_factory=list, max_length=40)
    endpoint: tuple[float, float] | None = None
    confirmed: bool = False


def atomic_write(path, data):
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        stream.write(data)
        temp = Path(stream.name)
    try:
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


@dataclass
class Job:
    key: str
    directory: Path
    harness: Harness
    files: dict
    routes: list
    index: DrawingIndex | None = None
    note: str = ""
    state: str = "processing"
    lock: RLock = field(default_factory=RLock)

    def decisions(self):
        path = self.directory / "review.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}

    def save(self, review):
        atomic_write(self.directory / "review.json", json.dumps(review).encode("utf-8"))


def build_job(key, directory, harness, files):
    return Job(key, directory, harness, files, list(graph_routes(harness, harness.connectors)))


def matched_connectors(job, review):
    result = {}
    rejected = set(review.get("rejected", ()))
    for key in job.harness.connectors:
        saved = review.get("connectors", {}).get(key)
        if saved and saved["id"] not in rejected:
            if connector_conflict(saved, job.index):
                continue
            current = job.index.evidence.get(saved["id"], {})
            result[key] = {**current, **saved, "variant": "applicable"}
        elif key in job.index.anchors:
            item = next(item for item in job.index.evidence.values() if item.get("key") == key)
            if item["id"] not in rejected:
                result[key] = {**item, "verified_by": "Automatic"}
    return result


def connector_conflict(item, index):
    for candidate in index.evidence.values():
        if (candidate["kind"] != "connector" or candidate["page"] != item["page"]
                or intersect(candidate["box"], item["box"]) < .55):
            continue
        if candidate.get("key") == node_key(item["text"]) and candidate["variant"] == "other":
            return "The marked label is beside a drawing variant for a different part."
        if candidate["source"] in {"PDF text", "Vector OCR"} and candidate["key"] != node_key(item["text"]):
            return "The marked location contains a different connector identifier."
    return ""


def connector_payload(key, connector, items, placed):
    candidates = [item for item in items if item["kind"] == "connector" and item["key"] == key]
    support = [] if candidates or key in placed else [
        item["id"] for item in items if item["kind"] == "housing" and item["key"] == key
    ]
    candidates.sort(key=lambda item: (
        {"applicable": 0, "unknown": 1, "other": 2}[item["variant"]],
        not item.get("endpoint"), not item.get("housing_box"), -item["confidence"],
    ))
    placement = placed.get(key)
    variants = {item["variant"] for item in candidates}
    applicability = ("Applies" if placement or "applicable" in variants else
                     "Review variant" if "unknown" in variants else
                     "Other variant only" if variants else "Awaiting label")
    if placement or any(item["source"] != "OCR" for item in candidates):
        label_status = "Label found"
    elif candidates:
        label_status = "OCR candidate"
    else:
        label_status = "Housing only" if support else "Label not found"
    return {
        "key": key, "name": connector.name, "line": connector.line, "condition": connector.condition,
        "placement": placement, "candidates": [item["id"] for item in candidates], "housing_evidence": support,
        "label_status": label_status,
        "placement_status": placement["verified_by"] if placement else (
            "Endpoint candidate" if any(item.get("endpoint") and item["variant"] != "other" for item in candidates)
            else "Placement required"
        ),
        "variant_status": applicability,
    }


def active_dimensions(job, review):
    rejected = set(review.get("rejected", ()))
    manual = {tuple(item["span"]): item["id"] for item in review.get("dimensions", {}).values()
              if item["id"] not in rejected}
    manually_bound = set(manual.values())
    items = dict(review.get("dimensions", {}))
    spans = {}
    for span, ids in job.index.spans.items():
        if span in manual:
            continue
        for key in ids:
            if key not in rejected and key not in manually_bound:
                page = job.index.pages[job.index.evidence[key]["page"] - 1]
                trace = [(point[0] / page["width"], point[1] / page["height"])
                         for _, point in (job.index.anchors[node] for node in span)]
                items[key] = {**job.index.evidence[key], "verified_by": "Automatic", "span": span, "trace": trace}
                spans.setdefault(span, []).append(key)
    spans.update({span: [key] for span, key in manual.items()})
    return spans, items


def recipe_payload(job, changed=()):
    harness = job.harness
    review = job.decisions()
    result = {"id": job.key, "state": job.state, "error": job.note, "files": job.files,
              "harness": {"part": harness.part, "revision": harness.revision, "customer": harness.customer,
                          "branches": len(harness.branches)}, "names": harness.names, "changed": changed}
    if job.state != "ready":
        return result
    index = job.index
    placed = matched_connectors(job, review)
    rejected = set(review.get("rejected", ()))
    items = {key: item for key, item in index.evidence.items() if key not in rejected}
    spans, measured = active_dimensions(job, review)
    dimensions = {key: Dimension(key, Decimal(item["value_mm"]), item["text"], center(item["box"]), item["source"])
                  for key, item in measured.items()}
    result.update(pages=index.pages, identity=index.identity, notes=index.notes, evidence=items)
    result["connectors"] = [connector_payload(key, connector, items.values(), placed)
                            for key, connector in harness.connectors.items()]
    pairs = []
    for start, end, nodes, branches, route_status in job.routes:
        conditions = {branch.condition for branch in branches}
        conditions.update(harness.connectors[key].condition for key in (start, end))
        status, length, ids, gaps = route_status, None, (), ()
        if not status:
            length, status, ids, gaps = route_dimensions(nodes, spans, dimensions, {})
            if start not in placed or end not in placed:
                status, length = "Placement required", None
        pairs.append({
            "id": f"{start}~{end}", "start": start, "end": end, "nodes": nodes,
            "lines": [b.line for b in branches], "conditions": sorted(conditions - {""}),
            "length": format(length.normalize(), "f") if length is not None else None, "status": status,
            "spans": [measured[key] for key in ids], "gaps": gaps,
        })
    result["pairs"] = pairs
    return result


def apply_review(job, command, review):
    index = job.index
    placed = review.setdefault("connectors", {})
    dimensions = review.setdefault("dimensions", {})
    rejected = set(review.get("rejected", ()))
    item = (index.evidence.get(command.candidate) or dimensions.get(command.candidate)
            or next((item for item in placed.values() if item["id"] == command.candidate), None))
    if command.action == "reject":
        if not item:
            raise ValueError("Select an annotation to exclude.")
        rejected.add(item["id"])
    elif command.action == "clear":
        if command.connector:
            placed.pop(command.connector, None)
        if command.candidate:
            rejected.discard(command.candidate)
            dimensions.pop(command.candidate, None)
    else:
        if not command.confirmed:
            raise ValueError("Confirm that this annotation applies to the selected part and revision.")
        if not item:
            page, box = command.page, command.box
            if not page or not 1 <= page <= len(index.pages) or not box or not (
                0 <= box[0] < box[2] <= 1 and 0 <= box[1] < box[3] <= 1
            ):
                raise ValueError("Mark the visible annotation on the drawing.")
            item = evidence(command.text.strip(), page, box, "Manual transcription", command.action)
        item = {**item, "verified_by": "Reviewer"}
        rejected.discard(item["id"])
        if command.action == "connector":
            if (command.connector not in job.harness.connectors or item["kind"] != "connector"
                    or node_key(item["text"]) != command.connector):
                raise ValueError("The drawing label must match this DSI connector, including any suffix.")
            if conflict := connector_conflict(item, index):
                raise ValueError(conflict)
            if command.endpoint is not None:
                if any(not 0 <= coordinate <= 1 for coordinate in command.endpoint):
                    raise ValueError("Mark the endpoint on the same drawing page as its label.")
                item["endpoint"] = command.endpoint
            item["variant"] = "applicable"
            placed[command.connector] = item
        else:
            start, end = command.start, command.end
            if not start or not end or start == end or not any(
                start in nodes and end in nodes for _, _, nodes, _, _ in job.routes
            ):
                raise ValueError("Choose two distinct nodes on a valid DSI route.")
            parsed = parse_dimension(item["text"], command.unit)
            if item["kind"] != "dimension" or not parsed:
                raise ValueError("Enter the complete printed nominal dimension, including any tolerance.")
            if not parsed["value_mm"]:
                raise ValueError("Confirm the units of this printed dimension.")
            if command.trace and (len(command.trace) < 2 or any(
                not (0 <= x <= 1 and 0 <= y <= 1) for x, y in command.trace
            )):
                raise ValueError("A span trace needs at least two points on the annotation page.")
            span = sorted((start, end))
            dimensions = {key: value for key, value in dimensions.items()
                          if value["span"] != span and key != item["id"]}
            dimensions[item["id"]] = {**item, **parsed, "span": span, "trace": command.trace}
    review.update(dimensions=dimensions, rejected=sorted(rejected))


def create_app(state_dir=None, ocr=True):
    state = state_path(state_dir)
    app = FastAPI(title="Harness Recipe")
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=[HOST, "localhost", "testserver"])
    jobs = {}
    guard = Lock()
    worker = ThreadPoolExecutor(max_workers=1)

    @app.get("/api/health")
    def health():
        return server_identity(state)

    def process(job):
        try:
            index = index_pdf((job.directory / "drawing.pdf").read_bytes(), job.harness, ocr=ocr)
            with job.lock:
                job.index = index
                job.state = "ready"
        except Exception:
            logging.exception("PDF indexing failed")
            with job.lock:
                job.state = "failed"
                job.note = "The drawing could not be indexed. Reopen the input files to try again."

    def get_job(key):
        if not (len(key) == 64 and set(key) <= set("abcdef0123456789")):
            raise HTTPException(404, "Recipe not found.")
        with guard:
            job = jobs.get(key)
            if job:
                return job
            directory = state / key
            if not (directory / "files.json").exists():
                raise HTTPException(404, "Recipe not found.")
            harness = read_dsi((directory / "harness.dsi").read_bytes())
            job = build_job(key, directory, harness, json.loads((directory / "files.json").read_text()))
            jobs[key] = job
            worker.submit(process, job)
            return job

    def ingest(dsi, drawing, files):
        try:
            harness = read_dsi(dsi)
            inspect_pdf(drawing)
        except ValueError as error:
            raise HTTPException(422, str(error)) from error
        key = sha256(sha256(dsi).digest() + sha256(drawing).digest()).hexdigest()
        with guard:
            job = jobs.get(key)
            if not job or job.state == "failed":
                directory = state / key
                directory.mkdir(parents=True, exist_ok=True)
                atomic_write(directory / "harness.dsi", dsi)
                atomic_write(directory / "drawing.pdf", drawing)
                atomic_write(directory / "files.json", json.dumps(files).encode())
                job = build_job(key, directory, harness, files)
                jobs[key] = job
                worker.submit(process, job)
        with job.lock:
            return recipe_payload(job)

    @app.post("/api/recipes", status_code=202)
    def upload(dsi: UploadFile = File(), drawing: UploadFile = File()):
        files = {"dsi": dsi.filename or "", "drawing": drawing.filename or ""}
        if not files["dsi"].lower().endswith(".dsi") or not files["drawing"].lower().endswith(".pdf"):
            raise HTTPException(422, "Choose one .dsi file and one .pdf drawing.")
        first, second = dsi.file.read(LIMIT + 1), drawing.file.read(LIMIT + 1)
        if not first or not second or max(len(first), len(second)) > LIMIT:
            raise HTTPException(413, "Each input must contain data and be no larger than 80 MB.")
        return ingest(first, second, files)

    @app.post("/api/sample", status_code=202)
    def sample():
        dsis, pdfs = list(ROOT.glob("*.dsi")), list(ROOT.glob("*.pdf"))
        if len(dsis) != 1 or len(pdfs) != 1:
            raise HTTPException(404, "Choose the input files to open a recipe.")
        return ingest(dsis[0].read_bytes(), pdfs[0].read_bytes(), {"dsi": dsis[0].name, "drawing": pdfs[0].name})

    @app.get("/api/recipes/{key}")
    def read(key: str):
        job = get_job(key)
        with job.lock:
            return recipe_payload(job)

    @app.get("/api/recipes/{key}/drawing")
    def drawing(key: str):
        return FileResponse(get_job(key).directory / "drawing.pdf", media_type="application/pdf")

    @app.patch("/api/recipes/{key}/review")
    def review(key: str, change: Review):
        job = get_job(key)
        with job.lock:
            if job.state != "ready":
                raise HTTPException(409, "The drawing is still being processed.")
            previous = {pair["id"]: pair for pair in recipe_payload(job)["pairs"]}
            decisions = job.decisions()
            try:
                apply_review(job, change, decisions)
            except ValueError as error:
                raise HTTPException(422, str(error)) from error
            job.save(decisions)
            result = recipe_payload(job)
            result["changed"] = [pair["id"] for pair in result["pairs"] if pair != previous[pair["id"]]]
            return result

    if (ROOT / "dist").is_dir():
        app.mount("/", StaticFiles(directory=ROOT / "dist", html=True), name="frontend")
    return app


app = create_app()
