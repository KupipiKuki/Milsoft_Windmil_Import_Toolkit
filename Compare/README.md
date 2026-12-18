# WindMil Model Compare

This Python 3.10+ command compares a baseline and a candidate WindMil ASCII export and writes a same-stem review model. It uses the standard library. Supply a ZIP containing one STD and its same-stem MPT and optional SEQ, or supply each STD path directly. MPT companions are used automatically. Inputs must share a coordinate system and units. The command uses the supplied coordinates directly.

## Run on Windows

```powershell
py -3 .\windmil_compare.py .\AS_Ref.zip .\AS_Script.zip -o .\Astatula_Comparison --stem Astatula
```

The output directory is created by the command. Extract the provided Astatula result archive to inspect the completed run. Open its `Astatula.compare.std`, `Astatula.compare.mpt` and `Astatula.compare.json` together in WindMil Review. In **Issues**, select `phase_parent_changed` or `relocation_review` from the issue-type filter to review the affected locations. The candidate STD and MPT are copied byte for byte. An available candidate SEQ is also copied under the same stem. The JSON holds the differences, match rationale, input file hashes, settings, and ambiguous match options.

## Comparing models

- Matches use compatible STD types and proximity. Line matches also use both endpoints and sampled MPT paths, with matching in either path direction. Reciprocal switch mates are evaluated as a pair, then side attachments disambiguate their orientation.
- The type, position and known neighbor evidence determine the crosswalk. Matching names and GUIDs help propose large geometry moves when independently matched parents agree. The report marks these proposals for review.
- Phase-specific parents are resolved within each export using name and GUID. Reachability traces through compatible phases and known switch and overcurrent-device states. Results distinguish verified reachability from paths whose state or upstream identity is uncertain. Feeder and source anchor changes are recorded where their identities are matched.
- An uncomplicated one-span-to-chain shape can be reported for segmentation review. Branched or ambiguous replacements require manual matching. Comparisons also show selected setting and equipment reference changes. Equipment definition equivalence and solved current, voltage, kW, or kvar analysis require additional inputs and comparison logic.
- Defaults are a five-unit proximity search, a quarter-unit changed-geometry tolerance, and a 0.05-unit tie margin. These are starting points for this Astatula export. Use `--search-radius`, `--geometry-tolerance`, and `--tie-margin` to tune them. `--crs` and `--units` record your known coordinate metadata.

## Supplied Astatula run

AS_Ref is the baseline (4,142 elements) and AS_Script is the candidate (4,150). The run matched 4,139 elements. It identified 11 elements with changed phase parents, three relocation candidates, six candidate-only open switch mates on previously single-sided records, and two other candidate-only elements. There was one additional element with an unverified parent match. The matched elements had zero confirmed modeled source or feeder reachability differences. Most of the 2,608 issue entries involve equipment reference text or circuit-level flags. Neither input includes a SEQ or a solved results file.

## Regression tests

```powershell
py -3 -m unittest -v
```

Tests cover physical renames with regenerated GUIDs, switch-side label swaps, reversed line geometry, open-to-closed transitions, phase-specific parent changes, uncertainty through overcurrent devices, split/merged span proposals, ambiguous geometry, and deterministic CLI output.

The field mapping follows the existing WindMil Review parser and the WindMil format catalog entries for lines, nodes, overcurrent devices, switches, sources, transformers, and consumers.
