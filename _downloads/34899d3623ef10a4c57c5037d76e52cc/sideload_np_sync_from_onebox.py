"""One-off recovery of BarcodeSync rows from OneBox barcodes.

Run from the repository root with --help for arguments. --dry-run computes and
reports the fit without inserting sync rows. Existing results are never replaced.
Requires an existing ProbeBarcodeExtraction master (missing_ttl_events/no_events
is fine) to satisfy the normal sync table FK; no probe events are fabricated.
"""

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from dj_pipeline.schemas.utils.np_sync import (
    align_barcodes,
    ALIGNMENT_VERSION,
    BarcodeAlignment,
    opening_edge_task_times,
    SyncConfig,
)

# The DAQ clock is read by native sample index, not inverted. Allow isolated
# sub-0.1-ms synchronization adjustments without altering the stored timestamps.
MAX_DAQ_TIMESTAMP_BACKSTEP_S = 100e-6


def _clock_arrays(root, row, *, require_samples, diagnostics=None):
    folder = root / row["stream_path"]
    timestamp_path = folder / "timestamps.npy"
    legacy_path = folder / "synchronized_timestamps.npy"
    if legacy_path.is_file():
        timestamp_path = legacy_path
    if not timestamp_path.is_file():
        raise ValueError(f"Missing Open Ephys synchronized timestamps: {timestamp_path}")
    times = np.load(timestamp_path, mmap_mode="r", allow_pickle=False)
    if (
        times.ndim != 1
        or len(times) != row["sample_count"]
        or not len(times)
        or not np.issubdtype(times.dtype, np.floating)
    ):
        raise ValueError(f"Timestamp count disagrees with stream metadata: {folder}")
    # The synchronizer may not have locked when recording began. Allow a prefix
    # of -1 sentinels. The probe clock must be strictly increasing for inversion;
    # the DAQ clock may contain bounded, isolated synchronization adjustments.
    first = 0
    previous = None
    found_valid = False
    previous_peak = None
    previous_nonpositive = False
    n_backward = n_repeated = 0
    max_backward = max_excursion = 0.0
    chunk_size = 1_000_000
    for start in range(0, len(times), chunk_size):
        chunk = np.asarray(times[start : start + chunk_size])
        if not np.isfinite(chunk).all():
            raise ValueError(f"Non-finite Open Ephys timestamps: {folder}")
        if not found_valid:
            valid = np.flatnonzero(chunk >= 0)
            if not len(valid):
                if np.any(chunk != -1):
                    raise ValueError(f"Invalid Open Ephys clock sentinel: {folder}")
                continue
            offset = int(valid[0])
            if np.any(chunk[:offset] != -1):
                raise ValueError(f"Invalid Open Ephys clock sentinel: {folder}")
            first = start + offset
            chunk = chunk[offset:]
            found_valid = True
        if np.any(chunk < 0):
            raise ValueError(
                f"Open Ephys synchronized clock resets or loses synchronization: {folder}"
            )
        delta = np.diff(chunk) if previous is None else np.diff(chunk, prepend=previous)
        if require_samples:
            peak = np.maximum.accumulate(chunk)
            if previous_peak is not None:
                peak = np.maximum(peak, previous_peak)
            excursion = peak - chunk
            local_excursion = float(np.max(excursion))
            if local_excursion > MAX_DAQ_TIMESTAMP_BACKSTEP_S:
                raise ValueError(
                    "DAQ synchronized clock exceeds the backward-adjustment limit: "
                    f"excursion={local_excursion * 1e6:.3f} us, "
                    f"limit={MAX_DAQ_TIMESTAMP_BACKSTEP_S * 1e6:.0f} us: {folder}"
                )
            nonpositive = delta <= 0
            if np.any(nonpositive[:-1] & nonpositive[1:]) or (
                previous_nonpositive and len(nonpositive) and nonpositive[0]
            ):
                raise ValueError(
                    f"DAQ synchronized clock has a sustained non-increasing run: {folder}"
                )
            previous_nonpositive = bool(nonpositive[-1]) if len(nonpositive) else False
            previous_peak = float(peak[-1])
            n_backward += int(np.sum(delta < 0))
            n_repeated += int(np.sum(delta == 0))
            if len(delta):
                max_backward = max(max_backward, float(max(0, -np.min(delta))))
            max_excursion = max(max_excursion, local_excursion)
        elif np.any(delta <= 0):
            raise ValueError(
                "Probe synchronized clock must be strictly increasing for timestamp inversion: "
                f"minimum_step={float(np.min(delta)):.9g} s: {folder}"
            )
        previous = float(chunk[-1])
    if not found_valid or len(times) - first < 2:
        raise ValueError(f"No usable Open Ephys synchronized clock: {folder}")
    if diagnostics is not None:
        diagnostics.update(
            {
                "n_backward_steps": n_backward,
                "n_repeated_timestamps": n_repeated,
                "max_backward_step_s": max_backward,
                "max_backward_excursion_s": max_excursion,
                "backward_limit_s": MAX_DAQ_TIMESTAMP_BACKSTEP_S,
            }
        )

    samples = None
    if require_samples:
        samples = np.load(folder / "sample_numbers.npy", mmap_mode="r", allow_pickle=False)
        if (
            samples.ndim != 1
            or len(samples) != len(times)
            or not np.issubdtype(samples.dtype, np.integer)
        ):
            raise ValueError(f"Invalid DAQ sample_numbers.npy: {folder}")
        # OneBoxBarcodeExtraction detects edges by continuous.dat index plus
        # start_sample. Gaps in native sample numbers invalidate that convention.
        origin = int(samples[0])
        if row["start_sample"] is None or origin != row["start_sample"]:
            raise ValueError(f"DAQ native sample origin is missing or inconsistent: {folder}")
        for start in range(0, len(samples), chunk_size):
            chunk = samples[start : start + chunk_size]
            if int(chunk[0]) != origin + start or np.any(np.diff(chunk) != 1):
                raise ValueError(
                    f"DAQ sample gaps invalidate extracted barcode sample indices: {folder}"
                )
    return times, first, samples


