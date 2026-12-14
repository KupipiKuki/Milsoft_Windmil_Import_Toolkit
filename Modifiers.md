# WindMil model modifiers

The Python CLI applies changes to an exported WindMil file set. It works with the model adapter's STD output and with WindMil ASCII exports. Python 3.10 or newer is sufficient. Each command writes a new directory and a JSON change report. The input files stay intact. All commands accept `--dry-run` to print the report without writing files.

## Rename feeder aliases

Use the attached Lua mapping table or a CSV with `Correct Name`, `Old_Name`, `Alt_Old_Name`, and an optional `Station` or `Upline Source` column.

```powershell
py -3 .\windmil_modify.py rename-feeders ".\input\AS-11-29-26_01-00.std" --lua-map ".\Rename Feeder Aliases.lua" -o ".\renamed"
```

The command reads the embedded Lua table as data and updates marked feeder bays. Unique old aliases match directly. Old aliases with multiple possible replacements use the upline source to disambiguate. When the current alias cannot be resolved, the command also checks the exact STD element name against `Old_Name` and `Alt_Old_Name`, honoring the map's station qualifier. A station-qualified old alias can match even when the alias also appears as a target. Each original alias is evaluated once, and the command leaves moves that would create duplicate aliases in the same station for review. Use the original STD for reruns, since a renamed alias that is also an old alias can be ambiguous in a subsequent run. The report records whether each change matched the alias or element name and lists unmapped and unresolved aliases.

## Remove secondary conductors

Run `remove-secondary` against the adapter output, a WindMil export, or the result of another modifier. The HTML reviewer's selection-based export is also available.

```powershell
py -3 .\windmil_modify.py remove-secondary ".\regulated\AS-11-29-26_01-00.std" --dry-run
py -3 .\windmil_modify.py remove-secondary ".\regulated\AS-11-29-26_01-00.std" -o ".\cleaned"
```

The command finds overhead and underground `scond_` lines marked secondary or with a blank circuit level. It follows each contiguous branch back to its distribution transformer, moves the consumers directly to that transformer by name and GUID, and removes the corresponding MPT vertices. The consumer's map symbol stays at the service location. When present, its physical attachment coordinates are written at the transformer.

The report lists each move and any branches retained for review. A branch is retained when it reaches a source or a marked substation transformer, has a non-consumer downline dependency, carries line-level billing or allocated load, has a phase mismatch, or has conflicting references. Available SEQ, GPS, and settings files are copied with the new export.

## Add source impedance, transformers, and LTCs

Generate the adapter STD with `--src-name` when the regulation CSV uses station names such as `Astatula`. Run the feeder rename first when a multi-transformer station's CSV lists the corrected aliases.

```powershell
py -3 .\windmil_modify.py station-regulation ".\renamed\AS-11-29-26_01-00.std" --regulation-csv ".\lua_regulation(1).csv" --eqdb-seq ".\eqdb_zsm(1).seq" --eqdb-seq ".\eqdb_zabc(1).seq" --source Astatula --derive-transformers -o ".\regulated"
```

Use the equipment SEQ next to the STD or pass an explicit `--base-seq`. The baseline must include the model's existing equipment and its regulator records, or a separate `--eqdb-seq` overlay must supply the regulators. For example, the supplied full 20261129 SEQ contains `833` and `32_Step_LTC`. Each equipment overlay can be a full SEQ or a compact, headerless export. The command merges types 3 through 6 by type and name, preserving the baseline GUID when it updates an existing record.

| Regulation CSV field | How it is used |
|---|---|
| Element Name | Matches the STD source name. The command processes the sources shared by both files. Use `--source` to select one or more explicitly. |
| bus id | Sets both minimum and maximum impedance equipment names on the source using the same type-3 Zsm definition. |
| Nominal LG Voltage | Reads source line-to-ground volts and converts to kV. The supplied sheet uses this header. |
| Nominal LL Voltage | When supplied as an alternative, reads line-to-line volts and divides by √3 and 1,000 to obtain line-to-ground kV. A WindMil delta source stores the corresponding line-to-line value. The existing source bus p.u. setpoint is preserved. |
| xfmr id | Names the transformer element in the STD. |
| serial | Looks up the transformer's equipment definition in the SEQ. |
| base LG kV | Sets the transformer's high-side rated and tap voltages. |
| sec LG kV | Sets the low-side rated and nominal voltages. |
| winding or transformer type | Optionally sets the transformer winding connection, STD column 9. |
| ltc id | Names the regulator/LTC element in the STD. |
| ltc_type | Looks up the type-6 regulator equipment in the SEQ. |
| feeders | Lists comma- or semicolon-delimited feeder aliases for a bank at a multi-transformer station. The sheet can leave the source voltage blank on subsequent rows for the same station. |

