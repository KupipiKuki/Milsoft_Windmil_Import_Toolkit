#!/usr/bin/env python3
"""Convert complete MultiSpeak 3 sectional XML dumps to WindMil ASCII files."""

from __future__ import annotations

import argparse
import csv
import json
import math
import re
import sqlite3
import sys
import tempfile
import uuid
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict, deque
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from itertools import product
from pathlib import Path

STD_HEADER = ("MILSOFT STD WM ASCII", "002")
SEQ_HEADER = ("MILSOFT STD WM ASCII", " EQUIPMENT ", "001")
GPS_HEADER = ("Map Point Name", " Map Point Type", " X Coordinate", " Y Coordinate",
              " Map Point GUID", " User Tag", " Substation", " Feeder")
ROOT_GUID = "{00000001-0000-0000-0000-000000000000}"
PREFERENCE_FIELDS = {
    "vinput": "MISsystemData_secDef_TranInVoltLtoG",
    "vinputrated": "MISsystemData_secDef_TranPrimaryVoltLtoG",
    "vout": "MISsystemData_secDef_TranOutVoltLtoG",
    "voutnom": "MISsystemData_secDef_TranNomVoltLtoG",
    "capacitor_phase_kvar": "MISsystemData_secDef_CapKvarPhase",
}
PHASE_CODE = dict(zip(("A", "B", "C", "AB", "AC", "BC", "ABC"), range(1, 8)))
LINE_TYPES = {"ohprimaryline": 1, "ohsecondaryline": 1,
              "ugprimaryline": 3, "ugsecondaryline": 3}
ELEMENT_TYPES = {
    **LINE_TYPES, "capacitorbank": 2, "regulatorbank": 4, "transformerbank": 5,
    "switchdevicebank": 6, "fakenodesection": 8, "substation": 9,
    "sourcesection": 9, "overcurrentdevicebank": 10, "servicelocation": 13,
}
GPS_TYPES = {"pole": "Pole", "pullbox": "PullBox", "cabinet": "Enclosure", "enclosure": "Enclosure"}
MAP_ONLY = {"genericpointfeature", "pull_box", *GPS_TYPES}
EQUIPMENT_TYPES = {1: "overhead", 2: "underground", 3: "zsm", 5: "transformer", 6: "regulator",
                   8: "construction", 10: "device"}
SERVICE_TYPES = (
    "Residential", "Small Commercial", "Large Commercial", "Large Power",
    "Motor Load", "Irrigation", "Oil and Gas", "Traffic Lights",
    "Security and Street Lights", "Flat Rate Load", "Primary", "Primary 120V",
    "Test 120V",
)
WINDINGS = {
    "y-y": 1, "y-y ground": 1, "grounded y-y": 1, "d-y": 2,
    "d-y ground": 2, "grounded d-y": 2, "grounded y-d": 3,
    "y-d ground": 3, "ungrounded y-d": 4, "y-d open": 5, "d-d": 6,
    "d-d open": 10, "d-y open": 13, "ungrounded d-y": 15,
}
REGULATOR_WINDINGS = {"1": 1, "6": 6, "9": 9, "10": 10}
OPEN = {"no", "open", "o", "normally open"}
CLOSED = {"nc", "closed", "c", "normally closed"}
NULL = {"", "unset", "unknown", "not listed"}
ROOT = {"root", "0"}

Point = tuple[Decimal, Decimal]


class ConversionError(ValueError):
    pass


class ConversionRejected(ConversionError):
    def __init__(self, message: str, report: dict, cycle_model=None, station_model=None):
        super().__init__(message)
        self.report = report
        self.cycle_model = cycle_model
        self.station_model = station_model


def write_conversion_report(path: Path, report: dict) -> None:
    path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def write_rejected_report(directory: Path, stem: str, report: dict, cycle_model=None, station_model=None) -> Path:
    diagnostics = directory / "diagnostics"
    diagnostics.mkdir(parents=True, exist_ok=True)
    path = diagnostics / f"{stem}.conversion.json"
    if cycle_model:
        std, mpt, issues = cycle_model
        base = f"{stem}.cycle"
        for extension, rows in (("std", (STD_HEADER, *std)), ("mpt", mpt)):
            with (diagnostics / f"{base}.{extension}").open("w", encoding=report["encoding"], newline="") as stream:
                csv.writer(stream, lineterminator="\r\n").writerows(rows)
        companion = f"{base}.conversion.json"
        write_conversion_report(diagnostics / companion, {
            "input": report["input"], "diagnostic_only": True, "encoding": report["encoding"],
            "std_elements": len(std), "mpt_vertices": len(mpt), "issues": issues,
        })
        report["cycle_diagnostic"] = {"std": f"{base}.std", "mpt": f"{base}.mpt", "report": companion}
    if station_model:
        std, mpt, seq, gps = station_model
        base = f"{stem}.repair"
        names = {row[0] for row in std}
        mpt = [row for row in mpt if row[0] in names]
        for extension, rows in (("std", (STD_HEADER, *std)), ("mpt", mpt),
                                ("seq", seq), ("gps", (GPS_HEADER, *gps))):
            with (diagnostics / f"{base}.{extension}").open("w", encoding=report["encoding"], newline="") as stream:
                csv.writer(stream, lineterminator="\r\n").writerows(rows)
        companion = f"{base}.conversion.json"
        write_conversion_report(diagnostics / companion, {
            **report, "diagnostic_only": True, "std_elements": len(std), "mpt_vertices": len(mpt),
            "issues": [*report["issues"], *(cycle_model[2] if cycle_model else [])],
        })
        report["station_repair"] = {"std": f"{base}.std", "mpt": f"{base}.mpt",
                                    "seq": f"{base}.seq", "gps": f"{base}.gps",
                                    "report": companion, "elements": len(std)}
    write_conversion_report(path, report)
    return path


class NoDoctype(ET.TreeBuilder):
    def doctype(self, name, pubid, system):
        raise ConversionError("XML document type declarations are unsupported")


def local(name: str) -> str:
    return name.rsplit("}", 1)[-1].lower()


def attr(node: ET.Element | None, key: str) -> str:
    if node is None:
        return ""
    return next((v.strip() for k, v in node.attrib.items() if local(k) == key), "")


def value(node: ET.Element, *paths: str) -> str:
    for path in paths:
        content = (node.findtext(path) or "").strip()
        if content:
            return content
    return ""


def signature(node: ET.Element) -> tuple:
    return (node.tag, tuple(sorted(node.attrib.items())), (node.text or "").strip(),
            tuple(signature(child) for child in node))


def phases(raw: str) -> str:
    raw = raw.upper()
    return "".join(p for p in "ABC" if p in raw) if raw and set(raw) <= set("ABC") else ""


def decimal(raw: str, label: str, required: bool = False) -> Decimal | None:
    if raw.lower() in NULL and not required:
        return None
    try:
        number = Decimal(raw)
        if number.is_finite() and math.isfinite(float(number)):
            return number
    except (InvalidOperation, OverflowError):
        pass
    raise ConversionError(f"{label}: expected a finite number, found {raw!r}")


def integer(raw: str, label: str) -> int | str:
    if not raw:
        return ""
    try:
        return int(raw)
    except ValueError as exc:
        raise ConversionError(f"{label}: expected an integer, found {raw!r}") from exc


def binary(raw: str, label: str) -> int | str:
    if not raw:
        return ""
    choices = {"0": 0, "false": 0, "1": 1, "true": 1}
    try:
        return choices[raw.lower()]
    except KeyError as exc:
        raise ConversionError(f"{label}: expected true/false or 1/0, found {raw!r}") from exc


def contact(raw: str) -> str:
    if raw.lower() in OPEN:
        return "O"
    if raw.lower() in CLOSED:
        return "C"
    raise ConversionError(f"unsupported device position {raw!r}")


def point(node: ET.Element, label: str) -> Point:
    return (decimal(value(node, "x"), f"{label}.X", required=True),
            decimal(value(node, "y"), f"{label}.Y", required=True))


def reference(node: ET.Element | None) -> tuple[str, ...]:
    if node is None:
        return ()
    keys = (attr(node, "name"), attr(node, "objectid"), (node.text or "").strip())
    return tuple(dict.fromkeys(key for key in keys if key.lower() not in NULL))


def inactive_service(node: ET.Element) -> bool:
    return node.tag == "servicelocation" and value(node, "servstatus").casefold() in {"0", "false"}


def unused_inactive_services(model: ET.Element) -> tuple[set[ET.Element], int]:
    inactive = {node for node in model if inactive_service(node)}
    if not inactive:
        return set(), 0
    pending = [node for node in model if node.tag in ELEMENT_TYPES and node not in inactive]
    present = {identity.casefold() for node in pending
               for identity in (value(node, "sectionid"), attr(node, "objectid")) if identity}
    by_id = defaultdict(set)
    for node in inactive:
        for identity in (value(node, "sectionid"), attr(node, "objectid")):
            if identity and identity.casefold() not in present:
                by_id[identity.casefold()].add(node)

    remaining = inactive.copy()
    for node in pending:
        for path in ("parentsectionid", "tertchild", "cntrckt", "partner", "feederlist/*/ealoc"):
            for ref in node.findall(path):
                for identity in reference(ref):
                    for parent in remaining.intersection(by_id.get(identity.casefold(), ())):
                        remaining.remove(parent)
                        pending.append(parent)
    return remaining, len(inactive) - len(remaining)


def text_field(data: str, label: str) -> str:
    if any(ord(char) < 32 for char in data):
        raise ConversionError(f"{label}: embedded control character")
    return data


def parent_first(elements: dict[str, Element], phase_refs=None) -> tuple[list[Element], list[Element]]:
    children = defaultdict(list)
    queue = deque()
    pending = {}
    for element in elements.values():
        if phase_refs is not None and element in phase_refs:
            parents = (parent for parent, _ in phase_refs[element])
        else:
            parents = element.phase_parents.values() if element.phase_parents else (element.parent,)
        parents = {parent for parent in parents if parent is not None}
        pending[element] = len(parents)
        if not parents:
            queue.append(element)
        for parent in parents:
            children[parent].append(element)
    ordered = []
    while queue:
        element = queue.popleft()
        ordered.append(element)
        for child in children[element]:
            pending[child] -= 1
            if pending[child] == 0:
                queue.append(child)
    return ordered, [element for element in elements.values() if pending[element]]


