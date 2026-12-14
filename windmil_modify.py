#!/usr/bin/env python3
"""Apply CSV-driven modifications to exported WindMil STD/SEQ models."""

from __future__ import annotations

import argparse
import csv
import json
import math
import re
import shutil
import sys
import tempfile
from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from time import sleep
from uuid import NAMESPACE_URL, UUID, uuid5

STD_HEADERS = {"MILSOFT STD WM ASCII", "MILSOFT STD ASCII"}
SEQ_HEADER = ["MILSOFT STD WM ASCII", " EQUIPMENT ", "001"]
ROOTS = {"", "root", "0", "none"}
FEEDER_TRUE = {"1", "true", "yes"}
WINDINGS = {
    "1": ("yy-grounded", "tranForm_A_1"),
    "2": ("dy-grounded", "tranForm_A_6"),
    "3": ("yd-grounded", "tranForm_A_5"),
    "4": ("yd-ungrounded", "tranForm_A_5ug"),
    "5": ("yd-open", "tranForm_A_5open"),
    "6": ("dd", "tranForm_A_7"),
    "7": ("yy-impedance-grounded", "tranForm_A_2"),
    "8": ("yy-three-phase-core", "tranForm_A_3"),
    "9": ("dd-one", "tranForm_A_7one"),
    "10": ("dd-open", "tranForm_A_7open"),
    "11": ("yyd-grounded", "tranForm_C_3"),
    "12": ("yd-one", "tranForm_A_5one"),
    "13": ("dy-open", "tranForm_A_6open"),
    "14": ("dy-one", "tranForm_A_6one"),
    "15": ("dy-ungrounded", "tranForm_A_6ug"),
    "16": ("yyy-grounded", "tranForm_C_1"),
    "17": ("dyd", "tranForm_C_6"),
    "18": ("ddd", "tranForm_C_7"),
}
WINDING_CODES = {name.casefold(): code for code, names in WINDINGS.items() for name in (code, *names)}
SOURCE_PHASE_PAIRS = {"ab": "4", "ac": "5", "bc": "6", "4": "4", "5": "5", "6": "6"}
REGULATOR_WINDINGS = {"yy": "1", "dd": "6", "dd-open": "10", "1": "1", "6": "6", "10": "10"}
REGULATOR_MODES = {"independent": ("1", "0"), "a": ("0", "1"), "b": ("0", "2"), "c": ("0", "3")}
SQRT3 = Decimal(3).sqrt()
PHASES = dict(zip("1234567", map(frozenset, ("A", "B", "C", "AB", "AC", "BC", "ABC"))))
# STD element references beyond the immediate parent. These match the reviewer's
# export checks, including phase-specific parents on multiparent nodes.
AUXILIARY_LINKS = {
    "1": ((36, 49, "parallel line"),), "2": ((17, 0, "capacitor control"),),
    "3": ((36, 49, "parallel line"),), "4": ((37, 49, "regulator control"),),
    "5": ((17, 0, "tertiary child"),), "6": ((11, 49, "switch partner"),),
    "8": ((28, 34, "phase A parent"), (29, 35, "phase B parent"), (30, 36, "phase C parent")),
    "12": ((29, 0, "voltage hold section"), (41, 49, "generator control")),
    "14": ((27, 49, "solar control"),),
}


class ModifyError(ValueError):
    pass


def key(text: str) -> str:
    return text.strip().casefold()


def winding_code(value: str) -> str:
    token = key(value)
    if integer_decimal := re.fullmatch(r"([1-9][0-9]*)\.0+", token):
        token = integer_decimal[1]
    if code := WINDING_CODES.get(token):
        return code
    raise ModifyError(f"Unknown transformer winding {value!r}. Use a code 1–18 or a WindMil form name.")


def cell(row: list[str], column: int) -> str:
    return row[column - 1] if len(row) >= column else ""


def fields(row: list[str], values: dict[int, str]) -> None:
    row.extend([""] * (max(values) - len(row)))
    for column, value in values.items():
        row[column - 1] = value


def num(value: str, label: str, *, positive: bool = False) -> Decimal:
    try:
        parsed = Decimal(value)
        if parsed.is_finite() and math.isfinite(float(parsed)) and (not positive or parsed > 0):
            return parsed
    except (InvalidOperation, OverflowError):
        pass
    raise ModifyError(f"{label}: expected a {'positive ' if positive else ''}finite number, found {value!r}")


def decimal_text(value: Decimal) -> str:
    return format(value, "f")


def stable_guid(value: str) -> str:
    return "{" + str(uuid5(NAMESPACE_URL, f"windmil-modifiers|{value}")).upper() + "}"


def guid_key(value: str, label: str) -> str:
    if not value:
        return ""
    try:
        return UUID(value).hex
    except ValueError as exc:
        raise ModifyError(f"{label}: invalid GUID {value!r}") from exc


def records(path: Path, encoding: str) -> list[list[str]]:
    with path.open(encoding=encoding, newline="") as stream:
        return [row for row in csv.reader(stream, strict=True) if any(row)]


def unused_inactive_consumers(rows: list[list[str]]) -> tuple[set[int], int]:
    inactive = {i for i, row in enumerate(rows) if cell(row, 2) == "13" and key(cell(row, 23)) in {"0", "false"}}
    if not inactive:
        return set(), 0
    by_name, by_guid = defaultdict(set), defaultdict(set)
    for i in inactive:
        row = rows[i]
        by_name[key(cell(row, 1))].add(i)
        if guid := references_guid(cell(row, 50)):
            by_guid[guid].add(i)

    # Start at retained records. An inactive parent can itself depend on an
    # inactive parent, but a chain made entirely of unused consumers can go.
    pending = [row for i, row in enumerate(rows) if i not in inactive]
    remaining = inactive.copy()
    for row in pending:
        for name_col, guid_col, _ in ((4, 51, "parent"), *AUXILIARY_LINKS.get(cell(row, 2), ())):
            name = key(cell(row, name_col))
            guid = references_guid(cell(row, guid_col)) if guid_col else ""
            matches = remaining.intersection(by_name.get(name, ())) if name not in ROOTS else set()
            matches.update(remaining.intersection(by_guid.get(guid, ())))
            for i in matches:
                remaining.remove(i)
                pending.append(rows[i])
    return remaining, len(inactive) - len(remaining)


