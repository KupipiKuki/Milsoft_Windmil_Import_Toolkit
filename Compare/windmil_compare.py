#!/usr/bin/env python3
"""Compare WindMil ASCII exports and produce a same-stem WindMil Review bundle."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict, deque
import csv
from dataclasses import dataclass, field
from hashlib import sha256
import io
import json
import math
from pathlib import Path, PurePosixPath
import shutil
import sys
import tempfile
from zipfile import BadZipFile, ZipFile

LINE = {"1", "3"}
ROOT = {"", "root", "0"}
ROOT_GUID = "00000001-0000-0000-0000-000000000000"
PHASES = dict(zip("1234567", ("A", "B", "C", "AB", "AC", "BC", "ABC")))
CLOSED = {"c", "l"}
POINTS = 12


def key(value):
    return value.strip().casefold()


def guid(value):
    value = key(value).strip("{}")
    return "" if value == "00000000-0000-0000-0000-000000000000" else value


def col(row, n):
    return row[n - 1].strip() if len(row) >= n else ""


def point(x, y):
    try:
        p = float(x), float(y)
        return p if all(math.isfinite(v) and abs(v) < 1e15 for v in p) else None
    except ValueError:
        return None


def coordinates(row, n):
    return point(col(row, n), col(row, n + 1))


def read_rows(raw):
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = raw.decode("utf-16")
    else:
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("cp1252")
    return [row for row in csv.reader(io.StringIO(text, newline=""), strict=True) if any(row)]


def read_inputs(path):
    """Read one STD and its same-stem MPT/SEQ without extracting input ZIPs."""
    roles = (".std", ".mpt", ".seq")
    if path.suffix.casefold() == ".zip":
        with ZipFile(path) as archive:
            names = [n for n in archive.namelist() if not n.endswith("/")]
            models = [n for n in names if PurePosixPath(n).suffix.casefold() == ".std"]
            if len(models) != 1:
                raise ValueError(f"{path} must contain exactly one STD")
            stem = models[0][:-4].casefold()
            assets = {}
            for n in names:
                if n[-4:].casefold() in roles and n[:-4].casefold() == stem:
                    role = n[-4:].casefold()
                    if role in assets:
                        raise ValueError(f"{path} contains duplicate {role} files")
                    assets[role] = (n, archive.read(n))
            return assets
    if path.suffix.casefold() != ".std":
        raise ValueError(f"Expected a ZIP or STD: {path}")
    assets = {".std": (path.name, path.read_bytes())}
    for n in sorted(path.parent.iterdir()):
        role = n.suffix.casefold()
        if n.is_file() and role in roles[1:] and n.stem.casefold() == path.stem.casefold():
            if role in assets:
                raise ValueError(f"{path} has duplicate {role} companions")
            assets[role] = (n.name, n.read_bytes())
    return assets


@dataclass
class Element:
    row: list[str]
    name: str
    id: str
    guid: str
    type: str
    phases: str
    position: tuple | None
    attachment: tuple | None
    path: tuple = ()
    samples: tuple = ()
    parents: dict = field(default_factory=dict)
    neighbors: set = field(default_factory=set)
    mate: str | None = None

    @property
    def anchor(self):
        return self.position or self.attachment

    @property
    def feeder(self):
        return self.type == "10" and key(col(self.row, 17)) in {"1", "true"}

    def ref(self):
        return {"name": self.name, "guid": self.guid, "type": int(self.type)}


def resample(path):
    if not path:
        return ()
    distance = [0.0]
    for first, last in zip(path, path[1:]):
        distance.append(distance[-1] + math.dist(first, last))
    if not distance[-1]:
        return (path[0],) * (POINTS + 1)
    out = [path[0]]
    j = 1
    for i in range(1, POINTS):
        target = distance[-1] * i / POINTS
        while distance[j] < target:
            j += 1
        delta = distance[j] - distance[j - 1]
        t = (target - distance[j - 1]) / delta if delta else 0
        out.append(tuple(a + (b - a) * t for a, b in zip(path[j - 1], path[j])))
    return (*out, path[-1])


class Model:
    def __init__(self, path):
        self.assets = read_inputs(path)
        self.name = path.name
        rows = read_rows(self.assets[".std"][1])
        if rows and key(rows[0][0]) in {"milsoft std wm ascii", "milsoft std ascii"}:
            if key(col(rows[0], 2)) == "equipment":
                raise ValueError(f"{path} is an equipment export")
            rows = rows[1:]
        if not rows:
            raise ValueError(f"No STD elements in {path}")
        self.elements = {}
        self.by_guid = {}
        self.diagnostics = []
        self.unmatched_vertices = 0
        for row in rows:
            name, type_ = col(row, 1), col(row, 2)
            id_, uid = key(name), guid(col(row, 50))
            if len(row) < 7 or id_ in ROOT or not type_.isdecimal():
                raise ValueError(f"{path}: invalid STD element {name!r}")
            if id_ in self.elements or (uid and uid in self.by_guid):
                raise ValueError(f"{path}: duplicate STD name or GUID for {name}")
            raw = key(col(row, 3)).upper()
            phases = PHASES.get(raw, "".join(p for p in "ABC" if p in raw) if raw and set(raw) <= set("ABC") else "")
            obj = Element(row, name, id_, uid, type_, phases, coordinates(row, 6), coordinates(row, 57))
            self.elements[id_] = obj
            if uid:
                self.by_guid[uid] = id_
        vertices = defaultdict(list)
        if ".mpt" in self.assets:
            for row in read_rows(self.assets[".mpt"][1]):
                id_, uid = key(col(row, 1)), guid(col(row, 4))
                owner = self.elements.get(id_)
                p = coordinates(row, 2)
                if owner and owner.type in LINE and (not uid or owner.guid == uid) and p is not None:
                    vertices[id_].append(p)
                else:
                    self.unmatched_vertices += 1
        self.mpt_vertices = sum(map(len, vertices.values()))
        for e in self.elements.values():
            start = coordinates(e.row, 32) if e.type in LINE else None
            if start is not None and e.position is not None:
                e.path = (start, *vertices[e.id], e.position)
                e.samples = resample(e.path)
            if not e.phases:
                self.diagnostic(e, "unknown_phase", value=col(e.row, 3))
            multi = e.type == "8" and key(col(e.row, 31)) in {"1", "true"}
            for phase in e.phases:
                i = "ABC".index(phase)
                cols = (28 + i, 34 + i) if multi else (4, 51)
                name, uid = (col(e.row, n) for n in cols)
                state, parent = self.link(name, uid)
                if multi and state == "root":
                    state = "unresolved"
                if state == "ok" and phase not in self.elements[parent].phases:
                    state = "phase_unavailable"
                e.parents[phase] = state, parent
                if parent is not None and parent != e.id:
                    e.neighbors.add(parent)
                    self.elements[parent].neighbors.add(e.id)
                if state not in {"ok", "root"}:
                    self.diagnostic(e, f"parent_{state}", phase=phase, parent=name, parent_guid=uid)
        for e in self.elements.values():
            if e.type != "6":
                continue
            state, mate = self.link(col(e.row, 11), col(e.row, 49))
            if state == "ok" and mate != e.id and self.elements[mate].type == "6":
                other = self.elements[mate]
                if self.link(col(other.row, 11), col(other.row, 49)) == ("ok", e.id):
                    e.mate = mate
                    continue
            self.diagnostic(e, "switch_mate_unverified", mate=col(e.row, 11))
        self.pairs = {e.id: self.elements[e.mate] for e in self.elements.values() if e.mate and e.id < e.mate}

    def diagnostic(self, obj, code, **context):
        self.diagnostics.append({"code": code, **obj.ref(), **context})

    def link(self, name, raw_guid):
        name, uid = key(name), guid(raw_guid)
        by_name, by_id = self.elements.get(name), self.by_guid.get(uid)
        if name in ROOT and uid in {"", ROOT_GUID}:
            return "root", None
        if name not in ROOT and uid and (not by_name or by_name.id != by_id):
            return "inconsistent" if by_name or by_id else "unresolved", None
        if by_name or by_id:
            return "ok", by_name.id if by_name else by_id
        return "unresolved", None

    def describe(self):
        return {
            "input": self.name,
            "files": {ext[1:]: {"name": member, "sha256": sha256(raw).hexdigest()}
                      for ext, (member, raw) in self.assets.items()},
            "elements": len(self.elements), "types": dict(Counter(e.type for e in self.elements.values())),
            "mpt_vertices": self.mpt_vertices, "unmatched_mpt_vertices": self.unmatched_vertices,
            "diagnostics": self.diagnostics,
        }


class Grid:
    def __init__(self, radius):
        self.radius = radius
        self.cells = defaultdict(set)

    def cell(self, p):
        return tuple(math.floor(x / self.radius) for x in p)

    def put(self, category, p, id_):
        if p is not None:
            i, j = self.cell(p)
            self.cells[category, i, j].add(id_)

    def near(self, category, p):
        if p is not None:
            i, j = self.cell(p)
            for x in range(i - 1, i + 2):
                for y in range(j - 1, j + 2):
                    yield from self.cells.get((category, x, y), ())


@dataclass(frozen=True)
class Fit:
    distance: float
    endpoint: float
    shape: float | None = None
    reversed: bool = False

    def json(self):
        result = {"distance": round(self.distance, 7), "endpoint_delta": round(self.endpoint, 7)}
        if self.shape is not None:
            result.update(path_delta=round(self.shape, 7), reversed_path=self.reversed)
        return result


def line_fit(a, b, compare_path):
    first, last = a.path[0], a.path[-1]
    forward = max(math.dist(first, b.path[0]), math.dist(last, b.path[-1]))
    backward = max(math.dist(first, b.path[-1]), math.dist(last, b.path[0]))
    choices = []
    for reverse, endpoint in ((False, forward), (True, backward)):
        other = b.samples[::-1] if reverse else b.samples
        shape = max(math.dist(p, q) for p, q in zip(a.samples, other)) if compare_path else None
        # Endpoints establish identity. Path shape ranks geometrically similar candidates.
        score = endpoint + (min(shape, max(1.0, endpoint) * 2) * 0.5 if shape is not None else 0)
        choices.append(Fit(score, endpoint, shape, reverse))
    return min(choices, key=lambda f: (f.endpoint, f.distance)) if not compare_path else min(
        choices, key=lambda f: (f.distance, f.endpoint))


def eligible_candidates(a, b, radius, have_mpt):
    grid = Grid(radius)
    for e in b.elements.values():
        if e.type in LINE and e.path:
            grid.put(e.type, e.path[0], e.id)
            grid.put(e.type, e.path[-1], e.id)
        elif e.type not in LINE:
            grid.put(e.type, e.anchor, e.id)
    out = {}
    for e in a.elements.values():
        p = (e.path[0] if e.path else None) if e.type in LINE else e.anchor
        options = {}
        for candidate in sorted(set(grid.near(e.type, p))):
            other = b.elements[candidate]
            fit = line_fit(e, other, have_mpt) if e.type in LINE else Fit(
                math.dist(p, other.anchor), math.dist(p, other.anchor))
            if fit.endpoint <= radius:
                options[candidate] = fit
        if options:
            out[e.id] = options
    return out


def unique_choice(options, margin):
    """Choose within the geometry margin only if context distinguishes the options."""
    if not options:
        return None
    near = sorted(options, key=lambda row: (row[1], -row[2], row[0]))
    best_fit = near[0][1]
    close = [o for o in near if o[1] <= best_fit + margin]
    strongest = max(o[2] for o in close)
    winners = [o for o in close if o[2] == strongest]
    return winners[0] if len(winners) == 1 else None


def spatial_matches(a, b, candidates, margin):
    paired, inverse, evidence = {}, {}, {}
    # A confirmed neighbor can disambiguate other objects on the next pass.
    while True:
        left, right = defaultdict(list), defaultdict(list)
        for id_, options in candidates.items():
            if id_ in paired or a.elements[id_].type == "6":
                continue
            anchored = {paired[n] for n in a.elements[id_].neighbors if n in paired}
            for other, fit in options.items():
                if other in inverse:
                    continue
                context = len(anchored & b.elements[other].neighbors)
                left[id_].append((other, fit.distance, context))
                right[other].append((id_, fit.distance, context))
        choice = {id_: unique_choice(options, margin) for id_, options in right.items()}
        found = []
        for id_, options in left.items():
            winner = unique_choice(options, margin)
            if winner and choice.get(winner[0]) and choice[winner[0]][0] == id_:
                found.append((id_, winner[0], winner[2]))
        if not found:
            return paired, inverse, evidence
        for id_, other, context in found:
            paired[id_] = other
            inverse[other] = id_
            basis = ["type", "endpoints" if a.elements[id_].type in LINE else "location"]
            if candidates[id_][other].shape is not None:
                basis.append("mpt_path")
            if context:
                basis.append("matched_neighbors")
            evidence[id_] = {"basis": basis, **candidates[id_][other].json(), "matched_neighbors": context}


def switch_matches(a, b, candidates, paired, inverse, evidence, margin):
    """Match a reciprocal pair first, then orient its sides against external attachments."""
    left, right, alternatives = defaultdict(list), defaultdict(list), {}
    def context(id_, mate, other, other_mate):
        source, target = a.elements[id_], b.elements[other]
        mapped = {paired[n] for n in source.neighbors - {mate} if n in paired}
        score = len(mapped & (target.neighbors - {other_mate}))
        source_roots = source.parents and all(state == "root" for state, _ in source.parents.values())
        target_roots = target.parents and all(state == "root" for state, _ in target.parents.values())
        if source_roots and target_roots:
            score += 1
        return score
    for first, second in a.pairs.items():
        second = second.id
        candidates1, candidates2 = candidates.get(first, {}), candidates.get(second, {})
        for x in candidates1:
            y = b.elements[x].mate
            if y not in candidates2:
                continue
            pair_id = min(x, y)
            cost = max(candidates1[x].distance, candidates2[y].distance)
            support = context(first, second, x, y) + context(second, first, y, x)
            alternatives.setdefault((first, pair_id), []).append((x, cost, support))
    for (first, other), options in alternatives.items():
        orient = unique_choice(options, margin)
        best = orient or min(options, key=lambda row: (row[1], -row[2], row[0]))
        left[first].append((other, best[1], best[2]))
        right[other].append((first, best[1], best[2]))
    back = {other: unique_choice(options, margin) for other, options in right.items()}
    accepted = []
    for first, options in left.items():
        winner = unique_choice(options, margin)
        if not winner or not back.get(winner[0]) or back[winner[0]][0] != first:
            continue
        other = winner[0]
        orient = unique_choice(alternatives[first, other], margin)
        second = a.pairs[first].id
        candidate_sides = [other, b.pairs[other].id]
        item = {"baseline": [first, second], "candidate": candidate_sides, "side_mapping_confirmed": bool(orient)}
        if orient:
            for id_, target in ((first, orient[0]), (second, b.elements[orient[0]].mate)):
                paired[id_] = target
                inverse[target] = id_
                evidence[id_] = {"basis": ["switch_pair", "location", "side_attachment"],
                                 **candidates[id_][target].json(), "matched_neighbors": orient[2]}
            item["candidate"] = [paired[first], paired[second]]
        accepted.append(item)
    return accepted


def partial_switch_matches(a, b, candidates, paired, inverse, evidence, full_pairs, margin):
    claimed_left = {id_ for item in full_pairs for id_ in item["baseline"]}
    claimed_right = {id_ for item in full_pairs for id_ in item["candidate"]}
    left, right = defaultdict(list), defaultdict(list)
    for id_, options in candidates.items():
        e = a.elements[id_]
        if e.type != "6" or id_ in claimed_left:
            continue
        anchors = {paired[n] for n in e.neighbors - {e.mate} if n in paired}
        for target, fit in options.items():
            other = b.elements[target]
            if target in claimed_right or (e.mate and other.mate):
                continue
            support = len(anchors & (other.neighbors - {other.mate}))
            if support:
                left[id_].append((target, fit.distance, support))
                right[target].append((id_, fit.distance, support))
    back = {target: unique_choice(options, margin) for target, options in right.items()}
    for id_, options in left.items():
        winner = unique_choice(options, margin)
        if winner and back.get(winner[0]) and back[winner[0]][0] == id_:
            target, _, support = winner
            paired[id_], inverse[target] = target, id_
            evidence[id_] = {"basis": ["type", "location", "side_attachment"],
                             **candidates[id_][target].json(), "matched_neighbors": support}


def relocation_proposals(a, b, paired, inverse, radius, excluded_a, excluded_b, candidates):
    """Flag same-identifier candidates only with independent matched parent evidence."""
    proposed = defaultdict(list)
    available = b.elements.keys() - inverse.keys() - excluded_b
    for id_ in sorted(a.elements.keys() - paired.keys() - excluded_a):
        e = a.elements[id_]
        if e.type == "6":
            continue
        options = {id_, b.by_guid.get(e.guid)}
        for target in sorted(options & available):
            if target in candidates.get(id_, {}):
                continue
            f = b.elements[target]
            if e.type != f.type or e.anchor is None or f.anchor is None:
                continue
            parents = link_parents(e)
            if not parents or not parents <= paired.keys() or {paired[p] for p in parents} != link_parents(f):
                continue
            if e.type in LINE and (not e.path or not f.path or
                                   min(math.dist(p, q) for p in (e.path[0], e.path[-1])
                                       for q in (f.path[0], f.path[-1])) > radius):
                continue
            proposed[id_].append(target)
    counts = Counter(target for options in proposed.values() for target in options)
    return [(id_, options[0]) for id_, options in proposed.items()
            if len(options) == 1 and counts[options[0]] == 1]


def link_parents(element):
    return {parent for state, parent in element.parents.values() if state == "ok"}


def segmentation_options(single, chains, eligible_single, eligible_chains, radius):
    """Find unbranched line chains with the same end points and approximate route."""
    grid = Grid(radius)
    for id_ in eligible_chains:
        e = chains.elements[id_]
        if e.type in LINE and e.path:
            grid.put(e.type, e.path[0], id_)
    for id_ in sorted(eligible_single):
        e = single.elements[id_]
        if e.type not in LINE or not e.path:
            continue
        for reverse in (False, True):
            path = e.path[::-1] if reverse else e.path
            for start in sorted(grid.near(e.type, path[0])):
                chain, joined = [], []
                current = chains.elements[start]
                if math.dist(path[0], current.path[0]) > radius:
                    continue
                while current.id not in chain and current.path:
                    if current.phases != e.phases or col(current.row, 60) != col(e.row, 60):
                        break
                    chain.append(current.id)
                    joined.extend(current.path if len(chain) == 1 else current.path[1:])
                    if len(chain) > 1 and math.dist(path[-1], joined[-1]) <= radius:
                        samples = e.samples[::-1] if reverse else e.samples
                        if max(math.dist(p, q) for p, q in zip(samples, resample(joined))) <= radius:
                            yield id_, tuple(chain)
                        break
                    parents = link_parents(current)
                    following = current.neighbors - parents
                    if len(following) != 1:
                        break
                    next_id, = following
                    if next_id not in eligible_chains:
                        break
                    nxt = chains.elements[next_id]
                    if (nxt.type != e.type or not nxt.path or link_parents(nxt) != {current.id}
                            or math.dist(current.path[-1], nxt.path[0]) > radius):
                        break
                    current = nxt


def segmentations(a, b, paired, inverse, radius):
    if ".mpt" not in a.assets or ".mpt" not in b.assets:
        return []
    left, right = a.elements.keys() - paired.keys(), b.elements.keys() - inverse.keys()
    proposals = set()
    for single, chain in segmentation_options(a, b, left, right, radius):
        proposals.add(((single,), chain))
    for single, chain in segmentation_options(b, a, right, left, radius):
        proposals.add((chain, (single,)))
    counts_a = Counter(id_ for x, _ in proposals for id_ in x)
    counts_b = Counter(id_ for _, y in proposals for id_ in y)
    return [(x, y) for x, y in sorted(proposals)
            if all(counts_a[id_] == 1 for id_ in x) and all(counts_b[id_] == 1 for id_ in y)]


def device_state(e, phase):
    if e.type != "10":
        return "closed"
    all_same = key(col(e.row, 15)) in {"1", "true"}
    i = "ABC".index(min(e.phases) if all_same else phase)
    return {"0":"open", "false":"open", "1":"closed", "true":"closed"}.get(key(col(e.row, 12 + i)), "unknown")


def switch_state(model, e):
    local = key(col(e.row, 9))
    if not e.mate:
        return "open" if local == "o" else "unknown"
    other = key(col(model.elements[e.mate].row, 9))
    if (local == "o") != (other == "o"):
        return "inconsistent" if (local in CLOSED or other in CLOSED) else "unknown"
    if local == other == "o":
        return "open"
    if local in CLOSED and other in CLOSED:
        return "closed"
    return "unknown"


def trace(model, phase):
    possible, certain = defaultdict(set), defaultdict(set)
    doubtful = set()
    for e in model.elements.values():
        if phase not in e.phases:
            continue
        state, parent = e.parents[phase]
        if state == "ok" and parent != e.mate:
            parent_status = device_state(model.elements[parent], phase)
            if parent_status != "open":
                possible[parent].add(e.id)
            if parent_status == "closed":
                certain[parent].add(e.id)
        elif state not in {"ok", "root"}:
            doubtful.add(e.id)
        if e.type == "6" and e.mate and phase in model.elements[e.mate].phases:
            status = switch_state(model, e)
            if status != "open":
                possible[e.id].add(e.mate)
            if status == "closed":
                certain[e.id].add(e.mate)
        elif e.type == "6" and switch_state(model, e) != "open":
            doubtful.add(e.id)
    sources = [e.id for e in model.elements.values() if e.type == "9" and phase in e.phases]
    def walk(graph):
        visited = defaultdict(set)
        pending = deque((root, root, None) for root in sources)
        while pending:
            node, source, feeder = pending.popleft()
            if model.elements[node].feeder:
                feeder = node
            token = source, feeder
            if token in visited[node]:
                continue
            visited[node].add(token)
            for child in graph[node]:
                if model.elements[child].type != "9":
                    pending.append((child, source, feeder))
        return visited
    known = walk(certain)
    maybe = walk(possible)
    unknown = list(doubtful)
    for origin in unknown:
        for child in possible[origin] - doubtful:
            doubtful.add(child)
            unknown.append(child)
    return known, maybe, doubtful


# Column pairs whose labels/settings can change without changing physical identity.
EQUIPMENT_FIELDS = {
    "1": {9:"conductor_a", 10:"conductor_b", 11:"conductor_c", 12:"neutral", 13:"impedance_length", 14:"construction"},
    "3": {9:"conductor_a", 10:"conductor_b", 11:"conductor_c", 12:"neutral", 13:"impedance_length", 14:"construction"},
    "4": {11:"winding", 12:"regulator_a", 13:"regulator_b", 14:"regulator_c", 15:"setting_a", 16:"setting_b", 17:"setting_c"},
    "5": {9:"winding", 11:"primary_tap_kv", 12:"primary_rated_kv", 14:"secondary_rated_kv",
          18:"secondary_nominal_kv", 25:"transformer_a", 26:"transformer_b", 27:"transformer_c"},
    "9": {9:"source_equipment_min", 10:"source_equipment_max", 12:"bus_kv", 15:"nominal_kv"},
    "10": {9:"protection_a", 10:"protection_b", 11:"protection_c"},
    "13": {23:"active", 24:"service_type"},
}
REFERENCE_PREFIXES = ("conductor", "transformer", "regulator", "source_equipment", "protection")


def equivalent_value(a, b):
    if key(a) == key(b):
        return True
    try:
        return math.isclose(float(a), float(b), rel_tol=1e-6, abs_tol=1e-6)
    except ValueError:
        return False


def parent_comparison(a, b, element, target, mapping):
    changes = {}
    for phase in sorted(set(element.phases) & set(target.phases)):
        left, parent = element.parents[phase]
        right, other = target.parents[phase]
        if left == right == "root":
            continue
        if left == right == "ok" and parent in mapping and mapping[parent] == other:
            continue
        if left == right == "ok" and parent == element.mate and other == target.mate:
            continue
        if left == right and left not in {"ok", "root"}:
            continue
        if left not in {"ok", "root"} or right not in {"ok", "root"}:
            result = "reference_quality_changed"
        elif left == right == "ok" and parent not in mapping:
            result = "parent_match_unverified"
        else:
            result = "phase_parent_changed"
        changes[phase] = {
            "result": result,
            "baseline": a.elements[parent].name if parent else left,
            "candidate": b.elements[other].name if other else right,
        }
    return changes


def supply_ref(model, pairs):
    return [{"source": model.elements[source].name, "feeder": model.elements[feeder].name if feeder else None}
            for source, feeder in sorted(pairs, key=lambda t: (t[0], t[1] or ""))]


def supply_comparison(a, b, old_id, new_id, reach_left, reach_right, paired, inverse):
    out = {}
    for phase in sorted(set(a.elements[old_id].phases) | set(b.elements[new_id].phases)):
        old_good, old_possible, old_doubt = reach_left[phase]
        new_good, new_possible, new_doubt = reach_right[phase]
        old, new = old_good.get(old_id, set()), new_good.get(new_id, set())
        old_maybe, new_maybe = old_possible.get(old_id, set()), new_possible.get(new_id, set())
        correlated = {(paired.get(source), paired.get(feeder)) for source, feeder in old}
        old_resolved = all(source in paired and (not feeder or feeder in paired) for source, feeder in old)
        new_resolved = all(source in inverse and (not feeder or feeder in inverse) for source, feeder in new)
        uncertain = old_id in old_doubt or new_id in new_doubt or old != old_maybe or new != new_maybe
        if old_resolved and new_resolved and correlated == new:
            if (old_id in old_doubt) == (new_id in new_doubt) and (old != old_maybe) == (new != new_maybe):
                continue
        if uncertain or not (old_resolved and new_resolved):
            result = "reachability_unverified"
        elif not old:
            result = "gained_source_reach"
        elif not new:
            result = "lost_source_reach"
        elif {source for source, _ in correlated} == {source for source, _ in new}:
            result = "feeder_paths_changed"
        elif len({source for source, _ in old}) > 1 or len({source for source, _ in new}) > 1:
            result = "reachable_source_set_changed"
        else:
            result = "source_transfer"
        out[phase] = {"result": result, "baseline": supply_ref(a, old), "candidate": supply_ref(b, new)}
        if uncertain:
            out[phase].update(baseline_possible=supply_ref(a, old_maybe),
                              candidate_possible=supply_ref(b, new_maybe))
    return out


def mapped_details(a, b, old_id, new_id, paired, inverse, fit, tolerance, left_reach, right_reach):
    e, f = a.elements[old_id], b.elements[new_id]
    changes = {}
    if e.name != f.name:
        changes["renamed"] = {"baseline": e.name, "candidate": f.name}
    if set(e.phases) != set(f.phases):
        changes["phase_configuration_changed"] = {"baseline": e.phases, "candidate": f.phases}
    if fit.endpoint > tolerance or (fit.shape is not None and fit.shape > tolerance):
        changes["geometry_changed"] = fit.json()
    if (e.type not in LINE and e.attachment and f.attachment
            and (delta := math.dist(e.attachment, f.attachment)) > tolerance):
        changes["attachment_location_changed"] = {"distance": round(delta, 7)}
    if col(e.row, 60) != col(f.row, 60):
        changes["circuit_level_changed"] = {"baseline": col(e.row, 60), "candidate": col(f.row, 60)}
    if e.type == "8" and (key(col(e.row, 31)) in {"1", "true"}) != (key(col(f.row, 31)) in {"1", "true"}):
        changes["multi_parent_flag_changed"] = {"baseline": col(e.row, 31), "candidate": col(f.row, 31)}
    if parents := parent_comparison(a, b, e, f, paired):
        changes["phase_parents"] = parents
    if supply := supply_comparison(a, b, e.id, f.id, left_reach, right_reach, paired, inverse):
        changes["source_reachability"] = supply
    if e.type == "10":
        device = {phase: {"baseline": device_state(e, phase), "candidate": device_state(f, phase)}
                  for phase in sorted(set(e.phases) & set(f.phases))
                  if device_state(e, phase) != device_state(f, phase)}
        if device:
            changes["protection_state_changed"] = device
        if e.feeder != f.feeder:
            changes["feeder_bay_changed"] = {"baseline": e.feeder,"candidate": f.feeder}
    if e.type == "6" and (not e.mate or not f.mate) and key(col(e.row, 9)) != key(col(f.row, 9)):
        changes["switch_side_status_changed"] = {"baseline": col(e.row, 9), "candidate": col(f.row, 9)}
    fields = {}
    for n, label in EQUIPMENT_FIELDS.get(e.type, {}).items():
        one, two = col(e.row, n), col(f.row, n)
        if label in {"neutral", "construction"} or label.startswith(REFERENCE_PREFIXES):
            if key(one) in {"", "none"} and key(two) in {"", "none"}:
                continue
        if not equivalent_value(one, two):
            fields[label] = {"baseline": one, "candidate": two}
    if fields:
        changes["settings_or_equipment_references"] = fields
    return changes


def location(e):
    path = e.path or ((e.anchor,) if e.anchor is not None else ())
    return {"first_xy": path[0], "last_xy": path[-1], "path": path} if path else {}


def issue(element, other, code, severity, detail, changes=None):
    chosen = other or element
    result = {"severity": severity, "code": code, "element": chosen.name if other else f"baseline:{chosen.name}",
              "detail": detail}
    if element:
        result["before"] = element.ref()
    if other:
        result["std_name"] = other.name
        result["after"] = other.ref()
    else:
        result["candidates"] = [location(element)]
    if changes:
        result["changes"] = changes
    return result


def finding_code(changes):
    if "switch_contact_changed" in changes:
        return "switch_contact_changed"
    if "protection_state_changed" in changes:
        return "protection_state_changed"
    if any(item["result"] == "phase_parent_changed" for item in changes.get("phase_parents", {}).values()):
        return "phase_parent_changed"
    if "phase_configuration_changed" in changes:
        return "phase_configuration_changed"
    if supply := changes.get("source_reachability"):
        kinds = {item["result"] for item in supply.values()}
        return next(iter(kinds)) if len(kinds) == 1 else "source_reachability_changed"
    if "phase_parents" in changes:
        return "phase_parent_review"
    for category in ("geometry_changed", "attachment_location_changed", "circuit_level_changed"):
        if category in changes:
            return category
    return next(iter(changes)) if len(changes) == 1 else "element_changed"


def describe_changes(changes):
    details = []
    for kind, values in changes.items():
        label = kind.replace("_", " ")
        if kind == "phase_parents":
            for phase, change in values.items():
                details.append(f"Phase {phase} parent {change['baseline']} → {change['candidate']}"
                               + (" (review)" if change["result"] != "phase_parent_changed" else ""))
        elif kind == "source_reachability":
            def sources(entries):
                return ", ".join(f"{item['source']}/{item['feeder']}" if item["feeder"] else item["source"]
                                 for item in entries) or "none confirmed"
            for phase, change in values.items():
                details.append(f"Phase {phase} {change['result'].replace('_', ' ')} "
                               f"({sources(change['baseline'])} → {sources(change['candidate'])})")
        elif kind in {"settings_or_equipment_references", "protection_state_changed"}:
            changes_list = [f"{k.replace('_', ' ')} {v['baseline'] or '(blank)'} → {v['candidate'] or '(blank)'}"
                            for k, v in values.items()]
            details.append(", ".join(changes_list))
        elif "baseline" in values and "candidate" in values:
            details.append(f"{label} {values['baseline'] or '(blank)'} → {values['candidate'] or '(blank)'}")
        elif "distance" in values:
            distance = max(values.get("endpoint_delta", values["distance"]), values.get("path_delta", 0))
            details.append(f"{label} by {distance:g} model units")
        else:
            details.append(label)
    return ". ".join(details) + "."


def compare(a, b, radius, tolerance, margin, crs=None, units=None):
    have_mpt = ".mpt" in a.assets and ".mpt" in b.assets
    candidates = eligible_candidates(a, b, radius, have_mpt)
    back = defaultdict(list)
    for id_, options in candidates.items():
        for other in options:
            back[other].append(id_)
    paired, inverse, fits = spatial_matches(a, b, candidates, margin)
    switch_pairs = switch_matches(a, b, candidates, paired, inverse, fits, margin)
    partial_switch_matches(a, b, candidates, paired, inverse, fits, switch_pairs, margin)
    segments = segmentations(a, b, paired, inverse, radius)
    segment_a = {id_ for group, _ in segments for id_ in group}
    segment_b = {id_ for _, group in segments for id_ in group}
    relocated = relocation_proposals(a, b, paired, inverse, radius, segment_a, segment_b, candidates)
    relocation_a = dict(relocated)
    relocation_b = {new: old for old, new in relocated}
    reach_left = {phase: trace(a, phase) for phase in "ABC"}
    reach_right = {phase: trace(b, phase) for phase in "ABC"}

    pair_state_changes, issues = {}, []
    for item in switch_pairs:
        side_a, side_b = item["baseline"][0], item["candidate"][0]
        old, new = switch_state(a, a.elements[side_a]), switch_state(b, b.elements[side_b])
        if old != new:
            if item["side_mapping_confirmed"]:
                pair_state_changes[side_a] = {"baseline": old, "candidate": new}
            else:
                issues.append(issue(a.elements[side_a], b.elements[side_b], "switch_contact_changed", "warning",
                                    f"Matched physical switch contact changed from {old} to {new}. Side mapping is unresolved.",
                                    {"switch_contact_changed": {"baseline": old, "candidate": new}}))

    matches, categories, flags, parent_counts, reach_counts = [], Counter(), Counter(), Counter(), Counter()
    for old_id, new_id in sorted(paired.items()):
        one, two = a.elements[old_id], b.elements[new_id]
        match_id = f"M-{len(matches)+1:06}"
        detail = {"id": match_id, "baseline": one.ref(), "candidate": two.ref(), "evidence": fits[old_id]}
        changes = mapped_details(a, b, old_id, new_id, paired, inverse, candidates[old_id][new_id],
                                 tolerance, reach_left, reach_right)
        if old_id in pair_state_changes:
            changes["switch_contact_changed"] = pair_state_changes[old_id]
        if changes:
            flags.update(changes.keys())
            parent_counts.update({item["result"] for item in changes.get("phase_parents", {}).values()})
            reach_counts.update({item["result"] for item in changes.get("source_reachability", {}).values()})
            code = finding_code(changes)
            info = set(changes) == {"renamed"}
            finding = issue(one, two, code, "info" if info else "warning", describe_changes(changes), changes)
            finding["match_id"] = match_id
            issues.append(finding)
            detail["result"] = "rename_only" if set(changes) == {"renamed"} else "changed"
        else:
            detail["result"] = "unchanged"
        categories[detail["result"]] += 1
        matches.append(detail)

    for old, new in segments:
        before, after = [a.elements[n] for n in old], [b.elements[n] for n in new]
        issues.append(issue(before[0], after[0], "span_segmentation_review", "review",
                            f"Possible {len(old)}-to-{len(new)} span segmentation with matching route and end points.",
                            {"baseline_spans": [e.ref() for e in before], "candidate_spans": [e.ref() for e in after]}))

    for old_id, new_id in relocated:
        old, new = a.elements[old_id], b.elements[new_id]
        data = {"baseline_geometry": location(old), "candidate_geometry": location(new)}
        data["comparison"] = mapped_details(
            a, b, old_id, new_id, paired, inverse,
            line_fit(old, new, have_mpt) if old.type in LINE else
            Fit(math.dist(old.anchor, new.anchor), math.dist(old.anchor, new.anchor)),
            tolerance, reach_left, reach_right)
        message = "Possible geometry change. The identifier and mapped parent agree."
        if data["comparison"]:
            message += " " + describe_changes(data["comparison"])
        issues.append(issue(old, new, "relocation_review", "review", message, data))

    unpaired = {"baseline": [], "candidate": []}
    for label, model, other, mapping, options, covered, moves in [
        ("baseline", a, b, paired, candidates, segment_a, relocation_a),
        ("candidate", b, a, inverse, back, segment_b, relocation_b),
    ]:
        for id_ in sorted(model.elements.keys() - mapping.keys()):
            e = model.elements[id_]
            alternatives = [other.elements[k].ref() for k in sorted(options.get(id_, ()))]
            if id_ in covered:
                disposition = "segmentation_review"
            elif id_ in moves:
                disposition = "relocation_review"
                alternatives = [other.elements[moves[id_]].ref()]
            elif (e.mate in mapping and not other.elements[mapping[e.mate]].mate
                  and not e.neighbors - {e.mate} and switch_state(model, e) == "open"
                  and all(state == "root" for state, _ in e.parents.values())):
                disposition = f"{label}_open_mate_only"
            elif alternatives:
                disposition = "ambiguous_match"
            elif not (e.path if e.type in LINE else e.anchor):
                disposition = "geometry_unavailable"
            else:
                disposition = f"{label}_only"
            unpaired[label].append({"element": e.ref(), "result": disposition, "alternatives": alternatives})
            if disposition in {"segmentation_review", "relocation_review"}:
                continue
            old, new = (e, None) if label == "baseline" else (None, e)
            code, severity = disposition, "review"
            if disposition == "baseline_only" and e.type == "13" and key(col(e.row, 23)) in {"0", "false"}:
                referenced = any(e.id in link_parents(a.elements[n]) for n in e.neighbors)
                if not referenced:
                    code, severity = "inactive_service_removed", "info"
            finding = issue(old, new, code, severity,
                            f"{label.capitalize()} {e.name} · {code.replace('_', ' ')}")
            if alternatives:
                finding["match_alternatives"] = alternatives
            issues.append(finding)

    for i, finding in enumerate(issues, 1):
        finding["change_id"] = f"C-{i:06}"
    summary = {"matches": len(matches), **dict(categories), "differences": len(issues),
               "issue_counts": dict(Counter(i["code"] for i in issues)), "change_flags": dict(flags),
               "physical_switch_pairs": len(switch_pairs),
               "confirmed_switch_side_pairs": sum(item["side_mapping_confirmed"] for item in switch_pairs),
               "parent_findings_by_element": dict(parent_counts),
               "reachability_findings_by_element": dict(reach_counts),
               "unpaired": {label: dict(Counter(x["result"] for x in rows)) for label, rows in unpaired.items()}}
    return {"format": "windmil-model-comparison", "schema_version": 1, "input": f"{a.name} → {b.name}",
            "std_elements": len(b.elements), "mpt_vertices": b.mpt_vertices + b.unmatched_vertices,
            "baseline": a.describe(), "candidate": b.describe(),
            "settings": {"search_radius": radius, "geometry_tolerance": tolerance, "tie_margin": margin,
                         "coordinate_system": crs, "coordinate_units": units, "geometry_resampling": POINTS,
                         "line_geometry": "mpt_paths" if have_mpt else "endpoints",
                         "analysis": "modeled_phase_connectivity_and_source_reachability"},
            "summary": summary, "matches": matches, "unpaired": unpaired,
            "switch_pairs": [{"baseline": [a.elements[id_].ref() for id_ in item["baseline"]],
                              "candidate": [b.elements[id_].ref() for id_ in item["candidate"]],
                              "side_mapping_confirmed": item["side_mapping_confirmed"]} for item in switch_pairs],
            "issues": issues}


def write_bundle(directory, stem, candidate, report):
    if directory.exists():
        raise ValueError(f"Output directory already exists: {directory}")
    directory.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".windmil-compare-", dir=directory.parent) as temp:
        staged = Path(temp) / "review"
        staged.mkdir()
        for extension, (_, raw) in candidate.assets.items():
            (staged / f"{stem}.compare{extension}").write_bytes(raw)
        (staged / f"{stem}.compare.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        if directory.exists():
            raise ValueError(f"Output directory already exists: {directory}")
        shutil.move(staged, directory)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path, help="Reference STD file or ZIP with one STD")
    parser.add_argument("candidate", type=Path, help="Revised STD file or ZIP with one STD")
    parser.add_argument("-o", "--output", type=Path, required=True, help="New folder for the WindMil Review bundle")
    parser.add_argument("--stem", default="System", help="Output stem before .compare")
    parser.add_argument("--search-radius", type=float, default=5.0, help="Candidate lookup distance in input units")
    parser.add_argument("--geometry-tolerance", type=float, default=0.25, help="Distance above which geometry is marked changed")
    parser.add_argument("--tie-margin", type=float, default=0.05, help="Geometry score interval treated as a tie")
    parser.add_argument("--crs", help="Shared projected CRS for reporting")
    parser.add_argument("--units", help="Shared coordinate units for reporting")
    args = parser.parse_args(argv)
    if Path(args.stem).name != args.stem or args.stem in {"", ".", ".."} or "\\" in args.stem:
        parser.error("--stem must be a filename stem")
    settings = (args.search_radius, args.geometry_tolerance, args.tie_margin)
    if not all(math.isfinite(v) for v in settings) or not (0 <= args.geometry_tolerance <= args.search_radius
           and 0 <= args.tie_margin <= args.search_radius and args.search_radius > 0):
        parser.error("Use finite tolerances within a positive search radius")
    try:
        baseline, revised = Model(args.baseline), Model(args.candidate)
        report = compare(baseline, revised, *settings, args.crs, args.units)
        write_bundle(args.output, args.stem, revised, report)
    except (OSError, ValueError, csv.Error, BadZipFile) as error:
        print(f"Comparison failed: {error}", file=sys.stderr)
        return 1
    s = report["summary"]
    print(f"{s['matches']} matched elements; {s['differences']} review findings\n{args.output / (args.stem + '.compare.json')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
