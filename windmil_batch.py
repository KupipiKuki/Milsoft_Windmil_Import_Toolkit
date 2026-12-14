#!/usr/bin/env python3
"""Convert station XML exports or integrate an existing WindMil batch into a system."""

from __future__ import annotations

import argparse
import csv
import json
import re
import shutil
import sys
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace

import multispeak_to_windmil as adapter
import windmil_modify as modify

VERIFIED = {"verified_local", "verified_interstation", "verified_interstation_disconnected",
            "verified_interstation_duplicate_side"}
SOURCE_TRACE_CONFLICT = "Both real sides must trace to distinct upstream sources."
INPUT_ERRORS = (adapter.ConversionError, modify.ModifyError, OSError, UnicodeError, LookupError,
                csv.Error, ET.ParseError, json.JSONDecodeError)


def write_json(path: Path, report: dict) -> None:
    path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


@dataclass
class Station:
    stem: str
    directory: Path

    def file(self, extension: str) -> Path:
        return self.directory / f"{self.stem}.{extension}"


@dataclass
class Side:
    station: str
    row: list[str]
    identities: tuple[str, ...]
    references: tuple[str, ...]
    facility: str
    synthetic: bool
    upstream_sources: tuple[str, ...]
    local_peer: Side | None = None
    dependencies: tuple[str, ...] = ()

    @property
    def key(self) -> tuple[str, str]:
        return self.station, modify.key(self.row[0])

    @property
    def upstream_source(self) -> str:
        return self.upstream_sources[0] if len(self.upstream_sources) == 1 else ""

    @property
    def ab_labels(self) -> list[tuple[str, str]]:
        matches = [re.fullmatch(r"(.+)-([ab])", identity, flags=re.I) for identity in self.identities]
        return [(m[1].casefold(), m[2].upper()) for m in matches if m]

    def describe(self) -> dict:
        return {
            "station_file": self.station, "upstream_source": self.upstream_source,
            "upstream_sources": self.upstream_sources,
            "std_name": self.row[0], "guid": modify.cell(self.row, 50),
            "xml_identities": self.identities, "xml_partner_refs": self.references,
            "status": modify.cell(self.row, 9), "phase_code": self.row[2],
            "facility_id": self.facility,
        }


@dataclass
class DuplicateSwitchRepair:
    first: Side
    second: Side
    relabeled: Side
    copies: tuple[Side, Side]

    def finding(self) -> dict:
        return {
            "result": "verified_interstation_duplicate_side",
            "side": self.first.describe(),
            "peer": self.second.describe(),
            "integrated_peer": self.relabeled.describe(),
            "omitted_copies": [side.describe() for side in self.copies],
            "issues": [
                f"Both source-connected records had the same label. "
                f"{self.first.station}/{self.first.row[3]} retains {self.first.row[0]}; "
                f"{self.second.station}/{self.second.row[3]} maps to {self.relabeled.row[0]}. "
                "Both sides are open. Two isolated copies were identified."
            ],
            "disposition": "repair_pending_assembly",
        }


@dataclass
class DeferredTie:
    child_station: str
    child: list[str]
    parent_station: str
    parent: list[str]

    def switch_rows(self) -> tuple[list[str], list[str]]:
        child_guid = modify.cell(self.child, 50)
        parent_guid = modify.cell(self.parent, 50)
        identity = f"deferred-parent|{parent_guid}|{child_guid}"
        base = "DP" + modify.references_guid(modify.stable_guid(identity))[:11].upper()
        names = [base + "-A", base + "-B"]
        guids = [modify.stable_guid(identity + "|" + side) for side in "AB"]
        parent_x, parent_y = (modify.cell(self.parent, col) for col in (57, 58))
        child_columns = (32, 33) if self.child[1] in {"1", "3"} else (57, 58)
        child_x, child_y = (modify.cell(self.child, col) for col in child_columns)
        common = {2: "6", 3: self.child[2], 9: "O", 60: modify.cell(self.child, 60) or "1"}
        a, b = [""] * 64, [""] * 64
        modify.fields(a, {**common, 1: names[0], 4: self.parent[0], 6: parent_x, 7: parent_y,
                          11: names[1], 49: guids[1], 50: guids[0], 51: parent_guid, 57: parent_x, 58: parent_y})
        modify.fields(b, {**common, 1: names[1], 4: "ROOT", 6: child_x, 7: child_y,
                          11: names[0], 49: guids[0], 50: guids[1], 51: adapter.ROOT_GUID, 57: child_x, 58: child_y})
        return a, b


def match_deferred_parents(inputs, stations, issues, args, equipment, defaults):
    by_station = {station.stem: station for station in stations}
    pending = defaultdict(list)
    for issue in issues:
        stem = Path(issue["input"]).stem
        if issue["code"] == "deferred_parent" and stem in by_station:
            pending[stem].append(issue)
    lookups = {modify.key(issue["parent_lookup"]) for group in pending.values() for issue in group}
    if not lookups:
        return [], []

    children, candidates = {}, defaultdict(list)
    for path in inputs:
        conversion = adapter.Conversion(path, equipment, args, defaults)
        try:
            conversion.read()
        except INPUT_ERRORS:
            continue  # The station's conversion report already records unreadable input.
        hits = [(query, element) for query in lookups
                for element in sorted(conversion.index.get(query, ()), key=lambda item: item.key)]
        if not hits and path.stem not in pending:
            continue
        station = by_station.get(path.stem)
        model = modify.Model(station.file("std"), args.encoding, allow_phase_warnings=args.repair_phasing) if station else None
        for issue in pending.get(path.stem, ()):
            row = model.by_guid.get(modify.references_guid(issue["guid"]))
            if row is not None and not model.parents(row):
                children[path.stem, issue["guid"]] = row
        for query, element in hits:
            candidate = model.by_guid.get(modify.references_guid(element.guid)) if model else None
            candidates[query].append((path.stem, element.key, element.kind, candidate))

    review, ties = [], []
    for stem, group in pending.items():
        for issue in group:
            query = modify.key(issue["parent_lookup"])
            matches = [(s, name, noun, row) for s, name, noun, row in candidates[query] if s != stem]
            item = {"input": issue["input"], "element": issue["element"], "phase": issue["phase"],
                    "parent_lookup": issue["parent_lookup"], "action": "left_disconnected",
                    "candidates": [{"station": s, "section": name} for s, name, _, _ in matches]}
            child = children.get((stem, issue["guid"]))
            if len(matches) != 1:
                item["reason"] = "ambiguous_parent" if matches else "parent_not_found"
            elif child is None:
                item["reason"] = "disconnected_child_unavailable"
            else:
                parent_station, _, kind, parent = matches[0]
                expected = adapter.local(issue["parent_noun"])
                if parent is None:
                    item["reason"] = "parent_unavailable_in_export"
                elif expected and expected != kind:
                    item["reason"] = "parent_noun_mismatch"
                elif not modify.PHASES[child[2]] <= modify.PHASES[parent[2]]:
                    item["reason"] = "parent_phase_mismatch"
                else:
                    tie = DeferredTie(stem, child, parent_station, parent)
                    ties.append(tie)
                    a, b = tie.switch_rows()
                    item.update(action="matched_open_tie", parent_station=parent_station, parent=parent[0],
                                switch_a=a[0], switch_b=b[0])
            review.append(item)
    return review, ties


