"""Regression tests for feeder naming, station topology and equipment updates."""

import csv
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from windmil_modify import (EquipmentCatalog, ModifyError, Model, SEQ_HEADER, alias_rows, fields, regulate,
                            publish_model_files, remove_secondary, rename_feeders, stable_guid, station_rows,
                            winding_code, write_csv)

ENCODING = "cp1252"
SCRIPT = Path(__file__).with_name("windmil_modify.py")
REG_HEADER = ["Element Name", "bus id", "Nominal LG Voltage", "xfmr id", "base LG kV", "sec LG kV",
              "ltc_type", "feeders", "winding"]


def element(name, kind, parent=None, **options):
    values = {1: name, 2: kind, 3: "7", 4: parent or "ROOT", 6: "1", 7: "2", 50: stable_guid(name)}
    if parent:
        values[51] = stable_guid(parent)
    values.update({int(k[1:]): v for k, v in options.items()})
    row = [""] * 64
    fields(row, values)
    return row


def type5(name):
    row = [""] * 50
    fields(row, {1: name, 2: "5", 4: "2", 5: "7", 11: "15000", 25: "15000"})
    return row


def zabc(name):
    return [name, "4", "100", "0", "15000", "24.94", "0"] + [
        "0.136", "3.093", "0", "0", "0", "0", "0", "0", "0.136", "3.093",
        "0", "0", "0", "0", "0", "0", "0.136", "3.093", "Station Transformers",
    ]


def zsm(name, r1="1", x1="2"):
    return [name, "3", "40000", "0", "100000", "69", "0",
            "0", "0", "0", "0", "0", "0", r1, x1, "4", "8", "0", "0", r1, x1, "Sources"]


class ModifierTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.std = self.root / "Model.std"
        self.seq = self.root / "Model.seq"
        self.reg = self.root / "reg.csv"
        self.source = element("Astatula", "9", c9="Old", c10="Old", c12="1.05", c15="14.4", c17="W")
        self.one = element("Bus1", "3", "Astatula")
        self.two = element("Bus2", "3", "Astatula")
        self.f1 = element("Bay1", "10", "Bus1", c17="1", c20="AS1")
        self.f2 = element("Bay2", "10", "Bus2", c17="1", c20="AS2")
        self.load = element("Load", "1", "Bay1", c63=stable_guid("Bay1"), c64="AS1")
        self.rows = [self.source, self.one, self.two, self.f1, self.f2, self.load]

    def setup_model(self, rows=None):
        write_csv(self.std, [["MILSOFT STD WM ASCII", "002"], *(self.rows if rows is None else rows)], ENCODING)
        return Model(self.std, ENCODING)

    def test_cli_phase_check_and_single_phase_transformer_repair(self):
        rows = [
            self.source,
            element("PhaseC", "3", "Astatula", c3="3"),
            element("Repairable", "5", "PhaseC", c3="1", c9="1", c25="25_UG"),
            element("WithChild", "5", "PhaseC", c3="1", c9="1", c25="25_UG"),
            element("Child", "1", "WithChild", c3="1"),
            element("OpenBank", "5", "Astatula", c3="7", c9="5", c15="5"),
            element("PhaseNode", "8", c3="5", c28="PhaseC", c30="PhaseC", c31="1"),
            element("OrphanLine", "3", c3="3"),
            element("OrphanPhaseNode", "8", c3="5", c31="1"),
        ]
        self.setup_model(rows)
        original = self.std.read_bytes()
        command = [sys.executable, str(SCRIPT), "check-phasing", str(self.std)]
        check = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(check.returncode, 0, check.stderr)
        report = json.loads(check.stdout)
        self.assertEqual({item["element"] for item in report["findings"]},
                         {"Repairable", "WithChild", "PhaseNode", "OrphanLine", "OrphanPhaseNode"})
        self.assertEqual({item["element"]: item["severity"] for item in report["findings"]
                          if item["code"] == "orphaned_section"},
                         {"OrphanLine": "warning", "OrphanPhaseNode": "warning"})
        self.assertEqual(report["repairs"], [])
        output = self.root / "repaired"
        repair = subprocess.run(command + ["--repair-phasing", "-o", str(output)], capture_output=True, text=True)
        self.assertEqual(repair.returncode, 0, repair.stderr)
        self.assertEqual(self.std.read_bytes(), original)
        result = Model(output / self.std.name, ENCODING)
        row = result.by_name["repairable"]
        self.assertEqual((row[2], row[24:27]), ("3", ["", "", "25_UG"]))
        self.assertEqual(result.by_name["withchild"][2], "1")
        report = json.loads((output / "Model.check-phasing.json").read_text(encoding="utf-8"))
        self.assertEqual([item["element"] for item in report["repairs"]], ["Repairable"])
        self.assertEqual({item["element"] for item in report["disconnections"]}, {"WithChild", "PhaseNode"})
        self.assertEqual(result.by_name["withchild"][3], "ROOT")
        self.assertEqual(result.by_name["child"][3], "WithChild")
        self.assertEqual({item["element"] for item in report["findings"] if item["code"] == "orphaned_section"},
                         {"OrphanLine", "OrphanPhaseNode"})

    def test_consumer_on_grounded_wye_delta_transformer_uses_secondary_pair(self):
        rows = [self.source, element("Delta", "5", "Astatula", c3="7", c9="3"),
                element("MeterA", "13", "Delta", c3="1"),
                element("MeterB", "13", "Delta", c3="2"),
                element("MeterC", "13", "Delta", c3="3"),
                element("Wye", "5", "Astatula", c3="7", c9="1"),
                element("WyeMeter", "13", "Wye", c3="1")]
        self.setup_model(rows)
        output = self.root / "delta_repaired"
        result = subprocess.run([sys.executable, str(SCRIPT), "check-phasing", str(self.std),
                                 "--repair-phasing", "-o", str(output)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        model = Model(output / self.std.name, ENCODING)
        self.assertEqual([model.by_name[name][2] for name in ("metera", "meterb", "meterc", "wyemeter")],
                         ["4", "6", "5", "1"])

    def test_consumer_phase_reduction_respects_downstream_demand(self):
        rows = [self.source,
                element("ParentAB", "1", "Astatula", c3="4"),
                element("Meter", "13", "ParentAB", c3="7"),
                element("ChildAB", "1", "Meter", c3="4"),
                element("UnsafeMeter", "13", "ParentAB", c3="7"),
                element("ChildABC", "1", "UnsafeMeter", c3="7")]
        self.setup_model(rows)
        output = self.root / "consumer_repaired"
        result = subprocess.run([sys.executable, str(SCRIPT), "check-phasing", str(self.std),
                                 "--repair-phasing", "-o", str(output)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        model = Model(output / self.std.name, ENCODING)
        self.assertEqual((model.by_name["meter"][2], model.by_name["meter"][3]), ("4", "ParentAB"))
        self.assertEqual(model.by_name["childab"][3], "Meter")
        self.assertEqual(model.by_name["unsafemeter"][3], "ROOT")
        report = json.loads((output / "Model.check-phasing.json").read_text(encoding="utf-8"))
        self.assertIn("Meter", [entry["element"] for entry in report["repairs"]])

    def test_publish_model_files_retries_windows_access_failure(self):
        source, target = self.root / "staged", self.root / "published"
        source.mkdir()
        (source / "Model.std").write_text("staged model", encoding="utf-8")
        (source / "Model.seq").write_text("equipment", encoding="utf-8")
        access_error = PermissionError("Access is denied")
        access_error.winerror = 5
        copy = shutil.copyfile
        attempts = []

        def first_attempt_denied(path, output):
            attempts.append(output.name)
            if len(attempts) == 1:
                output.write_text("incomplete", encoding="utf-8")
                raise access_error
            return copy(path, output)

        with patch("windmil_modify.shutil.copyfile", first_attempt_denied), patch("windmil_modify.sleep") as wait:
            publish_model_files(source, target)
        wait.assert_called_once_with(0.1)
        self.assertEqual(attempts, ["Model.seq", "Model.seq", "Model.std"])
        self.assertEqual((target / "Model.seq").read_text(encoding="utf-8"), "equipment")
        self.assertEqual((target / "Model.std").read_text(encoding="utf-8"), "staged model")

    def test_publish_model_files_cleans_partial_output_and_preserves_existing_folders(self):
        source, target = self.root / "staged", self.root / "published"
        source.mkdir()
        (source / "Model.gps").write_text("points", encoding="utf-8")
        (source / "Model.std").write_text("model", encoding="utf-8")
        copy = shutil.copyfile
        error = PermissionError("Access is denied")
        error.winerror = 5

        def fail_std(path, output):
            if output.suffix == ".std":
                output.write_text("partial model", encoding="utf-8")
                raise error
            return copy(path, output)

        with patch("windmil_modify.shutil.copyfile", fail_std), patch("windmil_modify.sleep") as wait:
            with self.assertRaises(PermissionError):
                publish_model_files(source, target)
        self.assertEqual(wait.call_count, 4)
        self.assertFalse(target.exists())
        self.assertTrue((source / "Model.std").exists())
        target.mkdir()
        existing = target / "Model.std"
        existing.write_text("existing model", encoding="utf-8")
        with self.assertRaises(FileExistsError):
            publish_model_files(source, target)
        self.assertEqual(existing.read_text(encoding="utf-8"), "existing model")

    def setup_equipment(self, *transformers):
        write_csv(self.seq, [SEQ_HEADER, zsm("Bus_Z"), ["833", "6", "578", "600", ".1", ".1", ".00625", ".02", ""],
                             *transformers], ENCODING)
        return EquipmentCatalog(self.seq, ENCODING)

    def config(self, *rows, header=REG_HEADER):
        write_csv(self.reg, [header, *rows], "utf-8")
        return station_rows(self.reg, "utf-8-sig")

    def row(self, transformer, feeders="", nominal="39837.168", winding="yy-grounded"):
        return ["Astatula", "Bus_Z", nominal, transformer, "39.837168574", "14.399115714", "833", feeders, winding]

    def test_rename_lua_source_disambiguation_and_downline_metadata(self):
        self.f1[19] = "10"
        self.load[63] = "10"
        self.f2[19] = "40"
        model = self.setup_model()
        lua = self.root / "rename.lua"
        lua.write_text("""local renameRows = {
  { correct = 'AS1', old = '10', alt = '', station = 'Astatula' },
  { correct = 'CO1', old = '10', alt = '', station = 'Continental' },
  { correct = 'CO4', old = '40', alt = '', station = 'Continental' },
}
error('data only')
""", encoding="utf-8")
        report = rename_feeders(model, alias_rows(lua, True, "utf-8"))
        self.assertEqual(model.by_name["bay1"][19], "AS1")
        self.assertEqual(model.by_name["load"][63], "AS1")
        self.assertEqual(model.by_name["bay2"][19], "CO4")
        self.assertEqual(report["counts"], {"feeders": 2, "renamed": 2})

    def test_alias_chain_uses_original_bays_in_either_mapping_order(self):
        source = element("Marion Oaks", "9")
        large = element("LargeBay", "10", "Marion Oaks", c17="1", c20="MO1000")
        small = element("SmallBay", "10", "Marion Oaks", c17="1", c20="MO10")
        load = element("Load", "1", "LargeBay", c63=stable_guid("LargeBay"), c64="MO1000")
        other_source = element("Other Source", "9")
        other = element("OtherBay", "10", "Other Source", c17="1", c20="MO10")
        rows = [source, large, small, load, other_source, other]
        mapping = [("MO1", "MO10", "", "Marion Oaks"), ("MO10", "MO1000", "", "Marion Oaks")]
        for order in (mapping, list(reversed(mapping))):
            model = self.setup_model(rows)
            report = rename_feeders(model, order)
            self.assertEqual(report["counts"]["renamed"], 2)
            self.assertEqual(model.by_name["smallbay"][19], "MO1")
            self.assertEqual(model.by_name["largebay"][19], "MO10")
            self.assertEqual(model.by_name["otherbay"][19], "MO10")
            self.assertEqual(model.by_name["load"][63], "MO10")
            again = rename_feeders(model, order)
            self.assertFalse(again["changes"])
            self.assertEqual(again["review"][0]["reason"], "target_collision")

    def test_station_import_routes_through_bus_stubs_and_is_idempotent(self):
        model = self.setup_model()
        catalog = self.setup_equipment(zabc("AS_T1"))
        config = self.config(self.row("AS_T1"))
        report = regulate(model, catalog, config, [], None, True)
        source, transformer, ltc = (model.by_name[n] for n in ("astatula", "as_t1", "as_t1_ltc"))
        self.assertEqual(source[8:10], ["Bus_Z", "Bus_Z"])
        self.assertEqual(source[11:15:3], ["1.05", "39.837168"])
        self.assertEqual(transformer[3:4], ["Astatula"])
        self.assertEqual(transformer[24:27], ["AS_T1"] * 3)
        self.assertEqual(ltc[11:17], ["833"] * 3 + ["1"] * 3)
        self.assertEqual(model.by_name["bay1"][3], "Bus1")
        self.assertEqual(model.by_name["bus1"][3], "AS_T1_LTC")
        self.assertEqual(model.by_name["bus2"][50], ltc[49])
        self.assertEqual(len(model.rows), 8)
        self.assertEqual(len(report["stations"][0]["feeders"]), 2)
        zabc_definition = catalog.require("4", "AS_T1")
        self.assertEqual(Decimal(zabc_definition[4]), 15000)
        copy = [r[:] for r in model.rows]
        regulate(model, catalog, config, [], None, True)
        self.assertEqual(copy, model.rows)
        self.assertEqual(len(catalog.changes), 0)

    def test_multi_station_transformer_routes_and_native_type5(self):
        model = self.setup_model()
        catalog = self.setup_equipment(type5("AS_T1"), type5("AS_T2"))
        header = ["Nominal LL Voltage" if h == "Nominal LG Voltage" else h for h in REG_HEADER]
        config = self.config(self.row("AS_T1", "AS1", nominal="69000"),
                             self.row("AS_T2", "AS2", nominal=""), header=header)
        regulate(model, catalog, config, ["ASTATULA"], None, False)
        self.assertAlmostEqual(float(model.by_name["astatula"][14]), 39.837168574)
        self.assertEqual(model.by_name["bus1"][3], "AS_T1_LTC")
        self.assertEqual(model.by_name["bus2"][3], "AS_T2_LTC")
        self.assertEqual(model.by_name["as_t2"][24:27], ["AS_T2"] * 3)

    def test_revised_columns_use_serial_and_explicit_regulator_element_name(self):
        model = self.setup_model()
        catalog = self.setup_equipment(zabc("G478-01"))
        config = self.config([*self.row("AS_T1"), "G478-01", "West Regulator"],
                             header=[*REG_HEADER, "serial", "ltc id"])
        report = regulate(model, catalog, config, [], None, True)["stations"][0]
        self.assertEqual(model.by_name["as_t1"][24:27], ["G478-01"] * 3)
        self.assertEqual(model.by_name["west regulator"][11:14], ["833"] * 3)
        self.assertEqual(model.by_name["bus1"][3], "West Regulator")
        self.assertNotIn("as_t1_ltc", model.by_name)
        self.assertEqual(report["banks"][0]["transformer_serial"], "G478-01")
        self.assertEqual(report["banks"][0]["regulator"], "West Regulator")
        regulate(model, catalog, config, [], None, True)
        self.assertEqual(model.by_name["bus2"][3], "West Regulator")

    def test_type4_zabc_is_referenced_directly_without_type5_derivation(self):
        model = self.setup_model()
        catalog = self.setup_equipment(zabc("G478-01"))
        config = self.config([*self.row("AS_T1"), "G478-01", "West Regulator"],
                             header=[*REG_HEADER, "serial", "ltc id"])
        report = regulate(model, catalog, config, [], None, True)
        self.assertEqual(model.by_name["as_t1"][24:27], ["G478-01"] * 3)
        self.assertEqual(catalog.require("4", "G478-01")[1], "4")
        self.assertEqual(catalog.changes, [])

    def test_shared_native_serial_keeps_transformer_feeder_routes_separate(self):
        model = self.setup_model()
        catalog = self.setup_equipment(type5("EQ-2"), zabc("EQ-2"))
        config = self.config([*self.row("AS_T1", "AS1"), "EQ-2", "Reg-1"],
                             [*self.row("AS_T2", "AS2", nominal=""), "EQ-2", "Reg-2"],
                             header=[*REG_HEADER, "serial", "ltc id"])
        result = regulate(model, catalog, config, [], None, True)
        self.assertEqual(model.by_name["bus1"][3], "Reg-1")
        self.assertEqual(model.by_name["bus2"][3], "Reg-2")
        self.assertEqual(model.by_name["as_t2"][24:27], ["EQ-2"] * 3)
        self.assertEqual(len(result["review"]), 2)
        self.assertEqual(catalog.changes, [])

    def test_revised_columns_reject_blank_values(self):
        model = self.setup_model()
        catalog = self.setup_equipment(zabc("G478-01"))
        header = [*REG_HEADER, "serial", "ltc id"]
        for serial, regulator, expected in (("", "Reg-1", "serial requires"),
                                            ("G478-01", "", "element name .* in ltc id")):
            with self.subTest(serial=serial, regulator=regulator):
                config = self.config([*self.row("AS_T1"), serial, regulator], header=header)
                with self.assertRaisesRegex(ModifyError, expected):
                    regulate(model, catalog, config, [], None, True)

    def test_winding_default_precedence_and_existing_value(self):
        model = self.setup_model()
        catalog = self.setup_equipment(type5("AS_T1"))
        blank = self.config(self.row("AS_T1", winding=""))
        result = regulate(model, catalog, blank, [], None, False)
        self.assertEqual(model.by_name["as_t1"][8], "1")
        self.assertEqual(result["stations"][0]["banks"][0]["winding_form"], "tranForm_A_1")
        override = self.config([*self.row("AS_T1", winding=""), "tranForm_A_3"],
                               header=[*REG_HEADER, "transformer type"])
        regulate(model, catalog, override, [], "2.0", False)
        self.assertEqual(model.by_name["as_t1"][8], "8")
        regulate(model, catalog, blank, [], None, False)
        self.assertEqual(model.by_name["as_t1"][8], "8")
        regulate(model, catalog, blank, [], "dy-grounded", False)
        self.assertEqual(model.by_name["as_t1"][8], "2")
        self.assertEqual(winding_code("8.0"), "8")

    def test_open_wye_delta_writes_apcnf_and_regulator_winding(self):
        equipment = type5("AS_T1")
        fields(equipment, {4: "0"})
        catalog = self.setup_equipment(equipment)
        model = self.setup_model()
        header = [*REG_HEADER, "apcnf", "regulator winding"]
        config = self.config([*self.row("AS_T1", winding="5"), "BC", "dd-open"], header=header)
        regulate(model, catalog, config, [], None, False)
        self.assertEqual(model.by_name["as_t1"][8], "5")
        self.assertEqual(model.by_name["as_t1"][14], "6")
        self.assertEqual(model.by_name["as_t1_ltc"][10], "10")
        self.assertEqual(model.by_name["bus1"][3], "AS_T1_LTC")
        bad_config = self.config([*self.row("AS_T1", winding="5"), "ABC", "dd-open"], header=header)
        with self.assertRaisesRegex(ModifyError, "requires an apcnf"):
            regulate(self.setup_model(), catalog, bad_config, [], None, False)

    def test_winding_forms_with_extra_model_requirements(self):
        catalog = self.setup_equipment(zabc("AS_T1"))
        for form, code, reason in (("tranForm_A_2", "7", "requires native type-5 equipment"),
                                   ("tranForm_A_6open", "13", "phase-specific topology"),
                                   ("tranForm_C_3", "11", "tertiary winding data"),
                                   ("tranForm_A_7open", "10", "open D–D phase-pair"),
                                   ("tranForm_A_5", "3", "requires a regulator winding")):
            with self.subTest(form=form):
                self.assertEqual(winding_code(form), code)
                config = self.config(self.row("AS_T1", winding=form))
                with self.assertRaisesRegex(ModifyError, reason):
                    regulate(self.setup_model(), catalog, config, [], None, True)

    def test_multi_transformer_rejects_incomplete_and_shared_assignments(self):
        catalog = self.setup_equipment(type5("AS_T1"), type5("AS_T2"))
        incomplete = self.config(self.row("AS_T1", "AS1"), self.row("AS_T2", ""))
        with self.assertRaisesRegex(ModifyError, "assignments missing for AS2"):
            regulate(self.setup_model(), catalog, incomplete, [], None, False)
        self.f2[3] = "Bus1"
        self.f2[50] = stable_guid("Bus1")
        complete = self.config(self.row("AS_T1", "AS1"), self.row("AS_T2", "AS2"))
        with self.assertRaisesRegex(ModifyError, "shared branch"):
            regulate(self.setup_model([r for r in self.rows if r is not self.two]), catalog, complete, [], None, False)

    def test_equipment_updates_keep_guid_and_fill_zsm_self_mutual(self):
        baseline = zsm("Bus_Z")
        fields(baseline, {31: "existing extension", 50: stable_guid("existing equipment")})
        write_csv(self.seq, [SEQ_HEADER, baseline], ENCODING)
        catalog = EquipmentCatalog(self.seq, ENCODING)
        overlay = self.root / "overlay.seq"
        write_csv(overlay, [zsm("Bus_Z", "2", "3")], ENCODING)
        catalog.overlay([overlay], ENCODING)
        updated = catalog.require("3", "Bus_Z")
        self.assertEqual(updated[49], baseline[49])
        self.assertEqual(updated[30], "existing extension")
        self.assertAlmostEqual(float(updated[7]), (2 + 2 + 4) / 3)
        self.assertAlmostEqual(float(updated[11]), (8 - 3) / 3)

    def test_cli_dry_run_and_companion_preservation(self):
        self.setup_model()
        mpt = self.std.with_suffix(".mpt")
        mpt.write_bytes(b"Bus1,1.5,2\r\n")
        gps = self.std.with_suffix(".gps")
        gps.write_bytes(b"Map Point Name, Map Point Type\r\n")
        self.setup_equipment(type5("AS_T1"))
        self.config(self.row("AS_T1", winding=""))
        command = [sys.executable, str(SCRIPT), "station-regulation", str(self.std), "--regulation-csv", str(self.reg)]
        preview = subprocess.run([*command, "--dry-run"], capture_output=True, text=True)
        self.assertEqual(preview.returncode, 0, preview.stderr)
        station = json.loads(preview.stdout)["stations"][0]
        self.assertEqual(station["source"], "Astatula")
        self.assertEqual(station["banks"][0]["winding_code"], "1")
        out = self.root / "result"
        actual = subprocess.run([*command, "--transformer-type", "tranForm_A_6", "-o", str(out)],
                                capture_output=True, text=True)
        self.assertEqual(actual.returncode, 0, actual.stderr)
        self.assertEqual((out / mpt.name).read_bytes(), mpt.read_bytes())
        self.assertEqual((out / gps.name).read_bytes(), gps.read_bytes())
        with (out / self.std.name).open(encoding=ENCODING, newline="") as stream:
            rows = list(csv.reader(stream))[1:]
        positions = {r[0]: i for i, r in enumerate(rows)}
        self.assertEqual(rows[positions["AS_T1"]][8], "2")
        self.assertLess(positions["Astatula"], positions["AS_T1"])
        self.assertLess(positions["AS_T1"], positions["AS_T1_LTC"])
        self.assertLess(positions["AS_T1_LTC"], positions["Bus1"])
        self.assertEqual(self.source[14], "14.4")

    def test_remove_secondary_reconnects_consumers_and_filters_vertices(self):
        transformer = element("TX", "5", "Astatula", c57="30", c58="40")
        primary = element("scond_primary", "1", "Astatula", c60="1")
        first = element("scond_a", "3", "TX", c60="2")
        second = element("SCOND_B", "1", "scond_a")
        consumer1 = element("Consumer1", "13", "scond_a", c23="1", c6="100", c7="200")
        consumer2 = element("Consumer2", "13", "SCOND_B", c23="0", c6="300", c7="400")
        model = self.setup_model([self.source, transformer, primary, first, second, consumer1, consumer2])
        retained = ["scond_primary", "9", "8", stable_guid("scond_primary")]
        vertices = [["SCOND_A", "7", "6", ""], retained, ["", "5", "4", stable_guid("SCOND_B")]]
        report, mpt = remove_secondary(model, vertices)
        self.assertEqual(report["counts"], {"candidate_conductors": 2, "conductors_removed": 2, "consumers_moved": 2,
                                           "conductors_retained_for_review": 0, "mpt_vertices_removed": 2})
        self.assertEqual(mpt, [retained])
        self.assertEqual(set(model.by_name), {"astatula", "tx", "scond_primary", "consumer1", "consumer2"})
        for name, symbol, status in (("consumer1", ["100", "200"], "1"), ("consumer2", ["300", "400"], "0")):
            row = model.by_name[name]
            self.assertEqual(row[3], "TX")
            self.assertEqual(row[50], transformer[49])
            self.assertEqual(row[5:7], symbol)
            self.assertEqual(row[22], status)
            self.assertEqual(row[56:58], ["30", "40"])
        again, revised = remove_secondary(model, mpt)
        self.assertEqual(again["counts"]["candidate_conductors"], 0)
        self.assertIsNone(revised)

    def test_remove_secondary_preserves_branches_with_dependents_load_or_conflicts(self):
        transformer = element("TX", "5", "Astatula", c3="1")
        station = element("Station TX", "5", "Astatula", c29="5")
        lines = [element(f"scond_{name}", "3", parent, **options)
                 for name, parent, options in (("load", "TX", {"c20": "0.01"}), ("node", "TX", {}),
                                               ("geo", "TX", {}), ("station", "Station TX", {}),
                                               ("phase", "TX", {}), ("aux", "TX", {}), ("safe", "TX", {}))]
        extras = [element("Node", "8", "scond_node"),
                  element("Off Phase", "13", "scond_phase", c3="2"),
                  element("Multi Parent", "8", "Astatula", c28="scond_aux", c34=stable_guid("scond_aux")),
                  element("Safe Consumer", "13", "scond_safe", c3="1")]
        model = self.setup_model([self.source, transformer, station, *lines, *extras])
        bad_vertex = ["scond_geo", "3", "4", stable_guid("scond_safe")]
        report, _ = remove_secondary(model, [bad_vertex])
        self.assertEqual(report["counts"]["conductors_removed"], 0)
        by_branch = {r["branch"]: " ".join(r["reasons"]) for r in report["skipped_branches"]}
        for branch, phrase in (("load", "allocated load"), ("node", "other than a consumer"),
                               ("geo", "MPT name/GUID conflict"), ("station", "distribution transformer"),
                               ("phase", "phase unavailable"), ("aux", "phase A parent"), ("safe", "MPT name/GUID conflict")):
            self.assertIn(phrase, by_branch[f"scond_{branch}"])
        report, _ = remove_secondary(model, None)
        self.assertEqual(report["counts"]["conductors_removed"], 2)
        self.assertEqual(model.by_name["safe consumer"][3], "TX")
        self.assertEqual(model.by_name["node"][3], "scond_node")


if __name__ == "__main__":
    unittest.main()