class Model:
    def __init__(self, path: Path, encoding: str, *, allow_phase_warnings: bool = False,
                 skip_inactive_consumers: bool = False):
        parsed = records(path, encoding)
        if not parsed or parsed[0][0].strip().upper() not in STD_HEADERS or key(cell(parsed[0], 2)) == "equipment":
            raise ModifyError(f"{path}: expected a WindMil STD header")
        self.header, *rows = parsed
        skipped, self.inactive_consumers_retained = unused_inactive_consumers(rows) if skip_inactive_consumers else (set(), 0)
        self.rows = []
        self.inactive_consumers_skipped = len(skipped)
        self.allow_phase_warnings = allow_phase_warnings
        self.by_name: dict[str, list[str]] = {}
        self.by_guid: dict[str, list[str]] = {}
        for i, row in enumerate(rows):
            if i in skipped:
                continue
            self.index(row)
            self.rows.append(row)

    def index(self, row: list[str]) -> None:
        name = key(cell(row, 1))
        if name in ROOTS or name in self.by_name or not cell(row, 2).isdigit() or len(row) < 4:
            raise ModifyError(f"Invalid or duplicate STD element {cell(row, 1)!r}")
        guid = guid_key(cell(row, 50), row[0])
        if guid and guid in self.by_guid:
            raise ModifyError(f"{row[0]}: duplicate element GUID")
        self.by_name[name] = row
        if guid:
            self.by_guid[guid] = row

    def parent(self, row: list[str]) -> list[str] | None:
        return self.resolve_parent(row[3], cell(row, 51), f"{row[0]} parent")

    def resolve_parent(self, name: str, guid: str, label: str) -> list[str] | None:
        guid = guid_key(guid, label)
        name = key(name)
        if name in ROOTS:
            return self.by_guid.get(guid)
        parent = self.by_name.get(name)
        if parent is None:
            raise ModifyError(f"{label}: unknown element {name!r}")
        parent_guid = guid_key(cell(parent, 50), parent[0])
        if guid and parent_guid and guid != parent_guid:
            raise ModifyError(f"{label}: inconsistent parent name/GUID for {parent[0]!r}")
        return parent

    def phase_parents(self, row: list[str]) -> dict[str, list[str]]:
        if row[1] != "8" or key(cell(row, 31)) not in FEEDER_TRUE:
            return {}
        active = PHASES.get(row[2].strip())
        if not active:
            raise ModifyError(f"{row[0]}: invalid multi-parent node phase code {row[2]!r}")
        result = {}
        for i, phase in enumerate("ABC"):
            label = f"{row[0]} phase {phase} parent"
            name, guid = cell(row, 28 + i), cell(row, 34 + i)
            if not name and not guid:
                continue
            parent = self.resolve_parent(name, guid, label)
            if phase in active:
                if parent is None:
                    raise ModifyError(f"{label}: unresolved name/GUID")
                if not self.allow_phase_warnings and phase not in PHASES.get(parent[2].strip(), ()):
                    raise ModifyError(f"{label}: {parent[0]!r} does not carry phase {phase}")
                result[phase] = parent
            elif parent is not None:
                raise ModifyError(f"{label}: specified for an inactive phase")
        return result

    def parents(self, row: list[str]) -> list[list[str]]:
        phase_parents = self.phase_parents(row)
        if row[1] == "8" and key(cell(row, 31)) in FEEDER_TRUE:
            return list({key(parent[0]): parent for parent in phase_parents.values()}.values())
        parent = self.parent(row)
        return [parent] if parent is not None else []

    def path(self, row: list[str]) -> list[list[str]]:
        path = []
        seen = set()
        while row is not None:
            name = key(row[0])
            if name in seen:
                raise ModifyError(f"Parent cycle involving {row[0]!r}")
            path.append(row)
            seen.add(name)
            parents = self.parents(row)
            if len(parents) > 1:
                raise ModifyError(f"{row[0]}: station regulation cannot route a feeder through multiple phase parents")
            row = parents[0] if parents else None
        return path[::-1]

    def upstream_sources(self, row: list[str]) -> set[str]:
        pending = [(row, phase) for phase in PHASES.get(row[2].strip(), "") or (None,)]
        visited = set()
        sources = set()
        while pending:
            current, phase = pending.pop()
            token = key(current[0]), phase
            if token in visited:
                continue
            visited.add(token)
            phase_parents = self.phase_parents(current)
            if current[1] == "8" and key(cell(current, 31)) in FEEDER_TRUE:
                parent = phase_parents.get(phase)
                if parent is not None and phase in PHASES.get(parent[2].strip(), ()):
                    pending.append((parent, phase))
                else:
                    sources.add("")
                continue
            parent = self.parent(current)
            if parent is None:
                sources.add(current[0] if current[1] == "9" else "")
            else:
                parent_phases = PHASES.get(parent[2].strip(), ())
                if phase in parent_phases:
                    pending.append((parent, phase))
                else:
                    pending.extend((parent, ph) for ph in parent_phases or (None,))
        return sources

    def feeders(self):
        return (row for row in self.rows if row[1] == "10" and key(cell(row, 17)) in FEEDER_TRUE)

    def reorder(self) -> None:
        result = []
        emitted = set()
        for row in self.rows:
            pending = [(row, False)]
            in_path = set()
            while pending:
                entry, ready = pending.pop()
                name = key(entry[0])
                if name in emitted:
                    continue
                if ready:
                    in_path.remove(name)
                    emitted.add(name)
                    result.append(entry)
                    continue
                if name in in_path:
                    raise ModifyError(f"Parent cycle involving {entry[0]!r}")
                in_path.add(name)
                pending.append((entry, True))
                pending.extend((parent, False) for parent in reversed(self.parents(entry)))
        self.rows = result

    def add(self, row: list[str]) -> None:
        self.index(row)
        self.rows.append(row)


def dict_records(path: Path, encoding: str, required: set[str]) -> list[dict[str, str]]:
    data = records(path, encoding)
    if not data:
        raise ModifyError(f"{path}: empty CSV")
    header = [key(v.lstrip("\ufeff")) for v in data[0]]
    missing = required - set(header)
    if missing or len(set(header)) != len(header):
        raise ModifyError(f"{path}: missing or duplicate headers (missing {', '.join(sorted(missing)) or 'none'})")
    result = []
    for number, row in enumerate(data[1:], 2):
        if len(row) != len(header):
            raise ModifyError(f"{path}: CSV record {number} has {len(row)} values, expected {len(header)}")
        result.append(dict(zip(header, (v.strip() for v in row))))
    return result


def alias_rows(path: Path, lua: bool, encoding: str) -> list[tuple[str, str, str, str]]:
    if not lua:
        rows = dict_records(path, encoding, {"correct name", "old_name", "alt_old_name"})
        return [(r["correct name"], r["old_name"], r["alt_old_name"], r.get("station") or r.get("upline source", ""))
                for r in rows]
    source = path.read_text(encoding=encoding)
    table = re.search(r"(?ms)^\s*local\s+renameRows\s*=\s*\{\s*\n(.*?)^\s*\}", source)
    if not table:
        raise ModifyError(f"{path}: could not find the Lua renameRows table")
    row_pattern = re.compile(r"""\{\s*correct\s*=\s*'([^']*)'\s*,\s*old\s*=\s*'([^']*)'\s*,\s*alt\s*=\s*'([^']*)'\s*,\s*station\s*=\s*'([^']*)'\s*\}\s*,?""")
    rows = []
    for line in table[1].splitlines():
        if not line.strip() or line.lstrip().startswith("--"):
            continue
        match = row_pattern.fullmatch(line.strip())
        if not match:
            raise ModifyError(f"{path}: unsupported Lua mapping row {line.strip()!r}")
        rows.append(match.groups())
    return rows


def rename_feeders(model: Model, mapping: list[tuple[str, str, str, str]]) -> dict:
    if not mapping:
        raise ModifyError("Feeder alias map is empty")
    by_alias = defaultdict(set)
    by_source = defaultdict(set)
    correct = set()
    for target, old, alternate, station in mapping:
        if not target or any(ord(c) < 32 for c in target):
            raise ModifyError(f"Invalid target feeder alias {target!r}")
        correct.add(key(target))
        for alias in {key(old), key(alternate)} - {""}:
            by_alias[alias].add(target)
            by_source[alias, key(station)].add(target)

    changes, review = [], []
    renamed_guids = {}
    counts = Counter()
    assignments = {}
    original = {}
    for feeder in model.feeders():
        alias = cell(feeder, 20)
        alias_key = key(alias)
        name_key = key(feeder[0])
        counts["feeders"] += 1
        try:
            sources = model.upstream_sources(feeder)
            station = (next(iter(sources)) or cell(feeder, 62)) if len(sources) == 1 else ""
        except ModifyError:
            station = cell(feeder, 62)
        station_key = key(station)
        original[name_key] = (feeder, alias, station)
        direct = by_alias.get(alias_key, set())
        scoped = by_source.get((alias_key, station_key), set()) or by_source.get((alias_key, ""), set())
        if alias_key in correct:
            # A target can also be an old alias at this station, as in MO10 -> MO1.
            if not scoped:
                counts["already_correct"] += 1
                continue
            direct = scoped
        options, matched_by = direct, "alias"
        if len(direct) != 1 and (direct or name_key in by_alias):
            options = scoped
            if len(options) != 1:
                # Some exports put the legacy identifier in the STD name and carry a different feeder alias.
                name_options = by_source.get((name_key, station_key), set()) | by_source.get((name_key, ""), set())
                if len(name_options) == 1:
                    options, matched_by = name_options, "element_name"
                elif len(name_options) > 1:
                    options = name_options
        if len(options) != 1:
            reason = "ambiguous" if len(direct) > 1 or len(options) > 1 else "no_mapping"
            counts[reason] += 1
            review.append({"element": feeder[0], "alias": alias, "source": station, "reason": reason})
            continue
        target = next(iter(options))
        if alias_key == key(target):
            counts["already_correct"] += 1
            continue
        assignments[name_key] = (target, matched_by)

    # Compare projected aliases before writing any changes. When one move is blocked,
    # it can leave the old alias occupied and block another move in the same chain.
    while assignments:
        occupants = defaultdict(list)
        for name_key, (_, alias, station) in original.items():
            final = assignments[name_key][0] if name_key in assignments else alias
            if final:
                occupants[key(station), key(final)].append(name_key)
        blocked = [name for names in occupants.values() if len(names) > 1 for name in names if name in assignments]
        if not blocked:
            break
        for name_key in blocked:
            target, _ = assignments.pop(name_key)
            feeder, alias, station = original[name_key]
            counts["target_collision"] += 1
            review.append({"element": feeder[0], "alias": alias, "source": station, "target": target,
                           "reason": "target_collision"})

    for name_key, (target, matched_by) in assignments.items():
        feeder, alias, _ = original[name_key]
        fields(feeder, {20: target})
        guid = guid_key(cell(feeder, 50), feeder[0])
        if guid:
            renamed_guids[guid] = target
        counts["renamed"] += 1
        changes.append({"element": feeder[0], "old_alias": alias, "new_alias": target, "matched_by": matched_by})

    for row in model.rows:
        if cell(row, 64) and cell(row, 63):
            target = renamed_guids.get(key(cell(row, 63)).strip("{}").replace("-", ""))
            if target is not None:
                row[63] = target
    return {"counts": dict(counts), "changes": changes, "review": review}


