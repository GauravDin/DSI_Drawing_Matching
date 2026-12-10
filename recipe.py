"""Parse the Capital HarnessXC export and build auditable connector routes."""

from collections import defaultdict, deque
from dataclasses import dataclass
from decimal import Decimal
import re


def node_key(text):
    return "".join(text.upper().split())


NUMBER = r"[+-]?(?:\d+(?:\.\d+)?|\.\d+)"
XYZ = re.compile(fr"x({NUMBER})y({NUMBER})z({NUMBER})", re.I)


@dataclass(frozen=True)
class Connector:
    name: str
    line: int
    condition: str
    housing: str = ""


@dataclass(frozen=True)
class Branch:
    start: str
    end: str
    line: int
    condition: str


@dataclass
class Harness:
    part: str
    revision: str
    customer: str
    connectors: dict[str, Connector]
    branches: list[Branch]
    points: dict[str, tuple[float, float]]
    names: dict[str, str]


def read_dsi(data):
    try:
        content = data.decode("utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig")
    except UnicodeDecodeError:
        content = data.decode("cp1252", errors="replace")
    sections = defaultdict(list)
    section = ""
    for line, text in enumerate(content.splitlines(), 1):
        text = text.strip()
        if text.startswith("%") or text.casefold() == "! harness name information":
            section = text[1:].strip().casefold()
        elif text and not text.startswith("!"):
            sections[section].append((line, [field.strip() for field in text.split(":")]))

    headers = sections["harness name information"]
    if len(headers) != 1:
        lines = ", ".join(str(line) for line, _ in headers) or "none"
        raise ValueError(f"Harness name information needs one part record. Found records on lines {lines}.")
    if len(headers[0][1]) < 7 or not all(headers[0][1][5:7]):
        raise ValueError(f"Harness name information, line {headers[0][0]}, needs a Motherson part number and revision.")
    _, header = headers[0]
    connectors = {}
    names = {}
    for line, fields in sections["harness main node components"]:
        if len(fields) > 4 and fields[4].upper() == "CONNECTOR":
            key = node_key(fields[0])
            if not key or key in connectors:
                raise ValueError(f"Missing or duplicate connector identifier on DSI line {line}.")
            connectors[key] = Connector(fields[0], line, fields[5] if len(fields) > 5 else "",
                                        fields[8] if len(fields) > 8 else "")
            names[key] = fields[0]
    if not connectors:
        raise ValueError("The DSI does not contain any CONNECTOR records in Harness main node components.")

    coordinates = defaultdict(set)
    branches = []
    for line, fields in sections["harness branch configuration"]:
        if len(fields) < 8 or not fields[0] or not fields[3]:
            raise ValueError(f"Harness branch configuration, line {line}, has an incomplete branch record.")
        for offset in (0, 3):
            node = node_key(fields[offset])
            names.setdefault(node, fields[offset])
            match = XYZ.fullmatch(fields[offset + 2])
            if match:
                coordinates[node].add(tuple(map(float, match.groups()[:2])))
        branches.append(Branch(node_key(fields[0]), node_key(fields[3]), line, fields[7]))
    points = {node: next(iter(values)) for node, values in coordinates.items() if len(values) == 1}
    return Harness(header[5], header[6], header[0], connectors, branches, points, names)


@dataclass(frozen=True)
class Dimension:
    id: str
    value: Decimal
    printed: str
    point: tuple[float, float]
    source: str
    ends: tuple[tuple[float, float], tuple[float, float]] | None = None


@dataclass(frozen=True)
class Pair:
    start: str
    end: str
    nodes: tuple[str, ...]
    branches: tuple[int, ...]
    length: Decimal | None
    status: str
    evidence: tuple[str, ...] = ()
    gaps: tuple[tuple[str, str], ...] = ()
    conditions: tuple[str, ...] = ()


