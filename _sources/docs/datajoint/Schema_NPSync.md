# Schema - mousear_np_sync

**Module**: `dj_pipeline/schemas/mousear_np_sync.py`

`mousear_np_sync` maps MouseAR task time to each probe's time using the
shared 32-bit hardware barcodes. It builds on the
[VR4Mice sync implementation](https://github.com/MMathisLab/FreelyMovingVR4Mice/blob/main/dj_pipeline/vr4mice/schema/np_sync.py),
using MouseAR's existing `TeensyBarcodes` and the NP pipeline's
`ProbeBarcodeExtraction.Event`.

## Setup

Install the NP pipeline into the same Python environment, or expose its `src`
directory on `PYTHONPATH`. For a local checkout:

```bash
python -m pip install -e /path/to/freelymoving_np_pipeline
```

Both pipelines and `base_schemas` must use the same MySQL server and DataJoint
connection. Set `NP_SCHEMA_TAG` to the existing NP deployment prefix (the NP
pipeline defaults to `NP_`); `TAG` independently controls MouseAR schemas. The
new schema follows this repo's naming convention: `${TAG}_mousear_np_sync`.
### Docker

For a new deployment, start from [`.env.example`](../../dj_pipeline/.env.example).
For an existing deployment, add these NP settings to the current `dj_pipeline/.env`:

```bash
NP_PIPELINE_SRC_PATH=/path/to/freelymoving_np_pipeline
INCLUDE_NP_SYNC=True
NP_SCHEMA_TAG=NP_
NP_SYNC_PARAMSET_ID=0
```

From `dj_pipeline/`, rebuild the client once for the core dependency requirements,
then recreate it to apply the mount and environment:

```bash
make client_build
docker compose up -d --force-recreate client
docker compose exec -T client python -c 'import np_pipeline; print(np_pipeline.__file__)'
```

Compose bind-mounts the checkout read-only at `/opt/np_pipeline` and prepends
`/opt/np_pipeline/src` to `PYTHONPATH`, following the
[FreelyMoving deployment approach](https://github.com/MMathisLab/FreelyMovingVR4Mice/blob/main/dj_pipeline/docker-compose.yml).
It does not copy the repository into the image or install its sorting/GPU extras.
The image includes the NP schemas' core DataJoint and NumPy requirements.
Use an existing checkout directory; a nonexistent mount source fails at container
startup rather than silently creating an empty directory.

Without a path, Compose mounts the tracked empty `np_pipeline_stub` directory.
With `INCLUDE_NP_SYNC=False` (the default), behavior-only population needs no NP
checkout. Explicitly requesting sync without the package raises an import error.
ERD discovery skips the optional schema only when `np_pipeline` itself is missing;
transitive dependency errors and database errors still propagate.

Normal probe sync reads database barcode events and needs no NP raw-data mount.
For the exceptional OneBox side-loading script, also mount the raw recording
files and provide an in-container `--recording-root` path. Host-only raw paths
stored in the NP database are not automatically visible inside this container.

## Population

Before populating sync:

1. Populate `SessionDataset`, `UnitySession`, and `TeensyBarcodes` in MouseAR.
2. In the NP pipeline, ingest the recording and populate
   `RecordingSessionLink` and `ProbeBarcodeExtraction`.
3. Check that the two session links refer to the same full `base_schemas.exp.Session`
   key. Sync uses these confirmed links and successful probe extractions, never
   searches for a recording by similar timestamps or matching payloads alone.
4. Legacy MouseAR sessions need a valid `task_start_time_ref` and `aligned=True`
   barcode extraction. Use the existing
   [task-start backfill workflow](../../dj_pipeline/scripts/backfill_task_start_time.py)
   and recompute the affected `TeensyBarcodes` before syncing.

Run sync independently from the repository root:

```bash
python -m dj_pipeline.populate_np_sync
```

This selects parameter set `0` by default. Choose another registered set for a run
with `--paramset-id`, or set `NP_SYNC_PARAMSET_ID` for either entry point:

```bash
python -m dj_pipeline.populate_np_sync --paramset-id 1
```

Or set `INCLUDE_NP_SYNC=True` in the environment used to run `populate.py`.
Both entry points use `suppress_errors=True, reserve_jobs=True`. Quality failures
raise before inserting results and are handled by DataJoint's job/error mechanism. The sync
step consumes NP tables; it does not ingest neural data or populate NP session links.

## Tables and parameters

One `BarcodeSync` row is stored per dataset, recording, probe serial number, and
`sync_paramset_id`. The default parameter set is `0`. Multiple probes retain
independent clock mappings. `SyncParameters` records the thresholds; register a
new ID to change them, for example:

```python
from dataclasses import replace

from dj_pipeline.populate_np_sync import populate_np_sync
from dj_pipeline.schemas.mousear_np_sync import SyncParameters
from dj_pipeline.schemas.utils.np_sync import SyncConfig

config = replace(SyncConfig(), max_rmse_ms=10.0)
SyncParameters.insert1({
    "sync_paramset_id": 1,
    "description": "Stricter RMS residual limit",
    "parameters": config.to_dict(),
})
populate_np_sync(sync_paramset_id=1, reserve_jobs=True)
# Optionally narrow the run to a dataset while choosing its configuration:
populate_np_sync({"dataset_id": "<MouseAR dataset>"}, sync_paramset_id=1, reserve_jobs=True)
```

Do not edit a used parameter set. Each result also snapshots its parameters and
alignment implementation version. The selected `sync_paramset_id` becomes part of
each result's primary key, so results from different configurations can coexist.
No per-session parameter assignment table is needed: the population call selects
the configuration for that run. An explicit argument overrides `NP_SYNC_PARAMSET_ID`;
otherwise the environment selects the ID, defaulting to `0`. An unregistered ID
raises an error before jobs are scheduled.

Adding a parameter set does not schedule it through the population helper.
The underlying DataJoint `BarcodeSync.populate()` still enumerates all eligible
parameter sets if called without a restriction. Use `populate_np_sync(...)` for
normal runs, or pass `{"sync_paramset_id": ...}` when calling the table directly.

`BarcodeSync` has three foreign keys: `TeensyBarcodes`, `ProbeBarcodeExtraction`,
and `SyncParameters`. Session links select eligible pairs through `key_source`;
they are not parents of the stored alignment. Deleting a barcode extraction
reaches its sync results through DataJoint's dependency graph. Deleting a session
association leaves existing numerical alignments intact, and changing an
association does not automatically recompute them.

## One-off DAQ recovery

For the exceptional sessions without saved probe TTL events, use the standalone
[side-loading script](../../dj_pipeline/scripts/sideload_np_sync_from_onebox.py).
This path does not add source-selection fields or change normal population.
Run once per affected dataset/recording/probe from the repository root:

```bash
python -m dj_pipeline.scripts.sideload_np_sync_from_onebox \
    --dataset-id '<MouseAR dataset>' \
    --recording-id '<NP recording>' \
    --probe-serial-number '<probe serial>' \
    --daq-stream-index 0 \
    --paramset-id 0 \
    --dry-run
```

The command reports the fit and quality metrics. Remove `--dry-run` to insert
the normal `BarcodeSync` and `TiePoint` rows in one transaction. Existing sync
results are never replaced. `--recording-root` can override the raw source location.
The regular `SyncParameters` row supplies fitting thresholds only.

Prerequisites:

- Both session links must match, and aligned `TeensyBarcodes` must exist.
- `ProbeBarcodeExtraction` must have an existing master row reporting
  `missing_ttl_events` or `no_events`. Run the NP extraction first if that row is
  absent: the restored sync foreign key requires it. The script does not create
  probe events or change the extraction status.
- The selected `OneBoxBarcodeExtraction` must report `success`.
- Both continuous streams must have shared-clock timestamps from the same
  Open Ephys Record Node, with their clock/sample files available on a mounted
  recording source. The script rejects missing clocks, clock resets and
  incompatible sample metadata.

The DAQ timestamp lookup tolerates isolated backward adjustments of at most
100 microseconds, including at file-processing chunk boundaries. The cumulative
backward excursion from the preceding maximum must also stay within that limit;
sustained non-increasing runs are rejected. These small adjustments can occur
when Open Ephys updates its clock scaling. The original timestamps are used
unchanged at each barcode's native sample index. The probe timestamp vector must
remain strictly increasing because recovery searches that vector by timestamp.
Per-block adjustment counts and maximum excursions are recorded in
`quality_summary['sideload']['daq_clock_adjustments']` and the command's report.

The script reads each DAQ barcode's synchronized timestamp and converts it into
probe sample-relative seconds, accounting for stream offsets, clock scaling and
concatenated recording blocks. For multiple acquisition blocks, it fits each
block separately: task time retains recording pauses, while concatenated probe
time removes them. Each block must pass the usual alignment quality gates.
Per-block models and accepted support boundaries are stored in
`quality_summary['block_models']`, without additional tables or columns.
Both conversion methods respect these boundaries in both directions and return
`None` between blocks, even with `extrapolate=True`. Explicit extrapolation uses
only the first/last block's line outside the full supported interval.

For these multi-block results, scalar `slope`/`intercept` describe the first block;
residual and R-squared summaries aggregate the within-block fits. Use
`align_timepoints`/`align_timepoints_lin` instead of applying scalar coefficients
directly. See the
[Open Ephys synchronization documentation](https://open-ephys.github.io/gui-docs/User-Manual/Synchronization.html)
for acquisition configuration; a good task/DAQ fit does not independently verify
that the two Open Ephys streams shared a clock.

Recovery provenance, DAQ stream identity, decoder configuration and clock
conversion diagnostics are stored in `quality_summary['sideload']`. Downstream
code continues to use `BarcodeSync.align_timepoints` with the usual key. The
exceptional DAQ source has no foreign key in this schema; if that extraction is
later corrected, explicitly remove and recover its side-loaded sync results.

## Time conversion

```python
from dj_pipeline.schemas.mousear_np_sync import BarcodeSync

key = {
    "dataset_id": "<MouseAR dataset>",
    "recording_id": "<NP recording>",
    "probe_serial_number": "<probe serial>",
    "sync_paramset_id": 0,
}
probe_seconds = BarcodeSync.align_timepoints(key, [0.5, 1.0, None])
task_seconds = BarcodeSync.align_timepoints(
    key, probe_seconds, direction="probe_to_task"
)
# Optional global rate/offset fit:
probe_seconds_linear = BarcodeSync.align_timepoints_lin(key, [0.5, 1.0])
```

### Clock conventions

- **Task seconds** have the same origin as `UnitySession.UnityData.step_time`:
  host time minus `task_start_time_ref`. Pass event times in seconds, not game-step
  indices. This measures task-side timing; display latency remains a separate
  concern handled by `ScreenSync`.
- **Probe seconds** are `ProbeBarcodeExtraction.Event.onset_time`, relative to
  the first preprocessed recording sample. They are not wall time or OneBox DAQ
  seconds. Do not apply one probe's mapping to another probe's spikes.
- MouseAR's existing barcode decoder timestamps the low phase before the opening
  pulse; NP timestamps the rising edge. Sync locates the actual opening rising
  edge in the original MouseAR packet stream and reads its host timestamp. This
  removes the wrapper-phase mismatch without changing existing barcode rows.
  If recording begins during the initial low phase, the decoder's negative
  pre-wrapper index is stored as `0`; sync accepts the earlier observed rising
  edge only when its opening pulse has the expected wrapper width.
  An isolated missing or inconsistent opening edge is marked as an unsupported
  timestamp, without shifting it to a different pulse. Population and side-loading
  require at least `SyncConfig.min_overlap` of all task barcode anchors to be
  valid (90% by default), then apply the usual matching and fit-quality gates.
  Excluded barcode positions, stored/observed/expected edge indices and sampling
  rate are recorded in `quality_summary['opening_edge_validation']`; excluded
  events also contribute to `n_nonfinite_task_events`. Structural errors such as
  mismatched sample/clock lengths, ambiguous multiple BarcodeTTL streams or clock
  resets still raise errors. Direct calls to `opening_edge_task_times` remain
  strict by default for diagnostic use.
- Conversion defaults to piecewise interpolation between accepted tie points.
  Missing inputs, times outside the first/last accepted barcode, and gaps over
  30 task seconds return `None`. Exact measured knots remain usable beside gaps.
  The global linear method spans internal gaps but is also bounded by default.
  `extrapolate=True` explicitly enables the global line outside shared support;
  its accuracy is not established by the barcode residuals inside support.

## Quality gates

Initial quality gates require at least 20 accepted barcodes spanning 60 seconds,
90% overlap in each stream's common matched interval, RMS residual at most 15 ms,
maximum residual at most 30 ms, and clock drift at most 1000 ppm. At most 5% of
matched candidates may be rejected as residual outliers. These are configurable
starting limits, not empirically calibrated MouseAR accuracy estimates. Unmatched
recording tails are excluded from the overlap gate; full-stream overlap is also
reported. Every occurrence of a repeated payload is excluded as ambiguous,
including after generator resets, even if another occurrence has an unsupported
timestamp or belongs to a different recovery block. Ambiguity is determined before
filtering timestamps or slicing blocks. Counter wrap is handled in chronological order.

## Diagnostics

Inspect `quality_summary` for event counts, discarded/ambiguous events, overlap,
supported intervals, gaps and drift. `BarcodeSync.TiePoint` stores all unambiguous
matched candidates, their residuals and whether they were used. Interpolators are
reconstructed from numerical tie points, with no pickled Python callables.
`r2` is diagnostic; the gates use timing residuals, completeness and clock drift.