def seq_key(row: list[str]) -> tuple[str, str]:
    return key(cell(row, 2)), key(cell(row, 1))


def seq_file(path: Path, encoding: str) -> tuple[list[str], list[list[str]]]:
    parsed = records(path, encoding)
    header = SEQ_HEADER
    if parsed and parsed[0][0].strip().upper() in STD_HEADERS:
        header, *parsed = parsed
        if key(cell(header, 2)) != "equipment":
            raise ModifyError(f"{path}: expected a SEQ equipment header")
    for row in parsed:
        if not row[0].strip() or not key(cell(row, 2)).isdigit():
            raise ModifyError(f"{path}: malformed SEQ record {row[:2]!r}")
    return header, parsed


class EquipmentCatalog:
    def __init__(self, path: Path | None, encoding: str):
        self.header, self.rows = seq_file(path, encoding) if path else (SEQ_HEADER, [])
        self.index = defaultdict(list)
        self.guid_owners = {}
        for row in self.rows:
            identity = seq_key(row)
            self.index[identity].append(row)
            if len(row) >= 50 and cell(row, 50) and identity[0] != "11":
                guid = guid_key(cell(row, 50), row[0])
                self.guid_owners[guid] = identity
        self.changes = []

    def get(self, code: str, name: str) -> list[str] | None:
        matches = self.index.get((code, key(name)), [])
        if len(matches) > 1:
            raise ModifyError(f"Ambiguous SEQ type {code} equipment {name!r}")
        return matches[0] if matches else None

    def require(self, code: str, name: str) -> list[str]:
        row = self.get(code, name)
        if row is None:
            raise ModifyError(f"Missing SEQ type {code} equipment {name!r}")
        return row

    def upsert(self, raw: list[str], origin: str) -> list[str]:
        code, identity = seq_key(raw)
        prior = self.get(code, identity)
        existing_guid = cell(prior, 50) if prior else ""
        equipment_guid = existing_guid or cell(raw, 50) or stable_guid(f"equipment|{code}|{identity}")
        guid = guid_key(equipment_guid, raw[0])
        owner = self.guid_owners.get(guid)
        if owner is not None and owner != (code, identity):
            raise ModifyError(f"{raw[0]}: equipment GUID is already assigned to {owner}")
        row = prior.copy() if prior is not None else []
        row[:len(raw)] = raw
        fields(row, {50: equipment_guid})
        if prior == row:
            return prior
        self.guid_owners[guid] = (code, identity)
        if prior is not None:
            prior[:] = row
            result = prior
        else:
            self.rows.append(row)
            self.index[code, identity].append(row)
            result = row
        self.changes.append({"name": row[0], "type": int(code), "operation": "updated" if prior is not None else "added",
                             "input": origin})
        return result

    def overlay(self, paths: list[Path], encoding: str) -> None:
        staged = {}
        for path in paths:
            _, rows = seq_file(path, encoding)
            for raw in rows:
                identity = seq_key(raw)
                if identity[0] not in {"3", "4", "5", "6"}:
                    continue
                if len(raw[0]) > 20:
                    raise ModifyError(f"{path}: {raw[0]!r} exceeds the SEQ equipment name width")
                prepared = complete_zsm(raw) if identity[0] == "3" else raw
                if identity in staged and staged[identity][0] != prepared:
                    raise ModifyError(f"Conflicting equipment overlays for {raw[0]!r} (type {identity[0]})")
                staged[identity] = (prepared, path.name)
        for row, origin in staged.values():
            self.upsert(row, origin)


def complete_zsm(raw: list[str]) -> list[str]:
    # The compact source catalog supplies equal positive and negative sequences
    # and leaves the self/mutual representation at zero.
    if len(raw) != 22 or key(cell(raw, 4)) != "0" or key(cell(raw, 7)) != "0":
        return raw
    values = {i: num(cell(raw, i) or "0", f"{raw[0]} Zsm column {i}") for i in range(8, 22)}
    if (any(values[i] for i in (8, 9, 10, 11, 12, 13, 18, 19))
            or (values[14], values[15]) != (values[20], values[21])):
        return raw
    row = raw.copy()
    r1, x1, r0, x0 = (values[i] for i in (14, 15, 16, 17))
    r_mutual, x_mutual = (r0 - r1) / 3, (x0 - x1) / 3
    fields(row, {i: decimal_text(v) for i, v in {
        8: r_mutual + r1, 9: x_mutual + x1, 11: r_mutual, 12: x_mutual, 18: r_mutual, 19: x_mutual,
    }.items()})
    return row


@dataclass(frozen=True)
class Bank:
    transformer_name: str
    transformer_equipment: str
    high_kv: Decimal
    low_kv: Decimal
    regulator_name: str
    regulator_equipment: str
    feeders: tuple[str, ...]
    winding: str
    apcnf: str
    regulator_winding: str
    regulator_mode: str
    regulator_pu: Decimal | None


def station_rows(path: Path, encoding: str) -> dict[str, list[dict[str, str]]]:
    rows = dict_records(path, encoding, {"element name", "bus id", "xfmr id", "base lg kv",
                                         "sec lg kv", "ltc_type", "feeders"})
    result = defaultdict(list)
    for row in rows:
        station = key(row["element name"])
        if not station:
            raise ModifyError(f"{path}: blank Element Name")
        if not {"nominal lg voltage", "nominal ll voltage"} & row.keys():
            raise ModifyError(f"{path}: expected Nominal LG Voltage or Nominal LL Voltage")
        result[station].append(row)
    return dict(result)


def bank_windings(model: Model, row: dict[str, str], transformer: str, regulator: str,
                  default: str | None) -> tuple[str, str, str]:
    existing = model.by_name.get(key(transformer), [])
    if cell(existing, 2) != "5":
        existing = []
    choices = {winding_code(row[col]) for col in ("winding", "transformer type") if row.get(col)}
    if len(choices) > 1:
        raise ModifyError(f"{transformer}: conflicting winding and transformer type values")
    code = next(iter(choices), None) or winding_code(default or cell(existing, 9) or "1")
    if code in {"9", "12", "13", "14"}:
        raise ModifyError(f"{transformer}: winding {code} requires phase-specific topology outside this ABC station modifier")
    if code in {"11", "16", "17", "18"}:
        raise ModifyError(f"{transformer}: winding {code} requires tertiary winding data and topology")
    if code == "10":
        raise ModifyError(f"{transformer}: winding 10 needs an open D–D phase-pair configuration verified in a WindMil STD export")

    apcnf = ""
    if code == "5":
        pair = row.get("apcnf") or cell(existing, 15)
        apcnf = SOURCE_PHASE_PAIRS.get(key(pair), "")
        if not apcnf:
            raise ModifyError(f"{transformer}: winding 5 requires an apcnf of AB, AC or BC")
    elif row.get("apcnf"):
        raise ModifyError(f"{transformer}: apcnf is only used with winding 5 in this modifier")

    regulator_winding = row.get("regulator winding", "")
    if code in {"3", "4", "5", "6"}:
        existing_regulator = model.by_name.get(key(regulator), [])
        regulator_winding = regulator_winding or cell(existing_regulator, 11)
        if REGULATOR_WINDINGS.get(key(regulator_winding)) not in {"6", "10"}:
            raise ModifyError(f"{transformer}: the delta secondary requires a regulator winding of dd or dd-open")
    if regulator_winding and key(regulator_winding) not in REGULATOR_WINDINGS:
        raise ModifyError(f"{regulator}: regulator winding must be yy, dd or dd-open")
    return code, apcnf, REGULATOR_WINDINGS.get(key(regulator_winding), "")