def collect_conversion_issues(issues: list[dict], path: Path, report: dict) -> None:
    issues.extend({"input": str(path), "stage": issue.get("stage", "conversion"), **issue}
                  for issue in report["issues"] if issue["severity"] != "info")


def convert_station(path: Path, args, equipment, defaults, aliases, configuration, winding, result: dict,
                    issues: list[dict]) -> Station | None:
    with modify.model_staging(args.output_dir, ".station-") as staging:
        source = Station(path.stem, staging / "converted")
        report = adapter.Conversion(path, equipment, args, defaults).run(
            source.directory, skip_empty_station=True, staged_output=True)
        collect_conversion_issues(issues, path, report)
        result["inactive_consumers_skipped"] = report["inactive_consumers_skipped"]
        result["inactive_consumers_retained"] = report["inactive_consumers_retained"]
        if report.get("result") == "skipped":
            diagnostic = adapter.write_rejected_report(args.output_dir, path.stem, report)
            result.update(result="skipped", reason=report["reason"], elements=0,
                          conversion_issue_counts=report["issue_counts"],
                          conversion_report=str(diagnostic.relative_to(args.output_dir)))
            return None
        model = modify.Model(source.file("std"), args.encoding, allow_phase_warnings=args.repair_phasing)
        sources = [row[0] for row in model.rows if row[1] == "9"]
        if not sources:
            raise modify.ModifyError(f"{path.name}: no source element in the station STD")
        result.update(sources=sources, conversion_issue_counts=report["issue_counts"],
                      multi_parent_nodes=len(report["multi_parent_nodes"]))
        changes = {}
        regulation_warnings = []
        catalog = None
        vertices = None
        try:
            if aliases is not None:
                result["stage"] = "rename-feeders"
                changes["rename-feeders"] = modify.rename_feeders(model, aliases)
                result["feeder_rename_counts"] = changes["rename-feeders"]["counts"]
                issues.extend({"input": str(path), "stage": "rename-feeders", "severity": "warning",
                               "element": item["element"], "code": "feeder_alias_target_collision",
                               "detail": f"{item['source']}: kept {item['alias']!r} because {item['target']!r} "
                                         "would be shared by multiple bays."}
                              for item in changes["rename-feeders"]["review"] if item["reason"] == "target_collision")
            if configuration is not None:
                result["stage"] = "station-regulation"
                catalog = modify.EquipmentCatalog(source.file("seq"), args.encoding)
                catalog.overlay(args.equipment_overlay, args.encoding)
                # A regulation run must cover the sources in this station artifact.
                changes["station-regulation"] = modify.regulate(model, catalog, configuration, sources, winding,
                                                                args.derive_transformers, warnings=regulation_warnings)
            if args.remove_secondary:
                result["stage"] = "remove-secondary"
                mpt = modify.records(source.file("mpt"), args.encoding)
                changes["remove-secondary"], vertices = modify.remove_secondary(model, mpt)
            if args.check_phasing:
                result["stage"] = "phase-connectivity"
                model.allow_phase_warnings = True
                connectivity = modify.check_phasing(model, repair=args.repair_phasing)
                changes["check-phasing"] = connectivity
                result["phase_connectivity"] = {
                    "findings": len(connectivity["findings"]), "repairs": len(connectivity["repairs"]),
                    "disconnections": len(connectivity["disconnections"])}
                for finding in connectivity["findings"]:
                    issues.append({"input": str(path), "stage": "phase-connectivity",
                                   "severity": "warning", **finding})
        except INPUT_ERRORS as error:
            # Preserve the last complete station bundle, before modifiers that may have failed mid-edit.
            repair = args.output_dir / "diagnostics" / f"{path.stem}.repair"
            repair.parent.mkdir(parents=True, exist_ok=True)
            with modify.model_staging(repair.parent, ".repair-") as candidate:
                for extension in ("std", "mpt", "seq", "gps"):
                    shutil.copyfile(source.file(extension), candidate / source.file(extension).name)
                diagnostic = {**report, "diagnostic_only": True, "result": "rejected",
                              "issues": [*report["issues"], {"code": "station_stage_failed",
                                  "severity": "error", "detail": f"{result['stage']}: {error}"}]}
                write_json(candidate / source.file("conversion.json").name, diagnostic)
                modify.publish_model_files(candidate, repair)
            result["station_repair"] = str((repair / source.file("std").name).relative_to(args.output_dir))
            raise
        finally:
            result["modifier_stages"] = list(changes)
            issues.extend({"input": str(path), "stage": "station-regulation", "severity": "warning",
                           "element": warning["transformer"], "code": warning["code"], "detail": warning["issue"]}
                          for warning in regulation_warnings if warning.get("code") == "feeder_bay_missing")
        result["stage"] = "publish"
        if changes:
            modified = staging / "modified"
            modify.retry_windows_io(modified.mkdir)
            options = SimpleNamespace(std=source.file("std"), encoding=args.encoding, operation="batch-modifiers")
            modify.write_modified_model(modified, options, model, source.file("seq"), catalog, changes, vertices)
            modify.retry_windows_io(shutil.copyfile, source.file("conversion.json"),
                                    modified / source.file("conversion.json").name)
            source = Station(path.stem, modified)
        final = Station(path.stem, args.output_dir / "stations" / path.stem)
        modify.publish_model_files(source.directory, final.directory)
    result.update(station_directory=str(final.directory.relative_to(args.output_dir)), elements=len(model.rows))
    return final