def cycle_members(blocked: list[Element]) -> set[Element]:
    """Find strongly connected components among blocked elements."""
    graph = {e: [] for e in blocked}
    reverse = {e: [] for e in blocked}
    for e in blocked:
        parents = e.phase_parents.values() if e.phase_parents else (e.parent,)
        for parent in set(parents):
            if parent in graph:
                graph[e].append(parent)
                reverse[parent].append(e)

    finished, seen = [], set()
    for e in blocked:
        if e in seen:
            continue
        seen.add(e)
        stack = [(e, iter(graph[e]))]
        while stack:
            current, edges = stack[-1]
            neighbor = next(edges, None)
            if neighbor is None:
                finished.append(current)
                stack.pop()
            elif neighbor not in seen:
                seen.add(neighbor)
                stack.append((neighbor, iter(graph[neighbor])))

    members, seen = set(), set()
    for e in reversed(finished):
        if e in seen:
            continue
        component, pending = {e}, [e]
        seen.add(e)
        while pending:
            for neighbor in reverse[pending.pop()]:
                if neighbor not in seen:
                    seen.add(neighbor)
                    component.add(neighbor)
                    pending.append(neighbor)
        if len(component) > 1 or e in graph[e]:
            members.update(component)
    return members


@dataclass(eq=False)
class Element:
    key: str
    xml: ET.Element
    name: str
    guid: str
    object_id: str
    phase: str = ""
    parent: Element | None = None
    phase_parents: dict[str, Element] = field(default_factory=dict)
    phase_order: dict[str, set[Element]] = field(default_factory=dict)
    multi_parent: bool = False
    phase_candidates: tuple[Element, ...] = ()
    merge_child: Element | None = None
    partner: Element | None = None
    status: str = ""
    physical: Point | None = None
    symbol: Point | None = None
    points: list[Point] = field(default_factory=list)
    synthetic: bool = False

    @property
    def kind(self) -> str:
        return self.xml.tag

    @property
    def code(self) -> int:
        return ELEMENT_TYPES[self.kind]


@dataclass
class EquipmentDatabase:
    rows: list[list[str]]
    definitions: dict[tuple[int, str], str | None]
    aliases: dict[tuple[int, str], str]
    header: list[str] | None = None
    overhead_neutral_defaults: dict[str, str] = field(default_factory=dict)

    @classmethod
    def load(cls, seq: Path | None, crosswalk: Path | None, encoding: str):
        rows, aliases = [], {}
        definitions = defaultdict(list)
        header = None
        if seq is not None:
            with seq.open(encoding=encoding, newline="") as stream:
                reader = csv.reader(stream, strict=True)
                for row in reader:
                    if not row or not any(row):
                        continue
                    if not rows and header is None and row[0].strip().upper() in {
                            "MILSOFT STD WM ASCII", "MILSOFT STD ASCII"}:
                        if len(row) < 3 or row[1].strip().upper() != "EQUIPMENT":
                            raise ConversionError(f"{seq}: expected a WindMil SEQ equipment header")
                        header = row
                        continue
                    if len(row) < 2 or not row[0].strip():
                        raise ConversionError(f"{seq}:{reader.line_num}: invalid equipment record")
                    code = integer(row[1], f"{seq}:{reader.line_num} equipment type")
                    if not isinstance(code, int) or code < 1:
                        raise ConversionError(f"{seq}:{reader.line_num}: invalid equipment type")
                    key = (code, row[0].strip().casefold())
                    rows.append(row)
                    definitions[key].append(row)
        # STD references identify equipment by type and name. Keep repeated SEQ
        # records in the export, including the GUIDs and all coordination pairs.
        # A repeated label can resolve only if the definition fields agree.
        labels = {}
        for key, records in definitions.items():
            payloads = set()
            for row in records:
                fields = row[2:49] + row[50:]  # SEQ column 50 is the equipment GUID.
                while fields and not fields[-1].strip():
                    fields.pop()
                payloads.add(tuple(field.strip() for field in fields))
            labels[key] = records[0][0].strip() if len(payloads) == 1 else None
        if crosswalk is not None:
            with crosswalk.open(encoding="utf-8-sig", newline="") as stream:
                reader = csv.DictReader(stream, strict=True)
                if reader.fieldnames != ["seq_type", "xml_name", "seq_name"]:
                    raise ConversionError(f"{crosswalk}: expected seq_type,xml_name,seq_name")
                for row in reader:
                    code = integer(row["seq_type"] or "", f"{crosswalk}:{reader.line_num}")
                    name = (row["xml_name"] or "").strip()
                    target = (row["seq_name"] or "").strip()
                    key = (code, name.casefold())
                    if None in row or code not in EQUIPMENT_TYPES or not name or not target or key in aliases:
                        raise ConversionError(f"{crosswalk}:{reader.line_num}: invalid or duplicate crosswalk row")
                    aliases[key] = target
                    if (code, target.casefold()) not in labels:
                        raise ConversionError(f"{crosswalk}:{reader.line_num}: no type {code} SEQ row for {target!r}")
        overhead_neutral_defaults = {}
        for key, records in definitions.items():
            code, name = key
            row = records[0]
            if code != 1 or labels[key] is None or len(row) <= 7:
                continue
            neutral = row[7].strip()
            if neutral and neutral.upper() != "NONE":
                overhead_neutral_defaults[name] = neutral
        return cls(rows, labels, aliases, header, overhead_neutral_defaults)

    def records(self):
        yield self.header or SEQ_HEADER
        yield from self.rows


def compact_device_label(name: str) -> str:
    return name[:20].rstrip().casefold()


def load_preferences(path: Path | None) -> dict[str, Decimal]:
    if path is None:
        return {}
    by_suffix = {suffix: field for field, suffix in PREFERENCE_FIELDS.items()}
    params = ",".join("?" for _ in by_suffix)
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
            rows = connection.execute(f"SELECT suffix, value FROM preferences WHERE name = ? AND suffix IN ({params})",
                                      ("SysData", *by_suffix)).fetchall()
    except sqlite3.Error as exc:
        raise ConversionError(f"{path}: could not read WindMil model preferences: {exc}") from exc
    defaults = {}
    for suffix, raw in rows:
        field = by_suffix[suffix]
        number = decimal(str(raw).strip() if raw is not None else "", f"{path.name} {suffix}")
        if number is None or number < 0 or (number == 0 and field != "capacitor_phase_kvar"):
            continue
        if field in defaults and defaults[field] != number:
            raise ConversionError(f"{path.name}: conflicting defaults for {suffix}")
        defaults[field] = number
    return defaults