def station_definition(model: Model, source: list[str], rows: list[dict[str, str]],
                       winding: str | None) -> tuple[str, Decimal, list[Bank]]:
    station = source[0]
    equipment = {key(r["bus id"]): r["bus id"] for r in rows if r["bus id"]}
    if len(equipment) != 1:
        raise ModifyError(f"{station}: expected one bus id across the transformer rows")
    nominal_lg = []
    for row in rows:
        if row.get("nominal lg voltage"):
            nominal_lg.append(num(row["nominal lg voltage"], f"{station} nominal LG volts", positive=True) / 1000)
        if row.get("nominal ll voltage"):
            nominal_lg.append(num(row["nominal ll voltage"], f"{station} nominal LL volts", positive=True) / (1000 * SQRT3))
    if not nominal_lg or any(abs(v - nominal_lg[0]) > Decimal("0.000001") for v in nominal_lg):
        raise ModifyError(f"{station}: missing or inconsistent nominal source voltage")
    banks = []
    names = set()
    for row in rows:
        transformer_name = row["xfmr id"]
        regulator_name = row.get("ltc id", f"{transformer_name}_LTC")
        for column, name in (("xfmr id", transformer_name), ("ltc id", regulator_name)):
            if not re.fullmatch(r"[A-Za-z0-9_. -]{1,25}", name) or key(name) in ROOTS or key(name) in names:
                raise ModifyError(f"{station}: invalid or repeated element name {name!r} in {column}")
            names.add(key(name))
        transformer_serial = row.get("serial", transformer_name)
        regulator_equipment = row["ltc_type"]
        for column, equipment_name in (("serial", transformer_serial), ("ltc_type", regulator_equipment)):
            if not 1 <= len(equipment_name) <= 20:
                raise ModifyError(f"{station}/{transformer_name}: {column} requires a 1–20 character equipment name")
        label = f"{station}/{transformer_name}"
        form, apcnf, regulator_winding = bank_windings(model, row, transformer_name, regulator_name, winding)
        mode = key(row.get("regulator mode", ""))
        if mode and mode not in REGULATOR_MODES:
            raise ModifyError(f"{label}: regulator mode must be independent, A, B or C")
        raw_pu = row.get("regulator pu", "")
        pu = num(raw_pu, f"{label} regulator pu", positive=True) if raw_pu else None
        feeders = tuple(v.strip() for v in re.split(r"[,;]", row["feeders"]) if v.strip())
        banks.append(Bank(
            transformer_name=transformer_name, transformer_equipment=transformer_serial,
            high_kv=num(row["base lg kv"], f"{label} high side", positive=True),
            low_kv=num(row["sec lg kv"], f"{label} low side", positive=True),
            regulator_name=regulator_name, regulator_equipment=regulator_equipment, feeders=feeders,
            winding=form, apcnf=apcnf, regulator_winding=regulator_winding, regulator_mode=mode, regulator_pu=pu,
        ))
    return next(iter(equipment.values())), nominal_lg[0], banks


def transformer_equipment(catalog: EquipmentCatalog, bank: Bank, derive: bool) -> tuple[list[str], dict | None]:
    serial = bank.transformer_equipment
    existing = catalog.get("5", serial)
    if existing is not None:
        for col, setting in ((5, "percent impedance"), (11, "base kVA"), (25, "rated kVA")):
            num(cell(existing, col), f"{existing[0]} {setting}", positive=True)
        if bank.winding == "5" and cell(existing, 4) != "0":
            raise ModifyError(f"{serial}: winding 5 requires a native single-phase transformer equipment definition")
        if cell(existing, 4) == "3":
            raise ModifyError(f"{serial}: three-winding equipment requires a tertiary winding model")
        if bank.winding == "7":
            for col in range(14, 20):
                num(cell(existing, col), f"{serial} grounding impedance in SEQ column {col}")
        return existing, None
    zabc = catalog.get("4", serial)
    if zabc is not None:
        if bank.winding in {"5", "7"}:
            purpose = "single-phase" if bank.winding == "5" else "with grounding impedance data"
            raise ModifyError(f"{serial}: winding {bank.winding} requires native type-5 equipment {purpose}")
        if not derive:
            raise ModifyError(f"{serial}: a type-4 Zabc definition is available. Use --derive-transformers to "
                              "reference the existing Zabc directly.")
        return zabc, None
    if bank.winding in {"5", "7"}:
        purpose = "single-phase" if bank.winding == "5" else "with grounding impedance data"
        raise ModifyError(f"{serial}: winding {bank.winding} requires native type-5 equipment {purpose}")
    raise ModifyError(f"{serial}: provide existing type-5 transformer equipment or type-4 Zabc equipment")


def specified_element(model: Model, name: str, kind: str, parent: list[str]) -> list[str]:
    found = model.by_name.get(key(name))
    if found is not None:
        if found[1:3] != [kind, "7"] or model.parent(found) is not parent or not cell(found, 50):
            raise ModifyError(f"{name}: existing element conflicts with the expected ABC type-{kind} child of {parent[0]}")
        return found
    row = [""] * 64
    guid = stable_guid(f"section|{guid_key(cell(parent, 50), parent[0])}|{kind}|{key(name)}")
    fields(row, {1: name, 2: kind, 3: "7", 4: parent[0], 6: parent[5], 7: parent[6],
                 50: guid, 51: cell(parent, 50), 57: cell(parent, 57) or parent[5],
                 58: cell(parent, 58) or parent[6], 59: "0", 60: "1"})
    if kind == "4":
        fields(row, {9: "1", 10: "0", 11: "1", 15: "1", 16: "1", 17: "1",
                     18: "0", 19: "0", 20: "0", 21: "0", 22: "0", 23: "0", 36: "1"})
    model.add(row)
    return row


def regulator_settings(regulator: list[str], bank: Bank, equipment: list[str]) -> None:
    fields(regulator, {12: equipment[0], 13: equipment[0], 14: equipment[0]})
    if bank.regulator_winding:
        fields(regulator, {11: bank.regulator_winding})
    if bank.regulator_mode:
        mode, control = REGULATOR_MODES[bank.regulator_mode]
        fields(regulator, {9: mode, 10: control, 36: "1"})
    if bank.regulator_pu is not None:
        pu = decimal_text(bank.regulator_pu)
        fields(regulator, {15: pu, 16: pu, 17: pu})


def assign_feeders(station: str, banks: list[Bank], paths: list[list[list[str]]],
                   warnings: list[dict]) -> list[tuple[Bank, list[list[str]]]]:
    if not paths:
        raise ModifyError(f"{station}: no feeder bays reach the source through STD parent links")
    if len(banks) == 1:
        return [(banks[0], path) for path in paths]
    by_alias = defaultdict(list)
    for path in paths:
        by_alias[key(cell(path[-1], 20))].append(path)
    assignments = []
    seen = set()
    for bank in banks:
        for alias in bank.feeders:
            matches = by_alias.get(key(alias), [])
            if not matches:
                bays = ", ".join(f"{cell(path[-1], 20)!r} ({path[-1][0]})" for path in paths)
                warnings.append({"code": "feeder_bay_missing", "source": station, "transformer": bank.transformer_name,
                                 "alias": alias, "issue": f"{station}/{bank.transformer_name}: feeder alias {alias!r} "
                                 f"matches 0 bays. Skipped this alias. Available aliases (STD elements): {bays}"})
                continue
            if len(matches) > 1:
                bays = ", ".join(f"{cell(path[-1], 20)!r} ({path[-1][0]})" for path in matches)
                raise ModifyError(f"{station}/{bank.transformer_name}: feeder alias {alias!r} matches {len(matches)} bays. "
                                  f"Matching bays: {bays}")
            path = matches[0]
            feeder = path[-1][0]
            if feeder in seen:
                raise ModifyError(f"{station}: feeder {alias!r} is assigned more than once")
            seen.add(feeder)
            assignments.append((bank, path))
    missing = [cell(path[-1], 20) or path[-1][0] for path in paths if path[-1][0] not in seen]
    if missing:
        raise ModifyError(f"{station}: multi-transformer feeder assignments missing for {', '.join(missing)}")
    return assignments