def read_sides(station: Station, encoding: str, *, allow_phase_warnings: bool = False) -> list[Side]:
    model = modify.Model(station.file("std"), encoding, allow_phase_warnings=allow_phase_warnings,
                         skip_inactive_consumers=True)
    model.reorder()
    report = json.loads(station.file("conversion.json").read_text(encoding="utf-8"))
    sides = {}
    for item in report["switch_identity"]:
        name = modify.key(item["std_name"])
        row = model.by_name.get(name)
        if row is None or row[1] != "6" or modify.cell(row, 50) != item["guid"]:
            raise modify.ModifyError(f"{station.stem}/{item['std_name']}: switch identity does not match the STD")
        sources = tuple(sorted(model.upstream_sources(row)))
        aliases = tuple(dict.fromkeys(v for v in (item["section_id"], item["object_id"]) if v))
        sides[name] = Side(station.stem, row, aliases, tuple(item["partner_refs"]),
                           item["facility_id"], item["synthetic"], sources)
    if sides.keys() != {modify.key(r[0]) for r in model.rows if r[1] == "6"}:
        raise modify.ModifyError(f"{station.stem}: STD switch missing XML identity metadata")
    isolated = {name: side for name, side in sides.items()
                if side.synthetic or (side.upstream_sources == ("",) and modify.cell(side.row, 9) == "O")}
    dependents = defaultdict(set)
    isolated_guids = {modify.references_guid(modify.cell(side.row, 50)): name
                      for name, side in isolated.items() if modify.cell(side.row, 50)}
    for side in sides.values():
        local = sides.get(modify.key(modify.cell(side.row, 11)))
        if local and modify.references_guid(modify.cell(local.row, 50)) == modify.references_guid(modify.cell(side.row, 49)):
            side.local_peer = local
    if isolated:
        for row in model.rows:
            links = ((4, 51, "parent"), *modify.AUXILIARY_LINKS.get(row[1], ()))
            for name_col, guid_col, label in links:
                by_name = modify.key(modify.cell(row, name_col))
                by_guid = isolated_guids.get(modify.references_guid(modify.cell(row, guid_col))) if guid_col else None
                for name in {by_name, by_guid} & isolated.keys():
                    if label == "switch partner" and isolated[name].local_peer is sides.get(modify.key(row[0])):
                        continue
                    dependents[name].add(row[0])
        for name, side in isolated.items():
            side.dependencies = tuple(sorted(dependents[name]))
    return list(sides.values())


def pair_issues(left: Side, right: Side) -> tuple[bool, list[str]]:
    issues = []
    a_labels, b_labels = left.ab_labels, right.ab_labels
    roles = {role for _, role in a_labels}, {role for _, role in b_labels}
    complementary = roles in [({"A"}, {"B"}), ({"B"}, {"A"})]
    if not complementary or not ({base for base, _ in a_labels} & {base for base, _ in b_labels}):
        issues.append("XML identities must identify complementary A and B sides of one switch.")
    if left.row[2] != right.row[2] or left.row[2] not in modify.PHASES:
        issues.append("Phase codes are invalid or disagree.")
    status = modify.cell(left.row, 9)
    if status not in {"O", "C"} or status != modify.cell(right.row, 9):
        issues.append("Switch positions are invalid or disagree.")
    if left.facility and right.facility and modify.key(left.facility) != modify.key(right.facility):
        issues.append("Facility IDs disagree.")
    cross = left.station != right.station or bool(
        left.upstream_source and right.upstream_source and left.upstream_source != right.upstream_source)
    if cross:
        if status != "O":
            issues.append("Interstation pairing requires both sides open for automatic assembly.")
        if not left.upstream_source or not right.upstream_source or modify.key(left.upstream_source) == modify.key(right.upstream_source):
            issues.append(SOURCE_TRACE_CONFLICT)
    if status == "O":
        for side, peer in ((left, right), (right, left)):
            if (modify.key(side.row[3]) == modify.key(peer.row[0])
                    or modify.references_guid(modify.cell(side.row, 51)) == modify.references_guid(modify.cell(peer.row, 50))):
                issues.append("An open switch side is parented across the contact.")
    if status == "C" and not cross and complementary:
        a, b = (left, right) if roles[0] == {"A"} else (right, left)
        if (modify.key(b.row[3]) != modify.key(a.row[0])
                or modify.references_guid(modify.cell(b.row, 51)) != modify.references_guid(modify.cell(a.row, 50))):
            issues.append("The closed B side must have the A side as its parent by name and GUID.")
    for side in (left, right):
        if side.local_peer is not None and side.local_peer.synthetic and side.local_peer.dependencies:
            names = ", ".join(side.local_peer.dependencies)
            issues.append(f"{side.station}/{side.local_peer.row[0]} placeholder is referenced by {names}.")
    return cross, list(dict.fromkeys(issues))


def duplicate_switch_repairs(sides: list[Side]) -> list[DuplicateSwitchRepair]:
    by_facility = defaultdict(list)
    for side in sides:
        if side.facility and not side.synthetic:
            by_facility[modify.key(side.facility)].append(side)
    repairs = []
    for group in by_facility.values():
        if len(group) != 4 or len({side.station for side in group}) != 2:
            continue
        active = sorted((side for side in group if side.upstream_source), key=lambda side: side.key)
        if len(active) != 2 or active[0].station == active[1].station:
            continue
        first, second = active
        copies = first.local_peer, second.local_peer
        if any(copy is None or copy.station != side.station or copy.local_peer is not side
               or copy.upstream_sources != ("",) or copy.dependencies
               or modify.key(copy.row[3]) not in modify.ROOTS
               or modify.references_guid(modify.cell(copy.row, 51)) not in
               {"", modify.references_guid(adapter.ROOT_GUID)}
               for side, copy in zip(active, copies)):
            continue
        if {side.key for side in group} != {side.key for side in (*active, *copies)}:
            continue
        if any(modify.cell(side.row, 9) != "O" for side in group):
            continue
        if any(pair_issues(side, copy)[1] for side, copy in zip(active, copies)):
            continue
        # Require duplicate GIS identities and reciprocal XML partner references
        # for both exported roles. The facility ID alone is insufficient.
        if any(not same_exported_switch_side(left, right)
               for left, right in ((first, second), copies)):
            continue
        if any(not ({modify.key(ref) for ref in side.references}
                    & {modify.key(identity) for identity in side.local_peer.identities}) for side in group):
            continue
        template = copies[1]
        renamed = second.row.copy()
        modify.fields(renamed, {1: template.row[0], 50: modify.cell(template.row, 50)})
        relabeled = replace(second, row=renamed, identities=template.identities, references=template.references)
        cross, problems = pair_issues(first, relabeled)
        if cross and not problems:
            repairs.append(DuplicateSwitchRepair(first, second, relabeled, copies))
    return repairs


def same_exported_switch_side(left: Side, right: Side) -> bool:
    guid = modify.references_guid(modify.cell(left.row, 50))
    return (bool(guid) and guid == modify.references_guid(modify.cell(right.row, 50))
            and left.key[1] == right.key[1]
            and {modify.key(identity) for identity in left.identities}
            == {modify.key(identity) for identity in right.identities})


