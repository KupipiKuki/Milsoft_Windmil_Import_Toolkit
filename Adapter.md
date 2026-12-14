# MultiSpeak 3 to WindMil ASCII

This Python adapter converts complete MultiSpeak 3.0 **sectional** XML dumps to WindMil STD (circuit elements), MPT (intermediate line vertices), SEQ (equipment), and GPS (map points). It writes a JSON conversion report beside each file set. Python 3.10 or newer is sufficient.

## Run on Windows

Extract the ZIP, open PowerShell in the extracted directory, and run one of these commands.

Convert one XML file:

```powershell
py -3 .\multispeak_to_windmil.py "C:\model\AS-11-29-26_01-00.xml" -o "C:\model\windmil-output"
```

Convert each XML dump in a directory using the same WindMil equipment catalog:

```powershell
py -3 .\multispeak_to_windmil.py "C:\model\xml-dumps" -o "C:\model\windmil-output" --eqdb-seq "C:\model\Utility_EQDB.seq"
```

You can pass several paths or add `--recursive` to search subfolders. Each XML is converted as a separate model to `<output-dir>/<xml-basename>/`. Choose a fresh destination for reruns. A file-level error leaves that file's output unpublished and the batch continues. The process returns a nonzero exit status if any input fails. Identical basenames across input directories are rejected before processing. Each dump needs its own referenced sections. Multipart dumps and merging across XML files are outside the current scope.

Add `--src-name` or `--SRC_NAME` to use the XML `<name>` as the source element name. For example, the sample source is named `Astatula` with the option and `sbstn_13384427` by default. When `<name>` is absent, the adapter uses the section ID. Source names follow the existing STD naming rules, and child references use the emitted name and the original section-derived GUID.

## Missing numeric settings

Pass `--wmprefs "C:\model\ModelSettings.wmprefs"` to read WindMil's circuit defaults from its SQLite preferences export. This option supplies missing transformer voltage fields and capacitor kVAR per phase. Named missing values such as `unset` use the applicable preference, or a known companion transformer voltage where applicable. If neither is available, the adapter writes a zero placeholder and flags it for review. A supplied capacitor bank total is divided across the active phases when individual ratings are absent. Explicit XML values take precedence for their own fields, including explicit per-phase capacitor ratings.

The JSON report records the original field value, value written, units, and preference or fallback used. `--strict` rejects zero placeholders that require review. The adapter reads preferences without modifying the file.

## Equipment definitions

The sample XML supplies conductor names, transformer equipment codes, overcurrent device names and source impedance names. It lacks the complete EQDB definitions required to make a usable equipment catalog. The adapter writes a header-only SEQ when you run it without `--eqdb-seq`.

Provide an ASCII **SEQ export from WindMil's equipment database** with `--eqdb-seq`. The output SEQ retains the equipment rows, their original order, GUIDs, and related definitions such as construction and device coordination records.

Overcurrent device labels in STD columns 9–11 have a 20-character width. The adapter checks the full MultiSpeak equipment name first. For longer names it also checks the first 20 characters against an existing type-10 SEQ label. For example, `40-Positrol Standard Fuse` resolves to `40-Positrol Standard` in the supplied catalog. The JSON report records the original name, the STD label, and `match_method`. Repeated SEQ labels can resolve when the definition fields agree and the GUIDs differ. A label with conflicting definitions or multiple XML names sharing the same shortened label requires review. The affected STD fields are blank, and `--strict` rejects the export.

If the XML and SEQ use different names, provide a UTF-8 CSV alongside `--eqdb-seq` using `--equipment-map`. Each target must exist in the supplied SEQ. The example names below are illustrative.

```csv
seq_type,xml_name,seq_name
1,OH #2 ACSR,Utility ACSR #2
10,40-Positrol Standard Fuse,40-Positrol Standard
```

| SEQ type | Equipment |
|---|---|
| 1 | Overhead conductor |
| 2 | Underground conductor |
| 3 | Source Zsm impedance |
| 5 | Transformer |
| 6 | Regulator |
| 8 | Line construction code |
| 10 | Overcurrent device |

The adapter does not estimate conductor impedance, transformer kVA or X/R, fault duty, or TCCs. Review those values in the source EQDB and follow your existing LightTable and WindMil preferences workflow for data outside the ASCII files.

## Conversion behavior