class Conversion:
    def __init__(self, path: Path, db: EquipmentDatabase, args, defaults: dict[str, Decimal] | None = None):
        self.path = path
        self.db = db
        self.args = args
        self.defaults = defaults or {}
        self.elements: dict[str, Element] = {}
        self.names: set[str] = {"root", "0"}
        self.index: dict[str, set[Element]] = defaultdict(set)
        self.issues: list[dict] = []
        self.input_counts: Counter = Counter()
        self.inactive_consumers_skipped = 0
        self.inactive_consumers_retained = 0
        self.map_features: list[ET.Element] = []
        self.skipped: Counter = Counter()
        self.equipment: Counter = Counter()
        self.device_labels: dict[str, set[str]] = defaultdict(set)
        self.feeder_info: dict[Element, tuple[str, str, str]] = {}

    def issue(self, code: str, element: str, detail: str, severity: str = "review", **data):
        self.issues.append(dict(severity=severity, code=code, element=element, detail=detail, **data))

    @contextmanager
    def check(self, stage: str, element: str = ""):
        try:
            yield
        except (ConversionError, ET.ParseError) as exc:
            self.issue("conversion_error", element, str(exc), "error", stage=stage)

    def read(self):
        root = ET.parse(self.path, parser=ET.XMLParser(target=NoDoctype())).getroot()
        namespace = root.tag.partition("}")[0].lstrip("{")
        for node in root.iter():
            node.tag = local(node.tag)
        if namespace.rstrip("/") != "http://www.multispeak.org/Version_3.0":
            raise ConversionError("expected the MultiSpeak Version_3.0 XML namespace")
        if root.tag == "multispeakmsgheader":
            datasets = root.findall("multispeak")
            if len(datasets) != 1:
                raise ConversionError("expected exactly one MultiSpeak document")
            if attr(root, "version") not in {"", "3.0"}:
                raise ConversionError("expected MultiSpeak header Version 3.0")
            if attr(root, "objectsremaining") not in {"", "0"}:
                raise ConversionError("the XML header indicates this dump has more parts")
            model = datasets[0]
        elif root.tag == "multispeak":
            model = root
        else:
            raise ConversionError(f"unsupported root element {root.tag}")
        if attr(model, "connectivitymodel").lower() != "sectional":
            raise ConversionError("expected connectivityModel='Sectional'")
        if attr(model, "documenttype").lower() not in {"", "dump"}:
            raise ConversionError("expected a complete XML dump")
        seen = defaultdict(dict)
        unknown = Counter()
        skipped_consumers, self.inactive_consumers_retained = unused_inactive_services(model)
        self.inactive_consumers_skipped = len(skipped_consumers)
        for node in model:
            self.input_counts[node.tag] += 1
            if node.tag in MAP_ONLY:
                self.map_features.append(node)
                continue
            if node.tag not in ELEMENT_TYPES:
                unknown[node.tag] += 1
                continue
            if node in skipped_consumers:
                continue
            key = value(node, "sectionid") or attr(node, "objectid")
            if not key or key.casefold() in ROOT:
                self.issue("invalid_section_id", key, f"{node.tag}: missing or reserved section ID", "error", stage="xml")
                continue
            if attr(node, "verb").lower() not in {"", "new"}:
                self.issue("unsupported_verb", key, f"{key}: only New records are supported", "error", stage="xml")
                continue
            variants = seen[key.casefold()]
            fingerprint = signature(node)
            if fingerprint in variants:
                self.issue("duplicate_identical", key, "Collapsed an identical XML record.", "info")
                continue
            variants[fingerprint] = key, node
        if unknown:
            self.issue("unsupported_xml_nouns", "", f"unsupported XML nouns: {dict(unknown)}", "error", stage="xml")
        for variants in seen.values():
            (key, node), *discarded = variants.values()
            if discarded:
                rejected = self.args.duplicate_policy == "error"
                detail = (f"conflicting section IDs: {key}. Checked the first record for diagnostics. "
                          "Correct the XML or select --duplicate-policy first for a draft." if rejected
                          else "Used the first distinct XML record.")
                self.issue("duplicate_conflict", key, detail, "error" if rejected else "review", stage="xml",
                           candidates=[self.describe(candidate) for _, candidate in [(key, node), *discarded]])
            with self.check("xml", key):
                self.add_element(key, node, attr(node, "objectid"))
    @staticmethod
    def describe(node: ET.Element) -> dict:
        vertices = node.findall("complexline/coord") or node.findall("maplocation/coord")
        return dict(noun=node.tag, object_id=attr(node, "objectid"),
                    parent=reference(node.find("parentsectionid")), status=value(node, "servstatus"),
                    first_xy=[value(vertices[0], axis) for axis in ("x", "y")] if vertices else [],
                    last_xy=[value(vertices[-1], axis) for axis in ("x", "y")] if vertices else [])

    def add_element(self, key: str, node: ET.Element, object_id: str) -> Element:
        stable_id = f"{self.args.guid_namespace}|{key.casefold()}"
        guid = "{" + str(uuid.uuid5(uuid.NAMESPACE_URL, stable_id)).upper() + "}"
        source_name = ""
        if self.args.src_name and ELEMENT_TYPES[node.tag] == 9:
            source_name = value(node, "name")
            if not source_name:
                self.issue("source_name_missing", key, "Used the section ID because the source has no <name>.", "info")
        requested_name = source_name or key
        name = re.sub(r"[^A-Za-z0-9_. -]", "_", requested_name)
        max_length = 15 if node.tag == "switchdevicebank" else 25
        if len(name) > max_length or name != requested_name or name.casefold() in self.names:
            if (node.tag == "switchdevicebank"
                    and re.fullmatch(r"[A-Za-z0-9_. -]{1,15}", object_id)
                    and object_id.casefold() not in self.names):
                name = object_id
            else:
                suffix = key[-2:].upper() if node.tag == "switchdevicebank" and key[-2:].upper() in {"-A", "-B"} else ""
                prefix_length = max_length - 9 - len(suffix)
                name = f"{name[:prefix_length]}_{guid[1:9]}{suffix}"
            self.issue("section_renamed", key, f"STD name is {name}.", "info", std_name=name)
        if name.casefold() in self.names or key.casefold() in self.elements:
            raise ConversionError(f"{key}: element identifier collision")
        element = Element(key, node, name, guid, object_id, phases(value(node, "phasecode")))
        self.elements[key.casefold()] = element
        self.names.add(name.casefold())
        for alias in {key, object_id, source_name} - {""}:
            self.index[alias.casefold()].add(element)
        return element

    def resolve(self, ref: ET.Element | None, label: str) -> Element | None:
        found = set()
        for key in reference(ref):
            found.update(self.index.get(key.casefold(), ()))
        if len(found) > 1:
            raise ConversionError(f"{label}: ambiguous reference {reference(ref)}")
        return next(iter(found), None)

    def unresolved_parent(self, e: Element, ref: ET.Element) -> None:
        keys = reference(ref)
        siblings = {}
        for ref_key in keys:
            split = re.fullmatch(r"([ps]cond_\d+)(?:_[abc])?", ref_key, re.I)
            if split:
                for phase in "abc":
                    record = self.elements.get(f"{split[1]}_{phase}".casefold())
                    if record:
                        siblings[record.key] = record.phase
        detail = f"{e.key}: unresolved parent {keys}"
        if siblings:
            detail += ". Split records present: " + ", ".join(f"{key} ({p})" for key, p in sorted(siblings.items()))
        if getattr(self.args, "defer_missing_parents", False):
            self.issue("deferred_parent", e.key, detail + ". Exported the branch disconnected.",
                       "review", stage="parent-links", phase=e.phase, std_name=e.name, guid=e.guid,
                       parent_lookup=attr(ref, "objectid") or keys[0], parent_references=keys,
                       parent_noun=attr(ref, "noun"), available_split_records=siblings)
        else:
            self.issue("unresolved_parent", e.key, detail, "error", stage="parent-links", phase=e.phase,
                       parent_references=keys, parent_noun=attr(ref, "noun"), available_split_records=siblings)

    def prepare_switches(self, switches: list[Element]):
        for element in switches:
            with self.check("switch", element.key):
                states = {contact(value(unit, "position"))
                          for unit in element.xml.findall("mspswitchdevicelist/*")}
                if len(states) != 1:
                    raise ConversionError(f"{element.key}: mixed or missing electric switch positions")
                element.status = states.pop()

        for element in switches:
            if not element.status:
                continue
            with self.check("switch", element.key):
                refs = element.xml.findall("partner")
                if len(refs) > 1:
                    raise ConversionError(f"{element.key}: multiple switch partner references")
                ref = refs[0] if refs else None
                partner = self.resolve(ref, element.key)
                if partner is None:
                    if element.status != "O":
                        raise ConversionError(f"{element.key}: closed switch has no resolvable partner")
                    refs = reference(ref)
                    match = re.fullmatch(r"(.+)-([ab])", element.key, flags=re.IGNORECASE)
                    if match:
                        suffix = "B" if match[2].upper() == "A" else "A"
                        key = f"{match[1]}-{suffix}"
                    else:
                        key = f"{element.key}-B"
                    node = ET.Element("switchdevicebank")
                    partner = self.add_element(key, node, attr(ref, "objectid") or (refs[0] if refs else ""))
                    for alias in refs:
                        self.index[alias.casefold()].add(partner)
                    partner.synthetic = True
                    partner.status = "O"
                    partner.partner = element
                    self.issue("switch_partner_created", element.key,
                               f"Created an open partner {key} with no parent in this dump.",
                               "info" if getattr(self.args, "cross_station_audit", False) else "review")
                if partner.code != 6 or partner is element:
                    raise ConversionError(f"{element.key}: invalid switch partner {partner.key}")
                element.partner = partner
        for element in switches:
            partner = element.partner
            if partner is None or partner.partner is None:
                continue
            with self.check("switch", element.key):
                if partner.partner is not element or partner.status != element.status:
                    raise ConversionError(f"{element.key}: inconsistent reciprocal partner or switch state")

    def link(self):
        switches = [element for element in self.elements.values() if element.code == 6]
        self.prepare_switches(switches)
        multi = {}
        for e in self.elements.values():
            if e.synthetic:
                continue
            with self.check("parent-links", e.key):
                refs = e.xml.findall("parentsectionid")
                if len(refs) > 1:
                    if e.code == 9:
                        raise ConversionError(f"{e.key}: a source cannot have phase parents")
                    phase_refs = []
                    for ref in refs:
                        with self.check("phase-parents", e.key):
                            phase_refs.append(self.phase_parent_reference(e, ref))
                    if len(phase_refs) == len(refs):
                        remaining = [ref for ref in phase_refs if ref is not None]
                        if remaining:
                            multi[e] = remaining
                            e.phase_order = self.ordered_phase_parents(e, phase_refs)
                    continue
                ref = refs[0] if refs else None
                keys = reference(ref)
                is_root = bool(keys and keys[0].lower() in ROOT)
                if is_root or (not keys and e.code == 9):
                    continue
                if not keys:
                    if e.code == 6 and e.status != "C":
                        continue
                    raise ConversionError(f"{e.key}: missing parentSectionID")
                parent = self.resolve(ref, e.key)
                if parent is e:
                    self.warn_self_parent(e, ref)
                    continue
                if e.code == 9:
                    raise ConversionError(f"{e.key}: source has a non-root parent {keys}")
                if parent is None:
                    self.unresolved_parent(e, ref)
                    continue
                e.parent = parent

        adjacency = defaultdict(list)
        for e in self.elements.values():
            if e.parent:
                adjacency[e.parent].append(e)
            for parent, _ in multi.get(e, ()):
                adjacency[parent].append(e)
        for e in switches:
            if e.phase:
                continue
            unit_phases = set("".join(phases(value(unit, "phase"))
                                     for unit in e.xml.findall("mspswitchdevicelist/*")))
            nearby = [e.partner, e.parent, *adjacency[e]]
            if e.partner is not None:
                nearby.extend([e.partner.parent, *adjacency[e.partner]])
            contexts = {p.phase for p in nearby if p is not None and p.phase}
            if unit_phases:
                e.phase = phases("".join(unit_phases))
            elif len(contexts) == 1:
                e.phase = contexts.pop()
            if e.phase:
                self.issue("switch_phase_inferred", e.key, f"Used {e.phase} for the switch phase code.")
        for e in switches:
            partner = e.partner
            if partner is not None and partner.synthetic:
                partner.phase = e.phase
        repair = getattr(self.args, "repair_phasing", False)
        for e in switches:
            partner = e.partner
            if partner is None:
                continue
            with self.check("switch", e.key):
                if e.status == "O" and e.parent is partner:
                    e.parent = None
                    self.issue("open_switch_parent_removed", e.key,
                               f"Removed the parent link across open switch {partner.key}.", "info")
                if e.status == "C" and e.parent is not partner and partner.parent is not e:
                    raise ConversionError(f"{e.key}: closed switch sides lack a parent link")
        if any(not e.phase and not e.synthetic for e in self.elements.values()):
            self.recover_invalid_phases(multi)
        if repair:
            self.repair_phasing(multi)
        else:
            for e, refs in multi.items():
                if e.phase:
                    with self.check("phase-parents", e.key):
                        self.link_phase_parents(e, refs)
        ordered, blocked = parent_first(self.elements)
        if blocked:
            self.record_parent_cycle(blocked)
            ordered.extend(blocked)
        else:
            ordered = self.collapse_phase_nodes(ordered, multi)
        for e in switches:
            if e.partner and e.phase and e.partner.phase and e.phase != e.partner.phase:
                self.issue("switch_phase_mismatch", e.key, f"{e.key}: switch sides have different phases",
                           "warning" if repair else "error", stage="parent-links", phase=e.phase)
        for e in self.elements.values():
            if not e.phase:
                if not e.synthetic:
                    detail = f"invalid phaseCode {value(e.xml, 'phasecode')!r}; no usable phase evidence"
                    self.issue("invalid_phase", e.key, f"{e.key}: {detail}", "error", stage="parent-links")
                continue
            required = self.input_phases(e) if repair else set(e.phase)
            if e.parent and e.parent.phase and required - set(e.parent.phase):
                self.issue("parent_phase_mismatch", e.key,
                           f"{''.join(sorted(required))} is not available on parent {e.parent.key} ({e.parent.phase}).",
                           "warning" if repair else "review", stage="parent-links", phase=e.phase)

        for e in ordered:
            if e.code != 9:
                continue
            for feeder in e.xml.findall("feederlist/*"):
                with self.check("feeder-list", e.key):
                    target = self.resolve(feeder.find("ealoc"), e.key)
                    if target is None or target.code != 10:
                        raise ConversionError(f"{e.key}: feederList entry does not resolve to an overcurrent device")
                    data = (value(feeder, "feedername"), value(feeder, "feederno"), value(feeder, "feedercolor"))
                    if target in self.feeder_info and self.feeder_info[target] != data:
                        raise ConversionError(f"{target.key}: conflicting feederList entries")
                    self.feeder_info[target] = data
        return ordered

    def warn_self_parent(self, e: Element, ref: ET.Element) -> None:
        self.issue("self_parent", e.key, "Element references itself as a parent. Dropped the self-link for import; "
                   "check its GIS category and export rules.", "warning", stage="parent-links",
                   phase=e.phase, parent_references=reference(ref))

    def phase_parent_reference(self, e: Element, ref: ET.Element) -> tuple[Element, str] | None:
        keys = reference(ref)
        parent = self.resolve(ref, e.key) if keys and keys[0].lower() not in ROOT else None
        if parent is e:
            self.warn_self_parent(e, ref)
            return None
        if parent is not None and e.status == "O" and parent is e.partner:
            self.issue("open_switch_parent_removed", e.key,
                       f"Removed the parent link across open switch {parent.key}.", "info")
            return None
        if parent is None:
            self.issue("missing_multi_parent_reference", e.key,
                       f"Ignored unresolved phase-parent reference {keys}; resolving the remaining references.",
                       "warning", stage="phase-parents", parent_references=keys,
                       parent_noun=attr(ref, "noun"))
            return None
        declared = {raw for raw in (attr(ref, "phasecode"), attr(ref, "phase"), value(ref, "phasecode"),
                                    value(ref, "phase")) if raw}
        parsed = {phases(raw) for raw in declared}
        if "" in parsed or len(parsed) > 1:
            raise ConversionError(f"{e.key}: invalid or conflicting phase qualifiers for {parent.key}")
        return parent, next(iter(parsed), "")

    @staticmethod
    def ordered_phase_parents(e: Element, refs: list[tuple[Element, str] | None]) -> dict[str, set[Element]]:
        raw = value(e.xml, "phasecode").upper()
        present = [ref for ref in refs if ref is not None]
        if (e.kind != "fakenodesection" or len(refs) != len(raw) or not e.phase
                or any(declared for _, declared in present)
                or (raw == e.phase and len({parent for parent, _ in present}) == len(present))):
            return {}
        by_phase = defaultdict(set)
        for phase, ref in zip(raw, refs):
            if ref is not None:
                by_phase[phase].add(ref[0])
        return dict(by_phase)

    @staticmethod
    def input_phases(e: Element) -> set[str]:
        if e.code == 5 and WINDINGS.get(value(e.xml, "wdgcode").lower()) == 5:
            raw = value(e.xml, "sourcesideconfig").upper()
            pair = {"4": "AB", "5": "AC", "6": "BC"}.get(raw, raw)
            if pair in {"AB", "AC", "BC"}:
                return set(pair)
        return set(e.phase)

    @staticmethod
    def unit_phases(e: Element) -> set[str]:
        lists = ("conductorlist", "transformerlist", "regulatorlist", "capacitorlist",
                 "mspovercurrentdevicelist", "mspswitchdevicelist")
        return {phase for name in lists for unit in e.xml.findall(f"{name}/*")
                for phase in phases(value(unit, "phase"))}

    def recover_invalid_phases(self, multi: dict[Element, list[tuple[Element, str]]]) -> None:
        ordered, _ = parent_first(self.elements, multi)
        served: dict[Element, set[str]] = defaultdict(set)
        downstream: dict[Element, set[str]] = defaultdict(set)
        numeric = {str(code): phase for phase, code in PHASE_CODE.items()}
        for e in reversed(ordered):
            if e.code == 13 and not inactive_service(e.xml):
                served[e].update(e.phase or numeric.get(value(e.xml, "phasecode"), ""))
            if e.parent is None or e in multi:
                continue
            if e.code in {1, 3, 8, 13}:
                served[e.parent].update(served[e])
            downstream[e.parent].update(self.input_phases(e))

        for e in ordered:
            if e.phase or e.synthetic:
                continue
            raw = value(e.xml, "phasecode")
            if e in multi:
                available = {phase for parent, declared in multi[e]
                             for phase in parent.phase if not declared or phase in declared}
            else:
                available = set(e.parent.phase) if e.parent is not None else set()
            evidence = (("numeric phase code", set(numeric.get(raw, ""))),
                        ("equipment unit phases", self.unit_phases(e)),
                        ("downstream service phases", served[e]),
                        ("downstream element phases", downstream[e]),
                        ("upstream phases", available),
                        ("paired switch phases", set(e.partner.phase) if e.partner else set()))
            for basis, candidate in evidence:
                if candidate:
                    e.phase = "".join(sorted(candidate))
                    break
            if e.phase:
                self.issue("invalid_phase", e.key, f"XML phaseCode {raw or '(blank)'!r} was recovered as {e.phase} "
                           f"using {basis}.", "warning", stage="phase-repair", phase=e.phase,
                           original_phase=raw, phase_evidence=basis, upstream_phases="".join(sorted(available)),
                           served_phases="".join(sorted(served[e])))
                if served[e] - set(e.phase):
                    self.issue("downstream_phase_unresolved", e.key, f"Recovered phase {e.phase} differs from the "
                               f"downstream service requirements {''.join(sorted(served[e]))}.", "warning",
                               stage="phase-repair", phase="".join(sorted(served[e] - set(e.phase))))
        for e in ordered:
            if e.synthetic:
                e.phase = e.partner.phase

    def record_parent_cycle(self, blocked: list[Element]) -> None:
        keys = [e.key for e in blocked]
        self.issue("parent_cycle", "", f"parent cycle affects {len(keys)} element(s): {', '.join(keys[:8])}",
                   "error", stage="parent-links", blocked_sections=keys)

    def repair_phasing(self, multi: dict[Element, list[tuple[Element, str]]]) -> None:
        ordered, blocked = parent_first(self.elements, multi)
        adjustable = {1, 3, 8}
        original = {e: e.phase for e in ordered}
        numeric = {str(code): phase for phase, code in PHASE_CODE.items()}
        check_connectivity = getattr(self.args, "check_phasing", False)

        def allowed_upstream(e, available):
            if check_connectivity and e.code in {1, 3}:
                # An upstream phase does not establish that this span has a wire
                # for it. Leave unsupported changes to the STD continuity check.
                return available & (set(e.phase) | self.unit_phases(e))
            return available

        for e in ordered:
            if not e.phase:
                e.phase = numeric.get(value(e.xml, "phasecode"), "") or "".join(sorted(self.unit_phases(e)))

        demand: dict[Element, set[str]] = defaultdict(set)
        for e in reversed(ordered):
            needed = self.input_phases(e)
            if e.code in adjustable and e.parent is not None and demand[e]:
                upstream = allowed_upstream(e, set(e.parent.phase))
                if demand[e] <= upstream:
                    needed = (needed & upstream) | demand[e]
            if e in multi:
                refs = multi[e]
                for phase in sorted(needed | set(e.phase)):
                    hinted = {parent for parent, declared in refs if phase in declared}
                    if not hinted:
                        hinted = e.phase_order.get(phase, set())
                    eligible = {parent for parent, declared in refs if not declared or phase in declared}
                    candidates = hinted or {parent for parent in eligible if phase in parent.phase} or eligible
                    if len(candidates) == 1:
                        demand[next(iter(candidates))].add(phase)
            elif e.parent is not None:
                demand[e.parent].update(needed)

        for e in ordered:
            wanted = demand[e]
            refs = multi.get(e)
            available = ({p for parent, declared in refs for p in parent.phase if not declared or p in declared}
                         if refs else set(e.parent.phase) if e.parent is not None else set())
            available = allowed_upstream(e, available)
            if e.code in adjustable and wanted and wanted <= available:
                e.phase = "".join(sorted((set(e.phase) & available) | wanted))
            if not e.phase:
                inferred = wanted or available or (set(e.partner.phase) if e.partner is not None else set())
                e.phase = "".join(sorted(inferred))
            if e.phase and e.phase != original[e] and not e.synthetic:
                raw = original[e] or value(e.xml, "phasecode")
                self.issue("phase_repaired", e.key, f"Phase {raw or '(blank)'} written as {e.phase}; "
                           f"downstream requires {''.join(sorted(wanted)) or 'none'}, "
                           f"upstream offers {''.join(sorted(available)) or 'unknown'}.", "warning",
                           stage="phase-repair", phase=e.phase, original_phase=raw,
                           downstream_phases="".join(sorted(wanted)), upstream_phases="".join(sorted(available)))
            if wanted - set(e.phase) and e.phase:
                self.issue("downstream_phase_unresolved", e.key,
                           f"Retained {e.phase}; downstream requires {''.join(sorted(wanted))} and upstream "
                           f"offers {''.join(sorted(available)) or 'unknown'}. Check in WindMil.",
                           "warning", stage="phase-repair", phase="".join(sorted(wanted - set(e.phase))))
            if refs and e.phase:
                with self.check("phase-parents", e.key):
                    self.link_phase_parents(e, refs, repair=True)
        # Candidate references can form a loop even when the resolved phase links do not.
        for e in blocked:
            if e in multi and e.phase:
                with self.check("phase-parents", e.key):
                    self.link_phase_parents(e, multi[e], repair=True)
        for e in ordered:
            if e.synthetic:
                e.phase = e.partner.phase

    def link_phase_parents(self, e: Element, refs: list[tuple[Element, str]], *, repair: bool = False):
        parents = tuple(dict.fromkeys(parent for parent, _ in refs))
        explicit, choices = {}, {}
        for phase in e.phase:
            explicit[phase] = {parent for parent, declared in refs if phase in declared}
            eligible = {parent for parent, declared in refs
                        if phase in parent.phase and (not declared or phase in declared)}
            choices[phase] = explicit[phase] & eligible or eligible

        # Using each referenced parent can disambiguate a normal phase split,
        # but stale or surplus references must not invalidate the other slots.
        solutions = []
        if len(parents) <= len(e.phase) and all(choices.values()):
            solutions = [row for row in product(*choices.values()) if set(row) == set(parents)]
        if solutions:
            choices = {phase: {row[i] for row in solutions} for i, phase in enumerate(e.phase)}

        positional = {phase: candidates & e.phase_order.get(phase, set())
                      for phase, candidates in choices.items() if not explicit[phase]}
        narrowed = {phase: candidates for phase, candidates in positional.items()
                    if candidates and candidates != choices[phase]}
        order_mapping = {}
        if narrowed:
            compatible = [row for row in solutions
                          if all(phase not in narrowed or parent in narrowed[phase]
                                 for phase, parent in zip(e.phase, row))]
            if not solutions or compatible:
                before = choices.copy()
                if solutions:
                    choices = {phase: {row[i] for row in compatible} for i, phase in enumerate(e.phase)}
                else:
                    choices.update(narrowed)
                order_mapping = {phase: next(iter(options)).key for phase, options in choices.items()
                                 if len(options) == 1 and options != before[phase]}
        if order_mapping:
            self.issue("multi_parent_phase_order", e.key, "Used XML parent order to match the raw phaseCode: " +
                       ", ".join(f"{phase} → {parent}" for phase, parent in order_mapping.items()) + ".",
                       stage="phase-parents", phase_parents=order_mapping)

        assigned = {}
        for phase, candidates in choices.items():
            hints = explicit[phase]
            if len(candidates) == 1:
                parent, = candidates
                assigned[phase] = parent
                if hints and parent not in hints:
                    before = ", ".join(sorted(p.key for p in hints))
                    self.issue("phase_parent_reassigned", e.key, f"Phase {phase} moved from {before} to {parent.key}.",
                               "warning", stage="phase-parents", phase=phase, original_parents=before,
                               assigned_parent=parent.key)
                continue

            listed = sorted(p.key for p in candidates or hints or parents)
            if candidates:
                code = "ambiguous_phase_parent"
                detail = f"{e.key}: ambiguous multi-parent phase {phase}: {', '.join(listed)}"
            else:
                code = "missing_phase_parent"
                detail = f"{e.key}: multi-parent node has no compatible parent for phase {phase}"
                if repair and len(hints) == 1:
                    assigned[phase], = hints
            action = (f"Kept XML assignment to {assigned[phase].key} for WindMil review." if phase in assigned
                      else "Left the STD phase-parent slot blank for WindMil review.")
            self.issue("phase_parent_unresolved" if repair else code, e.key, f"{detail}. {action}",
                       "warning", stage="phase-parents", phase=phase, parent_sections=listed)
        unused = sorted(p.key for p in set(parents) - set(assigned.values()))
        if unused:
            self.issue("phase_parent_not_used", e.key, "Referenced parents without a confirmed slot: " + ", ".join(unused),
                       "warning", stage="phase-parents", parent_sections=unused)
        self.set_phase_parents(e, assigned, parents)

    @staticmethod
    def single_phase_parent(e: Element, assignment: dict[str, Element]) -> Element | None:
        used = set(assignment.values())
        if len(used) == 1 and set(assignment) == set(e.phase):
            parent, = used
            if set(e.phase) <= set(parent.phase):
                return parent
        return None

    def set_phase_parents(self, e: Element, assignment: dict[str, Element], parents: tuple[Element, ...]):
        if (parent := self.single_phase_parent(e, assignment)) is not None:
            e.parent = parent
            return
        node = e
        if e.code != 8:
            node = self.add_element(f"MP_{e.key}", ET.Element("fakenodesection"), "")
            node.phase = e.phase
            node.merge_child = e
            e.parent = node
            self.issue("multi_parent_node_inserted", e.key, f"Inserted node {node.name} for the phase merge.", "info")
        node.multi_parent = True
        node.phase_candidates = parents
        node.phase_parents = assignment

    def collapse_phase_nodes(self, ordered: list[Element],
                             multi: dict[Element, list[tuple[Element, str]]]) -> list[Element]:
        replacements = {}
        children = defaultdict(set)
        child_phases = defaultdict(set)
        for e in ordered:
            if e.parent is not None:
                children[e.parent].add(e.key)
                child_phases[e.parent].update(self.input_phases(e))
            for phase, parent in e.phase_parents.items():
                children[parent].add(e.key)
                child_phases[parent].add(phase)

        for e in ordered:
            e.parent = replacements.get(e.parent, e.parent)
            for phase, parent in e.phase_parents.items():
                e.phase_parents[phase] = replacements.get(parent, parent)
            if e.multi_parent:
                e.phase_candidates = tuple(dict.fromkeys(replacements.get(p, p) for p in e.phase_candidates))
                if (parent := self.single_phase_parent(e, e.phase_parents)) is not None:
                    e.parent = parent
                    e.multi_parent = False
                    e.phase_parents.clear()
            if (e.code != 8 or (e not in multi and e.merge_child is None) or e.parent is None
                    or (child_phases[e] & set(e.parent.phase)) - set(e.phase)):
                continue
            # Keep junctions with model data independent of their upstream connection.
            if (value(e.xml, "gridlocation", "usertag", "load")
                    or value(e.xml, "ldpoint").lower() not in {"", "0", "false"}
                    or value(e.xml, "cktlvl") not in {"", "0"}):
                continue
            replacements[e] = e.parent
            del self.elements[e.key.casefold()]
            for entries in (self.index[alias.casefold()] for alias in {e.key, e.object_id} - {""}):
                entries.discard(e)
            self.issue("multi_parent_node_collapsed", e.key, f"Removed redundant node and mapped its children to "
                       f"{e.parent.key}.", "info", stage="phase-parents", assigned_parent=e.parent.key,
                       child_sections=sorted(children[e]))
        return [e for e in ordered if e not in replacements]

    def geometry(self, elements: list[Element]):
        for e in elements:
            if e.synthetic:
                continue
            with self.check("geometry", e.key):
                if e.code in {1, 3}:
                    points = [point(node, e.key) for node in e.xml.findall("complexline/coord")]
                    if len(points) < 2:
                        raise ConversionError(f"{e.key}: line needs at least two complexLine coordinates")
                    e.points = points
                    continue
                location = e.xml.find("maplocation/coord")
                symbol = e.xml.find("extensions/symbolcoord")
                if location is None:
                    unresolved_merge = e.parent is None and len(e.xml.findall("parentsectionid")) > 1
                    if not e.multi_parent and not unresolved_merge:
                        raise ConversionError(f"{e.key}: missing mapLocation/coord")
                else:
                    e.physical = point(location, e.key)
                e.symbol = point(symbol, e.key) if symbol is not None else e.physical
        for e in elements:
            if e.synthetic:
                e.physical, e.symbol = e.partner.physical, e.partner.symbol
            if e.multi_parent and e.physical is None:
                if not e.phase_parents and e.merge_child is not None:
                    child = e.merge_child
                    e.physical = child.physical or (child.points[0] if child.points else None)
                    e.symbol = e.physical
                    if e.physical is not None:
                        continue
                parents = tuple(dict.fromkeys(e.phase_parents.values())) or e.phase_candidates
                ends = [parent.physical for parent in parents]
                if any(end is None for end in ends):
                    continue
                if any(math.dist(ends[0], end) > self.args.endpoint_tolerance for end in ends[1:]):
                    anchor = e.merge_child.physical if e.merge_child is not None else None
                    if anchor is None or not all(
                        any(math.dist(anchor, xy) <= self.args.endpoint_tolerance
                            for xy in (parent.points[0], parent.points[-1]))
                        if parent.points else math.dist(anchor, parent.physical) <= self.args.endpoint_tolerance
                        for parent in parents
                    ):
                        detail = f"{e.key}: phase parents end at different locations; supply mapLocation/coord"
                        self.issue("phase_parent_geometry", e.key, detail, "error", stage="geometry")
                        continue
                    e.physical = anchor
                    offset = [parent.key for parent in parents
                              if math.dist(anchor, parent.physical) > self.args.endpoint_tolerance]
                    self.issue("phase_parent_endpoint_conflict", e.key,
                               f"Placed the junction at {e.merge_child.key}'s XML location. All referenced parents "
                               f"have an endpoint there, but {', '.join(offset)} face away from the junction. "
                               "Kept the XML parent assignments and line directions.", stage="geometry", parent_sections=offset)
                else:
                    e.physical = ends[0]
                e.symbol = e.symbol or e.physical
            if not e.points:
                continue
            if e.parent is not None and e.parent.physical is not None:
                start, end = [math.dist(p, e.parent.physical) for p in (e.points[0], e.points[-1])]
                if end <= self.args.endpoint_tolerance < start:
                    e.points.reverse()
                    self.issue("line_reversed", e.key, "Reversed coordinates to match the parent endpoint.", "info")
                elif min(start, end) > self.args.endpoint_tolerance:
                    self.issue("line_endpoint_offset", e.key,
                               f"Retained XML vertex order. Nearest endpoint is {min(start, end):.2f} "
                               f"coordinate units from parent {e.parent.key}.")
            e.physical = e.symbol = e.points[-1]

    def equipment_name(self, e: Element, code: int, source: str) -> str:
        if not source or source.upper() == "NONE":
            return source
        source_key = code, source.casefold()
        alias = self.db.aliases.get(source_key)
        mapped = alias or source
        key = code, mapped.casefold()
        method = "explicit_map" if alias else "exact"
        ambiguous_label = False
        if alias is None and code == 10 and len(source) > 20 and key not in self.db.definitions:
            short_name = compact_device_label(source)
            short_key = code, short_name
            if short_key in self.db.definitions:
                key = short_key
                method = "device_label_limit"
                ambiguous_label = len(self.device_labels[short_name]) > 1
        definition = self.db.definitions.get(key)
        target = definition or mapped
        text_field(target, f"{e.key} equipment name")
        if ambiguous_label:
            status, written = "ambiguous_device_label", ""
        elif key in self.db.definitions and definition is None:
            status, written = "ambiguous_definition", ""
        elif len(target) > 20:
            status, written = "name_too_long", ""
        elif definition is None:
            status, written = "missing_definition", target
        else:
            status, written = "matched", target
        self.equipment[code, source, written, status, method if status == "matched" else ""] += 1
        return written

    def phase_values(self, e: Element, units, field_name: str) -> dict[str, str]:
        by_phase = {}
        omitted = {}
        for unit in units:
            unit_phase = phases(value(unit, "phase"))
            inactive = set(unit_phase) - set(e.phase)
            if not unit_phase or (inactive and e.code not in {1, 3}):
                raise ConversionError(f"{e.key}: invalid unit phase {value(unit, 'phase')!r} for element phases {e.phase}")
            current = value(unit, field_name)
            for phase in unit_phase:
                if phase in inactive:
                    omitted.setdefault(phase, set()).add(current)
                    continue
                if phase in by_phase and by_phase[phase] != current:
                    raise ConversionError(f"{e.key}: conflicting {field_name} values on phase {phase}")
                by_phase[phase] = current
        if omitted:
            inactive_phases = "".join(sorted(omitted))
            self.issue("phase_conductor_equipment_omitted", e.key,
                       f"XML conductor equipment on phase(s) {inactive_phases} was omitted because the STD "
                       f"element carries {e.phase}.", "warning", stage="phase-repair", phase=inactive_phases,
                       exported_phase=e.phase, omitted_equipment={p: sorted(labels) for p, labels in omitted.items()})
        return by_phase

    def phase_equipment(self, e: Element, code: int, start: int, by_phase, fallback=""):
        result = {}
        for index, phase in enumerate("ABC", start):
            if phase not in e.phase:
                continue
            name = by_phase.get(phase) or fallback
            if not name or name.upper() == "NONE":
                self.issue("missing_equipment_name", e.key, f"Phase {phase} has no type {code} equipment name.",
                           "warning", stage="std-fields", phase=phase)
            result[index] = self.equipment_name(e, code, name)
        return result

    def line(self, e: Element) -> dict:
        node = e.xml
        code = 1 if e.code == 1 else 2
        units = node.findall("conductorlist/*")
        neutral_units = [unit for unit in units if value(unit, "phase").upper() == "N"]
        neutral_names = {value(unit, "conductortype") for unit in neutral_units}
        neutral = value(node, "condn")
        if len(neutral_names | ({neutral} if neutral else set())) > 1:
            raise ConversionError(f"{e.key}: conflicting neutral conductor names")
        neutral = neutral or next(iter(neutral_names), "")
        units = [unit for unit in units if unit not in neutral_units]
        length = decimal(value(node, "condlength"), e.key + " condLength", required=True)
        if length < 0:
            raise ConversionError(f"{e.key}: negative impedance length")
        graphical = sum(math.dist(a, b) for a, b in zip(e.points, e.points[1:]))
        start_x, start_y = e.points[0] if e.points else ("", "")
        load = value(node, "load")
        if load:
            self.issue("unmapped_line_load", e.key, "Line load is outside this adapter's supported mapping.")
        conductors = self.phase_equipment(e, code, 9, self.phase_values(e, units, "conductortype"))
        if code == 1 and not neutral:
            defaults = {self.db.overhead_neutral_defaults[name.casefold()].casefold()
                        for name in conductors.values()
                        if name.casefold() in self.db.overhead_neutral_defaults}
            if len(defaults) == 1:
                default = self.db.definitions.get((1, next(iter(defaults))))
                if default and len(default) <= 20:
                    neutral = text_field(default, f"{e.key} neutral equipment name")
                    self.equipment[1, default, neutral, "matched", "eqdb_default"] += 1
        else:
            neutral = self.equipment_name(e, code, neutral)
        return {
            **conductors,
            12: neutral, 13: length,
            14: self.equipment_name(e, 8, value(node, "constr")),
            32: start_x, 33: start_y,
            34: 1 if neutral and neutral.upper() != "NONE" else "",
            35: format(graphical * self.args.coordinate_feet, ".12g"), 37: 1,
        }

    def source(self, e: Element) -> dict:
        n = e.xml
        voltage = self.number(e, "nomvolts", required=True)
        load_alloc = binary(value(n, "ldalloc", "ldaolloc"), e.key + " ldAlloc")
        regulated = binary(value(n, "isregulated"), e.key + " isRegulated")
        connection = value(n, "ldcon").upper()
        if connection not in {"", "W", "D"}:
            raise ConversionError(f"{e.key}: unsupported source connection {connection!r}")
        zmin, zmax = value(n, "zmin"), value(n, "zmax")
        if not zmin or not zmax:
            self.issue("source_impedance_unspecified", e.key, "Source minimum or maximum impedance name is missing.")
        return {9: self.equipment_name(e, 3, zmin), 10: self.equipment_name(e, 3, zmax),
                12: self.number(e, "busvolts"), 13: self.number(e, "ohgndz"), 14: self.number(e, "uggndz"),
                15: voltage, 16: load_alloc, 17: connection, 18: {1: "R", 0: "U", "": ""}[regulated]}

    def transformer(self, e: Element) -> dict:
        n = e.xml
        raw = value(n, "wdgcode")
        winding = WINDINGS.get(raw.lower())
        if winding is None:
            winding = 1
            self.issue("transformer_winding_defaulted", e.key,
                       f"XML winding {raw!r} on {e.phase} has no recognized designation. "
                       f"Used WindMil winding code {winding}.",
                       original_value=raw, assigned_value=winding, phase=e.phase)
        input_kv, rated_input = self.transformer_voltages(e, "vinput", "vinputrated")
        output_kv, nominal_out = self.transformer_voltages(e, "vout", "voutnom")
        # XML can supply one input voltage or separate rated and nominal values.
        config = value(n, "sourcesideconfig").upper()
        apcnf = {"": "", "AB": 4, "AC": 5, "BC": 6, "4": 4, "5": 5, "6": 6}
        if config not in apcnf or (winding in {5, 10, 13} and not config):
            raise ConversionError(f"{e.key}: unsupported or missing open-bank source side configuration {config!r}")
        tertiary = n.find("tertchild")
        child = self.resolve(tertiary, e.key) if reference(tertiary) else None
        if reference(tertiary) and child is None:
            raise ConversionError(f"{e.key}: unresolved tertiary child")
        units = n.findall("transformerlist/*")
        equipment = self.phase_values(e, units, "eaequipment")
        if any(value(u, "kva", "nlloss") or value(u, "impedance") not in {"", "0", "0.0"} for u in units):
            self.issue("transformer_unit_parameters", e.key, "Check unit kVA, losses and impedance against the EQDB.")
        return {9: winding, 11: input_kv, 12: rated_input,
                14: output_kv, 15: apcnf[config], 16: self.number(e, "tertvolts"),
                17: child.name if child else "", 18: nominal_out,
                19: self.number(e, "voutnomtertiary"),
                **self.phase_equipment(e, 5, 25, equipment, value(n, "transdescr"))}

    def regulator(self, e: Element) -> dict:
        n = e.xml
        mode = binary(value(n, "regtype"), e.key + " regType")
        if mode == 0 and e.phase != "ABC":
            raise ConversionError(f"{e.key}: a coupled regulator bank requires ABC phases")
        control = value(n, "ctrlphase").upper()
        controlling = 0 if mode == 1 else ""
        if mode != 1 and control:
            if control not in set(e.phase):
                raise ConversionError(f"{e.key}: regulator controlling phase {control!r} is not active")
            controlling = "ABC".index(control) + 1
        if mode == 0 and not control:
            self.issue("regulator_control_unspecified", e.key, "Coupled regulator bank has no controlling phase.")
        raw_winding = value(n, "wdgtype") or "1"
        winding = REGULATOR_WINDINGS.get(raw_winding)
        if winding is None:
            raise ConversionError(f"{e.key}: unsupported regulator winding {raw_winding!r}")
        if (winding in {6, 10} and e.phase != "ABC") or (winding == 9 and len(e.phase) != 2):
            raise ConversionError(f"{e.key}: regulator winding {winding} is incompatible with phases {e.phase}")
        units = n.findall("regulatorlist/*")
        equipment = self.phase_values(e, units, "eaequipment")
        result = {9: mode, 10: controlling, 11: winding, **self.phase_equipment(e, 6, 12, equipment)}
        nominal = value(n, "opervolt") or attr(n, "opervolt")
        for phase, raw in self.phase_values(e, units, "vout").items():
            if (setpoint := self.regulator_setpoint(e, phase, raw, nominal)) is not None:
                result[15 + "ABC".index(phase)] = setpoint
        for tag, column in (("ldcr", 18), ("ldcx", 21), ("fhhi", 24), ("fhlo", 27)):
            for phase, raw in self.phase_values(e, units, tag).items():
                result[column + "ABC".index(phase)] = decimal(raw, f"{e.key} phase {phase} {tag}")
        phase_settings = {tuple(result.get(col + "ABC".index(phase)) for col in range(12, 28, 3))
                          for phase in e.phase}
        result[36] = int(len(phase_settings) == 1)
        return result

    def regulator_setpoint(self, e: Element, phase: str, raw: str, nominal: str) -> Decimal | None:
        if not raw:
            return None
        setting = decimal(raw, f"{e.key} phase {phase} vOut")
        low, high = Decimal("0.5"), Decimal("1.5")
        if setting is not None and low <= setting <= high:
            return setting
        if setting is not None and setting > high:
            base = decimal(nominal, f"{e.key} regulator operVolt")
            if base is not None and base > 0 and low <= (ratio := setting / base) <= high:
                pu = Decimal(format(ratio, ".12g"))
                self.issue("regulator_setpoint_normalized", e.key,
                           f"Phase {phase}: XML vOut {raw} / bank operVolt {nominal} = {pu} p.u.", phase=phase)
                return pu
        self.issue("regulator_setpoint_unspecified", e.key,
                   f"Phase {phase}: left the STD setpoint blank for XML vOut {raw!r} with operVolt {nominal!r}.",
                   phase=phase)
        return None

    def switch(self, e: Element) -> dict:
        ids = {v for side in (e, e.partner) if (v := value(side.xml, "facilityid"))}
        if len(ids) > 1:
            self.issue("switch_facility_id_conflict", e.key, "Partner records have differing facility IDs.")
        switch_id = next(iter(ids)) if len(ids) == 1 else ""
        if len(switch_id) > 15:
            self.issue("switch_id_too_long", e.key, f"Omitted overlength switch ID {switch_id!r}.")
            switch_id = ""
        return {9: e.status, 10: switch_id, 11: e.partner.name, 49: e.partner.guid}

    def device(self, e: Element) -> dict:
        n = e.xml
        units = n.findall("mspovercurrentdevicelist/*")
        positions = self.phase_values(e, units, "position")
        missing = "".join(p for p in e.phase if positions.get(p, "").lower() in NULL)
        states = {12 + "ABC".index(p): int(contact(state) == "C") for p, state in positions.items()
                  if p not in missing}
        ganged = binary(value(n, "isganged"), e.key + " isGanged")
        if ganged and len(set(states.values())) > 1:
            raise ConversionError(f"{e.key}: ganged device has different phase positions")
        if missing:
            opened = e.phase if ganged else missing
            states.update({12 + "ABC".index(p): 0 for p in opened})
            self.issue("overcurrent_position_missing", e.key, f"XML position missing for phase(s) {missing}; "
                       f"exported phase(s) {opened} open for review.", "warning", stage="std-fields",
                       phase=missing, opened_phases=opened)
        feeder_name, feeder_no, feeder_color = self.feeder_info.get(e, ("", "", ""))
        is_feeder = 1 if e in self.feeder_info else binary(value(n, "extensions/isfeeder"), e.key + " isFeeder")
        alias = feeder_name or attr(n, "alias") or value(n, "facilityid")
        return {
            **self.phase_equipment(e, 10, 9, self.phase_values(e, units, "eaequipment")),
            **states, 15: ganged, 16: binary(value(n, "ldpoint"), e.key + " ldPoint"), 17: is_feeder,
            18: integer(feeder_no or value(n, "extensions/feedernumber"), e.key + " feeder number"),
            19: integer(feeder_color or value(n, "extensions/feedercolor"), e.key + " feeder color"),
            20: alias if is_feeder else "",
        }

    def capacitor(self, e: Element) -> dict:
        n = e.xml
        switch_types = {"manual": 0, "voltage": 1, "current": 2,
                        "reactive amps": 3, "time": 4, "temperature": 5}
        connection_codes = {"w": 0, "wye": 0, "d": 1, "delta": 1, "same as parent": 2, "series": 3}
        raw_type = value(n, "swtype").lower()
        raw_connection = value(n, "connectioncd").lower()
        raw_status = value(n, "swstatus").lower()
        status = {"0": 0, "1": 1, "2": 2, "disconnected": 0, "on": 1, "off": 2,
                  "off (controlled)": 2}.get(raw_status)
        if status is None:
            raise ConversionError(f"{e.key}: unsupported capacitor status {raw_status!r}")
        switch_type = switch_types.get(raw_type)
        connection = connection_codes.get(raw_connection)
        if raw_type in {str(v) for v in switch_types.values()}:
            switch_type = int(raw_type)
        if raw_connection in {str(v) for v in connection_codes.values()}:
            connection = int(raw_connection)
        if switch_type is None or connection is None:
            self.issue("capacitor_settings_incomplete", e.key,
                       f"Check capacitor switching type {raw_type!r} and connection {raw_connection!r}.")
        kvar = self.number(e, "bankkvar")
        unit_kvar = self.phase_values(e, n.findall("capacitorlist/*"), "kvar")
        if unit_kvar:
            ratings = {}
            for phase, raw in unit_kvar.items():
                rating = decimal(raw, f"{e.key} phase {phase} kvar")
                ratings[phase] = rating if rating is not None else self.numeric_fallback(
                    e, f"phase {phase} kvar", raw, "capacitor_phase_kvar", "kVAR per phase")
        elif kvar is not None:
            ratings = {p: kvar / len(e.phase) for p in e.phase}
        else:
            rating = self.numeric_fallback(e, "bankkvar", value(n, "bankkvar"),
                                           "capacitor_phase_kvar", "kVAR per phase")
            ratings = dict.fromkeys(e.phase, rating)
        volts = self.number(e, "volts")
        control_ref = n.find("cntrckt")
        control_key = attr(control_ref, "name") or attr(control_ref, "objectid")
        control = self.resolve(control_ref, e.key) if control_key else None
        if control_key and control is None:
            raise ConversionError(f"{e.key}: unresolved capacitor control element {control_key!r}")
        return {
            **{9 + "ABC".index(p): v for p, v in ratings.items()},
            12: volts * 1000 if volts is not None else "",
            13: switch_type, 14: status, 15: self.number(e, "swon"), 16: self.number(e, "swoff"),
            17: control.name if control else "", 18: connection,
        }

    def consumer(self, e: Element) -> dict:
        n = e.xml
        service_type = value(n, "servtype")
        if service_type.casefold() in {name.casefold() for name in SERVICE_TYPES}:
            service_type = str(next(i for i, name in enumerate(SERVICE_TYPES)
                                    if name.casefold() == service_type.casefold()))
        if service_type not in {str(i) for i in range(len(SERVICE_TYPES))}:
            self.issue("consumer_type_unspecified", e.key, f"Unmapped service type {service_type!r}.")
            service_type = ""
        return {23: binary(value(n, "servstatus"), e.key + " servStatus"), 24: service_type}

    def node(self, e: Element) -> dict:
        if value(e.xml, "load"):
            self.issue("unmapped_node_load", e.key, "Node load is outside this adapter's supported mapping.")
        result = {10: binary(value(e.xml, "ldpoint"), e.key + " ldPoint"),
                  26: integer(value(e.xml, "cktlvl"), e.key + " cktLvl")}
        if e.multi_parent:
            result[31] = 1
            for phase, parent in e.phase_parents.items():
                index = "ABC".index(phase)
                result[28 + index] = parent.name
                result[34 + index] = parent.guid
        return result

    def number(self, e: Element, path: str, required: bool = False):
        return decimal(value(e.xml, path), f"{e.key} {path}", required)

    def numeric_fallback(self, e: Element, field: str, raw: str, preference: str, units: str,
                         alternate: tuple[str, Decimal | None] | None = None) -> Decimal:
        number = self.defaults.get(preference)
        if number is not None:
            origin = PREFERENCE_FIELDS[preference]
        elif alternate and alternate[1] is not None and alternate[1] > 0:
            origin, number = alternate
        else:
            origin, number = "zero placeholder", Decimal(0)
        zero_placeholder = origin == "zero placeholder"
        self.issue("numeric_zero_placeholder" if zero_placeholder else "numeric_default_applied", e.key,
                   f"{field} was {raw or 'missing'!r}. Wrote {number} {units} from {origin}.",
                   "review" if zero_placeholder else "info", field=field, original_value=raw,
                   assigned_value=format(number, "f"), units=units, value_source=origin)
        return number

    def transformer_voltages(self, e: Element, primary: str, companion: str) -> tuple[Decimal, Decimal]:
        first_raw, second_raw = (value(e.xml, tag) for tag in (primary, companion))
        first, second = (self.number(e, tag) for tag in (primary, companion))
        first_missing = first is None
        if first_missing:
            alternate = (companion, second) if second is not None else (
                PREFERENCE_FIELDS[companion], self.defaults.get(companion))
            first = self.numeric_fallback(e, primary, first_raw, primary, "kV L–G", alternate)
        if second is None:
            if not second_raw and not first_missing:
                second = first
            else:
                second = self.numeric_fallback(e, companion, second_raw, companion, "kV L–G", (primary, first))
        return first, second

    def gps_rows(self) -> list[tuple[str, ...]]:
        records = {}
        for node in self.map_features:
            object_id = attr(node, "objectid") or value(node, "sectionid", "facilityid")
            raw_type = value(node, "featuretype") if node.tag == "genericpointfeature" else node.tag
            point_type = GPS_TYPES.get(re.sub(r"[\s_-]+", "", raw_type.casefold()))
            name = value(node, "gridlocation")
            label = object_id or name or node.tag
            try:
                if point_type is None:
                    raise ConversionError(f"Unsupported GPS feature type {raw_type!r}.")
                if not name:
                    raise ConversionError("GPS point has no gridLocation name.")
                location = node.find("maplocation/coord")
                if location is None:
                    raise ConversionError("GPS point has no mapLocation/coord.")
                x, y = (format(v, "f") for v in point(location, label))
                name = text_field(name, f"{label} GPS name")
                tag = text_field(value(node, "usertag"), f"{label} GPS user tag")
            except ConversionError as exc:
                self.skipped[node.tag] += 1
                self.issue("gps_point_skipped", label, str(exc))
                continue
            identity = object_id.casefold() if object_id else f"{name.casefold()}|{x}|{y}"
            stable_id = f"{self.args.guid_namespace}|gps|{point_type}|{identity}"
            guid = "{" + str(uuid.uuid5(uuid.NAMESPACE_URL, stable_id)).upper() + "}"
            row = (name, point_type, x, y, guid, tag, "", "")
            if guid in records and records[guid] != row:
                self.skipped[node.tag] += 1
                if self.args.duplicate_policy == "error":
                    self.issue("gps_duplicate_conflict", label, f"{label}: conflicting GPS point records", "error", stage="gps")
                else:
                    self.issue("gps_duplicate_conflict", label, "Used the first conflicting GPS point record.")
            records.setdefault(guid, row)
        return list(records.values())

    def std_row(self, e: Element) -> list | None:
        symbol, physical = e.symbol, e.physical
        map_name = value(e.xml, "gridlocation")
        user_tag = value(e.xml, "usertag")
        if len(map_name) > 31 or len(user_tag) > 32:
            raise ConversionError(f"{e.key}: map number or user tag exceeds STD width")
        mapper = {1: self.line, 2: self.capacitor, 3: self.line, 4: self.regulator, 5: self.transformer,
                  6: self.switch, 8: self.node, 9: self.source, 10: self.device, 13: self.consumer}
        element_fields = mapper[e.code](e)
        if symbol is None or physical is None:
            return None
        fields = {1: e.name, 2: e.code, 3: PHASE_CODE[e.phase], 4: e.parent.name if e.parent else "ROOT",
                  5: map_name, 6: symbol[0], 7: symbol[1], 8: user_tag,
                  50: e.guid, 51: e.parent.guid if e.parent else ROOT_GUID,
                  57: physical[0], 58: physical[1], 59: self.number(e, "rotation")}
        if e.kind in LINE_TYPES:
            fields[60] = 2 if "secondary" in e.kind else 1
        elif e.code in {2, 4, 5, 6, 9, 10, 13}:
            fields[60] = 2 if e.code == 13 and e.parent and (
                e.parent.kind == "transformerbank" or "secondary" in e.parent.kind) else 1
        fields.update(element_fields)
        row = [""] * 64
        for index, data in fields.items():
            if isinstance(data, Decimal):
                data = format(data, "f")
            row[index - 1] = text_field(data, f"{e.key} STD column {index}") if isinstance(data, str) else data
        return row

    def run(self, output: Path, *, skip_empty_station: bool = False, staged_output: bool = False) -> dict:
        with self.check("xml"):
            self.read()
        if not any(issue["severity"] == "error" for issue in self.issues):
            if skip_empty_station and all(e.code == 9 for e in self.elements.values()):
                self.issue("no_station_network", "", "Skipped XML with no electrical elements beyond the source.",
                           "warning", stage="input")
                return dict(input=self.path.name, result="skipped", reason="no_station_network", std_elements=0,
                            input_nouns=dict(self.input_counts), inactive_consumers_skipped=self.inactive_consumers_skipped,
                            inactive_consumers_retained=self.inactive_consumers_retained,
                            issues=self.issues,
                            issue_counts=dict(Counter(i["code"] for i in self.issues)))
            if not self.elements:
                self.issue("no_supported_elements", "", "No supported electrical elements found.", "error", stage="xml")
        ordered = self.link()
        self.geometry(ordered)
        for e in ordered:
            if e.code != 10:
                continue
            for unit in e.xml.findall("mspovercurrentdevicelist/*"):
                name = value(unit, "eaequipment")
                if name:
                    self.device_labels[compact_device_label(name)].add(name.casefold())
        std = []
        for e in ordered:
            if not e.phase or (e.code == 6 and e.partner is None):
                continue
            with self.check("std-fields", e.key):
                if (row := self.std_row(e)) is not None:
                    std.append(row)
        mpt = [(e.name, format(x, "f"), format(y, "f"), e.guid)
               for e in ordered for x, y in e.points[1:-1]]
        gps = self.gps_rows()
        equipment = [
            dict(seq_type=code, category=EQUIPMENT_TYPES[code], xml_name=source,
                 std_name=target, status=status, references=count, match_method=method)
            for (code, source, target, status, method), count in sorted(self.equipment.items())
        ]
        unassigned_neutrals = sum(row[1] == 1 and row[11] in {"", "NONE"} for row in std)
        if unassigned_neutrals:
            self.issue("overhead_neutral_unassigned", "",
                       f"{unassigned_neutrals} overhead rows have no explicit neutral equipment assignment.", "info")
        if ordered and not self.db.rows:
            self.issue("seq_no_definitions", "", "The XML supplies no SEQ equipment records. Supply a WindMil EQDB ASCII export.")
        if any(row["status"] != "matched" for row in equipment):
            self.issue("equipment_unresolved", "",
                       "See equipment references for missing, ambiguous, or overlength equipment names.")
        if any(e.code == 13 for e in ordered):
            self.issue("service_loads_not_allocated", "", "Service locations were converted without assigning kW or kvar.", "info")
        report = dict(
            input=self.path.name, format="MultiSpeak 3.0 Sectional",
            input_nouns=dict(self.input_counts), skipped_map_features=dict(self.skipped),
            inactive_consumers_skipped=self.inactive_consumers_skipped,
            inactive_consumers_retained=self.inactive_consumers_retained,
            std_elements=len(std), std_type_counts=dict(Counter(e.code for e in ordered)),
            multi_parent_nodes=[dict(node=e.name, parents={phase: parent.name for phase, parent in e.phase_parents.items()})
                                for e in ordered if e.multi_parent],
            mpt_vertices=len(mpt), seq_equipment_records=len(self.db.rows),
            gps_points=len(gps), gps_type_counts=dict(Counter(row[1] for row in gps)),
            source_names_from_xml=self.args.src_name,
            guid_namespace=self.args.guid_namespace, xml_coordinate_to_feet=self.args.coordinate_feet,
            duplicate_policy=self.args.duplicate_policy, encoding=self.args.encoding,
            wmprefs=self.args.wmprefs.name if getattr(self.args, "wmprefs", None) else None,
            switch_sides=dict(Counter(e.status for e in ordered if e.code == 6)),
            switch_identity=[
                dict(std_name=e.name, guid=e.guid, section_id=e.key, object_id=e.object_id,
                     partner_refs=reference(e.xml.find("partner")), facility_id=value(e.xml, "facilityid"),
                     synthetic=e.synthetic)
                for e in ordered if e.code == 6
            ],
            overhead_rows_without_neutral=unassigned_neutrals,
            consumer_parent_nouns=dict(Counter(
                e.parent.kind if e.parent else "ROOT" for e in ordered if e.code == 13)),
            issues=self.issues, issue_counts=dict(Counter(i["code"] for i in self.issues)),
            equipment=equipment,
        )
        errors = [issue for issue in self.issues if issue["severity"] == "error"]
        reviews = [issue for issue in self.issues if issue["severity"] in {"review", "warning"}]
        if errors or (self.args.strict and reviews):
            if errors:
                summary = f"{len(errors)} conversion error(s). First: {errors[0]['detail']}"
            else:
                codes = sorted({issue["code"] for issue in reviews})
                summary = f"--strict: {len(reviews)} review items ({', '.join(codes)})."
            report.update(result="rejected", std_elements=0, checked_std_rows=len(std))
            cycle_model = None
            if any(issue["code"] == "parent_cycle" for issue in errors):
                _, blocked = parent_first(self.elements)
                members = cycle_members(blocked)
                names = {e.name for e in members}
                cycle_std = [row for row in std if row[0] in names]
                if cycle_std:
                    mapped = {row[0] for row in cycle_std}
                    cycle_mpt = [row for row in mpt if row[0] in mapped]
                    cycle_issues = [
                        {"code": "parent_cycle", "severity": "error", "element": row[0],
                         "std_name": row[0],
                         "detail": "Section participates in a parent loop. Diagnostic only."}
                        for row in cycle_std
                    ]
                    cycle_model = (cycle_std, cycle_mpt, cycle_issues)
                    report["cycle_sections"] = sorted(names)
            station_model = (std, mpt, self.db.records(), gps) if std else None
            raise ConversionRejected(summary, report, cycle_model, station_model)
        if len(std) != len(ordered):
            raise ConversionError("could not construct all STD rows")
        if staged_output:
            output.mkdir()
            self.write_model_files(output, std, mpt, gps, report)
        else:
            self.publish(output, std, mpt, gps, report)
        return report

    def publish(self, output: Path, std: list, mpt: list, gps: list, report: dict):
        if output.exists():
            raise ConversionError(f"output exists: {output}. Choose an unused output directory.")
        output.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=output.parent, prefix=".windmil-") as temp:
            directory = Path(temp) / "model"
            directory.mkdir()
            self.write_model_files(directory, std, mpt, gps, report)
            directory.rename(output)

    def write_model_files(self, directory: Path, std: list, mpt: list, gps: list, report: dict) -> None:
        basename = self.path.stem
        self.write_csv(directory / f"{basename}.std", (STD_HEADER, *std))
        self.write_csv(directory / f"{basename}.mpt", mpt)
        self.write_csv(directory / f"{basename}.seq", self.db.records())
        self.write_csv(directory / f"{basename}.gps", (GPS_HEADER, *gps))
        write_conversion_report(directory / f"{basename}.conversion.json", report)

    def write_csv(self, path: Path, records):
        with path.open("w", encoding=self.args.encoding, newline="") as stream:
            csv.writer(stream, lineterminator="\r\n").writerows(records)