def audit_switches(sides: list[Side], *, allow_disconnected_open: bool = False) -> tuple[list[dict], list[tuple[Side, Side]]]:
    real = {side.key: side for side in sides if not side.synthetic}
    index = defaultdict(set)
    seen_names = defaultdict(list)
    seen_guids = defaultdict(list)
    for side in real.values():
        for identity in side.identities:
            index[modify.key(identity)].add(side.key)
        seen_names[side.key[1]].append(side)
        seen_guids[modify.references_guid(modify.cell(side.row, 50))].append(side)
    outbound = {}
    review = []
    reported_duplicates = set()
    for matches in [*seen_names.values(), *seen_guids.values()]:
        signature = tuple(side.key for side in matches)
        if len(matches) > 1 and signature not in reported_duplicates:
            reported_duplicates.add(signature)
            review.append({"result": "duplicate_real_side", "side": matches[0].describe(),
                           "candidates": [side.describe() for side in matches[1:]],
                           "issues": ["Multiple real switch records share an STD name or GUID."]})
    for side in real.values():
        local = side.local_peer
        if local is None or local.local_peer is not side:
            review.append({"result": "invalid_local_links", "side": side.describe(),
                           "issues": ["Local STD partner names and GUIDs are not reciprocal."]})
            continue
        if not local.synthetic:
            outbound[side.key] = local.key
            continue
        candidates = set().union(*(index[modify.key(ref)] for ref in side.references)) - {side.key}
        if len(candidates) == 1:
            outbound[side.key] = next(iter(candidates))
        else:
            review.append({
                "result": "ambiguous_partner" if candidates else "missing_real_side", "side": side.describe(),
                "placeholder": local.row[0], "candidates": [real[k].describe() for k in sorted(candidates)],
                "issues": ["Expected a unique real partner from the XML references for this generated side."],
            })
    interstation = []
    for anchor, target in outbound.items():
        a, b = real[anchor], real[target]
        if outbound.get(target) != anchor:
            review.append({"result": "nonreciprocal", "side": a.describe(), "peer": b.describe(),
                           "issues": ["The real partner does not point back to this side."]})
            continue
        if anchor > target:
            continue
        if {role for _, role in a.ab_labels} == {"B"}:
            a, b = b, a
        cross, issues = pair_issues(a, b)
        result = "pair_conflict" if issues else "verified_interstation" if cross else "verified_local"
        if (allow_disconnected_open and a.station != b.station and issues == [SOURCE_TRACE_CONFLICT]
                and ((a.upstream_sources == ("",) and b.upstream_source)
                     or (b.upstream_sources == ("",) and a.upstream_source))):
            result = "verified_interstation_disconnected"
            issues = ["One real side has no upstream source. Kept both sides open and preserved their parent links."]
        review.append({"result": result, "side": a.describe(), "peer": b.describe(), "issues": issues})
        if result in {"verified_interstation", "verified_interstation_disconnected"}:
            interstation.append((a, b))
    return review, interstation


def unmatched_open_placeholders(sides: list[Side], review: list[dict]) -> list[dict]:
    real = {side.key: side for side in sides if not side.synthetic}
    eligible = []
    for finding in review:
        if finding["result"] != "missing_real_side":
            continue
        identity = finding["side"]
        side = real[identity["station_file"], modify.key(identity["std_name"])]
        peer = side.local_peer
        # Audit already required reciprocal local names and GUIDs. The synthetic
        # side must also be isolated before it can be kept as an open boundary.
        if peer is None or not peer.synthetic:
            continue
        problems = pair_issues(side, peer)[1]
        if modify.cell(side.row, 9) != "O" or modify.cell(peer.row, 9) != "O":
            problems.append("Both sides must be open to keep the generated partner.")
        root_guid = modify.references_guid(modify.cell(peer.row, 51))
        if (modify.key(modify.cell(peer.row, 4)) not in modify.ROOTS
                or root_guid not in {"", modify.references_guid(adapter.ROOT_GUID)}):
            problems.append("The generated partner has an upstream connection.")
        if problems:
            finding["issues"].extend(problems)
        else:
            eligible.append(finding)
    return eligible


def equipment_rows(stations: list[Station], encoding: str) -> list[list[str]]:
    groups = {}
    guids = {}
    merged = []
    header = modify.SEQ_HEADER
    for index, station in enumerate(stations):
        legacy_header, rows = modify.seq_file(station.file("seq"), encoding)
        if index == 0:
            header = legacy_header
        current = defaultdict(Counter)
        for row in rows:
            identity = modify.seq_key(row)
            current[identity][tuple(row)] += 1
            guid = modify.references_guid(modify.cell(row, 50))
            if guid and identity[0] != "11" and guids.setdefault(guid, identity) != identity:
                raise modify.ModifyError(f"{station.stem}: conflicting equipment GUID for {row[0]!r}")
        for identity, group in current.items():
            if identity in groups and groups[identity] != group:
                raise modify.ModifyError(f"{station.stem}: conflicting SEQ definitions for type {identity[0]} {identity[1]!r}")
        merged.extend(row for row in rows if modify.seq_key(row) not in groups)
        groups.update(current)
    return [header, *merged]


def resolve_ambiguous_phase_parents(model, stations, encoding):
    """Resolve blank phase slots only when all candidates lie on one verified chain."""
    decisions = []
    for station in stations:
        report = json.loads(station.file("conversion.json").read_text(encoding="utf-8"))
        for issue in report.get("issues", []):
            if issue.get("code") not in {"phase_parent_unresolved", "ambiguous_phase_parent"}:
                continue
            name, phase = issue.get("element", ""), issue.get("phase", "")
            candidates = issue.get("parent_sections", [])
            if phase not in "ABC" or len(phase) != 1 or len(candidates) < 2:
                continue
            decision = {"station": station.stem, "element": name, "phase": phase,
                        "candidates": candidates, "action": "left_disconnected"}
            node = model.by_name.get(modify.key(name))
            index = "ABC".index(phase)
            if (not node or node[1] != "8" or modify.key(modify.cell(node, 31)) not in modify.FEEDER_TRUE
                    or modify.cell(node, 28 + index) or modify.cell(node, 34 + index)):
                decision["reason"] = "node_or_phase_slot_unavailable"
                decisions.append(decision)
                continue
            rows = [model.by_name.get(modify.key(candidate)) for candidate in candidates]
            if any(row is None or phase not in modify.PHASES.get(modify.cell(row, 3).strip(), ()) for row in rows):
                decision["reason"] = "candidate_missing_or_incompatible"
                decisions.append(decision)
                continue
            candidate_names = {modify.key(row[0]) for row in rows}
            winners = []
            for row in rows:
                current, visited, ancestors = row, set(), set()
                try:
                    while current is not None:
                        current_key = modify.key(current[0])
                        if current_key in visited or current_key == modify.key(name):
                            break
                        visited.add(current_key)
                        ancestors.add(current_key)
                        if phase not in modify.PHASES.get(modify.cell(current, 3).strip(), ()):
                            break
                        if current[1] == "6" and modify.cell(current, 9).strip().upper() != "C":
                            break
                        if current[1] == "8" and modify.key(modify.cell(current, 31)) in modify.FEEDER_TRUE:
                            current = model.phase_parents(current).get(phase)
                        else:
                            current = model.parent(current)
                    else:
                        if candidate_names <= ancestors:
                            winners.append(row)
                except modify.ModifyError:
                    pass
            if len(winners) == 1:
                chosen = winners[0]
                modify.fields(node, {28 + index: chosen[0], 34 + index: modify.cell(chosen, 50)})
                decision.update(action="resolved", selected_parent=chosen[0],
                                selected_guid=modify.cell(chosen, 50),
                                reason="unique_phase_compatible_upstream_chain")
            else:
                decision["reason"] = "no_unique_verified_chain"
            decisions.append(decision)
    return decisions


