"""Regression checks for the MultiSpeak adapter. Run with python -m unittest -v."""

import csv
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

SCRIPT = Path(__file__).with_name("multispeak_to_windmil.py")

SOURCE = """
<substation objectID="Station">
  <sectionId>Source</sectionId><parentSectionID name="ROOT" objectID="Station"/>
  <phaseCode>ABC</phaseCode><nomVolts>14.4</nomVolts>
  <zMin>Utility Source</zMin><zMax>Utility Source</zMax>
  <mapLocation><coord><X>0</X><Y>0</Y></coord></mapLocation>
</substation>
"""
LINE = """
<ugPrimaryLine objectID="wire-1">
  <sectionID>Span</sectionID><parentSectionID noun="SourceSection" objectID="Station"/>
  <phaseCode>CA</phaseCode><condLength>100</condLength>
  <conductorList><conductor><phase>AC</phase><conductorType>Utility Cable</conductorType></conductor></conductorList>
  <complexLine>
    <coord><X>10</X><Y>0</Y></coord><coord><X>5</X><Y>3</Y></coord><coord><X>0</X><Y>0</Y></coord>
  </complexLine>
</ugPrimaryLine>
"""
SWITCH = """
<switchDeviceBank objectID="tie-A">
  <sectionID>Switch-A</sectionID><parentSectionID name="Span"/>
  <phaseCode>AC</phaseCode><partner objectID="tie-B"/>
  <mspSwitchDeviceList><switch><phase>AC</phase><position>NO</position></switch></mspSwitchDeviceList>
  <mapLocation><coord><X>10</X><Y>0</Y></coord></mapLocation>
</switchDeviceBank>
"""
SWITCH_B = """
<switchDeviceBank objectID="tie-B">
  <sectionID>Switch-B</sectionID><parentSectionID objectID="tie-A"/>
  <phaseCode>AC</phaseCode><partner objectID="tie-A"/>
  <mspSwitchDeviceList><switch><phase>AC</phase><position>NO</position></switch></mspSwitchDeviceList>
  <mapLocation><coord><X>10</X><Y>0</Y></coord></mapLocation>
</switchDeviceBank>
"""
CONSUMER = """
<serviceLocation objectID="meter">
  <sectionID>Customer</sectionID><parentSectionID name="Span"/><phaseCode>C</phaseCode>
  <mapLocation><coord><X>10</X><Y>0</Y></coord></mapLocation>
  <extensions><symbolCoord><X>10</X><Y>2</Y></symbolCoord></extensions>
  <servStatus>1</servStatus><servType>Primary</servType>
</serviceLocation>
"""
DEVICE = """
<overcurrentDeviceBank objectID="FuseBank">
  <sectionID>FuseBank</sectionID><parentSectionID name="Span"/><phaseCode>AC</phaseCode>
  <mspOverCurrentDeviceList>
    <fuse><phase>A</phase><position>NC</position><eaEquipment>40-Positrol Standard Fuse</eaEquipment></fuse>
    <fuse><phase>C</phase><position>NO</position><eaEquipment>65-Unknown Fuse</eaEquipment></fuse>
  </mspOverCurrentDeviceList>
  <mapLocation><coord><X>10</X><Y>0</Y></coord></mapLocation>
</overcurrentDeviceBank>
"""

SEQ = """MILSOFT STD WM ASCII, EQUIPMENT ,001
Utility Source,3,100
Mapped Cable,2,1,200,0.03
Construction,8,18,48,72
"""


class AdapterTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.seq = self.root / "utility.seq"
        self.seq.write_text(SEQ, encoding="cp1252")
        self.crosswalk = self.root / "crosswalk.csv"
        self.crosswalk.write_text("seq_type,xml_name,seq_name\n2,Utility Cable,Mapped Cable\n", encoding="utf-8")

    def model(self, stem, body, model="Sectional"):
        file = self.root / f"{stem}.xml"
        file.write_text(
            '<?xml version="1.0" encoding="windows-1252"?>\n'
            '<MultiSpeakMsgHeader xmlns="http://www.multispeak.org/Version_3.0" Version="3.0">'
            f'<MultiSpeak documentType="dump" connectivityModel="{model}">'
            f'{body}</MultiSpeak></MultiSpeakMsgHeader>', encoding="cp1252")
        return file

    def convert(self, *inputs, output="out", options=()):
        return subprocess.run([sys.executable, str(SCRIPT), *map(str, inputs), "-o",
                               str(self.root / output), *map(str, options)],
                              text=True, capture_output=True, check=False)

    def records(self, stem, extension, output="out"):
        with (self.root / output / stem / f"{stem}.{extension}").open(encoding="cp1252", newline="") as stream:
            return list(csv.reader(stream))

    def report(self, stem):
        return json.loads((self.root / "out" / stem / f"{stem}.conversion.json").read_text())

    def write_device_catalog(self, same_payload=True):
        rows = list(csv.reader(SEQ.splitlines()))
        first = ["40-Positrol Standard", "10", "5", "40"] + [""] * 45
        rows.append(first + ["{00000001-0000-0000-0000-000000000001}"])
        second = first.copy()
        if not same_payload:
            second[3] = "80"
        rows += [
            ["65-Unknown Fuse", "10", "5", "65"],
            second + ["{00000002-0000-0000-0000-000000000002}"],
            ["40-Positrol Standard", "11", "65-Unknown Fuse", "1"],
            ["40-Positrol Standard", "11", "65-Unknown Fuse", "2"],
        ]
        with self.seq.open("w", encoding="cp1252", newline="") as stream:
            csv.writer(stream, lineterminator="\r\n").writerows(rows)
        return rows

    def test_device_labels_resolve_per_phase_and_repeated_seq_records_are_preserved(self):
        catalog = self.write_device_catalog()
        model = self.model("protection", SOURCE + LINE + DEVICE)
        result = self.convert(model, options=("--strict", "--eqdb-seq", self.seq,
                                             "--equipment-map", self.crosswalk))
        self.assertEqual(result.returncode, 0, result.stderr)
        device = self.records("protection", "std")[-1]
        self.assertEqual(device[:4], ["FuseBank", "10", "5", "Span"])
        self.assertEqual(device[8:14], ["40-Positrol Standard", "", "65-Unknown Fuse", "1", "", "0"])
        self.assertEqual(self.records("protection", "seq"), catalog)
        report = self.report("protection")
        self.assertEqual(report["seq_equipment_records"], len(catalog) - 1)
        methods = {r["xml_name"]: r["match_method"] for r in report["equipment"] if r["seq_type"] == 10}
        self.assertEqual(methods, {"40-Positrol Standard Fuse": "device_label_limit",
                                   "65-Unknown Fuse": "exact"})

    def test_conflicting_device_definitions_are_reported_and_not_assigned(self):
        self.write_device_catalog(same_payload=False)
        model = self.model("ambiguous", SOURCE + LINE + DEVICE)
        result = self.convert(model, options=("--eqdb-seq", self.seq, "--equipment-map", self.crosswalk))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.records("ambiguous", "std")[-1][8:11], ["", "", "65-Unknown Fuse"])
        status = next(r["status"] for r in self.report("ambiguous")["equipment"]
                      if r["xml_name"] == "40-Positrol Standard Fuse")
        self.assertEqual(status, "ambiguous_definition")
        strict = self.convert(model, output="strict", options=("--strict", "--eqdb-seq", self.seq,
                                                              "--equipment-map", self.crosswalk))
        self.assertEqual(strict.returncode, 1)
        self.assertIn("equipment_unresolved", strict.stderr)

    def test_equipment_map_can_resolve_colliding_long_xml_device_names(self):
        self.write_device_catalog()
        different_name = DEVICE.replace("65-Unknown Fuse", "40-Positrol Standard Recloser")
        model = self.model("collision", SOURCE + LINE + different_name)
        options = ("--eqdb-seq", self.seq, "--equipment-map", self.crosswalk)
        result = self.convert(model, options=options)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.records("collision", "std")[-1][8:11], ["", "", ""])
        statuses = {r["status"] for r in self.report("collision")["equipment"] if r["seq_type"] == 10}
        self.assertEqual(statuses, {"ambiguous_device_label"})
        with self.crosswalk.open("a", encoding="utf-8") as stream:
            stream.write("10,40-Positrol Standard Fuse,40-Positrol Standard\n"
                         "10,40-Positrol Standard Recloser,65-Unknown Fuse\n")
        resolved = self.convert(model, output="mapped", options=("--strict", *options))
        self.assertEqual(resolved.returncode, 0, resolved.stderr)
        self.assertEqual(self.records("collision", "std", output="mapped")[-1][8:11],
                         ["40-Positrol Standard", "", "65-Unknown Fuse"])

    def test_section_links_line_orientation_and_equipment_round_trip(self):
        xml = self.model("linked", SOURCE + LINE + CONSUMER)
        result = self.convert(xml, options=("--strict", "--eqdb-seq", self.seq,
                                           "--equipment-map", self.crosswalk, "--coordinate-feet", "3"))
        self.assertEqual(result.returncode, 0, result.stderr)
        _, source, line, consumer = self.records("linked", "std")
        self.assertTrue(all(len(row) == 64 for row in (source, line, consumer)))
        self.assertEqual(line[:4], ["Span", "3", "5", "Source"])
        self.assertEqual(line[5:7], ["10", "0"])
        self.assertEqual(line[8:13], ["Mapped Cable", "", "Mapped Cable", "", "100"])
        self.assertEqual(line[31:33], ["0", "0"])
        self.assertAlmostEqual(float(line[34]), 6 * (34 ** 0.5))
        self.assertEqual(line[50], source[49])
        self.assertEqual(consumer[:4], ["Customer", "13", "3", "Span"])
        self.assertEqual(consumer[5:7], ["10", "2"])
        self.assertEqual(consumer[22:24], ["1", "10"])
        self.assertEqual(consumer[56:58], ["10", "0"])
        self.assertEqual(consumer[50], line[49])
        self.assertEqual(self.records("linked", "mpt"), [["Span", "5", "3", line[49]]])
        self.assertEqual(self.records("linked", "seq"), list(csv.reader(SEQ.splitlines())))
        self.assertEqual(self.report("linked")["issue_counts"]["line_reversed"], 1)
        for ext in ("std", "mpt", "seq"):
            raw = (self.root / "out" / "linked" / f"linked.{ext}").read_bytes()
            self.assertNotIn(b"\n", raw.replace(b"\r\n", b""))

    def test_overhead_neutral_defaults_use_resolved_equipment_and_preserve_xml(self):
        with self.seq.open("a", encoding="cp1252") as stream:
            stream.write("OH Main,1,0,0,0,0,0,Default Neutral\n"
                         "OH Other,1,0,0,0,0,0,Explicit Neutral\n"
                         "OH No Default,1,0,0,0,0,0,NONE\n"
                         "OH Missing,1,0,0,0,0,0,Undefined Neutral\n"
                         "Default Neutral,1\nExplicit Neutral,1\n")
        with self.crosswalk.open("a", encoding="utf-8") as stream:
            stream.write("1,Utility Cable,OH Main\n")
        overhead = LINE.replace("ugPrimaryLine", "ohPrimaryLine")
        conflict = overhead.replace("AC</phase>", "A</phase>").replace(
            "</conductorList>", "<conductor><phase>C</phase>"
            "<conductorType>OH Other</conductorType></conductor></conductorList>")
        for label, line, expected in (
            ("fallback", overhead, ["Default Neutral", "1"]),
            ("explicit", overhead.replace("<condLength>", "<condN>Explicit Neutral</condN><condLength>"),
             ["Explicit Neutral", "1"]),
            ("explicit_none", overhead.replace("<condLength>", "<condN>NONE</condN><condLength>"),
             ["NONE", ""]),
            ("conflict", conflict, ["", ""]),
            ("no_default", overhead.replace("Utility Cable", "OH No Default"), ["", ""]),
            ("missing_definition", overhead.replace("Utility Cable", "OH Missing"), ["", ""]),
            ("underground", LINE, ["", ""]),
        ):
            with self.subTest(label=label):
                xml = self.model(label, SOURCE + line)
                result = self.convert(xml, output=label, options=("--eqdb-seq", self.seq,
                                                                  "--equipment-map", self.crosswalk))
                self.assertEqual(result.returncode, 0, result.stderr)
                row = self.records(label, "std", output=label)[2]
                self.assertEqual([row[11], row[33]], expected)

    def test_skips_inactive_consumers_before_resolving_duplicate_sections(self):
        active = CONSUMER.replace("Customer", "12345678").replace('objectID="meter"', 'objectID="12345678"')
        inactive = active.replace('name="Span"', 'name="unresolved_parent"').replace(">C<", ">BC<")
        zero = inactive.replace("<servStatus>1", "<servStatus>0")
        false = inactive.replace("<servStatus>1", "<servStatus> False ")
        model = self.model("duplicate_service", SOURCE + LINE + zero + active + false)
        options = ("--strict", "--eqdb-seq", self.seq, "--equipment-map", self.crosswalk)
        result = self.convert(model, options=options)
        self.assertEqual(result.returncode, 0, result.stderr)
        _, source, line, consumer = self.records("duplicate_service", "std")
        self.assertEqual(consumer[:4], ["12345678", "13", "3", "Span"])
        self.assertEqual(consumer[50], line[49])
        report = self.report("duplicate_service")
        self.assertEqual(report["input_nouns"]["servicelocation"], 3)
        self.assertEqual(report["inactive_consumers_skipped"], 2)
        self.assertNotIn("duplicate_conflict", report["issue_counts"])
        self.assertEqual(report["std_type_counts"]["13"], 1)
        conflict = self.model("active_duplicate", SOURCE + LINE + active + active.replace(">C<", ">AC<"))
        rejected = self.convert(conflict, options=options)
        self.assertEqual(rejected.returncode, 1, rejected.stderr)
        self.assertIn("conflicting section IDs: 12345678", rejected.stderr)

    def test_retains_inactive_consumer_needed_as_conductor_parent(self):
        parent = (CONSUMER.replace("Customer", "80101115").replace('name="Span"', 'name="Source"')
                  .replace(">C<", ">AC<").replace("<servStatus>1", "<servStatus>0"))
        unused = parent.replace("80101115", "Unused").replace('objectID="meter"', 'objectID="unused"')
        line = LINE.replace("Span", "pcond_415696525").replace(
            'noun="SourceSection" objectID="Station"', 'noun="serviceLocation" objectID="meter"')
        model = self.model("inactive_parent", SOURCE + parent + unused + line)
        result = self.convert(model, options=("--strict", "--eqdb-seq", self.seq, "--equipment-map", self.crosswalk))
        self.assertEqual(result.returncode, 0, result.stderr)
        _, _, consumer, conductor = self.records("inactive_parent", "std")
        self.assertEqual((consumer[0], consumer[22]), ("80101115", "0"))
        self.assertEqual((conductor[0], conductor[3], conductor[50]),
                         ("pcond_415696525", "80101115", consumer[49]))
        report = self.report("inactive_parent")
        self.assertEqual(report["inactive_consumers_retained"], 1)
        self.assertEqual(report["inactive_consumers_skipped"], 1)

    def test_source_name_option_preserves_guid_and_parent_relationship(self):
        source = SOURCE.replace("</substation>", "<name>Astatula</name></substation>")
        line = LINE.replace("<sectionID>Span</sectionID>",
                            "<sectionID>Span</sectionID><gridLocation>00122021</gridLocation>")
        model = self.model("named", source + line)
        result = self.convert(model)
        self.assertEqual(result.returncode, 0, result.stderr)
        _, default_source, default_line = self.records("named", "std")
        self.assertEqual(default_source[0], "Source")
        self.assertEqual(default_line[3:5], ["Source", "00122021"])
        for option in ("--src-name", "--SRC_NAME"):
            result = self.convert(model, output=option, options=(option,))
            self.assertEqual(result.returncode, 0, result.stderr)
            _, named_source, named_line = self.records("named", "std", output=option)
            self.assertEqual(named_source[0], "Astatula")
            self.assertEqual(named_source[49], default_source[49])
            self.assertEqual(named_line[3:5], ["Astatula", "00122021"])
            self.assertEqual(named_line[50], default_source[49])
        missing = self.model("unnamed", SOURCE + LINE)
        result = self.convert(missing, options=("--src-name",))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.records("unnamed", "std")[1][0], "Source")
        self.assertEqual(self.report("unnamed")["issue_counts"]["source_name_missing"], 1)

    def test_gps_names_types_coordinates_and_guid_stability(self):
        location = "<mapLocation><coord><X>10.25</X><Y>-20.125</Y></coord></mapLocation>"
        points = (
            f'<pole objectID="pole_1"><gridLocation>00122021</gridLocation>{location}</pole>'
            f'<pull_box objectID="pull_box_2"><gridLocation>122022</gridLocation>{location}</pull_box>'
            f'<cabinet objectID="cabinet_3"><gridLocation>122023</gridLocation>{location}</cabinet>'
            f'<genericPointFeature objectID="feature_4"><featureType>Pull Box</featureType>'
            f'<gridLocation>122024</gridLocation>{location}</genericPointFeature>'
            f'<pole objectID="unnamed">{location}</pole>'
            f'<genericPointFeature objectID="unknown"><featureType>Marker</featureType>'
            f'<gridLocation>122025</gridLocation>{location}</genericPointFeature>'
        )
        model = self.model("points", SOURCE + points)
        result = self.convert(model)
        self.assertEqual(result.returncode, 0, result.stderr)
        header, *rows = self.records("points", "gps")
        self.assertEqual([col.strip() for col in header], [
            "Map Point Name", "Map Point Type", "X Coordinate", "Y Coordinate",
            "Map Point GUID", "User Tag", "Substation", "Feeder",
        ])
        self.assertEqual([row[:2] for row in rows], [["00122021", "Pole"], ["122022", "PullBox"],
                                                    ["122023", "Enclosure"], ["122024", "PullBox"]])
        self.assertTrue(all(row[2:4] == ["10.25", "-20.125"] for row in rows))
        self.assertEqual(len({row[4] for row in rows}), 4)
        self.assertEqual(len(self.records("points", "std")), 2)
        report = self.report("points")
        self.assertEqual(report["gps_points"], 4)
        self.assertEqual(report["gps_type_counts"], {"Pole": 1, "PullBox": 2, "Enclosure": 1})
        self.assertEqual(report["issue_counts"]["gps_point_skipped"], 2)
        rerun = self.convert(model, output="rerun", options=("--src-name",))
        self.assertEqual(rerun.returncode, 0, rerun.stderr)
        self.assertEqual(self.records("points", "gps", output="rerun"), [header, *rows])

    def test_open_switch_partners_remain_open_with_no_cross_parent(self):
        single = self.model("single", SOURCE + LINE + SWITCH)
        pair = self.model("pair", SOURCE + LINE + SWITCH + SWITCH_B)
        result = self.convert(single, pair)
        self.assertEqual(result.returncode, 0, result.stderr)
        for stem in ("single", "pair"):
            sides = {row[0]: row for row in self.records(stem, "std")[1:] if row[1] == "6"}
            a, b = sides["Switch-A"], sides["Switch-B"]
            self.assertEqual((a[3], b[3], a[8], b[8]), ("Span", "ROOT", "O", "O"))
            self.assertEqual((a[10], b[10], a[48], b[48]), (b[0], a[0], b[49], a[49]))
            self.assertEqual(len(self.records(stem, "seq")), 1)
        self.assertEqual(self.report("single")["issue_counts"]["switch_partner_created"], 1)
        self.assertEqual(self.report("pair")["issue_counts"]["open_switch_parent_removed"], 1)

    def test_conflicts_require_explicit_draft_policy_and_preserve_diagnostics(self):
        conflict = LINE.replace("<condLength>100", "<condLength>101")
        model = self.model("duplicate", SOURCE + LINE + LINE + conflict)
        result = self.convert(model)
        self.assertEqual(result.returncode, 1)
        self.assertIn("conflicting section IDs", result.stderr)
        self.assertFalse((self.root / "out" / "duplicate").exists())
        result = self.convert(model, options=("--duplicate-policy", "first"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.records("duplicate", "std")[-1][12], "100")
        self.assertEqual(self.report("duplicate")["issue_counts"]["duplicate_conflict"], 1)
        self.assertEqual(self.report("duplicate")["issue_counts"]["duplicate_identical"], 1)
        strict = self.convert(model, output="strict", options=("--duplicate-policy", "first", "--strict"))
        self.assertEqual(strict.returncode, 1)
        self.assertFalse((self.root / "strict" / "duplicate").exists())

    def test_batch_continues_after_bad_input_and_refuses_to_overwrite(self):
        self.model("bad", SOURCE, model="Nodal")
        self.model("good", SOURCE)
        batch = self.convert(self.root)
        self.assertEqual(batch.returncode, 1)
        self.assertIn("connectivityModel", batch.stderr)
        self.assertTrue((self.root / "out" / "good" / "good.std").exists())
        self.assertFalse((self.root / "out" / "bad").exists())
        again = self.convert(self.root / "good.xml")
        self.assertEqual(again.returncode, 1)
        self.assertIn("output exists", again.stderr)

    def test_parent_cycles_and_external_xml_entities_are_rejected(self):
        cycle = self.model("cycle", SOURCE + LINE.replace('objectID="Station"/>', 'name="Another"/>')
                           + LINE.replace('>Span<', '>Another<').replace('objectID="wire-1"', 'objectID="wire-2"')
                           .replace('objectID="Station"/>', 'name="Span"/>') + CONSUMER)
        doctype = self.root / "doctype.xml"
        doctype.write_text('<!DOCTYPE MultiSpeak><MultiSpeak/>')
        result = self.convert(cycle, doctype)
        self.assertEqual(result.returncode, 1)
        self.assertIn("parent cycle", result.stderr)
        self.assertIn("document type", result.stderr)
        diagnostics = self.root / "out" / "diagnostics"
        report = json.loads((diagnostics / "cycle.cycle.conversion.json").read_text(encoding="utf-8"))
        self.assertTrue(report["diagnostic_only"])
        self.assertEqual({issue["std_name"] for issue in report["issues"]}, {"Span", "Another"})
        with (diagnostics / "cycle.cycle.std").open(encoding="cp1252", newline="") as stream:
            reader = csv.reader(stream)
            next(reader)
            self.assertEqual({row[0]: row[3] for row in reader}, {"Span": "Another", "Another": "Span"})
        self.assertTrue((diagnostics / "cycle.cycle.mpt").stat().st_size)
        repair = json.loads((diagnostics / "cycle.repair.conversion.json").read_text(encoding="utf-8"))
        self.assertTrue(repair["diagnostic_only"])
        self.assertEqual(repair["std_elements"], 4)
        with (diagnostics / "cycle.repair.std").open(encoding="cp1252", newline="") as stream:
            reader = csv.reader(stream)
            next(reader)
            self.assertEqual({row[0] for row in reader}, {"Source", "Span", "Another", "Customer"})


    @staticmethod
    def phase_node(name, phase, parents):
        return (f'<fakeNodeSection objectID="{name}"><sectionID>{name}</sectionID>'
                f'<phaseCode>{phase}</phaseCode>{parents}'
                '<mapLocation><coord><X>0</X><Y>0</Y></coord></mapLocation></fakeNodeSection>')

    def test_explicit_multi_parent_node_preserves_phase_names_and_guids(self):
        left = self.phase_node("Left", "AB", '<parentSectionID name="Source"/>')
        right = self.phase_node("Right", "C", '<parentSectionID name="Source"/>')
        merge = self.phase_node("MP_pcond_fixture", "ABC",
                                '<parentSectionID name="Right"/><parentSectionID name="Left"/>')
        model = self.model("mp", SOURCE + merge + right + left)
        result = self.convert(model)
        self.assertEqual(result.returncode, 0, result.stderr)
        records = self.records("mp", "std")[1:]
        self.assertEqual([row[0] for row in records], ["Source", "Right", "Left", "MP_pcond_fixture"])
        by_name = {row[0]: row for row in records}
        node = by_name["MP_pcond_fixture"]
        self.assertEqual(node[1:4], ["8", "7", "ROOT"])
        self.assertEqual(node[27:31], ["Left", "Left", "Right", "1"])
        self.assertEqual(node[33:36], [by_name[name][49] for name in ("Left", "Left", "Right")])
        self.assertEqual(self.report("mp")["multi_parent_nodes"], [
            {"node": "MP_pcond_fixture", "parents": {"A": "Left", "B": "Left", "C": "Right"}}])

    def test_multi_parent_element_inserts_junction_and_preserves_line(self):
        left = self.phase_node("Left", "A", '<parentSectionID name="Source"/>')
        right = self.phase_node("Right", "C", '<parentSectionID name="Source"/>')
        line = LINE.replace('<parentSectionID noun="SourceSection" objectID="Station"/>',
                            '<parentSectionID name="Left"/><parentSectionID name="Right"/>')
        model = self.model("implicit", SOURCE + line + right + left)
        result = self.convert(model)
        self.assertEqual(result.returncode, 0, result.stderr)
        by_name = {row[0]: row for row in self.records("implicit", "std")[1:]}
        junction = by_name["MP_Span"]
        self.assertEqual(junction[27:31], ["Left", "", "Right", "1"])
        self.assertEqual(junction[56:58], ["0", "0"])
        self.assertEqual(by_name["Span"][1:4], ["3", "5", "MP_Span"])
        self.assertEqual(by_name["Span"][50], junction[49])
        self.assertEqual(self.records("implicit", "mpt")[0][0], "Span")

    def test_multi_parent_overlap_missing_phase_and_cycle(self):
        left = self.phase_node("Left", "AB", '<parentSectionID name="Source"/>')
        right = self.phase_node("Right", "BC", '<parentSectionID name="Source"/>')
        links = '<parentSectionID name="Left"/><parentSectionID name="Right"/>'
        ambiguous = self.model("ambiguous_mp", SOURCE + left + right + self.phase_node("MP", "ABC", links))
        result = self.convert(ambiguous)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.records("ambiguous_mp", "std")[-1][27:31], ["Left", "", "Right", "1"])
        issues = [issue for issue in self.report("ambiguous_mp")["issues"]
                  if issue["code"] == "ambiguous_phase_parent"]
        self.assertEqual([(i["element"], i["phase"], i["severity"]) for i in issues], [("MP", "B", "warning")])
        failure = self.convert(ambiguous, output="strict", options=("--strict",))
        self.assertEqual(failure.returncode, 1, failure.stderr)
        self.assertIn("ambiguous_phase_parent", failure.stderr)
        qualified = links.replace('name="Left"', 'name="Left" phaseCode="AB"')
        valid = self.model("qualified_mp", SOURCE + left + right + self.phase_node("MP", "ABC", qualified))
        success = self.convert(valid)
        self.assertEqual(success.returncode, 0, success.stderr)
        self.assertEqual(self.records("qualified_mp", "std")[-1][27:31], ["Left", "Left", "Right", "1"])
        broader = self.phase_node("Left", "ABC", '<parentSectionID name="Source"/>')
        narrow = self.phase_node("Right", "C", '<parentSectionID name="Source"/>')
        unique = self.model("unique_mp", SOURCE + broader + narrow + self.phase_node("MP", "ABC", links))
        success = self.convert(unique)
        self.assertEqual(success.returncode, 0, success.stderr)
        self.assertEqual(self.records("unique_mp", "std")[-1][27:31], ["Left", "Left", "Right", "1"])
        missing = self.model("missing_mp", SOURCE + left + right.replace(">BC<", ">B<")
                             + self.phase_node("MP", "ABC", qualified))
        result = self.convert(missing)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.records("missing_mp", "std")[-1][27:31], ["Left", "Left", "", "1"])
        self.assertIn("missing_phase_parent", self.report("missing_mp")["issue_counts"])
        cycle = self.model("cycle_mp", SOURCE + left + self.phase_node("Right", "C", '<parentSectionID name="MP"/>')
                           + self.phase_node("MP", "ABC", links))
        failure = self.convert(cycle)
        self.assertEqual(failure.returncode, 1)
        self.assertIn("parent cycle", failure.stderr)
        repair_failure = self.convert(cycle, output="repair", options=("--repair-phasing",))
        self.assertEqual(repair_failure.returncode, 1)
        self.assertIn("parent cycle", repair_failure.stderr)

    def test_generated_merge_can_use_verified_child_location(self):
        left = LINE.replace("Span", "Left").replace("wire-1", "Left").replace('>CA<', '>A<').replace('>AC<', '>A<')
        right = (left.replace("Left", "Right").replace('>A<', '>C<').replace('<X>10</X>', '<X>20</X>'))
        load = (CONSUMER.replace('<parentSectionID name="Span"/>',
                                 '<parentSectionID name="Left"/><parentSectionID name="Right"/>')
                .replace('<phaseCode>C', '<phaseCode>AC').replace('<X>10</X>', '<X>0</X>'))
        model = self.model("merge_geometry", SOURCE + left + right + load)
        result = self.convert(model)
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = {row[0]: row for row in self.records("merge_geometry", "std")[1:]}
        self.assertEqual(rows["MP_Customer"][56:58], ["0", "0"])
        self.assertEqual(rows["MP_Customer"][27:31], ["Left", "", "Right", "1"])
        self.assertEqual(rows["Customer"][50], rows["MP_Customer"][49])
        self.assertEqual((rows["Left"][56], rows["Right"][56]), ("10", "20"))
        issues = self.report("merge_geometry")["issues"]
        self.assertIn("phase_parent_endpoint_conflict", {issue["code"] for issue in issues})
        unrelated = self.model("unrelated", SOURCE + left + right + load.replace('<X>0</X>', '<X>99</X>'))
        self.assertIn("phase parents end at different locations", self.convert(unrelated).stderr)

    def test_missing_parent_reports_available_split_records(self):
        sibling = self.phase_node("pcond_1_C", "C", '<parentSectionID name="Source"/>')
        child = self.phase_node("Child", "B", '<parentSectionID name="pcond_1" objectID="pcond_1_B"/>')
        result = self.convert(self.model("split_parent", SOURCE + sibling + child))
        self.assertEqual(result.returncode, 1, result.stderr)
        diagnostic = json.loads((self.root / "out/diagnostics/split_parent.conversion.json").read_bytes())
        issue, = [i for i in diagnostic["issues"] if i["severity"] == "error"]
        self.assertEqual(issue["available_split_records"], {"pcond_1_C": "C"})
        self.assertEqual(issue["parent_references"], ["pcond_1", "pcond_1_B"])
        self.assertEqual(issue["phase"], "B")

    def test_regulator_bank_and_transformer_winding_defaults(self):
        point = '<mapLocation><coord><X>0</X><Y>0</Y></coord></mapLocation>'
        units = ''.join(f'<regulator><phase>{phase}</phase><eaEquipment>328</eaEquipment>'
                        '<vOut>12.5</vOut><kva>328</kva></regulator>' for phase in 'ABC')
        regulator = ('<regulatorBank xmlns:seco="urn:fixture" objectID="rgltr_520178022" seco:operVolt="12.5">'
                     '<sectionID>rgltr_520178022</sectionID><parentSectionID name="Source"/>'
                     '<phaseCode>ABC</phaseCode><gridLocation>269698</gridLocation>' + point +
                     '<regType>1</regType><ctrlPhase>A</ctrlPhase><wdgType>1</wdgType>'
                     f'<regulatorList>{units}</regulatorList></regulatorBank>')
        cases = (
            ('TXABC', 'ABC', '<wdgCode>0</wdgCode>', '1'),
            ('TXA', 'A', '<wdgCode>0</wdgCode>', '1'),
            ('TXMissing', 'ABC', '', '1'),
            ('TXUnknown', 'ABC', '<wdgCode>unknown</wdgCode>', '1'),
            ('TXDelta', 'ABC', '<wdgCode>D-D</wdgCode>', '6'),
        )
        transformers = ''.join(f'<transformerBank><sectionID>{name}</sectionID><phaseCode>{phase}</phaseCode>'
                               f'<parentSectionID name="rgltr_520178022"/>{designation}'
                               '<vInput>12.5</vInput><vOut>0.12</vOut><transDescr>TX_Equipment</transDescr>' + point +
                               '</transformerBank>' for name, phase, designation, _ in cases)
        with self.seq.open('a', encoding='cp1252') as stream:
            stream.write('328,6,328\nTX_Equipment,5,25\n')
        model = self.model("regulator", SOURCE + regulator + transformers)
        result = self.convert(model, options=("--eqdb-seq", self.seq))
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = {row[0]: row for row in self.records("regulator", "std")[1:]}
        bank = rows['rgltr_520178022']
        self.assertEqual(bank[1:5], ['4', '7', 'Source', '269698'])
        self.assertEqual(bank[8:17], ['1', '0', '1', '328', '328', '328', '1', '1', '1'])
        self.assertEqual(bank[35], '1')
        for name, _, _, expected in cases:
            self.assertEqual(rows[name][8], expected, name)
        self.assertEqual(rows['TXABC'][50], bank[49])
        report = self.report('regulator')
        self.assertEqual(report['issue_counts']['transformer_winding_defaulted'], 4)
        self.assertEqual(report['issue_counts']['regulator_setpoint_normalized'], 3)
        self.assertIn(('regulator', '328', 'matched'),
                      {(item['category'], item['xml_name'], item['status']) for item in report['equipment']})

    def test_multi_parent_ordered_phase_slots_are_a_reported_fallback(self):
        left = self.phase_node("Left", "ABC", '<parentSectionID name="Source"/>')
        right = self.phase_node("Right", "ABC", '<parentSectionID name="Source"/>')
        source = SOURCE + left + right
        links = '<parentSectionID name="Left"/><parentSectionID name="Left"/><parentSectionID name="Right"/>'
        model = self.model("phase_slots", source + self.phase_node("MP", "BCA", links))
        options = ("--eqdb-seq", self.seq)
        result = self.convert(model, options=options)
        self.assertEqual(result.returncode, 0, result.stderr)
        std = {row[0]: row for row in self.records("phase_slots", "std")[1:]}
        self.assertEqual(std["MP"][27:31], ["Right", "Left", "Left", "1"])
        self.assertEqual(std["MP"][33:36], [std[name][49] for name in ("Right", "Left", "Left")])
        issue, = self.report("phase_slots")["issues"]
        self.assertEqual((issue["code"], issue["severity"]), ("multi_parent_phase_order", "review"))
        self.assertEqual(issue["phase_parents"], {"A": "Right", "B": "Left", "C": "Left"})
        strict = self.convert(model, output="strict", options=(*options, "--strict"))
        self.assertEqual(strict.returncode, 1, strict.stderr)
        self.assertIn("multi_parent_phase_order", strict.stderr)

        # Repeated entries cannot assign a phase that the chosen parent lacks.
        left_bc = left.replace(">ABC<", ">BC<")
        invalid = self.model("invalid_slots", SOURCE + left_bc + right + self.phase_node("MP", "ABC", links))
        result = self.convert(invalid, options=options)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.records("invalid_slots", "std")[-1][27:31], ["Right", "Left", "Right", "1"])

    def test_repeated_slots_preserve_only_unique_assignments(self):
        node = self.phase_node
        ref = '<parentSectionID name="{}"/>'
        dad = ("pcond_3454786", "pcond_517696265")
        south = ("pcond_110519570", "pcond_135591638", "pcond_509106972")
        merge_da, merge_so = "MP_pcond_3445766", "MP_pcond_159492076"
        parents = "".join(node(name, supply, ref.format("Source"))
                          for name, supply in zip((*dad, *south), ("ABC", "ABC", "AC", "AC", "B")))
        daemon = node(merge_da, "ABCABC", "".join(ref.format(name) for name in (dad[0],) * 3 + (dad[1],) * 3))
        south_refs = (south[0], south[0], south[1], south[1], south[2])
        southern = node(merge_so, "ACACB", "".join(ref.format(name) for name in south_refs))
        child = node("SouthChild", "AB", ref.format(merge_so))
        result = self.convert(self.model("repeat", SOURCE + parents + daemon + southern + child))
        self.assertEqual(result.returncode, 0, result.stderr)
        std = {row[0]: row for row in self.records("repeat", "std")[1:]}
        self.assertEqual(std[merge_da][27:31], ["", "", "", "1"])
        self.assertEqual(std[merge_da][33:36], ["", "", ""])
        self.assertEqual(std[merge_so][27:31], ["", south[2], "", "1"])
        self.assertEqual(std[merge_so][33:36], ["", std[south[2]][49], ""])
        self.assertEqual((std["SouthChild"][3], std["SouthChild"][50]), (merge_so, std[merge_so][49]))
        ambiguities = {(i["element"], i["phase"], i["severity"])
                       for i in self.report("repeat")["issues"] if i["code"] == "ambiguous_phase_parent"}
        self.assertEqual(ambiguities, {(name, phase, "warning") for name, phases in (
            (merge_da, "ABC"), (merge_so, "AC")) for phase in phases})

    def test_missing_and_surplus_transformer_parent_references(self):
        ref = '<parentSectionID name="{}"/>'
        node = self.phase_node
        first, second, missing = "pcond_505627944", "pcond_505628198", "pcond_505627944_1"
        other = ("UnusedB", "UnusedA")
        parents = "".join(node(name, supply, ref.format("Source")) for name, supply in zip(
            (first, second, *other), ("AB", "C", "B", "A")))
        bank = ('<transformerBank objectID="ugtxr_505628040"><sectionID>ugtxr_505628040</sectionID>'
                '<mapLocation><coord><X>0</X><Y>0</Y></coord></mapLocation>'
                '<phaseCode>ABC</phaseCode><wdgCode>Y-Y</wdgCode><vInput>14.4</vInput><vOut>0.277</vOut>'
                '<transformerList><transformer><phase>ABC</phase><eaEquipment>1500_UG</eaEquipment>'
                '</transformer></transformerList>{}</transformerBank>')
        options = ("--eqdb-seq", self.seq)
        stem = "transformer_parents"
        result = self.convert(self.model(stem, SOURCE + parents + bank.format(
            "".join(ref.format(name) for name in (first, second, missing)))), options=options)
        self.assertEqual(result.returncode, 0, result.stderr)
        std = {row[0]: row for row in self.records(stem, "std")[1:]}
        merge = std["MP_ugtxr_505628040"]
        self.assertEqual(merge[27:31], [first, first, second, "1"])
        self.assertEqual(std["ugtxr_505628040"][50], merge[49])
        issue, = [i for i in self.report(stem)["issues"] if i["code"] == "missing_multi_parent_reference"]
        self.assertEqual((issue["parent_references"], issue["severity"]), ([missing], "warning"))

        stem = "surplus_parents"
        result = self.convert(self.model(stem, SOURCE + parents + bank.format(
            "".join(ref.format(name) for name in (first, second, *other)))), options=options)
        self.assertEqual(result.returncode, 0, result.stderr)
        std = {row[0]: row for row in self.records(stem, "std")[1:]}
        self.assertEqual(std["MP_ugtxr_505628040"][27:31], ["", "", second, "1"])

    def test_redundant_node_collapse_rewires_names_guids_and_phase_slots(self):
        ref = '<parentSectionID name="{}"/>'
        node = self.phase_node
        source = ref.format("Source")
        supply = node("Supply", "AB", source)
        redundant = node("Repeated", "AB", ref.format("Supply") * 2)
        chain = node("RepeatedAgain", "AB", ref.format("Repeated") * 2)
        child = node("Branch", "B", ref.format("RepeatedAgain"))
        right = node("Right", "C", source)
        merge = node("Merge", "BC", ref.format("Repeated") + ref.format("Right"))
        missing = node("KeepMissing", "ABC", ref.format("Supply") + ref.format("Missing"))
        stem = "repeated_parent"
        result = self.convert(self.model(stem, SOURCE + merge + child + chain + redundant + supply + right + missing))
        self.assertEqual(result.returncode, 0, result.stderr)
        std = {row[0]: row for row in self.records(stem, "std")[1:]}
        self.assertNotIn("Repeated", std)
        self.assertNotIn("RepeatedAgain", std)
        self.assertEqual((std["Branch"][3], std["Branch"][50]), ("Supply", std["Supply"][49]))
        self.assertEqual(std["Merge"][27:31], ["", "Supply", "Right", "1"])
        self.assertEqual(std["Merge"][33:36], ["", std["Supply"][49], std["Right"][49]])
        self.assertEqual(std["KeepMissing"][27:31], ["Supply", "Supply", "", "1"])
        self.assertEqual(self.report(stem)["issue_counts"]["multi_parent_node_collapsed"], 2)

    def test_repair_phasing_preserves_children_and_reassigns_only_supported_slots(self):
        node = self.phase_node
        source_ref = '<parentSectionID name="Source"/>'
        supply = node("Supply", "AB", source_ref)
        left = node("Left", "A", source_ref)
        limit = node("Limit", "A", '<parentSectionID name="Left"/>')
        span = (LINE.replace('>CA<', '>C<').replace('>AC<', '>C<')
                .replace('noun="SourceSection" objectID="Station"', 'name="Supply"'))
        downstream = node("ChildB", "B", '<parentSectionID name="Span"/>')
        bad = node("StillC", "C", '<parentSectionID name="Limit"/>')
        right = node("Right", "BC", source_ref)
        merge = node("MoveB", "ABC", '<parentSectionID name="Limit" phaseCode="AB"/>'
                     '<parentSectionID name="Right"/>')
        only_b = node("OnlyB", "B", source_ref)
        incomplete = node("KeepGap", "ABC", '<parentSectionID name="Limit"/><parentSectionID name="OnlyB"/>')
        explicit = node("KeepXML", "ABC", '<parentSectionID name="Limit" phaseCode="AC"/>'
                        '<parentSectionID name="OnlyB"/>')
        model = self.model("phase_repairs", SOURCE + supply + span + downstream + left + limit + bad
                           + right + merge + only_b + incomplete + explicit)
        result = self.convert(model, options=("--repair-phasing", "--eqdb-seq", self.seq))
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = {row[0]: row for row in self.records("phase_repairs", "std")[1:]}
        self.assertEqual(rows["Span"][2:4], ["2", "Supply"])
        self.assertEqual(rows["ChildB"][2:4], ["2", "Span"])
        self.assertEqual(rows["StillC"][2:4], ["3", "Limit"])
        self.assertEqual(rows["MoveB"][27:31], ["Limit", "Right", "Right", "1"])
        self.assertEqual(rows["MoveB"][33:36], [rows["Limit"][49], rows["Right"][49], rows["Right"][49]])
        self.assertEqual(rows["KeepGap"][27:31], ["Limit", "OnlyB", "", "1"])
        self.assertEqual(rows["KeepGap"][35], "")
        self.assertEqual(rows["KeepXML"][27:31], ["Limit", "OnlyB", "Limit", "1"])
        self.assertEqual(rows["KeepXML"][35], rows["Limit"][49])
        warnings = {(i["element"], i["code"], i["phase"]) for i in self.report("phase_repairs")["issues"]
                    if i["severity"] == "warning"}
        self.assertIn(("Span", "phase_repaired", "B"), warnings)
        self.assertIn(("Span", "phase_conductor_equipment_omitted", "C"), warnings)
        self.assertIn(("StillC", "parent_phase_mismatch", "C"), warnings)
        self.assertIn(("MoveB", "phase_parent_reassigned", "B"), warnings)
        self.assertIn(("KeepGap", "phase_parent_unresolved", "C"), warnings)
        self.assertIn(("KeepXML", "phase_parent_unresolved", "C"), warnings)
        strict = self.convert(model, output="strict", options=("--repair-phasing", "--strict"))
        self.assertEqual(strict.returncode, 1, strict.stderr)
        self.assertIn("phase_parent_unresolved", strict.stderr)

    def test_inactive_conductor_unit_warns_without_phase_repair(self):
        section = "pcond_510297291"
        line = LINE.replace("Span", section).replace(">CA<", ">C<").replace(">AC<", ">B<")
        model = self.model("inactive_unit", SOURCE + line)
        result = self.convert(model, options=("--eqdb-seq", self.seq))
        self.assertEqual(result.returncode, 0, result.stderr)
        row = self.records("inactive_unit", "std")[-1]
        self.assertEqual(row[:4], [section, "3", "3", "Source"])
        self.assertEqual(row[8:11], ["", "", ""])
        issue, = [i for i in self.report("inactive_unit")["issues"] if i["code"] == "phase_conductor_equipment_omitted"]
        self.assertEqual((issue["severity"], issue["phase"], issue["exported_phase"]), ("warning", "B", "C"))
        self.assertEqual(issue["omitted_equipment"], {"B": ["Utility Cable"]})
        strict = self.convert(model, output="strict", options=("--eqdb-seq", self.seq, "--strict"))
        self.assertEqual(strict.returncode, 1, strict.stderr)
        self.assertIn("phase_conductor_equipment_omitted", strict.stderr)

    def test_missing_fuse_position_exports_open_and_warns(self):
        device = DEVICE.replace('<fuse><phase>C</phase><position>NO</position><eaEquipment>65-Unknown Fuse</eaEquipment></fuse>', '')
        model = self.model("fuse_position", SOURCE + LINE + device)
        result = self.convert(model, options=("--eqdb-seq", self.seq))
        self.assertEqual(result.returncode, 0, result.stderr)
        row = self.records("fuse_position", "std")[-1]
        self.assertEqual(row[11:14], ["1", "", "0"])
        issue, = [i for i in self.report("fuse_position")["issues"] if i["code"] == "overcurrent_position_missing"]
        self.assertEqual((issue["severity"], issue["phase"], issue["opened_phases"]), ("warning", "C", "C"))
        self.assertTrue(any(i["code"] == "missing_equipment_name" and i["phase"] == "C"
                            for i in self.report("fuse_position")["issues"]))
        ganged = self.model("ganged_position", SOURCE + LINE + device.replace(
            "<mspOverCurrentDeviceList>", "<isGanged>1</isGanged><mspOverCurrentDeviceList>"))
        result = self.convert(ganged, options=("--eqdb-seq", self.seq))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.records("ganged_position", "std")[-1][11:14], ["0", "", "0"])

    def test_recovers_malformed_transformer_phase_from_downstream_service(self):
        transformer = ('<transformerBank><sectionID>ohtxr_140441490</sectionID><phaseCode>ADDE</phaseCode>'
                       '<parentSectionID name="Source"/><wdgCode>Y-Y</wdgCode><vInput>14.4</vInput><vOut>0.24</vOut>'
                       '<mapLocation><coord><X>0</X><Y>0</Y></coord></mapLocation></transformerBank>')
        line = LINE.replace('noun="SourceSection" objectID="Station"', 'name="ohtxr_140441490"').replace(
            ">CA<", ">ABC<").replace(">AC<", ">ABC<")
        inactive = (CONSUMER.replace("Customer", "Dormant").replace('objectID="meter"', 'objectID="inactive"')
                    .replace(">C<", ">B<").replace("<servStatus>1", "<servStatus>0"))
        model = self.model("load_phasing", SOURCE + transformer + line + CONSUMER + inactive)
        result = self.convert(model, options=("--eqdb-seq", self.seq))
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = {row[0]: row for row in self.records("load_phasing", "std")[1:]}
        self.assertEqual(rows["ohtxr_140441490"][2], "3")
        self.assertNotIn("Dormant", rows)
        warning, = [i for i in self.report("load_phasing")["issues"] if i["code"] == "invalid_phase"]
        self.assertEqual((warning["severity"], warning["original_phase"], warning["served_phases"]), ("warning", "ADDE", "C"))
        self.assertEqual(warning["phase_evidence"], "downstream service phases")

    def test_drops_self_parent_but_keeps_downline_connection(self):
        line = LINE.replace('noun="SourceSection" objectID="Station"', 'name="Span"')
        model = self.model("self_parent", SOURCE + line + CONSUMER)
        result = self.convert(model, options=("--eqdb-seq", self.seq))
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = {row[0]: row for row in self.records("self_parent", "std")[1:]}
        self.assertEqual(rows["Span"][3], "ROOT")
        self.assertEqual((rows["Customer"][3], rows["Customer"][50]), ("Span", rows["Span"][49]))
        issue, = [i for i in self.report("self_parent")["issues"] if i["code"] == "self_parent"]
        self.assertEqual((issue["severity"], issue["parent_references"]), ("warning", ["Span"]))

    def test_unset_numeric_values_use_preferences_or_flag_zero(self):
        point = '<mapLocation><coord><X>0</X><Y>0</Y></coord></mapLocation>'
        transformer = ('<transformerBank><sectionID>TX</sectionID><phaseCode>ABC</phaseCode>'
                       '<parentSectionID name="Source"/><wdgCode>Y-Y</wdgCode>'
                       '<vInput>unset</vInput><vOut>0.277</vOut><transDescr>Utility Transformer</transDescr>'
                       + point + '</transformerBank>')
        cap = ('<capacitorBank><sectionID>CAP</sectionID><phaseCode>AB</phaseCode>'
               '<parentSectionID name="Source"/><swType>Manual</swType><connectionCd>Wye</connectionCd>'
               '<swStatus>2</swStatus><bankKvar>unset</bankKvar>' + point + '</capacitorBank>')
        model = self.model("defaults", SOURCE + transformer + cap)
        with self.seq.open("a", encoding="cp1252") as stream:
            stream.write("Utility Transformer,5,500\n")
        prefs = self.root / "ModelSettings.wmprefs"
        with closing(sqlite3.connect(prefs)) as connection, connection:
            connection.execute("CREATE TABLE preferences (name, suffix, value)")
            connection.executemany("INSERT INTO preferences VALUES (?, ?, ?)", [
                ("SysData", "MISsystemData_secDef_TranInVoltLtoG", "14.400000"),
                ("SysData", "MISsystemData_secDef_TranPrimaryVoltLtoG", "14.500000"),
                ("SysData", "MISsystemData_secDef_TranOutVoltLtoG", "0.120000"),
                ("SysData", "MISsystemData_secDef_CapKvarPhase", 100),
                ("RunData", "MISsystemData_secDef_CapKvarPhase", 999),
            ])
        original = prefs.read_bytes()
        result = self.convert(model, options=("--eqdb-seq", self.seq, "--wmprefs", prefs, "--strict"))
        self.assertEqual(result.returncode, 0, result.stderr)
        _, _, tx, capacitor = self.records("defaults", "std")
        self.assertEqual([tx[i] for i in (10, 11, 13, 17)], ["14.400000", "14.500000", "0.277", "0.277"])
        self.assertEqual(capacitor[8:11], ["100", "100", ""])
        report = self.report("defaults")
        self.assertEqual(report["wmprefs"], prefs.name)
        self.assertEqual(report["issue_counts"], {"numeric_default_applied": 3})
        self.assertEqual(prefs.read_bytes(), original)

        result = self.convert(model, output="zeros", options=("--eqdb-seq", self.seq))
        self.assertEqual(result.returncode, 0, result.stderr)
        _, _, tx, capacitor = self.records("defaults", "std", output="zeros")
        self.assertEqual(tx[10:12], ["0", "0"])
        self.assertEqual(capacitor[8:11], ["0", "0", ""])
        result = self.convert(model, output="strict", options=("--eqdb-seq", self.seq, "--strict"))
        self.assertEqual(result.returncode, 1)
        self.assertIn("numeric_zero_placeholder", result.stderr)


if __name__ == "__main__":
    unittest.main()