| Area | Mapping |
|---|---|
| Section relationships | Uses section IDs as STD names where possible. Switch names use the shorter XML object ID when needed to fit the 15-character partner field. The adapter resolves parent references by section ID or XML object ID. An unresolved conductor reference lists any same-base A/B/C records available in the XML. Uses reproducible GUIDs and writes parents before children. Set `--guid-namespace` consistently within a model family and use a different value for unrelated datasets that may reuse section IDs. |
| Multi-parent junctions | Resolves available parents per phase and reports missing references. Unconfirmed phase slots remain blank with a warning. Uses a type-8 junction where distinct or incomplete phase assignments need to be represented. Removes redundant junctions when a single parent supplies all phases and the children can be rerouted without expanding their electrical connection. |
| Line geometry | Keeps original X/Y values and `condLength` in feet. STD holds both endpoints and MPT holds the ordered intermediate vertices. The tool reverses a line when only its last vertex matches the parent's endpoint within tolerance and reports offsets beyond that tolerance. |
| Coordinate units | Graphical lengths assume one foot per XML coordinate unit. Adjust `--coordinate-feet` and `--endpoint-tolerance` if needed. The adapter does no coordinate reprojection. |
| Switches | Exports reciprocal partner names and GUIDs. Writes both sides of an open pair as open and clears a parent link across the open contact. It keeps each independently sourced side's existing parent. It creates a disconnected open side when the partner is absent from the dump and records the synthetic side. It rejects mixed switch positions that one STD switch status cannot represent. |
| Overcurrent devices | Uses per-phase equipment and normal position. Missing equipment names are flagged as warnings. Missing or unset positions are exported open for the affected phase, or for the full bank if ganged, and reported as `overcurrent_position_missing`. Preserves explicit feeder bay IDs, aliases, numbers and colors where supplied. |
| Regulators | Converts `regulatorBank` to a type-4 STD element with per-phase type-6 equipment, bank type, control, winding, and supplied regulator settings. Independent units use control code `0`. The STD setpoint is in per unit. For a voltage-scale `vOut`, the adapter uses the supplied bank `operVolt` to normalize the value and flags the conversion for review. Values it cannot interpret leave the setpoint blank for review. |
| Transformers and capacitors | Uses the supplied winding, phase equipment and voltage data. XML transformer winding `0` defaults to WindMil code `8` for ABC and code `1` for one or two phases, with a review finding. Capacitor bank kVAR is distributed evenly across active phases when individual ratings are absent. Missing capacitor data is reported. |
| Consumers | Skips service locations explicitly marked inactive (`servStatus` of `0` or `false`) when no retained element references them. A service location used as a parent remains inactive and preserves its sectional connections. Blank statuses are preserved for compatibility. The report counts the skipped and retained records in `inactive_consumers_skipped` and `inactive_consumers_retained`. |
| Map Name | Writes an electrical element's `gridLocation` to STD column 5, the WindMil Map Name field. This preserves values such as `00122021` as text. |
| GPS points | Uses `gridLocation` as the point name and preserves the input X/Y coordinates. Maps `pole` to `Pole`, `pull_box` to `PullBox`, and `cabinet` to `Enclosure`. Generic point features use the same mapping based on `featureType`. The JSON report lists unsupported points and points missing a name or valid coordinates. |
| Unsupported records | Rejects unknown nouns, nodal or incremental data, confirmed parent cycles, and unresolved single electrical parents unless deferral is enabled. |
| Encoding | Reads XML with its declared encoding. Writes CSV-style WindMil files with CRLF and defaults to Windows-1252 for SEQ input and WindMil output. Use `--encoding` where the input catalog and intended output need a different encoding. |

Use `--strict` to block a file when its conversion reports review items. The JSON report lists data issues and equipment reference status. A successful structural conversion still requires a WindMil import to verify how that version of the application interprets the resulting model.

The adapter collects independent XML record, parent and phase link, switch, geometry, and STD field errors within each parseable input. It checks the other records and input files when possible. A failed conversion or `--strict` rejection writes `diagnostics/<input-name>.conversion.json` under the output directory. Use this report for the full issue list, including phase and parent candidates where available. Rejected inputs do not produce model files.

A direct self-parent reference is dropped with a `self_parent` warning. The element and its downstream branches are retained, and the warning identifies the GIS export issue to review. An invalid element phase code is recovered when there is usable evidence such as known equipment unit phases, downstream active service phases, or the upstream connection. Service phases are traced through conductors and nodes without assuming that all phases on a multiphase connection serve the same load. Confirm the inferred phase in the station conversion report. A record with no usable phase evidence still requires correction before export.

For a multi-parent node, STD column 31 is set to `1`. Columns 28–30 hold the A/B/C parent names, and 34–36 hold their GUIDs. The common parent fields use `ROOT`; the phase-specific fields hold the upstream connections. Where present, a `phase` or `phaseCode` qualifier on a parent reference identifies the assigned phases. A junction with no coordinates can use its common incoming endpoint when the parent locations agree within `--endpoint-tolerance`. The conversion report lists each multi-parent node and its assigned parents.

When oriented parent endpoints disagree, a generated junction can use the downstream element's XML location if each explicitly referenced parent touches it within `--endpoint-tolerance`. The report records `phase_parent_endpoint_conflict` so line directions can be reviewed. The adapter retains the XML phase assignments and the line directions determined from upstream links.