def onebox_samples_to_probe_seconds(
    onset_samples, *, recording_root, daq_blocks, probe_blocks, probe_sample_rate
):
    """Use the saved common Open Ephys clock, preserving the probe's sample basis.

    DAQ onsets are absolute native sample numbers, NOT OneBox Event.onset_time.
    For each acquisition block, read the DAQ sample's global timestamp, invert
    the probe's global timestamp vector, and divide its fractional sample index
    by the probe sample rate. Preceding blocks contribute their sample counts,
    matching the NP pipeline's concatenated SpikeInterface recording.

    Requires both streams to share one Record Node's synchronized timestamp
    reference. Unsupported events (pre-lock, outside probe support) return NaN;
    missing clocks, resets, overlapping blocks and incompatible metadata raise.
    """
    samples = np.asarray(onset_samples)
    if samples.ndim != 1 or not np.issubdtype(samples.dtype, np.integer):
        raise ValueError("DAQ onset samples must be a one-dimensional integer array")
    if not np.isfinite(probe_sample_rate) or probe_sample_rate <= 0:
        raise ValueError("A finite positive probe sample rate is required")
    root = Path(recording_root)
    daq = {r["block_index"]: r for r in daq_blocks}
    probe = {r["block_index"]: r for r in probe_blocks}
    if (
        not daq
        or daq.keys() != probe.keys()
        or len(daq) != len(daq_blocks)
        or len(probe) != len(probe_blocks)
    ):
        raise ValueError("DAQ and probe must have the same unique acquisition blocks")
    mapped = np.full(samples.shape, np.nan)
    assigned = np.zeros(samples.shape, dtype=bool)
    event_blocks = np.full(samples.shape, -1, dtype=np.int64)
    probe_offset = 0
    previous_daq_end = None
    previous_probe_end = None
    daq_clock_quality = []
    for index in sorted(probe):
        daq_row, probe_row = daq[index], probe[index]
        if Path(daq_row["stream_path"]).parent != Path(probe_row["stream_path"]).parent:
            raise ValueError("DAQ and probe streams must share a Record Node and recording block")
        daq_diagnostics = {"block_index": int(index)}
        daq_times, daq_first, native_samples = _clock_arrays(
            root, daq_row, require_samples=True, diagnostics=daq_diagnostics
        )
        daq_clock_quality.append(daq_diagnostics)
        probe_times, probe_first, _ = _clock_arrays(root, probe_row, require_samples=False)
        if (previous_daq_end is not None and daq_times[daq_first] <= previous_daq_end) or (
            previous_probe_end is not None and probe_times[probe_first] <= previous_probe_end
        ):
            raise ValueError("Open Ephys global clock resets or overlaps across acquisition blocks")
        previous_daq_end, previous_probe_end = float(daq_times[-1]), float(probe_times[-1])
        in_block = (samples >= native_samples[0]) & (samples <= native_samples[-1])
        if np.any(assigned & in_block):
            raise ValueError("DAQ barcode sample numbers are ambiguous across acquisition blocks")
        assigned |= in_block
        event_blocks[in_block] = index
        positions = np.flatnonzero(in_block)
        daq_indices = (samples[in_block] - native_samples[0]).astype(np.int64)
        global_times = np.asarray(daq_times[daq_indices], dtype=float)
        valid = (
            (daq_indices >= daq_first)
            & (global_times >= probe_times[probe_first])
            & (global_times <= probe_times[-1])
        )
        global_times, positions = global_times[valid], positions[valid]
        # Binary search stays lazy on large memory-mapped probe timestamp arrays.
        right = np.searchsorted(probe_times, global_times, side="left")
        right = np.clip(right, probe_first + 1, len(probe_times) - 1)
        left = right - 1
        fraction = (global_times - probe_times[left]) / (probe_times[right] - probe_times[left])
        supported = (
            (probe_times[right] - probe_times[left] <= 3 / probe_sample_rate)
            | (global_times == probe_times[left])
            | (global_times == probe_times[right])
        )
        mapped[positions[supported]] = (
            probe_offset + left[supported] + fraction[supported]
        ) / probe_sample_rate
        probe_offset += probe_row["sample_count"]
    if not assigned.all():
        raise ValueError("DAQ barcode onset samples fall outside the recorded acquisition blocks")
    return mapped, {
        "clock_conversion": "openephys_synchronized_timestamps",
        "n_unmapped_daq_events": int(np.sum(~np.isfinite(mapped))),
        "n_acquisition_blocks": len(probe),
        "event_block_indices": event_blocks.tolist(),
        "daq_clock_adjustments": daq_clock_quality,
    }


