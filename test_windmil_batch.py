"""Exercise cross-station switch provenance and system assembly."""

import csv
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_adapter
import windmil_batch
from test_windmil_modify import REG_HEADER, element, type5, zsm
from windmil_modify import Model, SEQ_HEADER, write_csv

SCRIPT = Path(__file__).with_name("windmil_batch.py")
LOCATION = "<mapLocation><coord><X>10</X><Y>20</Y></coord></mapLocation>"


def rows(path):
    with path.open(encoding="cp1252", newline="") as stream:
        return list(csv.reader(stream))[1:]


def switch(station, tie, side, phase="ABC"):
    opposite = "B" if side == "A" else "A"
    return f"""
    <switchDeviceBank objectID="{tie}-{side}">
      <sectionID>switch-section-{station}-{tie}-{side}</sectionID>
      <parentSectionID name="sbstn_{station}"/>
      <partner name="{tie}-{opposite}" objectID="{tie}-{opposite}"/>
      <phaseCode>{phase}</phaseCode>
      {LOCATION}
      <mspSwitchDeviceList><switch><phase>{phase}</phase><position>NO</position></switch></mspSwitchDeviceList>
    </switchDeviceBank>"""


class BatchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.inputs = self.root / "inputs"
        self.inputs.mkdir()
        self.output = self.root / "result"

    def station(self, name, *switches, extra=""):
        source = f"""
        <substation objectID="sbstn_{name}">
          <sectionID>sbstn_{name}</sectionID>
          <name>{name}</name>
          <parentSectionID name="ROOT"/>
          <phaseCode>ABC</phaseCode><nomVolts>14.4</nomVolts>
          <zMin>SourceZ</zMin><zMax>SourceZ</zMax>
          {LOCATION}
        </substation>"""
        path = self.inputs / f"{name}.xml"
        path.write_text(
            '<MultiSpeak xmlns="http://www.multispeak.org/Version_3.0" '
            'documentType="dump" connectivityModel="Sectional">'
            + source + "".join(switches) + extra + "</MultiSpeak>", encoding="utf-8")
        return path

    def run_batch(self, *args):
        result = subprocess.run([sys.executable, str(SCRIPT), str(self.inputs), "-o", str(self.output), *args],
                                capture_output=True, text=True)
        report = json.loads((self.output / "batch-report.json").read_text(encoding="utf-8"))
        return result, report

    def integrate(self, *args, name="integrated"):
        destination = self.root / name
        result = subprocess.run([sys.executable, str(SCRIPT), "--integrate", str(self.output),
                                 "-o", str(destination), *args], capture_output=True, text=True)
        report = json.loads((destination / "batch-report.json").read_text(encoding="utf-8"))
        return result, report, destination

    def test_phase_parent_sweep_resolves_chain_and_leaves_branches_ambiguous(self):
        source = element("Source", "9")
        upstream = element("Upstream", "1", "Source")
        downstream = element("Downstream", "3", "Upstream")
        branch = element("Branch", "1", "Source")
        node = element("Merge", "8", c31="1")
        ambiguous = element("Ambiguous", "8", c31="1")
        path = self.root / "System.std"
        write_csv(path, [["MILSOFT STD WM ASCII", "002"], source, upstream, downstream,
                         branch, node, ambiguous], "cp1252")
        model = Model(path, "cp1252", allow_phase_warnings=True)
        station = windmil_batch.Station("fixture", self.root)
        station.file("conversion.json").write_text(json.dumps({"issues": [
            {"code": "phase_parent_unresolved", "element": "Merge", "phase": "A",
             "parent_sections": ["Upstream", "Downstream"]},
            {"code": "phase_parent_unresolved", "element": "Ambiguous", "phase": "A",
             "parent_sections": ["Downstream", "Branch"]},
        ]}), encoding="utf-8")
        result = windmil_batch.resolve_ambiguous_phase_parents(model, [station], "cp1252")
        self.assertEqual(result[0]["selected_parent"], "Downstream")
        self.assertEqual(model.by_name["merge"][27], "Downstream")
        self.assertEqual(result[1]["action"], "left_disconnected")
        self.assertEqual(model.by_name["ambiguous"][27], "")

    def test_list_inputs_matches_folder_scan_and_creates_no_outputs(self):
        first = self.station("East")
        second = self.station("West").rename(self.inputs / "West.XML")
        nested = self.inputs / "subfolder"
        nested.mkdir()
        third = self.station("North").rename(nested / "North.xml")
        (self.inputs / "notes.txt").write_text("This is not an XML export.", encoding="utf-8")
        command = [sys.executable, str(SCRIPT), str(self.inputs), "--list-inputs"]
        flat = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(flat.returncode, 0, flat.stderr)
        self.assertEqual(flat.stdout.splitlines(), ["XML files queued (2):", f"  {first}", f"  {second}"])
        recursive = subprocess.run([*command, "--recursive"], capture_output=True, text=True)
        self.assertEqual(recursive.returncode, 0, recursive.stderr)
        self.assertEqual(recursive.stdout.splitlines()[0], "XML files queued (3):")
        self.assertEqual(set(recursive.stdout.splitlines()[1:]), {f"  {first}", f"  {second}", f"  {third}"})
        self.assertEqual(set(self.root.iterdir()), {self.inputs})

        result, report = self.run_batch()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.startswith(flat.stdout))
        self.assertIn("[1/2] East.xml", result.stdout)
        self.assertIn("[2/2] West.XML", result.stdout)
        self.assertEqual([Path(entry["input"]) for entry in report["stations"]], [first, second])
        self.assertEqual(report["station_skipped"], 2)

    def test_feeder_element_names_are_resolved_before_multi_bank_regulation(self):
        station = "American Cement"
        first, second = "rclsr_333635601", "rclsr_333635612"
        phases = "".join(f"<recloser><phase>{phase}</phase><position>NC</position></recloser>" for phase in "ABC")
        bays = "".join(f"""<overcurrentDeviceBank objectID="{name}">
            <sectionID>{name}</sectionID><parentSectionID name="sbstn_{station}"/>
            <phaseCode>ABC</phaseCode><extensions><isFeeder>1</isFeeder></extensions>
            <facilityID>AC</facilityID>{LOCATION}
            <mspOverCurrentDeviceList>{phases}</mspOverCurrentDeviceList>
            </overcurrentDeviceBank>""" for name in (first, second))
        self.station(station, extra=bays)
        eq = self.root / "base.seq"
        write_csv(eq, [SEQ_HEADER, zsm("SourceZ"), type5("AC_T1"), type5("AC_T2"),
                       ["833", "6", "578", "600", ".1", ".1", ".00625", ".02"]], "cp1252")
        reg = self.root / "regulation.csv"
        write_csv(reg, [REG_HEADER, *([station, "SourceZ", "69", transformer, "69", "14.4", "833", alias, "1"]
                                     for transformer, alias in (("AC_T1", "AC1"), ("AC_T2", "AC2")))], "utf-8")
        aliases = self.root / "aliases.csv"
        alias_header = ["Correct Name", "Old_Name", "Alt_Old_Name", "Upline Source"]
        write_csv(aliases, [alias_header, ["Other1", first, "", "Another Station"]], "utf-8")
        args = ("--eqdb-seq", str(eq), "--regulation-csv", str(reg), "--remove-secondary")
        failed, report = self.run_batch(*args, "--alias-csv", str(aliases))
        failed_station = report["stations"][0]
        self.assertEqual(failed.returncode, 1, failed.stderr)
        self.assertEqual(failed_station["failed_stage"], "station-regulation")
        self.assertEqual(failed_station["modifier_stages"], ["rename-feeders"])
        self.assertEqual(failed_station["feeder_rename_counts"], {"feeders": 2, "no_mapping": 2})
        self.assertIn("multi-transformer feeder assignments missing for AC", failed.stderr)
        with (self.output / "batch-issues.csv").open(encoding="utf-8-sig", newline="") as stream:
            warnings = [row["detail"] for row in csv.DictReader(stream) if row["severity"] == "warning"]
        self.assertTrue(any("feeder alias 'AC1' matches 0 bays" in detail and f"'AC' ({first})" in detail
                            for detail in warnings))
        self.assertFalse((self.output / "stations" / station).exists())

        write_csv(aliases, [alias_header, ["AC1", first, "", station], ["AC2", "", second, station],
                            ["Other1", first, "", "Another Station"]], "utf-8")
        self.output = self.root / "corrected"
        passed, report = self.run_batch(*args, "--alias-csv", str(aliases))
        self.assertEqual(passed.returncode, 0, passed.stderr)
        self.assertEqual(report["stations"][0]["modifier_stages"],
                         ["rename-feeders", "station-regulation", "remove-secondary"])
        folder = self.output / "stations" / station
        final = {row[0]: row for row in rows(folder / f"{station}.std")}
        self.assertEqual((final[first][19], final[first][3]), ("AC1", "AC_T1_LTC"))
        self.assertEqual((final[second][19], final[second][3]), ("AC2", "AC_T2_LTC"))
        for feeder in (first, second):
            self.assertEqual(final[feeder][50], final[final[feeder][3]][49])
        stages = json.loads((folder / f"{station}.batch-modifiers.json").read_text(encoding="utf-8"))
        self.assertEqual([row["matched_by"] for row in stages["rename-feeders"]["changes"]],
                         ["element_name", "element_name"])

    def test_missing_configured_bay_warns_and_present_bays_still_regulate(self):
        bays = {"BU1": "rclsr_167169843", "BU2": "rclsr_167169868", "BU4": "rclsr_167169858",
                "BU5": "rclsr_167169848", "BU6": "rclsr_167169853", "BU7": "rclsr_167169838",
                "BU8": "rclsr_167169873"}
        phases = "".join(f"<recloser><phase>{phase}</phase><position>NC</position></recloser>" for phase in "ABC")
        devices = "".join(f"""<overcurrentDeviceBank objectID="{name}">
            <sectionID>{name}</sectionID><parentSectionID name="sbstn_Bushnell"/>
            <phaseCode>ABC</phaseCode><extensions><isFeeder>1</isFeeder></extensions>
            <facilityID>{alias}</facilityID>{LOCATION}
            <mspOverCurrentDeviceList>{phases}</mspOverCurrentDeviceList>
            </overcurrentDeviceBank>""" for alias, name in bays.items())
        self.station("Bushnell", extra=devices)
        eq = self.root / "base.seq"
        write_csv(eq, [SEQ_HEADER, zsm("SourceZ"), type5("BU_T1"), type5("BU_T2"),
                       ["833", "6", "578", "600", ".1", ".1", ".00625", ".02"]], "cp1252")
        reg = self.root / "regulation.csv"
        write_csv(reg, [REG_HEADER, ["Bushnell", "SourceZ", "69", "BU_T1", "69", "14.4", "833", "BU1,BU2,BU3,BU4", "1"],
                        ["Bushnell", "SourceZ", "69", "BU_T2", "69", "14.4", "833", "BU5,BU6,BU7,BU8", "1"]], "utf-8")
        args = ("--eqdb-seq", str(eq), "--regulation-csv", str(reg), "--assemble")
        result, report = self.run_batch(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertGreaterEqual(report["issue_totals"]["warning"], 1)
        self.assertEqual(report["assembly"]["result"], "assembled")
        final = {row[0]: row for row in rows(self.output / "stations/Bushnell/Bushnell.std")}
        for alias, name in bays.items():
            regulator = "BU_T1_LTC" if alias in {"BU1", "BU2", "BU4"} else "BU_T2_LTC"
            self.assertEqual((final[name][3], final[name][50]), (regulator, final[regulator][49]))
        with (self.output / "batch-issues.csv").open(encoding="utf-8-sig", newline="") as stream:
            warning, = [row for row in csv.DictReader(stream) if row["code"] == "feeder_bay_missing"]
        self.assertEqual(warning["severity"], "warning")
        self.assertEqual((warning["code"], warning["element"]), ("feeder_bay_missing", "BU_T1"))
        self.assertIn("feeder alias 'BU3' matches 0 bays", warning["detail"])

        self.station("Bushnell", extra=devices.replace("<facilityID>BU6</facilityID>", "<facilityID>BU5</facilityID>"))
        self.output = self.root / "duplicated_bay"
        result, report = self.run_batch(*args)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("feeder alias 'BU5' matches 2 bays", result.stderr)
        self.assertEqual(report["assembly"]["result"], "held")

    def test_actual_guids_replace_only_generated_peers(self):
        self.station("East", switch("East", "Tie1", "A"))
        self.station("West", switch("West", "Tie1", "B"))
        eq = self.root / "base.seq"
        eq.write_text("MILSOFT STD WM ASCII, EQUIPMENT ,001\nSourceZ,3,100\n")
        result, report = self.run_batch("--eqdb-seq", str(eq), "--strict", "--assemble")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(report["switch_counts"], {"verified_interstation": 1})
        self.assertEqual(report["assembly"]["synthetic_sides_replaced"], 2)
        system = {row[0]: row for row in rows(self.output / "system/System.std")}
        self.assertEqual(set(system), {"East", "West", "Tie1-A", "Tie1-B"})
        for name, parent, peer in (("Tie1-A", "East", "Tie1-B"), ("Tie1-B", "West", "Tie1-A")):
            row = system[name]
            self.assertEqual(row[3], parent)
            self.assertEqual(row[50], system[parent][49])
            self.assertEqual(row[8], "O")
            self.assertEqual(row[10], peer)
            self.assertEqual(row[48], system[peer][49])
            original = {r[0]: r for r in rows(self.output / f"stations/{parent}/{parent}.std")}
            self.assertNotEqual(original[name][48], row[48])

    def test_missing_real_side_holds_system(self):
        self.station("East", switch("East", "Tie1", "A"))
        self.station("West")
        result, report = self.run_batch("--assemble")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(report["switch_counts"], {"missing_real_side": 1})
        self.assertEqual(report["switch_audit"][0]["side"]["xml_partner_refs"], ["Tie1-B"])
        self.assertEqual(report["assembly"]["result"], "held")
        self.assertTrue((self.output / "stations/East/East.std").is_file())
        self.assertFalse((self.output / "system").exists())

    def test_integration_keeps_only_verified_open_placeholders_on_request(self):
        source = self.station("East", switch("East", "Tie1", "A"))
        result, report = self.run_batch()
        self.assertEqual(result.returncode, 1, result.stderr)
        source.unlink()
        station_file = self.output / "stations/East/East.std"
        original = station_file.read_bytes()
        strict, report, destination = self.integrate(name="strict")
        self.assertEqual(strict.returncode, 1, strict.stderr)
        self.assertEqual(report["switch_blocking_findings"], 1)
        self.assertFalse((destination / "system").exists())
        review, report, destination = self.integrate("--allow-unmatched-open")
        self.assertEqual(review.returncode, 0, review.stderr)
        self.assertEqual(report["switch_blocking_findings"], 0)
        self.assertEqual(report["assembly"]["unmatched_open_placeholders"], 1)
        findings = report["switch_audit"]
        self.assertEqual(findings[0]["disposition"], "kept_open_placeholder")
        system = {row[0]: row for row in rows(destination / "system/System.std")}
        a, b = system["Tie1-A"], system["Tie1-B"]
        self.assertEqual((a[3], b[3], a[8], b[8]), ("East", "ROOT", "O", "O"))
        self.assertEqual((a[10], b[10], a[48], b[48]), (b[0], a[0], b[49], a[49]))
        self.assertEqual(station_file.read_bytes(), original)
        with station_file.open(encoding="cp1252", newline="") as stream:
            modified = list(csv.reader(stream))
        next(row for row in modified[1:] if row[0] == "Tie1-B")[8] = "C"
        write_csv(station_file, modified, "cp1252")
        unsafe, report, destination = self.integrate("--allow-unmatched-open", name="unsafe")
        self.assertEqual(unsafe.returncode, 1, unsafe.stderr)
        self.assertEqual(report["switch_blocking_findings"], 1)
        self.assertFalse((destination / "system").exists())

    def test_phase_conflict_holds_system(self):
        self.station("East", switch("East", "Tie1", "A"))
        self.station("West", switch("West", "Tie1", "B", "AB"))
        result, report = self.run_batch("--assemble")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(report["switch_counts"], {"pair_conflict": 1})
        self.assertIn("Phase codes are invalid or disagree.", report["switch_audit"][0]["issues"])
        self.assertFalse((self.output / "system").exists())
        integrated, report, destination = self.integrate("--allow-unmatched-open")
        self.assertEqual(integrated.returncode, 1, integrated.stderr)
        self.assertEqual(report["switch_blocking_findings"], 1)
        self.assertFalse((destination / "system").exists())

    def test_integration_pairs_real_open_sides_with_an_explicitly_disconnected_side(self):
        self.station("East", switch("East", "3676", "A"))
        self.station("West", switch("West", "3676", "B").replace('name="sbstn_West"', 'name="ROOT"'))
        strict, manifest = self.run_batch("--assemble")
        self.assertEqual(strict.returncode, 1, strict.stderr)
        finding, = manifest["switch_audit"]
        self.assertEqual(finding["result"], "pair_conflict")
        self.assertEqual(finding["peer"]["upstream_sources"], [""])
        result, manifest, destination = self.integrate("--allow-disconnected-open")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(manifest["switch_counts"], {"verified_interstation_disconnected": 1})
        self.assertEqual(manifest["assembly"]["open_pairs_with_disconnected_side"], 1)
        self.assertEqual(manifest["assembly"]["synthetic_sides_replaced"], 2)
        system = {row[0]: row for row in rows(destination / "system/System.std")}
        a, b = system["3676-A"], system["3676-B"]
        self.assertEqual((a[3], b[3], a[8], b[8]), ("East", "ROOT", "O", "O"))
        self.assertEqual((a[10], b[10], a[48], b[48]), (b[0], a[0], b[49], a[49]))
        for station, side in (("East", a), ("West", b)):
            original = {row[0]: row for row in rows(self.output / f"stations/{station}/{station}.std")}
            self.assertEqual(side[50], original[side[0]][50])

    def test_disconnected_open_option_keeps_other_pair_conflicts_blocking(self):
        self.station("East", switch("East", "Tie1", "A"))
        self.station("West", switch("West", "Tie1", "B", "AB").replace('name="sbstn_West"', 'name="ROOT"'))
        result, report = self.run_batch("--assemble", "--allow-unmatched-open", "--allow-disconnected-open")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(report["switch_counts"], {"pair_conflict": 1})
        self.assertEqual(report["switch_blocking_findings"], 1)
        self.assertFalse((self.output / "system").exists())

    def test_ambiguous_real_side_is_reported(self):
        self.station("East", switch("East", "Tie1", "A"))
        self.station("West", switch("West", "Tie1", "B"))
        self.station("North", switch("North", "Tie1", "B"))
        result, report = self.run_batch("--assemble")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(report["switch_counts"], {"ambiguous_partner": 1, "nonreciprocal": 2, "duplicate_real_side": 1})
        self.assertFalse((self.output / "system").exists())

    def duplicate_switch_stations(self, ww_downline_parent):
        for station, span in (("WW", "pcond_507341542"), ("LP", "pcond_LP")):
            line = (test_adapter.LINE.replace("wire-1", span).replace("Span", span)
                    .replace('noun="SourceSection" objectID="Station"', f'name="sbstn_{station}"')
                    .replace("<X>0</X><Y>0</Y>", "<X>10</X><Y>20</Y>"))
            copies = [switch("GIS", "5324", side, "AC")
                      .replace('name="sbstn_GIS"', f'name="{parent}"')
                      .replace(LOCATION, LOCATION.replace("<Y>20</Y>", "<Y>0</Y>"))
                      .replace("<phaseCode>", "<facilityID>5324</facilityID><phaseCode>")
                      for side, parent in (("A", span), ("B", "ROOT"))]
            extra = line
            if station == "WW":
                extra += test_adapter.AdapterTests.phase_node(
                    "WW-branch", "AC", f'<parentSectionID objectID="5324-{ww_downline_parent}"/>')
            self.station(station, *copies, extra=extra)

    def test_repair_duplicate_open_sides_during_saved_integration(self):
        self.duplicate_switch_stations("A")
        result, report = self.run_batch()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(report["switch_counts"].get("duplicate_real_side"), 2)
        original = self.output / "stations/WW/WW.std"
        original_bytes = original.read_bytes()
        original_b = next(row for row in rows(original) if row[0] == "5324-B")
        result, report, destination = self.integrate("--repair-duplicate-switch-sides")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(report["switch_blocking_findings"], 0)
        self.assertEqual(report["assembly"]["duplicate_switch_pairs_repaired"], 1)
        self.assertEqual(report["assembly"]["synthetic_sides_replaced"], 0)
        finding, = report["switch_audit"]
        self.assertEqual(finding["peer"]["std_name"], "5324-A")
        self.assertEqual(finding["integrated_peer"]["std_name"], "5324-B")
        self.assertEqual(finding["disposition"], "repaired_duplicate_switch_side")
        system = {row[0]: row for row in rows(destination / "system/System.std")}
        a, b = system["5324-A"], system["5324-B"]
        self.assertEqual((a[3], b[3], a[8], b[8]), ("pcond_LP", "pcond_507341542", "O", "O"))
        self.assertEqual((a[10], b[10], a[48], b[48]), (b[0], a[0], b[49], a[49]))
        self.assertEqual(b[49], original_b[49])
        self.assertEqual((system["WW-branch"][3], system["WW-branch"][50]), (b[0], b[49]))
        self.assertEqual(original.read_bytes(), original_bytes)

    def test_duplicate_open_side_repair_holds_if_a_copy_has_dependents(self):
        self.duplicate_switch_stations("B")
        result, report = self.run_batch("--assemble", "--repair-duplicate-switch-sides")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(report["switch_counts"].get("duplicate_real_side"), 2)
        self.assertEqual(report["assembly"]["result"], "held")
        self.assertTrue((self.output / "stations" / "WW" / "WW.std").is_file())
        self.assertFalse((self.output / "diagnostics" / "system_draft").exists())
        self.assertFalse((self.output / "system").exists())
        self.assertFalse((self.output / "system").exists())

    def test_saved_integration_omits_inactive_duplicate_consumer(self):
        for station in ("LI", "WE"):
            consumer = (test_adapter.CONSUMER.replace("Customer", "12345678")
                        .replace('objectID="meter"', 'objectID="12345678"')
                        .replace('name="Span"', f'name="sbstn_{station}"'))
            self.station(station, extra=consumer)
        result, report = self.run_batch("--assemble")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("Duplicate STD name/GUID for '12345678'", report["assembly"]["reason"])
        original = self.output / "stations/LI/LI.std"
        legacy = windmil_batch.modify.records(original, "cp1252")
        inactive = next(row for row in legacy[1:] if row[0] == "12345678")
        inactive[3] = "unresolved_parent"
        inactive[22] = "0"
        write_csv(original, legacy, "cp1252")
        legacy_bytes = original.read_bytes()
        result, report, destination = self.integrate()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(report["assembly"]["inactive_consumers_omitted"], 1)
        consumer, = [row for row in rows(destination / "system/System.std") if row[1] == "13"]
        self.assertEqual(consumer[:4], ["12345678", "13", "3", "WE"])
        self.assertEqual(consumer[22], "1")
        self.assertEqual(original.read_bytes(), legacy_bytes)

    def test_saved_integration_preserves_inactive_parents_of_federal_switch_conductor(self):
        self.station("CO", switch("CO", "3676", "B").replace('name="sbstn_CO"', 'name="ROOT"'))
        upstream = (test_adapter.CONSUMER.replace("Customer", "upstream-service")
                    .replace('objectID="meter"', 'objectID="upstream-service"')
                    .replace('name="Span"', 'name="sbstn_FE"').replace(">C<", ">ABC<"))
        service = upstream.replace("upstream-service", "80101115").replace('name="sbstn_FE"', 'name="upstream-service"')
        line = (test_adapter.LINE.replace("Span", "pcond_415696525").replace(">CA<", ">ABC<").replace(">AC<", ">ABC<")
                .replace('noun="SourceSection" objectID="Station"', 'name="80101115"'))
        self.station("FE", switch("FE", "3676", "A").replace('name="sbstn_FE"', 'name="pcond_415696525"'),
                     extra=upstream + service + line)
        converted, _ = self.run_batch("--allow-disconnected-open", "--assemble")
        self.assertEqual(converted.returncode, 0, converted.stderr)
        saved = self.output / "stations/FE/FE.std"
        legacy = windmil_batch.modify.records(saved, "cp1252")
        for row in legacy:
            if row[0] in {"80101115", "upstream-service"}:
                row[22] = "0"
        write_csv(saved, legacy, "cp1252")
        legacy_bytes = saved.read_bytes()
        result, report, destination = self.integrate("--allow-disconnected-open")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(report["switch_counts"], {"verified_interstation_disconnected": 1})
        self.assertEqual(report["assembly"]["inactive_consumers_retained"], 2)
        system = {row[0]: row for row in rows(destination / "system/System.std")}
        self.assertEqual((system["80101115"][3], system["80101115"][22]), ("upstream-service", "0"))
        self.assertEqual((system["pcond_415696525"][3], system["pcond_415696525"][50]),
                         ("80101115", system["80101115"][49]))
        self.assertEqual((system["3676-A"][8], system["3676-B"][8]), ("O", "O"))
        self.assertEqual(saved.read_bytes(), legacy_bytes)

    def test_fifty_station_batch(self):
        total = 50
        for index in range(total):
            name = f"S{index:02d}"
            sides = []
            if index:
                sides.append(switch(name, f"T{index - 1:02d}", "B"))
            if index < total - 1:
                sides.append(switch(name, f"T{index:02d}", "A"))
            self.station(name, *sides)
        result, report = self.run_batch("--assemble")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(report["stations"]), total)
        self.assertEqual(report["switch_counts"], {"verified_interstation": total - 1})
        self.assertEqual(report["assembly"]["synthetic_sides_replaced"], 2 * (total - 1))
        self.assertEqual(report["assembly"]["elements"], 3 * total - 2)
        for path in self.inputs.glob("*.xml"):
            path.unlink()
        integrated, reused, destination = self.integrate()
        self.assertEqual(integrated.returncode, 0, integrated.stderr)
        self.assertEqual({station["result"] for station in reused["stations"]}, {"reused"})
        self.assertEqual(reused["assembly"], report["assembly"])
        for extension in ("std", "mpt", "seq", "gps"):
            file = f"System.{extension}"
            self.assertEqual((destination / "system" / file).read_bytes(),
                             (self.output / "system" / file).read_bytes())

    def test_batch_publishes_modified_stations_and_system_when_renames_are_denied(self):
        self.station("East", switch("East", "Tie1", "A"))
        self.station("West", switch("West", "Tie1", "B"))
        error = PermissionError("Access is denied")
        error.winerror = 5
        with patch.object(Path, "rename", side_effect=error) as rename:
            status = windmil_batch.main([
                str(self.inputs), "--remove-secondary", "--assemble", "-o", str(self.output),
            ])
            rename.assert_not_called()
        self.assertEqual(status, 0)
        report = json.loads((self.output / "batch-report.json").read_text(encoding="utf-8"))
        self.assertEqual(report["station_errors"], 0)
        self.assertEqual(report["assembly"]["result"], "assembled")
        for station in ("East", "West"):
            station_dir = self.output / "stations" / station
            self.assertEqual({path.name for path in station_dir.iterdir()}, {
                f"{station}.{extension}" for extension in
                ("std", "mpt", "seq", "gps", "conversion.json", "batch-modifiers.json")
            })
        self.assertTrue((self.output / "system" / "System.std").exists())
        self.assertFalse(any(path.name.startswith((".station-", ".assembly-")) for path in self.output.iterdir()))

    def test_tie_upline_source_follows_active_phases_at_multi_parent_node(self):
        additional_source = ("<substation><sectionID>sbstn_other</sectionID><name>Other</name>"
                             "<phaseCode>ABC</phaseCode><nomVolts>14.4</nomVolts>"
                             + LOCATION + "</substation>")
        node_ab = ("<fakeNodeSection><sectionID>BranchAB</sectionID><phaseCode>AB</phaseCode>"
                   '<parentSectionID name="sbstn_East"/>' + LOCATION + "</fakeNodeSection>")
        node_c = ("<fakeNodeSection><sectionID>BranchC</sectionID><phaseCode>C</phaseCode>"
                  '<parentSectionID name="sbstn_other"/>' + LOCATION + "</fakeNodeSection>")
        junction = ("<fakeNodeSection><sectionID>PhaseMerge</sectionID><phaseCode>ABC</phaseCode>"
                    '<parentSectionID name="BranchAB"/><parentSectionID name="BranchC"/>'
                    + LOCATION + "</fakeNodeSection>")
        east = switch("East", "Tie1", "A", "AB").replace('name="sbstn_East"', 'name="PhaseMerge"')
        self.station("East", east, extra=additional_source + node_ab + node_c + junction)
        self.station("West", switch("West", "Tie1", "B", "AB"))
        result, report = self.run_batch("--assemble")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(report["switch_counts"], {"verified_interstation": 1})
        self.assertEqual(report["switch_audit"][0]["side"]["upstream_sources"], ["East"])
        system = {row[0]: row for row in rows(self.output / "system/System.std")}
        self.assertEqual(system["PhaseMerge"][27:31], ["BranchAB", "BranchAB", "BranchC", "1"])
        self.assertEqual(system["Tie1-A"][3], "PhaseMerge")

    def test_batch_converts_ambiguous_merge_with_ordered_slots(self):
        left, right, merge = "pcond_122288927", "pcond_507201067", "MP_pcond_3515544"
        node = test_adapter.AdapterTests.phase_node
        left_xml, right_xml = (node(parent, "ABC", '<parentSectionID name="sbstn_DE"/>')
                               for parent in (left, right))
        refs = "".join(f'<parentSectionID name="{parent}"/>' for parent in (left, left, right))
        self.station("DE", extra=left_xml + right_xml + node(merge, "BCA", refs))
        result, report = self.run_batch()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(report["stations"][0]["conversion_issue_counts"]["multi_parent_phase_order"], 1)
        std = {row[0]: row for row in rows(self.output / "stations/DE/DE.std")}
        self.assertEqual(std[merge][27:31], [right, left, left, "1"])

    def test_collects_independent_conversion_errors_and_keeps_good_stations(self):
        node = test_adapter.AdapterTests.phase_node
        ordinary_parent = '<parentSectionID name="sbstn_Bad"/>'
        ambiguous_parents = '<parentSectionID name="Left"/><parentSectionID name="Right"/>'
        bad_switch = switch("Bad", "Tie", "A").replace("<position>NO", "<position>NC")
        bad = self.station("Bad", bad_switch, extra=(
            node("Left", "ABC", ordinary_parent) + node("Right", "ABC", ordinary_parent)
            + node("Merge", "ABC", ambiguous_parents)
            + node("BrokenLink", "A", '<parentSectionID name="Missing"/>')
            + node("BrokenGeometry", "A", ordinary_parent).replace("<X>0</X>", "<X>bad</X>")
            + node("BrokenFields", "A", ordinary_parent + "<ldPoint>bad</ldPoint>")
        ))
        malformed = self.inputs / "Malformed.xml"
        malformed.write_text("<MultiSpeak>", encoding="utf-8")
        good = self.station("West", extra=node("WestBus", "ABC", '<parentSectionID name="sbstn_West"/>'))
        result, report = self.run_batch("--assemble")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(report["station_errors"], 2)
        self.assertEqual(report["assembly"]["result"], "held")
        self.assertFalse((self.output / "system").exists())
        self.assertTrue((self.output / f"stations/{good.stem}/{good.stem}.std").exists())
        self.assertFalse((self.output / f"stations/{bad.stem}").exists())
        failed = report["stations"][0]
        diagnostic = json.loads((self.output / failed["conversion_report"]).read_bytes())
        self.assertEqual(diagnostic["std_elements"], 0)
        self.assertEqual(diagnostic["result"], "rejected")
        self.assertEqual(report["issue_totals"]["error"], 5)
        with (self.output / report["issue_file"]).open(encoding="utf-8-sig", newline="") as stream:
            issues = list(csv.DictReader(stream))
        failures = [row for row in issues if row["severity"] == "error"]
        self.assertEqual({(row["element"], row["stage"]) for row in failures}, {
            ("switch-section-Bad-Tie-A", "switch"), ("BrokenLink", "parent-links"),
            ("BrokenGeometry", "geometry"), ("BrokenFields", "std-fields"), ("", "xml"),
        })
        self.assertEqual([row["phase"] for row in issues if row["element"] == "Merge"
                          and row["code"] == "ambiguous_phase_parent" and row["severity"] == "warning"], list("ABC"))

    def test_defers_missing_parents_and_assembles_only_exact_phase_compatible_open_matches(self):
        node = test_adapter.AdapterTests.phase_node
        west_root = '<parentSectionID name="sbstn_West"/>'
        shared = '<parentSectionID noun="fakeNodeSection" name="span" objectID="span_B"/>'
        self.station("East", extra=(node("Branch", "B", shared) + node("WrongPhase", "A", shared)
                                    + node("Missing", "B", shared.replace("span_B", "span_C"))
                                    + node("Downline", "B", '<parentSectionID name="Branch"/>')))
        parent = node("RemoteSpan", "B", west_root).replace('objectID="RemoteSpan"', 'objectID="span_B"')
        self.station("West", extra=parent + node("span", "ABC", west_root))
        result, report = self.run_batch("--defer-missing-parents", "--assemble")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(report["deferred_parent_counts"], {"matched_open_tie": 1, "left_disconnected": 2})
        self.assertEqual(report["assembly"]["deferred_open_ties"], 1)
        findings = {item["element"]: item for item in report["deferred_parents"]}
        self.assertEqual(findings["Missing"]["reason"], "parent_not_found")
        self.assertEqual(findings["WrongPhase"]["reason"], "parent_phase_mismatch")
        a_name, b_name = (findings["Branch"][field] for field in ("switch_a", "switch_b"))
        system = {row[0]: row for row in rows(self.output / "system/System.std")}
        a, b = system[a_name], system[b_name]
        self.assertEqual((a[1:4], b[1:4]), (["6", "2", "RemoteSpan"], ["6", "2", "ROOT"]))
        self.assertEqual((a[8], b[8]), ("O", "O"))
        self.assertEqual((a[10], a[48], b[10], b[48]), (b_name, b[49], a_name, a[49]))
        self.assertEqual(a[50], system["RemoteSpan"][49])
        self.assertEqual((system["Branch"][3], system["Branch"][50]), (b_name, b[49]))
        self.assertEqual(system["Downline"][50], system["Branch"][49])
        self.assertEqual(system["Missing"][3], "ROOT")
        self.assertEqual(system["WrongPhase"][3], "ROOT")
        local = {row[0]: row for row in rows(self.output / "stations/East/East.std")}
        self.assertEqual(local["Branch"][3], "ROOT")
        for path in self.inputs.glob("*.xml"):
            path.unlink()
        # Reuse the format saved by a conversion run that hadn't published a system.
        manifest = self.output / "batch-report.json"
        for item in report["deferred_parents"]:
            if item["action"] == "matched_open_tie":
                item["action"] = "match_pending_assembly"
        manifest.write_text(json.dumps(report), encoding="utf-8")
        integrated, report, destination = self.integrate()
        self.assertEqual(integrated.returncode, 0, integrated.stderr)
        self.assertEqual(report["assembly"]["deferred_open_ties"], 1)
        self.assertEqual(report["deferred_parent_counts"], {"matched_open_tie": 1, "left_disconnected": 2})
        self.assertEqual((destination / "system/System.std").read_bytes(),
                         (self.output / "system/System.std").read_bytes())

    def test_phase_warnings_allow_station_and_combined_exports_with_partial_node(self):
        node = test_adapter.AdapterTests.phase_node
        self.station("East", extra=(node("Left", "A", '<parentSectionID name="sbstn_East"/>')
                                    + node("Right", "B", '<parentSectionID name="sbstn_East"/>')
                                    + node("Merge", "ABC", '<parentSectionID name="Left"/>'
                                           '<parentSectionID name="Right"/>')))
        self.station("West")
        result, report = self.run_batch("--assemble")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(report["assembly"]["result"], "assembled")
        self.assertEqual(report["station_skipped"], 1)
        self.assertFalse((self.output / "stations/West").exists())
        self.assertGreater(report["issue_totals"]["warning"], 0)
        combined = {row[0]: row for row in rows(self.output / "system/System.std")}
        self.assertEqual(combined["Merge"][27:31], ["Left", "Right", "", "1"])
        with (self.output / "batch-issues.csv").open(encoding="utf-8-sig", newline="") as stream:
            self.assertTrue(any((row["element"], row["phase"], row["severity"], row["code"])
                                == ("Merge", "C", "warning", "missing_phase_parent")
                                for row in csv.DictReader(stream)))

    def test_batch_skips_source_and_map_only_input_without_error(self):
        name = self.station("Dixie", extra='<pole objectID="1"/>').stem
        result, report = self.run_batch("--assemble", "--strict")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(report["station_errors"], 0)
        self.assertEqual(report["station_skipped"], 1)
        self.assertEqual(report["assembly"]["result"], "skipped")
        station, = report["stations"]
        self.assertEqual((station["result"], station["reason"]), ("skipped", "no_station_network"))
        self.assertFalse((self.output / "stations" / name).exists())
        diagnostic = json.loads((self.output / station["conversion_report"]).read_bytes())
        self.assertEqual(diagnostic["input_nouns"], {"substation": 1, "pole": 1})


if __name__ == "__main__":
    unittest.main()
