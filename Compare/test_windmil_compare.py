import csv
import json
from pathlib import Path
import tempfile
import unittest
from uuid import uuid5, NAMESPACE_URL
from zipfile import ZipFile

from windmil_compare import Model, compare, main


def model(directory, label, definitions, aliases=None, reverse=False, vertices=None):
    aliases = aliases or {}
    name = lambda id_: aliases.get(id_, id_)
    uid = lambda id_: "{" + str(uuid5(NAMESPACE_URL, label + ":" + id_)) + "}"
    rows = []
    for id_, type_, phase, parent, xy, extra in definitions:
        row = [""] * 64
        fields = {1: name(id_), 2: type_, 3: phase, 4: name(parent), 6: xy[0], 7: xy[1],
                  50: uid(id_), 57: xy[0], 58: xy[1]}
        if parent != "ROOT":
            fields[51] = uid(parent)
        for col, value in extra.items():
            if col in {11, 28, 29, 30} and isinstance(value, str):
                fields[col] = name(value)
            elif col in {34, 35, 36, 49}:
                fields[col] = uid(value)
            else:
                fields[col] = value
        for col, value in fields.items():
            row[col - 1] = value
        rows.append(row)
    path = directory / (label + ".std")
    with path.open("w", encoding="utf-8", newline="") as stream:
        csv.writer(stream).writerows([["MILSOFT STD WM ASCII", "002"], *(rows[::-1] if reverse else rows)])
    if vertices is not None:
        with path.with_suffix(".mpt").open("w", encoding="utf-8", newline="") as stream:
            csv.writer(stream).writerows([[name(n), x, y, uid(n)] for n, x, y in vertices])
    return path


def line(id_, parent, start, stop, phase="7"):
    return id_, "1", phase, parent, stop, {32:start[0], 33:start[1], 60:"1"}


def tie(state):
    return [
        ("source", "9", "7", "ROOT", (0, 0), {}),
        line("line", "source", (0, 0), (20, 0)),
        ("tie-A", "6", "7", "line", (20, 0), {9:state, 11:"tie-B", 49:"tie-B"}),
        ("tie-B", "6", "7", "ROOT", (20, 0), {9:state, 11:"tie-A", 49:"tie-A"}),
        ("load", "13", "1", "tie-B", (23, 5), {23:"1"}),
    ]


class ComparisonTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)

    def run_models(self, left, right):
        return compare(Model(left), Model(right), 5, 0.25, 0.05)

    def test_rename_and_switch_side_swap_preserve_electrical_identity(self):
        definitions = tie("O")
        left = model(self.path, "before", definitions, vertices=[("line", 8, 2)])
        aliases = {"source":"new-source", "line":"new-line", "tie-A":"switch-B",
                   "tie-B":"switch-A", "load":"new-load"}
        right = model(self.path, "after", definitions, aliases, reverse=True, vertices=[("line", 8, 2)])
        result = self.run_models(left, right)
        self.assertEqual(result["summary"]["matches"], len(definitions))
        self.assertEqual(result["summary"]["issue_counts"], {"renamed":len(definitions)})
        self.assertEqual(result["summary"]["confirmed_switch_side_pairs"], 1)
        self.assertEqual(result["switch_pairs"][0]["candidate"][0]["name"], "switch-B")

    def test_reversed_geometry_preserves_match(self):
        source = ("source", "9", "7", "ROOT", (0, 0), {})
        left = model(self.path, "before", [source, line("span", "source", (0, 0), (25, 0))],
                     vertices=[("span", 10, 4), ("span", 18, 2)])
        right = model(self.path, "after", [source, line("span", "source", (25, 0), (0, 0))],
                      vertices=[("span", 18, 2), ("span", 10, 4)])
        report = self.run_models(left, right)
        self.assertEqual(report["issues"], [])
        self.assertTrue(report["matches"][1]["evidence"]["reversed_path"])

    def test_switch_closure_changes_reachability(self):
        result = self.run_models(model(self.path, "before", tie("O")), model(self.path, "after", tie("C")))
        by_name = {i["element"]:i for i in result["issues"]}
        self.assertEqual(by_name["tie-A"]["changes"]["switch_contact_changed"], {"baseline":"open", "candidate":"closed"})
        self.assertEqual(by_name["load"]["changes"]["source_reachability"]["A"]["result"], "gained_source_reach")
        self.assertEqual(by_name["load"]["changes"]["source_reachability"]["A"]["candidate"],
                         [{"source": "source", "feeder": None}])

    def test_changed_phase_parent_and_source_transfer(self):
        common = [("s1", "9", "7", "ROOT", (0, 0), {}), ("s2", "9", "7", "ROOT", (0, 30), {}),
                  ("s3", "9", "7", "ROOT", (0, 60), {})]
        def defs(b):
            return [*common, ("mp", "8", "4", "ROOT", (50, 0), {28:"s1", 29:b, 31:"1", 34:"s1", 35:b})]
        report = self.run_models(model(self.path, "before", defs("s2")), model(self.path, "after", defs("s3")))
        issue, = report["issues"]
        self.assertEqual(issue["changes"]["phase_parents"]["B"]["result"], "phase_parent_changed")
        self.assertEqual(issue["changes"]["source_reachability"]["B"]["result"], "source_transfer")
        self.assertNotIn("A",issue["changes"]["phase_parents"])

    def test_phase_protection_unknown_creates_uncertain_reach(self):
        source = ("source", "9", "7", "ROOT", (0, 0), {})
        def defs(state):
            return [source, ("relay", "10", "4", "source", (10, 0), {12:"1", 13:state, 17:"1"}),
                    ("load", "13", "4", "relay", (20, 0), {23:"1"})]
        report = self.run_models(model(self.path, "before", defs("1")), model(self.path, "after", defs("")))
        load = next(i for i in report["issues"] if i["element"] == "load")
        self.assertEqual(load["changes"]["source_reachability"]["B"]["result"], "reachability_unverified")
        self.assertEqual(load["changes"]["source_reachability"]["B"]["candidate_possible"],
                         [{"source":"source","feeder":"relay"}])

    def test_split_and_merged_spans_flag_review(self):
        source = ("source", "9", "7", "ROOT", (0, 0), {})
        whole = model(self.path, "whole", [source, line("span", "source", (0, 0), (60, 0))], vertices=[])
        split = model(self.path, "split", [source, line("left", "source", (0, 0), (30, 0)),
                                        line("right", "left", (30, 0), (60, 0))], vertices=[])
        for left, right, counts in ((whole, split, (1, 2)), (split, whole, (2, 1))):
            result = self.run_models(left, right)
            issue, = result["issues"]
            self.assertEqual(issue["code"], "span_segmentation_review")
            self.assertEqual(tuple(len(issue["changes"][f"{side}_spans"]) for side in ("baseline", "candidate")), counts)

    def test_tied_geometry_is_ambiguous(self):
        source = ("source", "9", "7", "ROOT", (0, 0), {})
        objects = [source, ("tx-1","5","7","source",(30,0),{}), ("tx-2","5","7","source",(30,0),{})]
        result = self.run_models(model(self.path,"before",objects),model(self.path,"after",objects))
        self.assertEqual(result["summary"]["matches"],1)
        self.assertEqual(result["summary"]["issue_counts"],{"ambiguous_match":4})
        self.assertTrue(all(len(i["match_alternatives"])==2 for i in result["issues"]))

    def test_cli_preserves_candidate_bytes_and_determinism(self):
        left = model(self.path,"left",tie("O"),vertices=[("line", 8, 2)])
        right = model(self.path,"right",tie("O"),vertices=[("line", 8, 2)])
        zipped = self.path/"in.zip"
        with ZipFile(zipped,"w") as archive:
            archive.write(right, "nested/area.STD")
            archive.write(right.with_suffix(".mpt"), "nested/area.MPT")
        reports = []
        for n in range(2):
            output = self.path/f"compare-{n}"
            self.assertEqual(main([str(left),str(zipped),"-o",str(output)]),0)
            self.assertEqual((output/"System.compare.std").read_bytes(),right.read_bytes())
            self.assertEqual((output/"System.compare.mpt").read_bytes(),right.with_suffix(".mpt").read_bytes())
            reports.append((output/"System.compare.json").read_bytes())
        self.assertEqual(reports[0],reports[1])
        self.assertEqual(json.loads(reports[0])["issues"],[])


if __name__ == "__main__":
    unittest.main()
