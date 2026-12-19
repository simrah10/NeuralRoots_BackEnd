"""CLI tool to import AGMARKNET mandi price CSV files into MongoDB Atlas safely and idempotently.

Usage (from backend/ directory):
    python scripts/import_mandi_csv.py --csv data/agmarknet_mandi_prices.csv
    python scripts/import_mandi_csv.py --csv path/to/updated.csv --dry-run
    python scripts/import_mandi_csv.py   # auto-picks single CSV in backend/data/
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from config import Config
from database.db import DatabaseConnectionError, get_db
from services.mandi_import_service import (
    DEFAULT_DATA_SOURCE,
    DEFAULT_DATA_SOURCE_LABEL,
    import_mandi_csv_to_db,
    parse_mandi_csv,
)

logging.basicConfig(
    level=logging.INFO,
    format="[%(levelname)s] %(message)s",
    stream=sys.stdout,
)
logger = logging.getLogger(__name__)


def _resolve_csv_path(explicit_path: str | None) -> Path:
    if explicit_path:
        path = Path(explicit_path)
        if not path.is_absolute():
            # Allow passing paths relative to current working dir OR backend/
            if not path.exists() and (BACKEND_DIR / path).exists():
                path = BACKEND_DIR / path
        if not path.exists() or not path.is_file():
            raise FileNotFoundError(f"CSV file not found: {explicit_path}")
        return path.resolve()

    data_dir = BACKEND_DIR / "data"
    csv_files = sorted(data_dir.glob("*.csv")) if data_dir.exists() else []
    if len(csv_files) == 1:
        return csv_files[0].resolve()
    if len(csv_files) > 1:
        names = ", ".join(p.name for p in csv_files)
        raise FileNotFoundError(
            f"Multiple CSV files found in {data_dir} ({names}). Please pass --csv <path>."
        )
    raise FileNotFoundError(
        "No CSV file specified and none found in backend/data/. Please pass --csv <path>."
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Import AGMARKNET mandi price CSV into MongoDB Atlas collection 'mandi_prices'."
    )
    parser.add_argument("--csv", dest="csv_path", default=None, help="Path to AGMARKNET CSV file.")
    parser.add_argument(
        "--source",
        dest="source_label",
        default=DEFAULT_DATA_SOURCE_LABEL,
        help="Human-readable data source label stored on imported records.",
    )
    parser.add_argument(
        "--data-source",
        dest="data_source",
        default=DEFAULT_DATA_SOURCE,
        help="Machine-readable data source identifier.",
    )
    parser.add_argument(
        "--db",
        dest="db_name",
        default=None,
        help="Optional MongoDB database name override (defaults to MONGODB_DATABASE).",
    )
    parser.add_argument(
        "--batch-size",
        dest="batch_size",
        type=int,
        default=500,
        help="Number of records processed per MongoDB bulk batch (default: 500).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate and inspect the CSV without connecting or writing to MongoDB.",
    )
    args = parser.parse_args(argv)

    try:
        csv_path = _resolve_csv_path(args.csv_path)
    except FileNotFoundError as exc:
        logger.error("%s", exc)
        return 1

    try:
        if args.dry_run:
            parsed = parse_mandi_csv(
                csv_path,
                source_label=args.source_label,
                data_source=args.data_source,
            )
            summary = {
                "fileName": parsed["fileName"],
                "encoding": parsed["encoding"],
                "dryRun": True,
                "detectedHeaders": parsed["detectedHeaders"],
                "mappedColumns": parsed["mappedColumns"],
                "totalRows": parsed["totalRows"],
                "validUniqueRows": len(parsed["validRecords"]),
                "duplicateInFileCount": parsed["duplicateInFileCount"],
                "invalidCount": parsed["invalidCount"],
                "invalidRows": parsed["invalidRows"][:25],
                "warningCount": parsed["warningCount"],
                "warnings": parsed["warnings"][:25],
            }
            print(json.dumps(summary, indent=2))
            return 0

        db = get_db(args.db_name or Config.MONGODB_DATABASE)
        db.command("ping")
        summary = import_mandi_csv_to_db(
            csv_path=csv_path,
            db=db,
            source_label=args.source_label,
            data_source=args.data_source,
            dry_run=False,
            batch_size=args.batch_size,
        )
        print(json.dumps(summary, indent=2))
        return 0
    except DatabaseConnectionError as exc:
        logger.error("MongoDB connection error: %s", exc.message)
        return 2
    except Exception as exc:
        logger.error("Import failed: %s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