def regulate(model: Model, catalog: EquipmentCatalog, configuration: dict[str, list[dict[str, str]]],
             selected: list[str], winding: str | None, derive: bool, *, warnings: list[dict] | None = None) -> dict:
    chosen = {key(name) for name in selected}
    sources = {key(row[0]): row for row in model.rows if row[1] == "9"}
    invalid = chosen - (sources.keys() & configuration.keys())
    if invalid:
        raise ModifyError(f"Selected sources must exist in both STD and CSV: {', '.join(sorted(invalid))}")
    active = (sources.keys() & configuration.keys()) if not chosen else chosen
    if not active:
        raise ModifyError("No regulation CSV Element Name matched a source. Generate STD with --src-name, "
                          "or use the exact STD source names in the CSV.")
    feeder_paths = defaultdict(list)
    for feeder in model.feeders():
        path = model.path(feeder)
        if path[0][1] == "9":
            feeder_paths[key(path[0][0])].append(path)
    children = defaultdict(list)
    for row in model.rows:
        for parent in model.parents(row):
            children[key(parent[0])].append(row)

    run = []
    if warnings is None:
        warnings = []
    derived_bases = {}
    for name, source in sources.items():
        if name not in active:
            continue
        if source[2] != "7" or model.parent(source) is not None or not cell(source, 50):
            raise ModifyError(f"{source[0]}: expected an ABC root source with a GUID")
        for col, axis in ((6, "X"), (7, "Y")):
            num(cell(source, col), f"{source[0]} {axis} position")
        bus_id, nominal_lg, banks = station_definition(model, source, configuration[name], winding)
        zsm = catalog.require("3", bus_id)
        r1, x1 = (num(cell(zsm, col) or "0", f"{zsm[0]} impedance") for col in (14, 15))
        self_r, self_x, mutual_r, mutual_x = (
            num(cell(zsm, col) or "0", f"{zsm[0]} impedance") for col in (8, 9, 11, 12))
        reverse_r, reverse_x = (num(cell(zsm, col) or "0", f"{zsm[0]} impedance") for col in (18, 19))
        if (r1, x1) == (0, 0) and (self_r, self_x) == (mutual_r, mutual_x) == (reverse_r, reverse_x):
            raise ModifyError(f"{zsm[0]}: source positive-sequence impedance is zero or missing")
        old_source = {"min": cell(source, 9), "max": cell(source, 10), "nominal_kv": cell(source, 15)}
        connection = cell(source, 17).strip().upper()
        if connection not in {"W", "D", ""}:
            raise ModifyError(f"{source[0]}: unsupported source connection {connection!r}")
        source_kv = nominal_lg * SQRT3 if connection == "D" else nominal_lg
        fields(source, {9: zsm[0], 10: zsm[0], 15: decimal_text(source_kv)})

        bank_names = {key(bank.transformer_name): bank for bank in banks}
        branches = {}
        links = []
        for bank, path in assign_feeders(source[0], banks, feeder_paths[name], warnings):
            offset = 1
            current_bank = bank_names.get(key(path[1][0]))
            if current_bank is not None:
                if (len(path) < 4 or path[1][1] != "5" or path[2][1] != "4"
                        or key(path[2][0]) != key(current_bank.regulator_name)):
                    raise ModifyError(f"{source[0]}: unexpected topology below {path[1][0]}")
                offset = 3
            if any(row[1] in {"4", "5"} for row in path[offset:-1]):
                raise ModifyError(f"{source[0]}: existing transformer/regulator upstream of {path[-1][0]}")
            branch, feeder = path[offset], path[-1]
            if branch[2] not in {"1", "2", "3", "4", "5", "6", "7"}:
                raise ModifyError(f"{branch[0]}: unsupported phase code for feeder branch")
            branch_name = key(branch[0])
            previous = branches.setdefault(branch_name, (branch, bank))
            if previous[1] != bank:
                raise ModifyError(f"{source[0]}: feeders on shared branch {branch[0]!r} are assigned to different banks")
            links.append({"feeder": feeder[0], "alias": cell(feeder, 20), "branch": branch[0],
                          "regulator": bank.regulator_name})

        uncovered = [row[0] for row in children[name] if key(row[0]) not in (branches.keys() | bank_names.keys())]
        if uncovered:
            raise ModifyError(f"{source[0]}: source children without a feeder assignment would stay at the new "
                              f"high-side voltage: {', '.join(uncovered)}")
        bank_report = []
        regulators = {}
        for bank in banks:
            xf_equipment, conversion = transformer_equipment(catalog, bank, derive)
            if conversion is not None:
                prior_base = derived_bases.setdefault(key(xf_equipment[0]), bank.low_kv)
                if prior_base != bank.low_kv:
                    raise ModifyError(f"{bank.transformer_equipment}: cannot share a derived equipment definition "
                                      "between transformers with different secondary voltages")
            elif derive and ("4", key(bank.transformer_equipment)) in catalog.index:
                warnings.append({"source": source[0], "equipment": xf_equipment[0],
                                 "issue": "A native type-5 definition takes precedence over the type-4 matrix with the same serial."})
            ltc_equipment = catalog.require("6", bank.regulator_equipment)
            bandwidth = num(cell(ltc_equipment, 8) or "0", f"{ltc_equipment[0]} bandwidth")
            if not 0 <= bandwidth < 1:
                warnings.append({"source": source[0], "equipment": ltc_equipment[0],
                                 "issue": f"Regulator bandwidth {bandwidth} p.u. is outside [0, 1). Value preserved."})
            xf = specified_element(model, bank.transformer_name, "5", source)
            high, low = map(decimal_text, (bank.high_kv, bank.low_kv))
            if bank.apcnf or (cell(xf, 9) == "5" and bank.winding != "5"):
                fields(xf, {15: bank.apcnf})
            fields(xf, {9: bank.winding, 11: high, 12: high, 14: low, 18: low,
                        25: xf_equipment[0], 26: xf_equipment[0], 27: xf_equipment[0], 29: "5"})
            regulator = specified_element(model, bank.regulator_name, "4", xf)
            regulator_settings(regulator, bank, ltc_equipment)
            regulators[bank.transformer_name] = regulator
            winding_label, winding_form = WINDINGS[bank.winding]
            bank_report.append({"transformer": xf[0], "equipment": xf_equipment[0], "regulator": regulator[0],
                                "transformer_serial": bank.transformer_equipment,
                                "regulator_equipment": ltc_equipment[0], "winding": winding_label,
                                "winding_code": bank.winding, "winding_form": winding_form, "apcnf": bank.apcnf,
                                "high_kv_lg": high, "low_kv_lg": low, "zabc_conversion": conversion,
                                "regulator_type": cell(regulator, 9), "control_phase": cell(regulator, 10),
                                "regulator_winding_code": cell(regulator, 11),
                                "regulator_setpoint_pu_abc": [cell(regulator, col) for col in (15, 16, 17)]})
        for branch, bank in branches.values():
            regulator = regulators[bank.transformer_name]
            fields(branch, {4: regulator[0], 51: regulator[49]})
        run.append({"source": source[0], "previous_source": old_source, "bus_equipment": zsm[0],
                    "nominal_kv_lg": decimal_text(nominal_lg), "nominal_std_kv": decimal_text(source_kv),
                    "source_bus_setpoint_pu": cell(source, 12), "banks": bank_report, "feeders": links})
    model.reorder()
    return {"stations": run, "review": warnings,
            "csv_sources_outside_run": [configuration[n][0]["element name"] for n in sorted(configuration.keys() - active)],
            "std_sources_outside_run": [sources[n][0] for n in sorted(sources.keys() - active)],
            "equipment_changes": catalog.changes}


def references_guid(raw: str) -> str:
    compact = key(raw).strip("{}").replace("-", "")
    return "" if compact == "0" * 32 else compact