def assemble(stations: list[Station], pairs: list[tuple[Side, Side]], target: Path, encoding: str,
             deferred_ties: tuple[DeferredTie, ...] = (), *, allow_phase_warnings: bool = False,
             switch_repairs: tuple[DuplicateSwitchRepair, ...] = ()) -> dict:
    omitted = set()
    partners = {}
    for left, right in pairs:
        for side, peer in ((left, right), (right, left)):
            partners[side.key] = peer
            if side.local_peer is not None and side.local_peer.synthetic:
                omitted.add(side.local_peer.key)
    renamed = {}
    renames_by_station = defaultdict(dict)
    for repair in switch_repairs:
        omitted.update(copy.key for copy in repair.copies)
        partners[repair.first.key] = repair.relabeled
        partners[repair.second.key] = repair.first
        renamed[repair.second.key] = repair.relabeled
        renames_by_station[repair.second.station][repair.second.key[1]] = repair
    with modify.model_staging(target.parent, ".assembly-") as candidate:
        std_path = candidate / "System.std"
        names = {}
        guids = {}
        elements = 0
        inactive_consumers = 0
        retained_inactive_consumers = 0
        open_switches = [(tie, *tie.switch_rows()) for tie in deferred_ties]
        for tie, a, _ in open_switches:
            parent_key = tie.parent_station, modify.key(tie.parent[0])
            if parent_key in omitted or (tie.child_station, modify.key(tie.child[0])) in omitted:
                raise modify.ModifyError("A deferred tie references an omitted switch copy.")
            if parent_key in renamed:
                parent = renamed[parent_key].row
                modify.fields(a, {4: parent[0], 51: modify.cell(parent, 50)})
        branch_parents = {(tie.child_station, modify.key(tie.child[0])): b for tie, _, b in open_switches}
        with std_path.open("w", encoding=encoding, newline="") as stream:
            writer = csv.writer(stream, lineterminator="\r\n")
            writer.writerow(adapter.STD_HEADER)
            for station in stations:
                model = modify.Model(station.file("std"), encoding, allow_phase_warnings=allow_phase_warnings,
                                     skip_inactive_consumers=True)
                inactive_consumers += model.inactive_consumers_skipped
                retained_inactive_consumers += model.inactive_consumers_retained
                station_renames = renames_by_station.get(station.stem, {})
                guid_renames = {modify.references_guid(modify.cell(repair.second.row, 50)): repair
                                for repair in station_renames.values()}
                for row in model.rows:
                    side_key = station.stem, modify.key(row[0])
                    if side_key in omitted:
                        continue
                    if station_renames:
                        rewrite_switch_references(row, station_renames, guid_renames)
                    if side_key in renamed:
                        updated = renamed[side_key].row
                        modify.fields(row, {1: updated[0], 50: modify.cell(updated, 50)})
                    name = modify.key(row[0])
                    guid = modify.references_guid(modify.cell(row, 50))
                    if name in names or (guid and guid in guids):
                        previous = names.get(name) or guids[guid]
                        raise modify.ModifyError(f"Duplicate STD name/GUID for {row[0]!r} in {previous} and {station.stem}")
                    names[name] = station.stem
                    if guid:
                        guids[guid] = station.stem
                    if side_key in partners:
                        peer = partners[side_key]
                        modify.fields(row, {11: peer.row[0], 49: modify.cell(peer.row, 50)})
                    if side_key in branch_parents:
                        b = branch_parents[side_key]
                        modify.fields(row, {4: b[0], 51: modify.cell(b, 50)})
                    writer.writerow(row)
                    elements += 1
            for _, a, b in open_switches:
                writer.writerows((a, b))
                elements += 2
        combined = modify.Model(std_path, encoding, allow_phase_warnings=allow_phase_warnings)
        phase_parent_sweep = resolve_ambiguous_phase_parents(combined, stations, encoding)
        combined.reorder()
        verify_system_switch_links(combined)
        if phase_parent_sweep or open_switches or any(modify.key(row[0]) != name for row, name in zip(combined.rows, names)):
            modify.write_csv(std_path, (combined.header, *combined.rows), encoding)
        write_csv_geometry(stations, combined, candidate, encoding)
        modify.write_csv(candidate / "System.seq", equipment_rows(stations, encoding), encoding)
        modify.publish_model_files(candidate, target)
    return {"result": "assembled", "directory": target.name, "elements": elements,
            "interstation_pairs": len(pairs) + len(switch_repairs),
            "synthetic_sides_replaced": len(omitted) - 2 * len(switch_repairs),
            "duplicate_switch_pairs_repaired": len(switch_repairs),
            "phase_parent_sweep": phase_parent_sweep,
            "inactive_consumers_omitted": inactive_consumers,
            "inactive_consumers_retained": retained_inactive_consumers,
            "deferred_open_ties": len(deferred_ties)}


def rewrite_switch_references(row: list[str], by_name: dict, by_guid: dict) -> None:
    links = ((4, 51, "parent"), *modify.AUXILIARY_LINKS.get(row[1], ()))
    for name_col, guid_col, label in links:
        name = modify.key(modify.cell(row, name_col))
        guid = modify.references_guid(modify.cell(row, guid_col)) if guid_col else ""
        repair = by_name.get(name) or by_guid.get(guid)
        if repair is None:
            continue
        if ((name not in modify.ROOTS and by_name.get(name) is not repair)
                or (guid and by_guid.get(guid) is not repair)):
            raise modify.ModifyError(f"{row[0]}: inconsistent {label} name/GUID for switch side repair.")
        new_side = repair.relabeled.row
        modify.fields(row, {name_col: new_side[0]})
        if guid_col:
            modify.fields(row, {guid_col: modify.cell(new_side, 50)})


def verify_system_switch_links(model: modify.Model) -> None:
    for row in model.rows:
        if row[1] != "6":
            continue
        peer = model.by_name.get(modify.key(modify.cell(row, 11)))
        if (peer is None or peer is row or peer[1] != "6"
                or modify.key(modify.cell(peer, 11)) != modify.key(row[0])
                or not modify.references_guid(modify.cell(row, 49))
                or modify.references_guid(modify.cell(row, 49)) != modify.references_guid(modify.cell(peer, 50))
                or row[2] != peer[2] or modify.cell(row, 9) != modify.cell(peer, 9)):
            raise modify.ModifyError(f"{row[0]}: invalid switch partner in the merged STD")


