# WindMil system batch

Use Python 3.10 or newer. The bundle contains the batch entry point, the MultiSpeak adapter, and the model modifiers. Put the complete sectional MultiSpeak 3 XML exports in a folder. Use a distinct filename for each export and a common coordinate system for the models.

## Convert and review the station files

```powershell
python .\windmil_batch.py ".\station_xml" --eqdb-seq ".\Utility_EQDB.seq" -o ".\batch_review"
```

Pass the folder path once. The batch finds all `.xml` and `.XML` files directly inside it, prints the queue, and processes each file in order. Use `--recursive` to include subfolders. To check what would run without creating an output directory, use:

```powershell
python .\windmil_batch.py ".\station_xml" --list-inputs
```

The batch uses the XML source names in the STD. Each successful station gets its STD, MPT, SEQ, GPS, and conversion report in `stations\<input-name>\`. It skips a valid input that contains zero non-source electrical elements and records `no_station_network` as a warning. The skip does not count as a station error. A small input with lines, equipment, or consumers still goes through conversion. The adapter collects independent conversion errors across the records in each XML and continues through the queue. A malformed or unsupported XML document can only be checked as far as its parser or document validation allows.

Add `--wmprefs ".\ModelSettings.wmprefs"` to use an exported WindMil preferences file for missing transformer voltages and capacitor kVAR. The station conversion reports show the value and its source. With no applicable default, the batch writes a flagged zero placeholder. `--strict` rejects those placeholders.

- `batch-issues.csv` lists conversion errors and review findings, plus failures in later station stages. Filter by input, stage, severity, element, or phase to work through the fixes together.
- `diagnostics\<input-name>.conversion.json` contains the detailed conversion report for a rejected XML, including any available parent candidates. The WindMil Review HTML can open this report by itself.
- `switch-audit.csv` lists switch sides, source names, states, phase codes, and review findings. `batch-report.json` includes the station results, issue totals, and any rejected report paths.

The batch still returns a nonzero exit code when a station fails or switch findings remain. When assembly is requested, a rejected station holds the combined export.

## Apply the optional modifiers and assemble the system

```powershell
py -3 .\windmil_batch.py ".\station_xml" --eqdb-seq ".\Utility_EQDB.seq" --alias-csv ".\Feeder_Alias_Map.csv" --regulation-csv ".\lua_regulation(1).csv" --equipment-overlay ".\eqdb_zsm(1).seq" --equipment-overlay ".\eqdb_zabc(1).seq" --derive-transformers --remove-secondary --assemble -o ".\batch_system"
```

The batch generates STD before applying the enabled modifiers in this order: feeder alias rename, station regulation, then secondary conductor removal. The bundled `Feeder_Alias_Map.csv` contains the mapping from the supplied Lua table. `--lua-map` is still supported. Rename evaluates each original alias once, so `MO10` moves to `MO1` while `MO1000` moves to `MO10` regardless of map or STD row order. When an old alias cannot be resolved, rename can use an exact STD feeder element name from the map and honors its station qualifier. The regulation CSV must cover all sources included in a regulation run. Winding codes can be supplied in the CSV and default to grounded Y–Y for new transformers.

The per-station `*.batch-modifiers.json` records alias changes, regulator assignments, and cleanup results. A configured feeder alias with zero matching bays is skipped with a `feeder_bay_missing` warning in `batch-issues.csv`. Duplicate matches and present bays with no bank assignment still fail station regulation. `batch-report.json` shows `failed_stage`, completed `modifier_stages`, and `feeder_rename_counts` when a station fails.

Use `--assemble` to write `system\System.std`, `System.mpt`, `System.seq`, and `System.gps` after the audit passes. Assembly keeps each real A/B side on its upstream network, drops only reconciled generated placeholders, and updates the two partner names and GUIDs. It checks for duplicate model identifiers, unresolved MPT owners, and conflicting equipment definitions before publishing the combined set. The station files remain available as individual review outputs. The combined export uses the supplied common EQDB baseline plus the compatible equipment added by station modifiers.

## Integrate a completed station batch

Pass the original batch output folder, which contains `batch-report.json` and `stations`, and choose a new output folder.

```powershell
py -3 .\windmil_batch.py --integrate ".\batch_review" -o ".\system_review"
```

Integration uses the saved station STD/MPT/SEQ/GPS files and their conversion reports. It reruns the switch audit against those files, checks the merged links, and writes `System.std`, `System.mpt`, `System.seq`, and `System.gps` in the new `system` folder. The original batch can have been run without `--assemble`. The original XML and modifier inputs are unnecessary. For a batch saved before the conversion settings were recorded, pass `--encoding` if the station files use an encoding other than `cp1252`. Pass `--repair-phasing` if the saved files include explicit phase-parent exceptions from that mode.

Station conversion and saved-batch integration skip an inactive consumer when no retained element references it. A consumer used as a parent remains inactive and keeps its original electrical links. The assembly report records the numbers in `inactive_consumers_omitted` and `inactive_consumers_retained`. Duplicate names or GUIDs among the records kept for assembly still hold the export.

If an outside station or a disconnected circuit did not provide the real partner of an open switch, you can build a review export with this command.

```powershell
py -3 .\windmil_batch.py --integrate ".\batch_review" --allow-unmatched-open -o ".\system_review_open"
```

The option keeps an unmatched pair only when both saved sides are open, their names and GUIDs point to each other, and the generated side has no upstream or downstream connection. `switch-audit.csv` marks those findings `kept_open_placeholder`. Name and GUID conflicts, ambiguous real matches, disagreement in phase or position, missing station artifacts, and failed stations still hold the export. The same option is available alongside `--assemble` when converting XML. The new `batch-report.json` records the number of verified ties, placeholders kept, and blocking switch findings. The original batch report retains the conversion-stage issues.

Use `--allow-disconnected-open` when both real A/B sides are available in different station exports and exactly one side has no traced source. This pairs the two real records while keeping the switches open and preserving both original parent links. All other switch verification checks still apply. The audit labels these pairs `verified_interstation_disconnected`. You can combine both options for a review export.

Use `--repair-duplicate-switch-sides` with `--integrate` or `--assemble` when two stations export the same physical switch and give their connected sides the same A/B label.

```powershell
python .\windmil_batch.py --integrate ".\batch_test" --allow-disconnected-open --repair-duplicate-switch-sides -o ".\system_repaired"
```

The repair requires both exports to contain the same reciprocal GIS and STD identities, four open records with matching phases, two distinct upstream sources, and two isolated copies with no other references. The first station in alphabetical order retains its connected side's label. The other station's connected side takes the complementary name and GUID. The repair updates its STD references in the merged model and preserves both existing conductor connections. The two isolated copies are omitted from the merged model. The original station exports remain available for comparison.

The audit labels verified matches `verified_interstation_duplicate_side`. Its disposition becomes `repaired_duplicate_switch_side` after publishing the combined model. The JSON report records the original sides, the final identity, and the omitted copies. Duplicate cases that fail the checks still hold the export.

The batch writes and checks station and system files in temporary folders, then copies the files into a fresh output directory. It copies the STD after its companions and briefly retries Windows access or sharing errors during publication. If a copy still fails, it removes the partial export and records the failure in the batch report. A cleanup failure is reported with the remaining folder path.

## Keep branches with a missing parent for cross-file review

Add `--defer-missing-parents` to keep a branch with an unresolved named single parent, including its existing downstream connections. The individual station export roots the branch as disconnected. The batch checks the other supplied XML files using the exact parent object ID, or the name when the object ID is empty. When the referenced element is unique and available in a station export, the XML element type agrees when specified, and the parent supplies the required phases, `--assemble` inserts an A/B tie with both sides open. Missing, ambiguous, unavailable, and incompatible matches stay disconnected. A reference to a specific phase record requires that exact record.

`batch-report.json` lists each match or reason the branch remains disconnected under `deferred_parents`. A match appears as `match_pending_assembly` if no combined model was written. The individual station files retain the disconnected branches. The usual assembly checks still apply to the existing switches and station outputs. `--strict` rejects deferred-parent review findings.

Integration can reuse the verified deferred-parent matches recorded by that original batch. It rechecks the saved child, remote parent, phases, and generated switch identities before inserting each open tie. A stale match is reported and the branch stays disconnected. Run the XML batch with `--defer-missing-parents` to discover new matches.

## Repair phasing for a WindMil review import

The batch ignores missing references on multi-parent records and resolves the remaining references per phase. Missing or ambiguous slots stay blank and appear in `batch-issues.csv`. The station conversion report lists the redundant junctions that were removed and where their children were moved. Unresolved slots stay disconnected during switch audit and assembly.

Add `--repair-phasing` to reconcile conductor and node phases with downstream requirements when the upstream connection supplies them. In this mode, a single incompatible but explicit phase-parent qualifier may be retained for review. `--strict` rejects conversion warnings and review items. Use the station conversion reports to compare unresolved phases with WindMil's native import results.

Add `--check-phasing` to check the final station STD parent links after modifiers. Combine it with `--repair-phasing` to also move a terminal single-phase Y–Y transformer and its equipment to the only available upstream phase when that repair is unambiguous. With both flags, conductor rephasing requires XML evidence for any added phase. Findings appear in the batch issues, and repairs are recorded in the station modifier report.

Check any standalone STD, including an assembled `System.std`, or write a repaired copy to a new directory:

```powershell
python .\windmil_modify.py check-phasing ".\System.std"
python .\windmil_modify.py check-phasing ".\System.std" --repair-phasing -o ".\System_phase_repaired"
```

The standalone check prints JSON. Both batch and standalone checks warn when a non-source section has no resolved parent, including a multi-parent node with no resolved phase parents. These warnings are advisory because an open tie can have an intentionally disconnected side. Add `--dry-run` with `--repair-phasing` to preview proposed changes without writing an export.

## How the switch audit works

- Local switches are checked for reciprocal STD names and GUIDs, complementary A/B identities, matching phases and positions, and valid parent links.
- The batch validates each multi-parent node's phase-specific STD links. For switch audit, it follows the switch's active phases through each phase merge when determining the upstream source.
- If an open partner was generated by the adapter, the batch matches the XML partner reference against real sides in the other exports. A verified interstation tie has a unique reciprocal match, an A and a B on distinct upstream sources, matching phases, and both sides open.
- Missing or ambiguous partners, duplicate real sides, mismatched phases, incompatible positions, and unresolved parent links require review. Closed ties split across exports require a topology review. The batch reports a conversion failure if the existing adapter cannot resolve a closed side locally.
- The command exits with code 1 for station failures, blocking switch findings, or a held assembly. Read the reports and station outputs in the run directory.

The standalone adapter and modifier commands are documented in `Adapter.md` and `Modifiers.md`. The adapter defaults to rejecting conflicting duplicate XML sections. The Astatula sample's previously reviewed draft required `--duplicate-policy first`; use it only when the first record policy fits the input. The `--strict` option rejects station conversion review items. Open-partner placeholders are checked at the batch audit stage.

## Verification

Run all packaged regression tests with `py -3 -m unittest`. A synthetic 50-station batch verified 49 interstation ties and replaced 98 placeholders. The Astatula pipeline ran feeder renaming, regulation, and secondary removal and verified 19 local pairs. Its three missing real B sides were `2149-B`, `6625-B`, and `6627-B`, so the combined export was held. A full utility-system run and WindMil import still require the other station exports.

Switch field references [WindMil File Layouts](https://www.scribd.com/document/433446234/Formatos-Archivos-WindMil) and [ArcFM export notes for Milsoft](https://resources.arcfmsolution.com/10.6.1b/desktopsdk/topic109.html).