def carries_line_load(row: list[str]) -> bool:
    for column in range(19, 29):
        raw = key(cell(row, column))
        if raw in {"", "none"}:
            continue
        try:
            if Decimal(raw) == 0:
                continue
        except InvalidOperation:
            pass
        return True
    return False


def remove_secondary(model: Model, mpt: list[list[str]] | None) -> tuple[dict, list[list[str]] | None]:
    lines = {name: row for name, row in model.by_name.items()
             if name.startswith("scond_") and row[1] in {"1", "3"} and cell(row, 60).strip() in {"", "2"}}
    parents = {}
    children = defaultdict(list)
    for name, row in model.by_name.items() if lines else ():
        parent = model.parent(row)
        parents[name] = parent
        if parent is not None:
            children[key(parent[0])].append(name)

    line_guids = {references_guid(cell(row, 50)): name for name, row in lines.items() if cell(row, 50)}
    line_guids.pop("", None)
    auxiliary = defaultdict(list)
    for name, row in model.by_name.items() if lines else ():
        for name_column, guid_column, label in AUXILIARY_LINKS.get(row[1], ()):
            by_name = key(cell(row, name_column))
            by_guid = line_guids.get(references_guid(cell(row, guid_column))) if guid_column else None
            for target in {by_name, by_guid} & lines.keys():
                auxiliary[target].append((name, label))

    vertex_targets = []
    vertex_conflicts = set()
    for row in mpt or ():
        name = key(cell(row, 1))
        guid = references_guid(cell(row, 4))
        from_guid = line_guids.get(guid)
        affected = {name, from_guid} & lines.keys()
        target = name if name in lines else from_guid
        if affected and name and guid and name != from_guid:
            vertex_conflicts.update(affected)
        vertex_targets.append(target)

    reviewed = set()
    removed = set()
    moves = []
    skipped = []
    for root in lines:
        transformer = parents[root]
        if transformer is not None and key(transformer[0]) in lines:
            continue
        branch = [root]
        retained = []
        for name in branch:
            for child in children.get(name, ()):
                (branch if child in lines else retained).append(child)
        branch_names = set(branch)
        reviewed.update(branch_names)
        issues = []
        if transformer is None or transformer[1] != "5" or key(cell(transformer, 29)) in {"5", "substation"}:
            issues.append("The secondary branch does not lead directly to a distribution transformer.")
        for name in branch:
            if carries_line_load(lines[name]):
                issues.append(f"{lines[name][0]} has a billing reference or allocated load or consumers.")
            if name in vertex_conflicts:
                issues.append(f"{lines[name][0]} has an MPT name/GUID conflict.")
            for dependent, label in auxiliary.get(name, ()):
                if dependent not in branch_names:
                    issues.append(f"{model.by_name[dependent][0]} references {lines[name][0]} as its {label}.")
        phases = PHASES.get(cell(transformer, 3).strip()) if transformer is not None else None
        for name in retained:
            row = model.by_name[name]
            if row[1] != "13":
                issues.append(f"{row[0]} is a downline element other than a consumer.")
            elif not (consumer_phases := PHASES.get(row[2].strip())) or not phases or not consumer_phases <= phases:
                issues.append(f"{row[0]} has a phase unavailable on the destination transformer.")
        if issues:
            skipped.append({"branch": lines[root][0], "conductors": len(branch), "reasons": issues})
            continue

        removed.update(branch_names)
        physical = (cell(transformer, 57), cell(transformer, 58))
        if not all(physical):
            physical = (cell(transformer, 6), cell(transformer, 7))
        for name in retained:
            consumer = model.by_name[name]
            moves.append({"consumer": consumer[0], "previous_parent": parents[name][0], "transformer": transformer[0]})
            fields(consumer, {4: transformer[0]})
            if len(consumer) >= 51 or cell(transformer, 50):
                fields(consumer, {51: cell(transformer, 50)})
            if len(consumer) >= 58 and all(physical):
                fields(consumer, {57: physical[0], 58: physical[1]})

    for name, row in lines.items():
        if name not in reviewed:
            skipped.append({"branch": row[0], "conductors": 1, "reasons": ["Cyclic secondary parent chain."]})
    model.rows[:] = [row for row in model.rows if key(row[0]) not in removed]
    for name in removed:
        row = model.by_name.pop(name)
        model.by_guid.pop(guid_key(cell(row, 50), row[0]), None)
    kept_vertices = [row for row, target in zip(mpt or (), vertex_targets) if target not in removed]
    vertices_removed = len(vertex_targets) - len(kept_vertices)
    report = {
        "counts": {"candidate_conductors": len(lines), "conductors_removed": len(removed), "consumers_moved": len(moves),
                   "conductors_retained_for_review": len(lines) - len(removed), "mpt_vertices_removed": vertices_removed},
        "mpt_available": mpt is not None,
        "removed_conductors": [row[0] for name, row in lines.items() if name in removed],
        "moved_consumers": moves, "skipped_branches": skipped,
    }
    return report, kept_vertices if vertices_removed else None


def write_csv(path: Path, rows, encoding: str) -> None:
    with path.open("w", encoding=encoding, newline="") as output:
        csv.writer(output, lineterminator="\r\n").writerows(rows)


def retry_windows_io(operation, *args, **kwargs):
    for delay in (0.1, 0.3, 1.0, 2.0, None):
        try:
            return operation(*args, **kwargs)
        except OSError as exc:
            if delay is None or getattr(exc, "winerror", None) not in {5, 32, 33}:
                raise
            sleep(delay)


@contextmanager
def model_staging(parent: Path, prefix: str):
    candidate = Path(retry_windows_io(tempfile.mkdtemp, dir=parent, prefix=prefix))
    try:
        yield candidate
    finally:
        try:
            retry_windows_io(shutil.rmtree, candidate)
        except OSError as exc:
            print(f"Warning: could not clean staging folder {candidate}: {exc}", file=sys.stderr)


def publish_model_files(source: Path, output: Path) -> None:
    # Write the WindMil entry point after the companion files are in place.
    files = sorted(source.iterdir(), key=lambda file: (file.suffix.casefold() == ".std", file.name))
    retry_windows_io(output.mkdir)
    try:
        for file in files:
            retry_windows_io(shutil.copyfile, file, output / file.name)
    except BaseException:
        try:
            retry_windows_io(shutil.rmtree, output)
        except OSError as cleanup_error:
            print(f"Warning: could not remove partial output {output}: {cleanup_error}", file=sys.stderr)
        raise


