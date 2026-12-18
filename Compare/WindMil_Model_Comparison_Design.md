# WindMil model comparison design

Compare a baseline export and a candidate export with a Python command that produces a standard WindMil Review model and a JSON differences report. Match physical objects first, then compare their parent links and phase-by-phase paths to a source. Use WindMil Review to inspect differences in map context. This design covers the first implementation and records the results of the Astatula pilot.

## Inputs and matching

Require an STD for each model. Load its matching MPT when available and use SEQ for equipment-definition comparisons. Resolve name and GUID references within each export before comparing the resulting models. Compare coordinates in a common projected coordinate system and record the CRS, coordinate units, search distances, and equality tolerances in the report. Where MPT is unavailable, mark line shape as endpoint-only evidence.

| Object | Primary match evidence | Tie-break evidence |
|---|---|---|
| Source, transformer, regulator, protection device, capacitor, consumer, node | STD element type and position. Use symbol and electrical attachment coordinates for their respective roles. | Position of connected conductors, matched neighbors, parent or feeder anchor, and device subtype where available. |
| OH / UG span | Type, circuit level, both endpoints, and MPT path. Check either path direction for identity and remember the original direction for connectivity. | Shared endpoint neighbors, route overlap, impedance length, equipment, and nearby tap or switch positions. |
| Switch | Match the physical switch using the location, reciprocal contacts, and attached network. | Match each side to its independently identified parent, tap or phase-specific source path. Accept a side swap when the attachments establish the correspondence. |

Use a spatial index for candidate lookup and a one-to-one match within each local group. A name or GUID can corroborate a match when the export lineage supports it. Store both identifiers for traceability. Leave ties for review when the evidence cannot distinguish two candidates, and put the alternatives and supporting evidence in JSON. Apply graph context only after reliable anchors are available. Keep attributes such as phase, voltage and equipment soft during identity matching so the comparator can detect changes to them.

Assess the possibility of split and merged spans before calling a line added or removed. A candidate segmentation change needs matching route and terminal connectivity, plus confirmation that it preserves intermediate taps, phase coverage, and switching boundaries. Report uncertain groups for review. Apply the same discipline to reroutes and OH-to-UG replacements.

## Electrical comparison

Build two phase-aware graphs from the exported connectivity. Resolve parent names and GUIDs per model, including the A/B/C parent slots on multi-parent nodes. Align the results using the physical match table.

1. **Compare modeled connectivity.** For each matched element, compare the mapped parent on each present phase, the mapped open-switch mate, and the source or feeder anchors. Report broken or inconsistent references, intentional open boundaries, and actual parent changes with their original IDs.
2. **Compare state-aware reachability.** Trace from matched sources through allowed phases and closed switch or protection-device states. Treat unknown states as uncertainty. Report gained or lost source reach, source transfers, phase changes, and multiple possible sources. Preserve disconnected records in the review model. Include downstream impact such as affected active consumers where the topology supports a reliable count.
3. **Compare solved flow separately.** When paired WindMil results are available, check that scenario, solve mode, units, and operating conditions agree. Compare matched voltages, phase currents, and signed kW and kvar using a common direction convention and stated tolerances. The first implementation reports topology and reachability as such.

Use a single difference record for each materially changed object, with flags for concurrent effects. Report an unchanged physical match with a new name as an informational rename. Track expected transformations such as inactive-consumer removal and secondary-conductor cleanup so these can be filtered during import QA. Keep a referenced inactive consumer in the connectivity analysis. Retain its status as inactive when counting impact.

## JSON and WindMil Review files

| File | Contents |
|---|---|
| `System.compare.std` | Full candidate network in the normal WindMil STD format. Preserve candidate names, element GUIDs, and parent and switch references so tracing has full circuit context. |
| `System.compare.mpt` | Matching candidate intermediate vertices. Preserve their line names and GUIDs. |
| `System.compare.json` | Versioned comparison report with input fingerprints, settings, counts, match evidence, ambiguity and differences. The top-level `issues` array is compatible with the current viewer. Each difference links back to its match evidence and before/after references. |
| `System.compare.seq` | Candidate equipment reference when available, under the same stem. |

Use that common stem so WindMil Review groups the files into one model. Existing issue entries can locate a candidate element by `std_name` and show its full MPT path. For an object present only in the baseline, use a distinct issue identifier and supply a baseline point or endpoints in `candidates`. The current viewer uses these coordinates to locate it. The next viewer iteration can draw full baseline paths from JSON and add before/after highlighting and filters for geometry, topology and reachability.

Example issue payload for a matched fixture whose phase-B attachment changed:

```json
{
  "severity": "warning",
  "code": "phase_parent_changed",
  "element": "candidate_span",
  "std_name": "candidate_span",
  "detail": "Phase B moved to a different physical parent.",
  "change_id": "C-00042",
  "phase": "B",
  "before": { "element": "baseline_span", "parent": "baseline_parent" },
  "after": { "element": "candidate_span", "parent": "candidate_parent" },
  "match": { "basis": ["type", "endpoints", "polyline"] }
}
```

## Astatula pilot

The pilot compared two archived WindMil exports of Astatula, one created from the native MultiSpeak import and one from the adapter import. It used type plus coordinates rounded to three decimal places for the geometry probe. This rounding step measured separability in this sample. Set actual matching tolerances from representative exports and verified coordinate units.

| Check | Result |
|---|---:|
| STD elements per export | 6,103 |
| Shared element names | 6,102 |
| Shared element GUIDs | 0 |
| Unique type + geometry pairs using endpoints for lines | 6,052 |
| Unique pairs with MPT geometry | 6,058 |
| Co-located switch pairs still ambiguous from geometry alone | 22 |
| Switch pairs resolved by unchanged matched parents or ROOT in the pilot | 9 of 22 |

The full-MPT pilot located one source with different names at the same coordinates. It found eight direct-parent differences among accepted geometry matches for follow-up. Those are candidates for topology review. The pilot did not evaluate phase-aware graph equivalence. A separate comparison to the current raw adapter sample found 77 baseline-only inactive consumers by name, which is a useful regression case for distinguishing expected filtering from missing active equipment.

The current WindMil Review parser accepted a same-stem STD, MPT and JSON probe for the 6,026-element candidate. It linked all 4,033 MPT vertices, resolved a candidate issue to its polyline, and located a baseline-only issue from its coordinates. This exercised the viewer's model parsing and issue-target functions. Browser rendering, the full-system comparison and solved-flow comparison remain to be verified.

## Implementation and acceptance

1. Build the Python comparator around the existing STD/MPT definitions and phase-reference handling. Emit match evidence, counts and the review files. Verify that each input row has a disposition and that rerunning the same files gives deterministic results.
2. Add switch side matching, phase-aware parent comparison and source reachability. Test a pure rename and regenerated GUIDs, reciprocal open pairs, A/B label swaps, split/merged spans, an altered phase parent, an open/closed change, and an unresolved ambiguous group. Confirm that a pure rename produces zero electrical differences.
3. Run the comparison on the full integrated model and the corresponding native or previously approved baseline. Sample ambiguous cases across stations and calibrate tolerances from those cases. Confirm that candidate STD/MPT references and review map selections resolve. Add comparable solved results when both runs are available.