def _fit_recovery_blocks(task_times, task_values, probe_times, probe_values, event_blocks, config):
    """Fit each acquisition block without treating removed pauses as clock drift."""
    task_times, probe_times = np.asarray(task_times), np.asarray(probe_times)
    task_values, probe_values = np.asarray(task_values), np.asarray(probe_values)
    event_blocks = np.asarray(event_blocks)
    if event_blocks.shape != probe_times.shape:
        raise ValueError("Acquisition block labels must match neural barcode events")
    block_ids = np.unique(event_blocks)
    if len(block_ids) == 1:
        return align_barcodes(task_times, task_values, probe_times, probe_values, config=config)
    # A reset in a different block (including unsupported events) must not make a
    # payload appear unique when fitting the individual block slices.
    excluded = []
    for values in (task_values, probe_values):
        unique, counts = np.unique(values, return_counts=True)
        excluded.extend(unique[counts > 1])
    fits, models = [], []
    for block_id in block_ids:
        mask = event_blocks == block_id
        fit = align_barcodes(
            task_times,
            task_values,
            probe_times[mask],
            probe_values[mask],
            config=config,
            excluded_values=excluded,
        )
        model = {
            "block_index": int(block_id),
            "slope": fit.slope,
            "intercept": fit.intercept,
            "r2": fit.r2,
            "rmse_ms": fit.rmse_ms,
            "max_abs_residual_ms": fit.max_abs_residual_ms,
            "n_shared_barcodes": int(fit.inlier.sum()),
            **fit.quality,
        }
        if models and (
            model["task_start_s"] <= models[-1]["task_end_s"]
            or model["probe_start_s"] <= models[-1]["probe_end_s"]
        ):
            raise ValueError("Recovered block supports must be chronological and disjoint")
        fits.append(fit)
        models.append(model)
    if not fits:
        raise ValueError("No acquisition blocks have barcode events")
    arrays = {
        name: np.concatenate([getattr(f, name) for f in fits])
        for name in ("barcode_values", "task_times", "probe_times", "inlier", "residual_ms")
    }
    accepted = arrays["inlier"]
    residual = arrays["residual_ms"][accepted]
    rmse = float(np.sqrt(np.mean(residual**2)))
    max_residual = float(np.max(np.abs(residual)))
    variance = sum(
        float(np.sum((f.probe_times[f.inlier] - f.probe_times[f.inlier].mean()) ** 2)) for f in fits
    )
    r2 = float(1 - np.sum((residual / 1000) ** 2) / variance)
    quality = {
        "alignment_model": "per_acquisition_block",
        "block_models": models,
        "linear_coefficients_scope": "first_acquisition_block",
        "n_task_events": len(task_times),
        "n_probe_events": len(probe_times),
        "n_nonfinite_task_events": int((~np.isfinite(task_times)).sum()),
        "n_nonfinite_probe_events": int((~np.isfinite(probe_times)).sum()),
        "n_ambiguous_task_events": int(np.isin(task_values, excluded).sum()),
        "n_ambiguous_probe_events": int(np.isin(probe_values, excluded).sum()),
        "n_shared_candidates": len(accepted),
        "n_rejected_outliers": int((~accepted).sum()),
        "task_overlap": min(m["task_overlap"] for m in models),
        "probe_overlap": min(m["probe_overlap"] for m in models),
        "task_full_overlap": float(accepted.sum() / np.isfinite(task_times).sum()),
        "probe_full_overlap": float(accepted.sum() / np.isfinite(probe_times).sum()),
        "task_start_s": models[0]["task_start_s"],
        "task_end_s": models[-1]["task_end_s"],
        "probe_start_s": models[0]["probe_start_s"],
        "probe_end_s": models[-1]["probe_end_s"],
        "max_task_gap_s": float(np.max(np.diff(arrays["task_times"][accepted]))),
        "drift_ppm": max((m["drift_ppm"] for m in models), key=abs),
    }
    # Retain the first block's coefficients in legacy scalar columns; conversion
    # uses block_models. Residual summaries are aggregated from within-block fits.
    return BarcodeAlignment(
        fits[0].slope, fits[0].intercept, r2, rmse, max_residual, quality=quality, **arrays
    )