Older sheets without `serial` use `xfmr id` for both the element name and equipment lookup. Sheets without `ltc id` use `<xfmr id>_LTC` as the regulator element name. When either new column is present, supply a value for each bank.

New regulators start with Y–Y winding, independent per-phase control, and a 1.0 p.u. target. Optional `regulator mode` (independent, A, B, or C) and `regulator pu` columns override the control mode and voltage target. Existing regulators retain their settings when those columns are blank.

The command inserts each transformer and its series regulator. At a single-transformer station, it moves every feeder branch to that regulator. At a multi-transformer station, each present feeder bay must be assigned to one bank. A configured alias with zero matching bays is skipped and listed in the review report. Duplicate matches still fail. If multiple feeders share an existing source branch, they must be assigned to the same bank so the shared branch can move as a unit. This preserves bus sections, feeder devices, and their existing downline connections. A branch left directly on the raised source voltage blocks the write. A rerun reuses the named transformer and LTC when their types, phasing, and parent links match.

A phase merge downstream of a feeder bay stays part of the model. The modifier requires a single upstream path for each feeder bay when assigning its station regulator. It reports any feeder bay whose upstream phase parents require a separate routing decision.

### Transformer winding

Put a code such as `2` or a form name such as `tranForm_A_6` in the optional `winding` or `transformer type` column. `--winding` and `--transformer-type` set a run-wide value for rows without an override. The existing STD winding is used when neither value is provided. New transformers default to `1`, grounded Y–Y. Legacy values such as `yy-grounded`, `dy-grounded`, and `yy-three-phase-core` still work. The report includes the selected code and form name.

| Codes | Requirements for this ABC station modifier |
|---|---|
| 1, 2, 8, 15 | Use the standard transformer and regulator rows. |
| 3, 4, 6 | Set `regulator winding` to `dd` or `dd-open`, or match an existing regulator with that winding. |
| 5 | Supply `apcnf` as `AB`, `AC`, or `BC`, native single-phase transformer equipment, and the delta regulator winding above. |
| 7 | Supply a native type-5 equipment definition with the grounding impedance fields populated. |
| 9, 12, 13, 14 | Require a phase-specific layout outside the ABC station workflow. The modifier reports the requirement before writing. |
| 10 | Requires a WindMil STD reference export to verify the open D–D source-side encoding. |
| 11, 16, 17, 18 | Require tertiary winding data and topology. |

### Zabc conversion

A native type-5 equipment definition matching `serial` takes precedence. The supplied `eqdb_zabc(1).seq` uses type 4, which stores phase impedance matrices under the transformer serials. For those inputs, `--derive-transformers` keeps the type-4 definition and generates a type-5 equivalent under a distinct equipment label, such as `G478-01_XF`. The option reports cases where a native type-5 definition takes precedence over a same-serial matrix. It assumes that the supplied matrix represents total transformer leakage ohms referred to the secondary. It accepts equal phase diagonals with zero mutuals and requires positive resistance and reactance. Transformer impedance is converted to percent on the CSV secondary voltage and stated three-phase base kVA, with the same X/R. Use a native type-5 definition for other matrices or when you have the actual transformer parameters.

The JSON report records equipment changes, source voltage, transformer and regulator settings, and the branches assigned to each regulator. It flags regulator bandwidths outside 0 to less than 1 p.u. and carries the supplied value through. Matching MPT, GPS, and available model settings are copied with the new output.

## Verification

Run the packaged tests with `py -3 -m unittest -v`. The Astatula workspace run used the supplied alias map and revised regulation and equipment inputs. It renamed four feeder aliases, set `AS_Bus_6903` at 39.837168 kV L–G, modeled `AS_T1` using the `G478-01` matrix, and routed all four feeder lead-in sections through `AS_T1_LTC` with regulator equipment `833`. Parent names and GUIDs agree and rerunning produced byte-identical STD, SEQ, MPT and GPS files. The user confirmed the regulation file imported cleanly in WindMil.

Secondary cleanup was checked on the regulated adapter sample and the direct WindMil export. Each run removed 1,955 conductors and 1,795 MPT vertices and moved 1,509 consumers. The cleaned export still needs a WindMil import check.

Field references include the WindMil STD and SEQ file layouts, the supplied full equipment export and the sample model export. [WindMil File Layouts](https://www.scribd.com/document/433446234/Formatos-Archivos-WindMil)