def write_csv_geometry(stations: list[Station], model: modify.Model, output: Path, encoding: str) -> None:
    with (output / "System.mpt").open("w", encoding=encoding, newline="") as stream:
        mpt = csv.writer(stream, lineterminator="\r\n")
        for station in stations:
            for row in modify.records(station.file("mpt"), encoding):
                owner = model.by_name.get(modify.key(modify.cell(row, 1)))
                if (owner is None or owner[1] not in {"1", "3"}
                        or modify.references_guid(modify.cell(owner, 50)) != modify.references_guid(modify.cell(row, 4))):
                    raise modify.ModifyError(f"{station.stem}: MPT vertex has an unresolved line reference {row[0]!r}")
                mpt.writerow(row)
    with (output / "System.gps").open("w", encoding=encoding, newline="") as stream:
        gps = csv.writer(stream, lineterminator="\r\n")
        gps.writerow(adapter.GPS_HEADER)
        points = {}
        for station in stations:
            header, *rows = modify.records(station.file("gps"), encoding)
            if tuple(header) != adapter.GPS_HEADER:
                raise modify.ModifyError(f"{station.stem}: invalid GPS header")
            for row in rows:
                guid = modify.references_guid(modify.cell(row, 5))
                if guid in points:
                    if points[guid] != row:
                        raise modify.ModifyError(f"{station.stem}: conflicting GPS point GUID for {row[0]!r}")
                    continue
                points[guid] = row
                gps.writerow(row)


def write_switch_csv(path: Path, review: list[dict]) -> None:
    columns = ("station_file", "upstream_source", "std_name", "status", "phase_code")
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        header = [f"{side}_{column}" for side in ("side", "peer") for column in columns]
        writer.writerow(["result", *header, "expected_xml_partner", "issues", "disposition"])
        for row in review:
            values = [row.get(side, {}).get(column, "") for side in ("side", "peer") for column in columns]
            writer.writerow([row["result"], *values, " | ".join(row["side"]["xml_partner_refs"]),
                             " | ".join(row["issues"]), row.get("disposition", "")])


def write_issue_csv(path: Path, issues: list[dict]) -> None:
    columns = ("input", "stage", "severity", "element", "phase", "code", "detail")
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(columns)
        for issue in issues:
            cells = [str(issue.get(column, "")) for column in columns]
            writer.writerow(["'" + value if value.lstrip().startswith(("=", "+", "-", "@")) else value for value in cells])


def load_saved_stations(root: Path, manifest: dict, encoding: str, repair_phasing: bool):
    stations, sides, results, issues, by_input = [], [], [], [], {}
    seen_stems = set()
    for entry in manifest["stations"]:
        result = dict(entry)
        results.append(result)
        if result["result"] in {"skipped", "error"}:
            continue
        try:
            if result["result"] != "converted":
                raise modify.ModifyError(f"Unexpected saved result {result['result']!r}")
            directory = Path(result["station_directory"].replace("\\", "/"))
            if len(directory.parts) != 2 or directory.parts[0] != "stations" or directory.name == "..":
                raise modify.ModifyError(f"Invalid station directory {directory}")
            stem = directory.name
            if stem.casefold() in seen_stems or result["input"] in by_input:
                raise modify.ModifyError(f"Duplicate saved station {stem}")
            seen_stems.add(stem.casefold())
            station = Station(stem, root / directory)
            for extension in ("std", "mpt", "seq", "gps", "conversion.json"):
                if not station.file(extension).is_file():
                    raise modify.ModifyError(f"Missing saved file {station.file(extension)}")
            station_sides = read_sides(station, encoding, allow_phase_warnings=repair_phasing)
        except INPUT_ERRORS as exc:
            result.update(result="error", failed_stage="load-saved-station", error=str(exc))
            issues.append({"input": result["input"], "stage": "load-saved-station", "severity": "error",
                           "code": "saved_station_invalid", "detail": str(exc)})
            continue
        result.update(result="reused", station_directory=str(station.directory.resolve()))
        stations.append(station)
        by_input[result["input"]] = station
        sides.extend(station_sides)
    return stations, sides, results, issues, by_input