For an unqualified `fakeNodeSection` with an ordered parent list, the adapter can use the original XML slots to narrow compatible candidates. For example, `BCA` and the parent entries `Left, Left, Right` associate B and C with `Left` and A with `Right`. Repeated phase codes such as `ABCABC` or `ACACB` can provide multiple candidates for the same phase. A missing reference leaves its original position empty. The report records `multi_parent_phase_order` when slot order resolves an overlap.

A missing `parentSectionID` target on a multi-parent record is logged as `missing_multi_parent_reference`. The remaining references are evaluated for all active phases. If a phase still has multiple candidates, `ambiguous_phase_parent` identifies the candidates and the STD slot stays blank. If no compatible phase parent remains, `missing_phase_parent` identifies the blank slot. Other confirmed phase slots and downstream connections are preserved. A redundant junction with one confirmed parent for all its phases can be removed. Children are moved to that parent's name and GUID, including references from another node's phase slots. Nodes with independent model data or a resulting expansion of downstream phases are retained. The conversion report records removed node IDs and their replacement parents.

For any conversion, a conductor unit on a valid phase outside the exported section's active phases is omitted with a `phase_conductor_equipment_omitted` warning. The report records the omitted phase and equipment label. `--strict` rejects this warning. Use `--repair-phasing` to also rephase conductors and plain nodes when the upstream connection supplies the downstream requirements. The adapter retains supported existing phases and warns when a new phase's equipment is unassigned. Recognized numeric or equipment phase information can also recover a malformed phase code. An element with no usable phase evidence still requires correction because STD requires a phase field.

With `--repair-phasing`, the adapter may retain a single explicit XML phase-parent assignment for WindMil review when no compatible match remains. It reports these and other unresolved slots as `phase_parent_unresolved`. Both modes report phase assignment warnings, which `--strict` rejects. Import the review export into WindMil and compare the logged sections to the native result.

## Included sample

The standalone adapter ZIP includes `sample/AS-11-29-26_01-00/`, the result from the supplied XML and the corrected `20261129(1).seq` equipment catalog. Supply the XML separately when reproducing the run. The sample uses `--src-name` to name the source `Astatula` and `--duplicate-policy first` to resolve eight conflicting section IDs in source order, including secondary sections with competing parents. The JSON report lists the candidates with parent references and coordinates where available. The default policy rejects these conflicts so they can be resolved upstream. Thirteen identical duplicates were collapsed.

```powershell
py -3 .\multispeak_to_windmil.py "C:\model\AS-11-29-26_01-00.xml" -o "C:\model\draft" --src-name --duplicate-policy first --eqdb-seq "C:\model\20261129(1).seq"
```

| Sample check | Count |
|---|---:|
| STD elements | 6,026 |
| Inactive service records skipped | 78 |
| MPT intermediate vertices | 4,033 |
| STD elements with a Map Name | 1,046 |
| GPS points | 407 |
| Open switch pairs | 9 |
| Closed switch pairs | 13 |
| Open switch partner sides generated | 3 |
| Switch sides with inferred phases | 14 |
| SEQ equipment records supplied | 592 |
| Overcurrent device banks | 301 |
| Overcurrent device-phase equipment assignments resolved | 398 |
| Device-phase assignments matched using the 20-character label | 314 |

Local checks verified that every STD parent and switch partner resolves by name and GUID, every MPT vertex belongs to the right line, and each exported line retains its XML geometry and impedance length. The overcurrent-device checks verified the equipment and normal switch state independently on every phase. The GPS coordinates match the 407 points in the direct WindMil export to its exported precision. The sample report also identifies three line endpoint offsets and four capacitors with incomplete settings. The new GPS output awaits an import test in WindMil.

## Verification and references

Run the included regression tests from the extracted directory:

```powershell
py -3 -m unittest -v
```

The adapter uses these WindMil Lua Coding references at build time. The Python script runs independently of those files.

- `windmil_sld_format.json` keys `lines`, `sources`, `transformers`, `switches`, `devices`, `capacitors`, `consumers`, and `nodes`.
- `windmil_appendix_tables.json` keys `phase`, `SLD_format`, and `SEQ_format.equipment_type`.
- `windmil_seq_format.json` and `windmil_eqdb_help_file.json` for equipment classes and fields.
- `assets/tutorial2.std`, `assets/tutorial2.mpt`, and `assets/Subdivision_Primary.std` for record shape, vertex representation and switch partner links.
- [Milsoft MultiSpeak interoperability assertion](https://www.multispeak.org/wp-content/uploads/2016/11/GeoDigital-Staking-Milsoft-EA-GIS-MultiSpeak-Assertion_AsTested.pdf), pages 20–30.
- [WindMil File Layouts](https://www.scribd.com/document/433446234/Formatos-Archivos-WindMil), STD common columns and SEQ ASCII header.