def publish(args, model: Model, base_seq: Path | None, catalog: EquipmentCatalog | None, report: dict,
            revised_mpt: list[list[str]] | None = None) -> None:
    output = args.output_dir
    if output.exists():
        raise ModifyError(f"Output directory already exists: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    with model_staging(output.parent, ".windmil-") as staging:
        write_modified_model(staging, args, model, base_seq, catalog, report, revised_mpt)
        publish_model_files(staging, output)


def write_modified_model(directory: Path, args, model: Model, base_seq: Path | None,
                         catalog: EquipmentCatalog | None, report: dict,
                         revised_mpt: list[list[str]] | None = None) -> None:
    write_csv(directory / args.std.name, (model.header, *model.rows), args.encoding)
    seq_name = args.std.with_suffix(".seq").name
    if catalog is not None:
        write_csv(directory / seq_name, (catalog.header, *catalog.rows), args.encoding)
    elif base_seq is not None:
        retry_windows_io(shutil.copyfile, base_seq, directory / seq_name)
    mpt_path = args.std.with_suffix(".mpt")
    companions = [args.std.with_suffix(".gps")]
    if revised_mpt is None:
        companions.append(mpt_path)
    else:
        write_csv(directory / mpt_path.name, revised_mpt, args.encoding)
    companions += [args.std.with_name(name) for name in ("ModelSettings.wmprefs", "LoadModels.ini")]
    for companion in companions:
        if companion.is_file():
            retry_windows_io(shutil.copyfile, companion, directory / companion.name)
    report_path = directory / f"{args.std.stem}.{args.operation}.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


# STD column groups (one-based) verified against windmil_std_format.json.
# Each tuple is A/B/C. The groups are intentionally explicit: not every
# three-column sequence is phase-indexed, and some fields are configuration.
PHASE_FIELD_GROUPS = {
 "1": ((9,10,11),(20,21,22),(23,24,25),(26,27,28)),
 "3": ((9,10,11),(20,21,22),(23,24,25),(26,27,28)),
 "2": ((9,10,11),),
 "4": ((12,13,14),(15,16,17),(18,19,20),(21,22,23),(24,25,26),(27,28,29),(33,34,35)),
 "5": ((20,21,22),(25,26,27)),
 "7": ((9,10,11),(12,13,14)),
 "8": ((16,17,18),(19,20,21),(22,23,24)),
 "10": ((13,14,15),(16,17,18),(19,20,21),(26,27,28),(29,30,31)),
 "11": ((17,18,19),(20,21,22),(23,24,25)),
 "12": ((17,18,19),(20,21,22),(23,24,25)),
}
# Do not silently rephase delta/open banks, independent regulator controls,
# multi-parent nodes, or sources. Other types may have undocumented constraints.
REPHASE_TYPES = {"1", "3", "2", "7", "8", "10", "11", "12"}


def phase_mapping(old: frozenset, available: frozenset) -> dict[str, str] | None:
    if not available or len(old) > len(available):
        return None
    retained = {phase: phase for phase in sorted(old & available)}
    missing = sorted(old - available)
    spare = [phase for phase in "ABC" if phase in available and phase not in retained]
    # A single missing phase and one available destination determine the mapping.
    # Multiple possible assignments require engineering review.
    return retained | dict(zip(missing, spare)) if len(missing) == len(spare) == 1 else None


def rephase_fields(row: list[str], mapping: dict[str, str]) -> dict[int, str]:
    updates = {}
    for group in PHASE_FIELD_GROUPS.get(row[1], ()):
        old_values = {phase: cell(row, column) for phase, column in zip("ABC", group)}
        # Preserve the original value on unchanged phases, relocate the others.
        new_values = {phase: "" for phase in "ABC"}
        for source, target in mapping.items():
            new_values[target] = old_values[source]
        updates.update({column: new_values[phase] for phase, column in zip("ABC", group)})
    if row[1] == "2":
        control = cell(row, 20).strip().upper()
        if control in mapping:
            updates[20] = mapping[control]
        elif control in "ABC" and control:
            raise ModifyError("Capacitor control phase is not mapped")
    if row[1] == "8" and key(cell(row, 31)) in FEEDER_TRUE:
        raise ModifyError("Multi-parent node requires explicit parent reassignment")
    return updates


def check_phasing(model: Model, *, repair: bool = False) -> dict:
    """Validate and optionally rephase STD records where the mapping is unambiguous."""
    findings, repairs, disconnections = [], [], []
    # Parent-first traversal, without changing the export order in check-only mode.
    if repair:
        model.reorder()
    children = defaultdict(list)
    for child in model.rows:
        try:
            for parent in model.parents(child):
                children[key(parent[0])].append(child)
        except ModifyError:
            # An unresolved link cannot prove that a phase reduction is safe.
            children[key(cell(child, 4))].append(child)
    for row in model.rows:
        name = row[0]
        active = PHASES.get(cell(row, 3).strip())
        if not active:
            findings.append(dict(code="invalid_phase_code", element=name, phase_code=cell(row, 3)))
            continue
        try:
            if row[1] == "8" and key(cell(row, 31)) in FEEDER_TRUE:
                parents = model.phase_parents(row)
                if not parents:
                    findings.append(dict(code="orphaned_section", element=name, severity="warning",
                                         detail="Section has no resolved phase parents."))
                    continue
                for phase in sorted(active):
                    parent = parents.get(phase)
                    if parent is None or phase not in PHASES.get(cell(parent, 3).strip(), ()):
                        finding = dict(code="multi_parent_phase_mismatch", element=name,
                                       severity="warning", phase=phase, parent=parent[0] if parent else None,
                                       detail="Multi-parent phase needs manual review.")
                        if repair and parent is not None:
                            index = "ABC".index(phase)
                            finding["original_parent_guid"] = cell(row, 34 + index)
                            fields(row, {28 + index: "", 34 + index: ""})
                            finding["detail"] = "Incompatible phase-parent link disconnected."
                            disconnections.append(finding)
                        else:
                            findings.append(finding)
                continue
            parent = model.parent(row)
        except ModifyError as exc:
            findings.append(dict(code="invalid_phase_parent", element=name, detail=str(exc)))
            continue
        if parent is None:
            if row[1] != "9":
                findings.append(dict(code="orphaned_section", element=name, severity="warning",
                                     detail="No resolved upstream parent."))
            continue
        # WindMil maps single-phase consumers on an ABC grounded Y–D bank
        # to the corresponding line-to-line secondary phase pair.
        if (row[1] == "13" and len(active) == 1 and parent[1] == "5"
                and cell(parent, 3).strip() == "7" and cell(parent, 9).strip() == "3"):
            pair = {"A": "AB", "B": "BC", "C": "AC"}[next(iter(active))]
            finding = dict(code="consumer_delta_secondary_phase", element=name, parent=parent[0],
                           phase="".join(sorted(active)), new_phase=pair,
                           detail="WindMil uses the line-to-line secondary pair for this transformer winding.")
            if repair:
                new_code = next(code for code, phases in PHASES.items() if phases == frozenset(pair))
                fields(row, {3: new_code})
                repairs.append(finding)
            else:
                findings.append(finding)
            continue
        required = active
        if row[1] == "5" and cell(row, 9).strip() == "5":
            required = PHASES.get(cell(row, 15).strip())
            if not required or len(required) != 2:
                findings.append(dict(code="invalid_source_phase_pair", element=name))
                continue
        available = PHASES.get(cell(parent, 3).strip(), frozenset())
        if required <= available:
            continue
        finding = dict(code="parent_phase_mismatch", element=name, parent=parent[0],
                       phase="".join(sorted(required)), parent_phase="".join(sorted(available)),
                       missing_phases="".join(sorted(required - available)))
        if not repair:
            findings.append(finding)
            continue
        if row[1] == "13" and available and available < active:
            dependents = children.get(key(name), [])
            downstream_phases = [PHASES.get(cell(child, 3).strip()) for child in dependents]
            if dependents and all(phases and phases <= available for phases in downstream_phases):
                new_code = next(code for code, phases in PHASES.items() if phases == available)
                fields(row, {3: new_code})
                repairs.append({**finding, "new_phase": "".join(sorted(available)),
                                "reason": "consumer_matches_upstream_and_downstream",
                                "downstream_elements": [child[0] for child in dependents]})
                continue
        mapping = phase_mapping(active, available)
        terminal_transformer = (row[1] == "5" and cell(row, 9).strip() == "1"
                                and not cell(row, 17).strip()
                                and not any(key(cell(child, 4)) == key(name) for child in model.rows))
        if (row[1] in REPHASE_TYPES or terminal_transformer) and mapping is not None:
            try:
                updates = rephase_fields(row, mapping)
                new_phases = frozenset(mapping.values())
                new_code = next(code for code, phases in PHASES.items() if phases == new_phases)
                updates[3] = new_code
                fields(row, updates)
                repairs.append({**finding, "new_phase": "".join(sorted(new_phases)),
                                "phase_mapping": mapping, "updated_columns": sorted(updates)})
                continue
            except (ModifyError, StopIteration) as exc:
                finding["repair_blocker"] = str(exc)
        else:
            finding["repair_blocker"] = "Unsupported equipment configuration or insufficient upstream phases"
        finding.update(severity="warning", original_parent_guid=cell(row, 51),
                       new_parent="ROOT", detail="Incompatible upstream link disconnected; downstream branch retained.")
        fields(row, {4: "ROOT", 51: ""})
        disconnections.append(finding)
    return {"checked_elements": len(model.rows), "findings": findings,
            "repairs": repairs, "disconnections": disconnections}


def fill_missing_conductors(model: Model, seq: Path, encoding: str) -> dict:
    """Fill empty active-phase conductor slots from compatible model neighbors."""
    line_equipment = {"1": "1", "3": "2"}
    empty = {"", "none", "nil"}
    _, equipment_rows = seq_file(seq, encoding)
    equipment = defaultdict(list)
    for row in equipment_rows:
        equipment[seq_key(row)].append(row)

    children = defaultdict(list)
    phase_links = {}
    parents = {}
    for row in model.rows:
        name = key(row[0])
        try:
            if row[1] == "8" and key(cell(row, 31)) in FEEDER_TRUE:
                phase_links[name] = model.phase_parents(row)
                upstream = {key(parent[0]): parent for parent in phase_links[name].values()}
            else:
                parent = model.parent(row)
                parents[name] = parent
                upstream = {key(parent[0]): parent} if parent is not None else {}
        except ModifyError:
            continue
        for parent_name in upstream:
            children[parent_name].append(row)

    def parent_on_phase(row, phase):
        name = key(row[0])
        if name in phase_links:
            return phase_links[name].get(phase)
        return parents.get(name)

    def carries(row, phase):
        return phase in PHASES.get(cell(row, 3).strip(), ())

    def passes(row, phase):
        if row[1] == "6":
            return key(cell(row, 9)) == "c"
        if row[1] == "10":
            return key(cell(row, 12 + "ABC".index(phase))) in FEEDER_TRUE
        return row[1] in {"1", "3", "8"}

    def assigned(row, column, kind):
        records = equipment.get((line_equipment[kind], key(cell(row, column))), [])
        return records[0][0] if len(records) == 1 else ""

    def downstream(boundary, target, phase, column):
        pending = [boundary]
        seen = {key(boundary[0])}
        while pending:
            next_level, matches = [], {}
            for current in pending:
                for child in children[key(current[0])]:
                    name = key(child[0])
                    if (name in seen or not carries(child, phase) or
                            parent_on_phase(child, phase) is not current):
                        continue
                    seen.add(name)
                    if ((child[1] in line_equipment and child[1] != target[1])
                            or not passes(child, phase)):
                        continue
                    conductor = assigned(child, column, target[1]) if child[1] == target[1] else ""
                    if conductor and child is not target:
                        matches.setdefault(key(conductor), (child[0], conductor))
                    next_level.append(child)
            if matches:
                return list(matches.values())
            pending = next_level
        return []

    changes, issues = [], []
    for row in model.rows:
        if row[1] not in line_equipment:
            continue
        for column, phase in enumerate("ABC", 9):
            if not carries(row, phase) or key(cell(row, column)) not in empty:
                continue
            current, visited = parent_on_phase(row, phase), {key(row[0])}
            matches, direction = [], "upstream"
            while current is not None and key(current[0]) not in visited and carries(current, phase):
                visited.add(key(current[0]))
                if current[1] == "5" or (current[1] in line_equipment and current[1] != row[1]):
                    matches, direction = downstream(current, row, phase, column), "downstream"
                    break
                if current[1] == "9":
                    matches, direction = downstream(row, row, phase, column), "downstream"
                    break
                if not passes(current, phase):
                    break
                if current[1] == row[1] and (conductor := assigned(current, column, row[1])):
                    matches = [(current[0], conductor)]
                    break
                current = parent_on_phase(current, phase)
            item = {"element": row[0], "phase": phase, "column": column}
            if len(matches) == 1:
                donor, conductor = matches[0]
                changes.append({**item, "donor": donor, "equipment": conductor, "direction": direction})
            else:
                detail = ("Nearest downstream lines disagree on conductor equipment." if matches else
                          "No connected same-type conductor with a unique SEQ definition was found.")
                issues.append({**item, "severity": "warning", "code": "missing_conductor_unresolved",
                               "detail": detail, "equipment_candidates": matches})
    # Use only the original assignments as evidence so row order cannot affect a repair.
    for change in changes:
        fields(model.by_name[key(change["element"])], {change["column"]: change["equipment"]})
    return {"counts": {"repaired": len(changes), "unresolved": len(issues)},
            "repairs": changes, "issues": issues}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(required=True, dest="operation")
    rename = subcommands.add_parser("rename-feeders", help="Apply a CSV or embedded Lua feeder-alias mapping")
    regulation = subcommands.add_parser("station-regulation", help="Apply SEQ equipment and source/transformer/LTC changes")
    secondary = subcommands.add_parser("remove-secondary", help="Remove secondary conductors and reconnect consumers")
    phasing = subcommands.add_parser("check-phasing", help="Check STD phase continuity across parent links")
    phasing.add_argument("--repair-phasing", action="store_true", help="Repair supported unambiguous phase mismatches")
    conductors = subcommands.add_parser("fill-missing-conductors", help="Fill missing OH/UG conductor equipment from connected lines")
    for command in (rename, regulation, secondary, phasing, conductors):
        command.add_argument("std", type=Path, help="Input WindMil .std export")
        command.add_argument("-o", "--output-dir", type=Path, help="Fresh directory for the modified export (required unless --dry-run)")
        command.add_argument("--base-seq", type=Path, help="Equipment baseline. Defaults to the SEQ beside the STD.")
        command.add_argument("--encoding", default="cp1252", help="WindMil STD/SEQ encoding")
        command.add_argument("--dry-run", action="store_true", help="Print the JSON change report without creating files")
    for command in (rename, regulation):
        command.add_argument("--mapping-encoding", default="utf-8-sig", help="CSV or Lua mapping encoding")
    mapping = rename.add_mutually_exclusive_group(required=True)
    mapping.add_argument("--alias-csv", type=Path, help="CSV with Correct Name, Old_Name, Alt_Old_Name and optional Station")
    mapping.add_argument("--lua-map", type=Path, help="Lua script with the embedded renameRows table")
    regulation.add_argument("--regulation-csv", type=Path, required=True)
    regulation.add_argument("--eqdb-seq", type=Path, action="append", default=[], help="SEQ equipment overlay. Repeat as needed.")
    regulation.add_argument("--source", action="append", default=[], help="Limit this run to a source name. Repeat as needed.")
    regulation.add_argument("--winding", "--transformer-type", metavar="FORM",
                            help="Default winding code (1–18) or form name for rows without a winding")
    regulation.add_argument("--derive-transformers", action="store_true",
                            help="Use an existing type-4 Zabc definition directly for the transformer bank")
    args = parser.parse_args(argv)
    if args.operation == "check-phasing" and not args.repair_phasing:
        if args.output_dir is not None:
            parser.error("check-phasing requires --repair-phasing to write an export")
        args.dry_run = True
    if args.output_dir is None and not args.dry_run:
        parser.error("--output-dir is required unless --dry-run is used")
    try:
        model = Model(args.std, args.encoding,
                      allow_phase_warnings=args.operation in {"check-phasing", "fill-missing-conductors"})
        default_seq = args.std.with_suffix(".seq")
        base_seq = args.base_seq if args.base_seq else default_seq if default_seq.is_file() else None
        if base_seq is not None and not base_seq.is_file():
            raise ModifyError(f"Equipment baseline does not exist: {base_seq}")
        catalog = None
        revised_mpt = None
        if args.operation == "rename-feeders":
            mapping_path = args.lua_map or args.alias_csv
            report = rename_feeders(model, alias_rows(mapping_path, bool(args.lua_map), args.mapping_encoding))
        elif args.operation == "station-regulation":
            if base_seq is None:
                raise ModifyError("Supply a baseline SEQ with the existing model equipment, including regulators")
            winding = winding_code(args.winding) if args.winding is not None else None
            catalog = EquipmentCatalog(base_seq, args.encoding)
            catalog.overlay(args.eqdb_seq, args.encoding)
            configuration = station_rows(args.regulation_csv, args.mapping_encoding)
            report = regulate(model, catalog, configuration, args.source, winding, args.derive_transformers)
        elif args.operation == "check-phasing":
            report = check_phasing(model, repair=args.repair_phasing)
        elif args.operation == "fill-missing-conductors":
            if base_seq is None:
                raise ModifyError("Supply a SEQ beside the STD or use --base-seq to validate conductor names")
            report = fill_missing_conductors(model, base_seq, args.encoding)
        else:
            mpt_path = args.std.with_suffix(".mpt")
            mpt = records(mpt_path, args.encoding) if mpt_path.is_file() else None
            report, revised_mpt = remove_secondary(model, mpt)
        report = {"operation": args.operation, "input_std": args.std.name, **report}
        if args.dry_run:
            print(json.dumps(report, indent=2, ensure_ascii=True))
        else:
            publish(args, model, base_seq, catalog, report, revised_mpt)
            print(f"{args.operation}: {len(model.rows)} STD elements -> {args.output_dir}")
    except (ModifyError, OSError, csv.Error, UnicodeError, LookupError, InvalidOperation) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