def restore_deferred_ties(records: list[dict], by_input: dict[str, Station], encoding: str, repair_phasing: bool,
                          issues: list[dict]) -> tuple[list[dict], list[DeferredTie]]:
    by_stem = {station.stem: station for station in by_input.values()}

    @lru_cache(maxsize=4)
    def model(stem: str) -> modify.Model:
        return modify.Model(by_stem[stem].file("std"), encoding, allow_phase_warnings=repair_phasing,
                            skip_inactive_consumers=True)

    @lru_cache(maxsize=4)
    def pending(stem: str) -> dict:
        report = json.loads(by_stem[stem].file("conversion.json").read_text(encoding="utf-8"))
        return {(issue["element"], issue["parent_lookup"]): issue["guid"]
                for issue in report["issues"] if issue["code"] == "deferred_parent"}

    review, ties = [], []
    linked = set()
    for entry in records:
        item = dict(entry)
        review.append(item)
        if item["action"] not in {"matched_open_tie", "match_pending_assembly"}:
            continue
        try:
            station = by_input[item["input"]].stem
            parent_station = item["parent_station"]
            candidates = item["candidates"]
            if (station == parent_station or len(candidates) != 1
                    or candidates[0]["station"] != parent_station):
                raise modify.ModifyError("The saved match does not identify a unique remote station")
            guid = pending(station)[item["element"], item["parent_lookup"]]
            local = model(station)
            child = local.by_guid.get(modify.references_guid(guid))
            parent = model(parent_station).by_name.get(modify.key(item["parent"]))
            if (child is None or parent is None or local.parents(child) or (station, guid) in linked
                    or not modify.PHASES[child[2]] <= modify.PHASES[parent[2]]):
                raise modify.ModifyError("The saved child or parent no longer supports the open tie")
            tie = DeferredTie(station, child, parent_station, parent)
            names = tuple(row[0] for row in tie.switch_rows())
            if names != (item["switch_a"], item["switch_b"]):
                raise modify.ModifyError("The tie identity differs from the prior match")
        except INPUT_ERRORS as exc:
            item.update(action="left_disconnected", reason="saved_match_no_longer_valid")
            issues.append({"input": item["input"], "element": item["element"], "phase": item.get("phase", ""),
                           "stage": "deferred-parent-matching", "severity": "warning",
                           "code": "saved_deferred_match_invalid", "detail": str(exc)})
            continue
        linked.add((station, guid))
        item["action"] = "matched_open_tie"
        ties.append(tie)
    return review, ties


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", nargs="*", type=Path, help="Complete sectional XML exports or folders of station exports")
    parser.add_argument("--integrate", type=Path, metavar="BATCH_DIR",
                        help="Assemble an existing batch's station exports without converting XML again")
    parser.add_argument("-o", "--output-dir", type=Path, help="New directory for the batch or system integration")
    parser.add_argument("--recursive", action="store_true", help="Include XML files in subfolders")
    parser.add_argument("--list-inputs", action="store_true", help="List the XML files that would be processed and exit")
    parser.add_argument("--eqdb-seq", type=Path, help="Common WindMil equipment SEQ")
    parser.add_argument("--equipment-map", type=Path, help="Adapter equipment crosswalk CSV")
    parser.add_argument("--wmprefs", type=Path, help="WindMil ModelSettings.wmprefs for missing transformer and capacitor values")
    parser.add_argument("--duplicate-policy", choices=("error", "first"), default="error")
    parser.add_argument("--coordinate-feet", type=adapter.positive, default=1.0)
    parser.add_argument("--endpoint-tolerance", type=adapter.positive, default=1.0)
    parser.add_argument("--guid-namespace", default="windmil-multispeak3")
    parser.add_argument("--encoding", help="Station file encoding (saved batch setting or cp1252 by default)")
    parser.add_argument("--mapping-encoding", default="utf-8-sig")
    parser.add_argument("--strict", action="store_true", help="Reject station conversion review items")
    parser.add_argument("--repair-phasing", action="store_true",
                        help="Repair supported phase conflicts and export unresolved phase assignments with warnings")
    parser.add_argument("--check-phasing", action="store_true",
                        help="Check final station STD phase connectivity; combine with --repair-phasing to repair supported transformers")
    alias = parser.add_mutually_exclusive_group()
    alias.add_argument("--alias-csv", type=Path)
    alias.add_argument("--lua-map", type=Path)
    parser.add_argument("--regulation-csv", type=Path)
    parser.add_argument("--equipment-overlay", type=Path, action="append", default=[])
    parser.add_argument("--winding", "--transformer-type")
    parser.add_argument("--derive-transformers", action="store_true")
    parser.add_argument("--remove-secondary", action="store_true")
    parser.add_argument("--defer-missing-parents", action="store_true",
                        help="Export missing named single-parent branches disconnected; look for open ties across XMLs")
    parser.add_argument("--assemble", action="store_true", help="Write a combined System export after verification")
    parser.add_argument("--allow-unmatched-open", action="store_true",
                        help="Allow verified open placeholders when a real switch side is absent")
    parser.add_argument("--allow-disconnected-open", action="store_true",
                        help="Pair verified real open sides when one side has no upstream source")
    parser.add_argument("--repair-duplicate-switch-sides", action="store_true",
                        help="Reconcile verified duplicate open switch sides in the combined system")
    parser.set_defaults(src_name=True, cross_station_audit=True)
    args = parser.parse_args(argv)
    if bool(args.input) == bool(args.integrate):
        parser.error("Supply XML inputs or --integrate BATCH_DIR")
    if args.allow_unmatched_open and not (args.assemble or args.integrate):
        parser.error("--allow-unmatched-open requires --assemble or --integrate")
    if args.allow_disconnected_open and not (args.assemble or args.integrate):
        parser.error("--allow-disconnected-open requires --assemble or --integrate")
    if args.repair_duplicate_switch_sides and not (args.assemble or args.integrate):
        parser.error("--repair-duplicate-switch-sides requires --assemble or --integrate")
    if args.integrate:
        if any((args.recursive, args.list_inputs, args.eqdb_seq, args.equipment_map, args.wmprefs,
                args.lua_map, args.alias_csv, args.regulation_csv, args.equipment_overlay, args.winding,
                args.derive_transformers, args.remove_secondary, args.defer_missing_parents, args.strict,
                args.check_phasing)):
            parser.error("--integrate uses the saved station files. Run XML conversion to apply conversion options.")
        if args.output_dir is None:
            parser.error("--output-dir is required for integration")
        return integrate_saved_batch(args)
    args.encoding = args.encoding or "cp1252"
    if not args.list_inputs:
        if args.output_dir is None:
            parser.error("--output-dir is required for conversion")
        if args.regulation_csv and not args.eqdb_seq:
            parser.error("--regulation-csv requires a common --eqdb-seq")
        if not args.regulation_csv and (args.equipment_overlay or args.winding or args.derive_transformers):
            parser.error("Regulation options require --regulation-csv")

    try:
        inputs = adapter.select_inputs(args.input, args.recursive)
        print(f"XML files queued ({len(inputs)}):", *(f"  {path}" for path in inputs), sep="\n", flush=True)
        if args.list_inputs:
            return 0
        equipment = adapter.EquipmentDatabase.load(args.eqdb_seq, args.equipment_map, args.encoding)
        defaults = adapter.load_preferences(args.wmprefs)
        mapping = args.lua_map or args.alias_csv
        aliases = modify.alias_rows(mapping, bool(args.lua_map), args.mapping_encoding) if mapping else None
        configuration = modify.station_rows(args.regulation_csv, args.mapping_encoding) if args.regulation_csv else None
        winding = modify.winding_code(args.winding) if args.winding else None
        args.output_dir.mkdir(parents=True)
        (args.output_dir / "stations").mkdir()
    except INPUT_ERRORS as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    stations = []
    sides = []
    results = []
    issues = []
    for index, path in enumerate(inputs, 1):
        progress = f"[{index}/{len(inputs)}] {path.name}"
        result = {"input": str(path), "stage": "conversion", "modifier_stages": []}
        try:
            station = convert_station(path, args, equipment, defaults, aliases, configuration, winding, result, issues)
            if station is None:
                print(f"{progress}: skipped (no station network)", flush=True)
                del result["stage"]
                results.append(result)
                continue
            result["stage"] = "switch-audit"
            station_sides = read_sides(station, args.encoding, allow_phase_warnings=args.repair_phasing)
            stations.append(station)
            sides.extend(station_sides)
            result["result"] = "converted"
            print(f"{progress}: {result['elements']} STD elements", flush=True)
        except INPUT_ERRORS as exc:
            result.update(result="error", failed_stage=result["stage"], error=str(exc))
            print(f"{progress}: {result['stage']}: {exc}", file=sys.stderr)
            if isinstance(exc, adapter.ConversionRejected):
                collect_conversion_issues(issues, path, exc.report)
                result["conversion_issue_counts"] = exc.report["issue_counts"]
                try:
                    diagnostic = adapter.write_rejected_report(args.output_dir, path.stem, exc.report,
                                                               exc.cycle_model, exc.station_model)
                    result["conversion_report"] = str(diagnostic.relative_to(args.output_dir))
                    if repair := exc.report.get("station_repair"):
                        result["station_repair"] = str((diagnostic.parent / repair["std"]).relative_to(args.output_dir))
                except OSError as report_error:
                    print(f"{progress}: could not write diagnostics: {report_error}", file=sys.stderr)
            else:
                issues.append({"input": str(path), "stage": result["stage"], "severity": "error",
                               "code": "station_stage_failed", "detail": str(exc)})
        del result["stage"]
        results.append(result)
    deferred_review, deferred_ties = [], []
    scan_error = None
    if args.defer_missing_parents:
        try:
            deferred_review, deferred_ties = match_deferred_parents(inputs, stations, issues, args, equipment, defaults)
        except INPUT_ERRORS as exc:
            scan_error = str(exc)
            issues.append({"stage": "deferred-parent-matching", "severity": "error",
                           "code": "deferred_parent_scan_failed", "detail": scan_error})
    deferred = (deferred_review, deferred_ties) if args.defer_missing_parents else None
    return finalize_batch(args, stations, sides, results, issues, deferred, scan_error)