def graph_routes(harness, matched):
    edges = defaultdict(list)
    for branch in harness.branches:
        edges[branch.start].append((branch.end, branch))
        edges[branch.end].append((branch.start, branch))
    # An edge on a cycle can't prove a unique physical route. Remove each edge
    # in turn and test connectivity between its endpoints to find bridges.
    bridges = set()
    for branch in harness.branches:
        seen = {branch.start}
        queue = [branch.start]
        for current in queue:
            for node, other in edges[current]:
                if other.line != branch.line and node not in seen:
                    seen.add(node)
                    queue.append(node)
        if branch.end not in seen:
            bridges.add(branch.line)
    keys = sorted(matched)
    for index, start in enumerate(keys[:-1]):
        previous = {start: (None, None)}
        queue = deque([start])
        while queue:
            parent = queue.popleft()
            for key, branch in edges[parent]:
                if key not in previous:
                    previous[key] = (parent, branch)
                    queue.append(key)
        for end in keys[index + 1:]:
            if end not in previous:
                yield start, end, (), (), "Disconnected"
                continue
            nodes = [end]
            branches = []
            while nodes[-1] != start:
                parent, branch = previous[nodes[-1]]
                nodes.append(parent)
                branches.append(branch)
            if any(branch.line not in bridges for branch in branches):
                yield start, end, (), (), "Ambiguous route"
            else:
                yield start, end, tuple(reversed(nodes)), tuple(reversed(branches)), ""


def route_dimensions(nodes, spans, dimensions, decisions):
    """Find exact covers of the route and prefer the fewest drawing spans."""
    positions = {node: index for index, node in enumerate(nodes)}
    outgoing = defaultdict(list)
    occupied = set()
    for span, candidates in spans.items():
        if any(node not in positions for node in span):
            continue
        left, right = sorted(positions[node] for node in span)
        if left == right:
            continue
        selected = decisions.get(span)
        items = (selected,) if selected in candidates else candidates
        occupied.update(range(left, right))
        outgoing[left].extend((right, dimensions[item]) for item in items)

    # Track min/max totals across all exact covers and a representative cover
    # with the fewest spans. These are sufficient to detect any disagreement.
    covers = {len(nodes) - 1: (Decimal(0), Decimal(0), Decimal(0), ())}
    for left in range(len(nodes) - 2, -1, -1):
        choices = []
        for right, dim in outgoing[left]:
            if right in covers:
                low, high, total, evidence = covers[right]
                choices.append((low + dim.value, high + dim.value, total + dim.value, (dim.id, *evidence)))
        if choices:
            preferred = min(choices, key=lambda choice: (len(choice[3]), choice[3]))
            covers[left] = (min(choice[0] for choice in choices), max(choice[1] for choice in choices), *preferred[2:])
    if 0 in covers:
        low, high, total, evidence = covers[0]
        if high != low:
            reachable = {0}
            competing = []
            for left in range(len(nodes) - 1):
                if left in reachable:
                    for right, dim in outgoing[left]:
                        if right in covers:
                            reachable.add(right)
                            competing.append(dim.id)
            return None, "Conflicting dimensions", tuple(dict.fromkeys(competing)), ()
        return total, "Verified", evidence, ()

    available = tuple(dict.fromkeys(dim.id for choices in outgoing.values() for _, dim in choices))
    gaps = tuple((nodes[i], nodes[i + 1]) for i in range(len(nodes) - 1) if i not in occupied)
    return None, "Missing dimensions" if gaps else "Overlapping dimensions", available, gaps


def make_pairs(harness, matched, spans, dimensions, decisions):
    for start, end, nodes, branches, status in graph_routes(harness, matched):
        if status:
            yield Pair(start, end, (), (), None, status)
            continue
        conditions = {branch.condition for branch in branches}
        conditions.update(harness.connectors[key].condition for key in (start, end))
        length, status, evidence, gaps = route_dimensions(nodes, spans, dimensions, decisions)
        yield Pair(start, end, nodes, tuple(branch.line for branch in branches), length, status,
                   evidence, gaps, tuple(sorted(conditions - {""})))