def _alignment_rows(key, fit, config, provenance, *, edge_quality=None):
    """Serialize the usual master/part rows, with recovery metadata in the blob."""
    quality = {**fit.quality, "sideload": provenance}
    if edge_quality is not None:
        quality["opening_edge_validation"] = edge_quality
    master = {
        **key,
        "alignment_version": ALIGNMENT_VERSION,
        "parameters": config.to_dict(),
        "slope": fit.slope,
        "intercept": fit.intercept,
        "r2": fit.r2,
        "rmse_ms": fit.rmse_ms,
        "max_abs_residual_ms": fit.max_abs_residual_ms,
        "n_shared_barcodes": int(fit.inlier.sum()),
        "n_rejected_outliers": quality["n_rejected_outliers"],
        **{
            name: quality[name]
            for name in ("task_start_s", "task_end_s", "probe_start_s", "probe_end_s")
        },
        "quality_summary": quality,
    }
    parts = [
        {
            **key,
            "tie_point_index": i,
            "barcode_value": int(value),
            "task_time": float(task),
            "probe_time": float(probe),
            "used_in_fit": bool(used),
            "residual_ms": float(residual),
        }
        for i, (value, task, probe, used, residual) in enumerate(
            zip(fit.barcode_values, fit.task_times, fit.probe_times, fit.inlier, fit.residual_ms)
        )
    ]
    return master, parts