def integrate_saved_batch(args) -> int:
    try:
        manifest_path = args.integrate / "batch-report.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if not isinstance(manifest, dict) or not isinstance(manifest.get("stations"), list) or "source_batch" in manifest:
            raise modify.ModifyError(f"{manifest_path}: expected a station conversion batch report")
        settings = manifest.get("conversion_settings", {})
        args.encoding = args.encoding or settings.get("encoding", "cp1252")
        args.repair_phasing = args.repair_phasing or settings.get("repair_phasing", False)
        for directory in (args.integrate / "stations", args.integrate / "diagnostics"):
            if args.output_dir.resolve().is_relative_to(directory.resolve()):
                raise modify.ModifyError("Choose an output folder outside the saved station and diagnostic folders")
        if args.output_dir.exists():
            raise modify.ModifyError(f"Output already exists: {args.output_dir}. Choose a new folder.")
        args.assemble = True
        stations, sides, results, issues, by_input = load_saved_stations(
            args.integrate, manifest, args.encoding, args.repair_phasing)
        deferred = None
        if "deferred_parents" in manifest:
            deferred = restore_deferred_ties(manifest["deferred_parents"], by_input, args.encoding,
                                             args.repair_phasing, issues)
        args.output_dir.mkdir(parents=True)
    except INPUT_ERRORS as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    return finalize_batch(args, stations, sides, results, issues, deferred)


def finalize_batch(args, stations, sides, results, issues, deferred=None, scan_error=None) -> int:
    repairs = duplicate_switch_repairs(sides) if args.repair_duplicate_switch_sides else []
    repaired_keys = {side.key for repair in repairs for side in (repair.first, repair.second, *repair.copies)}
    switch_review, pairs = audit_switches([side for side in sides if side.key not in repaired_keys],
                                          allow_disconnected_open=args.allow_disconnected_open)
    repair_review = [repair.finding() for repair in repairs]
    switch_review.extend(repair_review)
    failed = sum(row["result"] == "error" for row in results)
    skipped = sum(row["result"] == "skipped" for row in results)
    conflicts = sum(row["result"] not in VERIFIED for row in switch_review)
    open_placeholders = unmatched_open_placeholders(sides, switch_review) if args.allow_unmatched_open else []
    blocking = conflicts - len(open_placeholders)
    deferred_review, deferred_ties = deferred if deferred is not None else ([], [])
    assembly = {"result": "not_requested"}
    if args.assemble:
        if failed or blocking or scan_error:
            assembly = {"result": "held", "reason": scan_error or "Incomplete stations or unresolved switch pairs"}
        elif not stations:
            assembly = {"result": "skipped", "reason": "No station networks to assemble"}
        else:
            try:
                assembly = assemble(stations, pairs, args.output_dir / "system", args.encoding, tuple(deferred_ties),
                                    allow_phase_warnings=args.repair_phasing, switch_repairs=tuple(repairs))
                assembly["unmatched_open_placeholders"] = len(open_placeholders)
                if args.allow_disconnected_open:
                    assembly["open_pairs_with_disconnected_side"] = sum(
                        row["result"] == "verified_interstation_disconnected" for row in switch_review)
                for finding in open_placeholders:
                    finding["disposition"] = "kept_open_placeholder"
                for finding in repair_review:
                    finding["disposition"] = "repaired_duplicate_switch_side"
            except INPUT_ERRORS as exc:
                assembly = {"result": "held", "reason": str(exc)}
    report = {"stations": results, "station_errors": failed, "station_skipped": skipped, "issue_totals": dict(Counter(
        issue["severity"] for issue in issues)), "issue_file": "batch-issues.csv", "switch_counts": dict(Counter(
        row["result"] for row in switch_review)), "switch_audit": switch_review, "switch_blocking_findings": blocking,
        "conversion_settings": {"encoding": args.encoding, "repair_phasing": args.repair_phasing}, "assembly": assembly}
    if args.integrate:
        report["source_batch"] = str(args.integrate.resolve())
    if deferred is not None:
        for item in deferred_review:
            if item["action"] == "matched_open_tie" and assembly["result"] != "assembled":
                item["action"] = "match_pending_assembly"
        report["deferred_parents"] = deferred_review
        report["deferred_parent_counts"] = dict(Counter(item["action"] for item in deferred_review))
    try:
        write_json(args.output_dir / "batch-report.json", report)
        write_switch_csv(args.output_dir / "switch-audit.csv", switch_review)
        write_issue_csv(args.output_dir / "batch-issues.csv", issues)
    except INPUT_ERRORS as exc:
        print(f"Could not write the batch reports: {exc}", file=sys.stderr)
        return 2
    action = "reused" if args.integrate else "converted"
    print(f"{len(stations)}/{len(results)} stations {action}; {len(pairs) + len(repairs)} interstation pairs; "
          f"{conflicts} switch findings for review ({blocking} blocking)")
    if assembly["result"] == "assembled":
        print(f"System export: {args.output_dir / 'system'} ({assembly['elements']} STD elements, "
              f"{len(open_placeholders)} unmatched open placeholders)")
    elif assembly["result"] == "held":
        print(f"System assembly held: {assembly['reason']}. See {args.output_dir / 'batch-report.json'}.",
              file=sys.stderr)
    for station in results:
        if repair := station.get("station_repair"):
            print(f"Editable station: {args.output_dir / repair}")
    if skipped:
        print(f"{skipped} station exports skipped because they contain no station network")
    if issues:
        print(f"{len(issues)} batch issues logged in {args.output_dir / 'batch-issues.csv'}")
    if deferred_review:
        print(f"{len(deferred_review)} deferred parent references; {len(deferred_ties)} open tie matches")
    return int(bool(failed or blocking or scan_error or assembly["result"] == "held"))


if __name__ == "__main__":
    sys.exit(main())