def select_inputs(inputs: list[Path], recursive: bool) -> list[Path]:
    found = {}
    for path in inputs:
        if path.is_dir():
            candidates = path.rglob("*") if recursive else path.iterdir()
            files = sorted(p for p in candidates if p.is_file() and p.suffix.lower() == ".xml")
            if not files:
                raise ConversionError(f"no XML files found in {path}")
        elif path.is_file() and path.suffix.lower() == ".xml":
            files = [path]
        else:
            raise ConversionError(f"expected an XML file or directory: {path}")
        for file in files:
            found.setdefault(file.resolve(), file)
    stems = Counter(p.stem.casefold() for p in found.values())
    collisions = [stem for stem, count in stems.items() if count > 1]
    if collisions:
        raise ConversionError(f"output basenames collide: {', '.join(collisions)}")
    return list(found.values())


def positive(raw: str) -> float:
    result = float(raw)
    if not math.isfinite(result) or result <= 0:
        raise argparse.ArgumentTypeError("expected a finite positive number")
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", nargs="+", type=Path, help="XML files or directories of XML files")
    parser.add_argument("-o", "--output-dir", required=True, type=Path, help="Parent directory for output sets")
    parser.add_argument("--recursive", action="store_true", help="Search input directories recursively")
    parser.add_argument("--src-name", "--SRC_NAME", action="store_true",
                        help="Name sources from their XML <name> when present")
    parser.add_argument("--eqdb-seq", type=Path, help="WindMil equipment database ASCII SEQ export")
    parser.add_argument("--equipment-map", type=Path, help="UTF-8 CSV with seq_type,xml_name,seq_name")
    parser.add_argument("--wmprefs", type=Path, help="WindMil ModelSettings.wmprefs for missing transformer and capacitor values")
    parser.add_argument("--duplicate-policy", choices=("error", "first"), default="error",
                        help="First keeps the first conflicting section record for draft review")
    parser.add_argument("--coordinate-feet", type=positive, default=1.0,
                        help="Feet per input coordinate unit for graphical lengths only (default: 1)")
    parser.add_argument("--endpoint-tolerance", type=positive, default=1.0,
                        help="Parent endpoint match tolerance in input coordinate units (default: 1)")
    parser.add_argument("--encoding", default="cp1252", help="SEQ input and WindMil output encoding (default: cp1252)")
    parser.add_argument("--guid-namespace", default="windmil-multispeak3",
                        help="Stable model family identifier for reproducible section GUIDs")
    parser.add_argument("--strict", action="store_true", help="Write output only when no review items are reported")
    parser.add_argument("--repair-phasing", action="store_true",
                        help="Repair supported phase conflicts and export unresolved phase assignments with warnings")
    args = parser.parse_args(argv)
    try:
        inputs = select_inputs(args.input, args.recursive)
        db = EquipmentDatabase.load(args.eqdb_seq, args.equipment_map, args.encoding)
        defaults = load_preferences(args.wmprefs)
    except (ConversionError, OSError, csv.Error, UnicodeError, LookupError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    failures = 0
    for path in inputs:
        try:
            output = args.output_dir / path.stem
            report = Conversion(path, db, args, defaults).run(output)
            reviews = sum(issue["severity"] == "review" for issue in report["issues"])
            print(f"{path.name}: {report['std_elements']} STD, {report['mpt_vertices']} MPT, {report['gps_points']} GPS, "
                  f"{report['seq_equipment_records']} SEQ, {reviews} review items -> {output}")
        except ConversionRejected as exc:
            failures += 1
            print(f"{path}: {exc}", file=sys.stderr)
            try:
                diagnostic = write_rejected_report(args.output_dir, path.stem, exc.report,
                                                   exc.cycle_model, exc.station_model)
                print(f"  Diagnostics: {diagnostic}", file=sys.stderr)
            except OSError as report_error:
                print(f"  Could not write diagnostics: {report_error}", file=sys.stderr)
        except (ConversionError, ET.ParseError, OSError, csv.Error, UnicodeError, LookupError) as exc:
            failures += 1
            print(f"{path}: {exc}", file=sys.stderr)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