def sideload_sync(
    *,
    dataset_id,
    recording_id,
    probe_serial_number,
    daq_stream_index,
    sync_paramset_id=0,
    recording_root=None,
    dry_run=False,
):
    """Compute one exceptional fit and atomically insert its normal sync rows.

    This does not modify neural barcode tables or fabricate missing probe events.
    The existing probe extraction master must report missing_ttl_events/no_events.
    Normal session-link checks and all configured alignment quality gates apply.
    """
    if (
        isinstance(daq_stream_index, (bool, np.bool_))
        or not isinstance(daq_stream_index, (int, np.integer))
        or daq_stream_index < 0
    ):
        raise ValueError("daq_stream_index must be a nonnegative integer")
    if (
        isinstance(sync_paramset_id, (bool, np.bool_))
        or not isinstance(sync_paramset_id, (int, np.integer))
        or not 0 <= sync_paramset_id <= 32767
    ):
        raise ValueError("sync_paramset_id must be an integer between 0 and 32767")
    # Lazy imports keep --help and clock tests independent of DB connections.
    from np_pipeline.ephys.recording import fetch_recording_root
    from np_pipeline.schemas import acquisition, barcodes, session_link

    from dj_pipeline.schemas.mousear_behavior import UnitySession
    from dj_pipeline.schemas.mousear_dataset import SessionDataset
    from dj_pipeline.schemas.mousear_np_sync import BarcodeSync, SyncParameters
    from dj_pipeline.schemas.mousear_screen_sync import TeensyBarcodes

    key = {
        "dataset_id": dataset_id,
        "recording_id": recording_id,
        "probe_serial_number": probe_serial_number,
        "sync_paramset_id": int(sync_paramset_id),
    }
    if len(BarcodeSync & key):
        raise ValueError(f"Sync result already exists; it will not be replaced: {key}")
    linked = (SessionDataset * session_link.RecordingSessionLink) & key
    if len(linked) != 1:
        raise ValueError(
            "Dataset and recording must have one confirmed matching experimental session"
        )
    probe_key = {"recording_id": recording_id, "probe_serial_number": probe_serial_number}
    extraction = barcodes.ProbeBarcodeExtraction & probe_key
    if len(extraction) != 1:
        raise ValueError(
            "Populate the probe extraction master first, even if it reports missing TTL events"
        )
    if extraction.fetch1("extraction_status") not in {"missing_ttl_events", "no_events"}:
        raise ValueError("Probe barcodes are available; use normal BarcodeSync population")
    daq_key = {"recording_id": recording_id, "daq_stream_index": int(daq_stream_index)}
    daq_extraction = (barcodes.OneBoxBarcodeExtraction & daq_key).fetch1()
    if daq_extraction["extraction_status"] != "success":
        raise ValueError("The selected OneBox barcode extraction must report success")
    config = SyncConfig(**(SyncParameters & key).fetch1("parameters"))
    barcode_info = (TeensyBarcodes & key).fetch1()
    if not barcode_info["aligned"]:
        raise ValueError("Backfill task_start_time_ref and recompute TeensyBarcodes first")
    streams = (UnitySession.TeensyStream & key & {"stream_family": "barcodettl"}).to_dicts(
        order_by="stream_id"
    )
    if len(streams) != 1 or streams[0]["timing_mode"] != "packet":
        raise ValueError("Recovery requires exactly one packet-aligned barcodettl stream")
    values, indices = (TeensyBarcodes.Barcode & key).to_arrays(
        "decoded_id", "stream_idx", order_by="barcode_idx"
    )
    edge_quality = {}
    task_times = opening_edge_task_times(
        streams[0]["values"],
        (UnitySession.TeensyData & key).fetch1("t_host"),
        indices,
        (UnitySession & key).fetch1("task_start_time_ref"),
        barcode_info["sample_rate_hz"],
        invalid="nan",
        diagnostics=edge_quality,
    )
    if np.isfinite(task_times).sum() < config.min_overlap * len(task_times):
        raise ValueError(f"Insufficient valid opening edges: {edge_quality}")
    neural_values, samples = (barcodes.OneBoxBarcodeExtraction.Event & daq_key).to_arrays(
        "barcode_value", "onset_sample", order_by="barcode_index"
    )
    probe_times, clock_quality = onebox_samples_to_probe_seconds(
        samples,
        recording_root=fetch_recording_root(probe_key, source_override=recording_root),
        daq_blocks=(acquisition.OneBoxDaq.StreamBlock & daq_key).to_dicts(order_by="block_index"),
        probe_blocks=(acquisition.RecordingProbe.StreamBlock & probe_key).to_dicts(
            order_by="block_index"
        ),
        probe_sample_rate=(acquisition.RecordingProbe & probe_key).fetch1("sample_rate"),
    )
    fit = _fit_recovery_blocks(
        task_times,
        values,
        probe_times,
        neural_values,
        clock_quality.pop("event_block_indices"),
        config,
    )
    master, parts = _alignment_rows(
        key,
        fit,
        config,
        {
            "script": "sideload_np_sync_from_onebox",
            "script_version": "1.1.2",
            "inserted_at_utc": datetime.now(timezone.utc).isoformat(),
            "barcode_source": "onebox",
            "recording_id": recording_id,
            "daq_stream_index": int(daq_stream_index),
            **clock_quality,
            "decoder_name": daq_extraction["decoder_name"],
            "decoder_version": daq_extraction["decoder_version"],
            "decoder_parameters": daq_extraction["decoder_parameters"],
        },
        edge_quality=edge_quality,
    )
    if not dry_run:
        with BarcodeSync.connection.transaction:
            if len(BarcodeSync & key):
                raise ValueError("Sync result was inserted concurrently; refusing to replace it")
            if len((SessionDataset * session_link.RecordingSessionLink) & key) != 1:
                raise ValueError("Session association changed while calculating the recovery fit")
            BarcodeSync.insert1(master, allow_direct_insert=True)
            BarcodeSync.TiePoint.insert(parts, allow_direct_insert=True)
    return {
        "key": key,
        "inserted": not dry_run,
        "n_shared_barcodes": master["n_shared_barcodes"],
        "rmse_ms": fit.rmse_ms,
        "max_abs_residual_ms": fit.max_abs_residual_ms,
        "drift_ppm": fit.quality["drift_ppm"],
        "daq_stream_index": int(daq_stream_index),
        "n_fitted_blocks": len(fit.quality.get("block_models", [None])),
        "n_invalid_task_opening_edges": edge_quality["n_invalid_events"],
        **clock_quality,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset-id", required=True)
    parser.add_argument("--recording-id", required=True)
    parser.add_argument("--probe-serial-number", required=True)
    parser.add_argument("--daq-stream-index", type=int, required=True)
    parser.add_argument("--paramset-id", type=int, default=0, dest="sync_paramset_id")
    parser.add_argument("--recording-root", help="Optional raw recording source override")
    parser.add_argument(
        "--dry-run", action="store_true", help="Compute and report without inserting sync rows"
    )
    print(json.dumps(sideload_sync(**vars(parser.parse_args(argv))), indent=2))


if __name__ == "__main__":
    main()
