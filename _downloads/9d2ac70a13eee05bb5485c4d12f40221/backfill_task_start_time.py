"""Backfill UnitySession.task_start_time_ref from raw session files.

``task_start_time_ref`` is a nullable column added to ``UnitySession`` so downstream tables
(e.g. ``TeensyBarcodes``) can align teensy ``t_host`` to the game ``step_time``/``game_step``.
It is now populated during ingestion from the raw file's ``task_start_time`` field, but sessions
ingested before the column existed have it NULL. This script reads the raw files and backfills them.

Workflow
--------
    python dj_pipeline/scripts/backfill_task_start_time.py [--dry-run]

For every session whose ``task_start_time_ref`` is NULL it loads the raw file and writes the
value via ``update1`` (pattern from repair_env_kv_params.py).

The column must already exist on the live table. If it does not, run ``UnitySession.alter()``
once (e.g. from a python shell) before running this script.

Options
-------
  --dry-run   Print what would be changed without touching the database.

Raw files are located via the RAW_DATA_PATH environment variable (used by
``UnitySession.load_data_from_file``).
"""

import argparse
import sys


def run(dry_run: bool) -> None:
    from dj_pipeline.schemas.mousear_behavior import UnitySession

    # The column must already exist on the live table (checked in both dry-run and live mode).
    # alter() is intentionally not run here so a dry-run never mutates the schema.
    if "task_start_time_ref" not in UnitySession.heading.names:
        print(
            "ERROR: task_start_time_ref column not present on UnitySession. "
            "Run UnitySession.alter() once to apply the schema change before backfilling.",
            file=sys.stderr,
        )
        sys.exit(1)

    missing = (UnitySession & "task_start_time_ref IS NULL").fetch("KEY")
    if not missing:
        print("No sessions with NULL task_start_time_ref — nothing to backfill.")
        return

    print(f"Found {len(missing)} session(s) with NULL task_start_time_ref.")
    updated = 0
    skipped = 0

    for key in missing:
        dataset_id = key["dataset_id"]
        try:
            behavior_data = UnitySession.load_data_from_file(dataset_id)
        except FileNotFoundError as exc:
            print(f"  [{dataset_id}] raw file not found, skipping: {exc}")
            skipped += 1
            continue

        t0 = behavior_data.get("task_start_time")
        if t0 is None:
            print(f"  [{dataset_id}] no 'task_start_time' in raw file, skipping")
            skipped += 1
            continue

        print(f"  [{dataset_id}] task_start_time_ref -> {float(t0)}", end="")
        if dry_run:
            print("  (dry-run, not applied)")
        else:
            UnitySession.update1({**key, "task_start_time_ref": float(t0)})
            print()
            updated += 1

    if dry_run:
        print("\nDry-run complete — no changes made.")
        return

    print(f"\nBackfilled {updated} session(s); skipped {skipped}.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print planned changes without modifying the database",
    )
    args = parser.parse_args()
    run(dry_run=args.dry_run)


if __name__ == "__main__":
    main()
