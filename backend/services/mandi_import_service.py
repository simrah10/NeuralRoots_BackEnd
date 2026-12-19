"""AGMARKNET CSV normalization, validation, deduplication, and MongoDB import service."""

from __future__ import annotations

import csv
import hashlib
import logging
import math
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from pymongo import UpdateOne
from pymongo.collection import Collection as PyMongoCollection
from pymongo.database import Database
from pymongo.errors import BulkWriteError, DuplicateKeyError, PyMongoError

from database.db import ensure_mandi_indexes

logger = logging.getLogger(__name__)

COLLECTION_NAME = "mandi_prices"
DEFAULT_DATA_SOURCE = "agmarknet_csv"
DEFAULT_DATA_SOURCE_LABEL = "AGMARKNET CSV Import"
PRICE_UNIT = "INR/quintal"

# Decode XML-escaped header characters produced by AGMARKNET / data.gov.in exports (e.g. _x0020_)
_XML_HEX_PATTERN = re.compile(r"_x([0-9a-fA-F]{4})_")
_CURRENCY_PATTERN = re.compile(r"(?:₹|rs\.?|inr|/q(?:uintal)?|,|\s)+", re.IGNORECASE)
_QTY_UNIT_SUFFIX_PATTERN = re.compile(r"\s*(?:tonnes?|metric\s*tons?|mt|quintals?|qtls?|qtl|kgs?|kg)\s*$", re.IGNORECASE)
_MISSING_TOKENS = {"", "na", "n/a", "null", "none", "-", "--", "nr", "nil", "nan", "not reported", "not available"}

# Canonical column alias map (keys are normalized header tokens)
COLUMN_ALIASES: dict[str, tuple[str, ...]] = {
    "state": ("state", "state name", "statename"),
    "district": ("district", "district name", "districtname"),
    "market": ("market", "market name", "mandi", "apmc", "market yard"),
    "commodity": ("commodity", "commodity name", "crop", "crop name"),
    "variety": ("variety", "variety name", "crop variety"),
    "grade": ("grade", "quality grade", "faq"),
    "arrival_date": ("arrival date", "price date", "reported date", "date", "arrivaldate"),
    "min_price": ("min price", "minimum price", "min price rs quintal", "minprice"),
    "max_price": ("max price", "maximum price", "max price rs quintal", "maxprice"),
    "modal_price": ("modal price", "model price", "modal price rs quintal", "modalprice"),
    "quantity": ("arrivals", "arrival qty", "arrival quantity", "quantity", "qty", "arrivals in tonnes", "arrivals tonnes", "arrival quantity quintals"),
}

REQUIRED_COLUMNS = ("state", "district", "market", "commodity", "arrival_date")
PRICE_COLUMNS = ("min_price", "max_price", "modal_price")

# Known AGMARKNET naming quirks / typos -> clean canonical display name
COMMODITY_DISPLAY_MAP: dict[str, str] = {
    "raddish": "Radish",
    "radish": "Radish",
    "bengal gram(gram)(whole)": "Bengal Gram (Whole)",
    "bengal gram (gram) (whole)": "Bengal Gram (Whole)",
    "bajra(pearl millet/cumbu)": "Bajra (Pearl Millet)",
    "bajra (pearl millet/cumbu)": "Bajra (Pearl Millet)",
    "paddy(common)": "Paddy (Common)",
    "paddy(fine/superfine/grade a)": "Paddy (Fine/Superfine/Grade A)",
    "paddy(dhan)(common)": "Paddy (Common)",
    "paddy(dhan)(basmati)": "Paddy (Basmati)",
    "ground nut seed": "Groundnut Seed",
    "groundnut seed": "Groundnut Seed",
    "groundnut": "Groundnut",
    "soyabean": "Soybean",
    "soybean": "Soybean",
    "bhindi(ladies finger)": "Bhindi (Ladies Finger)",
    "green chilli": "Green Chilli",
    "field pea": "Field Pea",
}

# Map AGMARKNET commodity keys to NeuralRoots internal crop IDs (matching SEED_CROPS where applicable)
CROP_ID_MAP: dict[str, str] = {
    "paddy": "rice",
    "paddy (common)": "rice",
    "paddy (fine/superfine/grade a)": "rice",
    "paddy (basmati)": "rice",
    "rice": "rice",
    "wheat": "wheat",
    "tomato": "tomato",
    "onion": "onion",
    "potato": "potato",
    "soybean": "soybean",
    "bengal gram (whole)": "bengal-gram",
    "bengal gram": "bengal-gram",
    "bajra (pearl millet)": "bajra",
    "bajra": "bajra",
    "groundnut seed": "groundnut-seed",
    "groundnut": "groundnut",
    "cotton": "cotton",
    "radish": "radish",
    "turnip": "turnip",
    "field pea": "field-pea",
    "carrot": "carrot",
    "apple": "apple",
    "cauliflower": "cauliflower",
    "banana": "banana",
}

# Accepted arrival date formats (DD/MM/YYYY prioritized for Indian AGMARKNET data)
DATE_FORMATS: tuple[str, ...] = (
    "%d/%m/%Y",
    "%d-%m-%Y",
    "%Y-%m-%d",
    "%Y/%m/%d",
    "%d.%m.%Y",
    "%d/%m/%y",
    "%d-%m-%y",
    "%d-%b-%Y",
    "%d %b %Y",
    "%d-%B-%Y",
    "%d %B %Y",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M:%S",
    "%d/%m/%Y %H:%M:%S",
    "%m/%d/%Y",
)


def decode_csv_header(raw_header: str) -> str:
    """Decode BOM, XML escapes (_x0020_), underscores, and spacing into a normalized key."""
    cleaned = raw_header.replace("\ufeff", "").strip()
    cleaned = _XML_HEX_PATTERN.sub(lambda m: chr(int(m.group(1), 16)), cleaned)
    cleaned = cleaned.replace("_", " ")
    cleaned = re.sub(r"[^\w\s]+", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip().lower()
    return cleaned


def clean_text(value: Any) -> str:
    """Trim and collapse internal whitespace."""
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value)).strip()


def normalize_key(value: Any) -> str:
    """Normalize text for case-insensitive matching and unique compound keys."""
    return clean_text(value).lower()


def slugify_crop_id(name: str) -> str:
    """Create a deterministic URL-safe crop slug."""
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def normalize_commodity(raw_commodity: str) -> tuple[str, str]:
    """Return (commodity_normalized_display, canonical_crop_id) without losing raw name."""
    cleaned = clean_text(raw_commodity)
    lower = cleaned.lower()

    if lower in COMMODITY_DISPLAY_MAP:
        display = COMMODITY_DISPLAY_MAP[lower]
    else:
        # Collapse extra spaces while spacing parentheses nicely e.g. "Foo(Bar)" -> "Foo (Bar)"
        spaced = re.sub(r"(\w)\(", r"\1 (", cleaned)
        display = re.sub(r"\s+", " ", spaced).strip()

    display_lower = display.lower()
    if display_lower in CROP_ID_MAP:
        crop_id = CROP_ID_MAP[display_lower]
    elif display_lower.startswith("paddy") or display_lower.startswith("rice "):
        crop_id = "rice"
    elif display_lower.startswith("wheat"):
        crop_id = "wheat"
    elif display_lower.startswith("soybean") or display_lower.startswith("soyabean"):
        crop_id = "soybean"
    elif display_lower.startswith("tomato"):
        crop_id = "tomato"
    elif display_lower.startswith("onion"):
        crop_id = "onion"
    elif display_lower.startswith("potato"):
        crop_id = "potato"
    else:
        crop_id = slugify_crop_id(display)

    return display, crop_id


def parse_arrival_date(raw_date: Any) -> Optional[tuple[str, datetime]]:
    """Parse multiple AGMARKNET/ISO date formats into (YYYY-MM-DD, UTC midnight datetime)."""
    cleaned = clean_text(raw_date)
    if cleaned.lower() in _MISSING_TOKENS:
        return None

    # Handle ISO strings with trailing Z or timezone offset
    iso_candidate = cleaned.replace("Z", "+00:00")
    if re.match(r"^\d{4}-\d{2}-\d{2}T", iso_candidate):
        try:
            dt = datetime.fromisoformat(iso_candidate)
            return dt.strftime("%Y-%m-%d"), datetime(dt.year, dt.month, dt.day, tzinfo=timezone.utc)
        except ValueError:
            pass

    for fmt in DATE_FORMATS:
        try:
            dt = datetime.strptime(cleaned, fmt)
            # Sanity check year bounds to prevent accidental garbage dates
            if dt.year < 2000 or dt.year > 2100:
                return None
            return dt.strftime("%Y-%m-%d"), datetime(dt.year, dt.month, dt.day, tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def parse_price(raw_value: Any) -> tuple[Optional[float], Optional[str]]:
    """Parse a numeric price value; returns (price_or_none, error_reason_or_none)."""
    cleaned = clean_text(raw_value)
    if cleaned.lower() in _MISSING_TOKENS:
        return None, None

    stripped = _CURRENCY_PATTERN.sub("", cleaned)
    if not stripped:
        return None, None

    try:
        val = float(stripped)
    except ValueError:
        return None, f"unparseable_price:{cleaned}"

    if math.isnan(val) or math.isinf(val):
        return None, f"invalid_price:{cleaned}"
    if val < 0:
        return None, f"negative_price:{cleaned}"
    if val == 0:
        # AGMARKNET exports sometimes encode unreported prices as 0; treat as missing, never ₹0
        return None, None

    return round(val, 2), None


def parse_quantity(raw_value: Any, quantity_header: str = "") -> tuple[Optional[float], Optional[str]]:
    """Parse optional arrival quantity value and infer unit from header/value."""
    cleaned = clean_text(raw_value)
    if cleaned.lower() in _MISSING_TOKENS:
        return None, None

    unit: Optional[str] = None
    header_l = quantity_header.lower()
    if "tonne" in header_l or "mt" in header_l or re.search(r"(?:tonnes?|mt)\s*$", cleaned, re.IGNORECASE):
        unit = "tonnes"
    elif "quintal" in header_l or "qtl" in header_l or re.search(r"(?:quintals?|qtls?)\s*$", cleaned, re.IGNORECASE):
        unit = "quintals"
    elif "kg" in header_l or re.search(r"kgs?\s*$", cleaned, re.IGNORECASE):
        unit = "kg"

    stripped = _QTY_UNIT_SUFFIX_PATTERN.sub("", cleaned)
    stripped = stripped.replace(",", "").strip()
    try:
        val = float(stripped)
    except ValueError:
        return None, None
    if math.isnan(val) or math.isinf(val) or val < 0:
        return None, None
    return round(val, 3), unit


def map_csv_headers(headers: list[str]) -> tuple[dict[str, str], dict[str, str]]:
    """Map actual CSV header names to canonical internal field names.

    Returns (canonical_to_raw_header, decoded_header_preview).
    """
    decoded_preview: dict[str, str] = {}
    canonical_map: dict[str, str] = {}

    for raw in headers:
        norm = decode_csv_header(raw)
        decoded_preview[raw] = norm
        for canonical, aliases in COLUMN_ALIASES.items():
            if canonical in canonical_map:
                continue
            if norm in aliases:
                canonical_map[canonical] = raw
                break

    # Substring fallback for verbose headers like "Min_x0020_Price (Rs/Quintal)"
    for raw in headers:
        norm = decoded_preview[raw]
        for canonical, aliases in COLUMN_ALIASES.items():
            if canonical in canonical_map:
                continue
            if any(norm.startswith(alias + " ") or (canonical == "quantity" and alias in norm) for alias in aliases):
                canonical_map[canonical] = raw
                break

    return canonical_map, decoded_preview


def compute_record_key(
    state_key: str,
    district_key: str,
    market_key: str,
    commodity_key: str,
    variety_key: str,
    grade_key: str,
    arrival_date: str,
) -> str:
    """Deterministic SHA-256 hash identifying a unique mandi price record."""
    parts = (state_key, district_key, market_key, commodity_key, variety_key, grade_key, arrival_date)
    payload = "|".join(parts).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _open_csv_text(csv_path: Path):
    """Open CSV read-only with BOM-aware UTF-8 fallback to cp1252/latin-1."""
    for encoding in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            with csv_path.open("r", encoding=encoding, newline="") as fh:
                # Test full decode before returning
                content = fh.read()
            return content.splitlines(), encoding
        except UnicodeDecodeError:
            continue
    raise ValueError(f"Could not decode CSV file '{csv_path.name}' with supported encodings.")


def parse_mandi_csv(
    csv_path: Path | str,
    source_label: str = DEFAULT_DATA_SOURCE_LABEL,
    data_source: str = DEFAULT_DATA_SOURCE,
) -> dict[str, Any]:
    """Read, normalize, validate, and deduplicate an AGMARKNET CSV file without modifying it."""
    path = Path(csv_path).resolve()
    if not path.exists() or not path.is_file():
        raise FileNotFoundError(f"CSV file not found: {path}")

    lines, encoding_used = _open_csv_text(path)
    if not lines:
        raise ValueError("CSV file is empty.")

    reader = csv.DictReader(lines)
    raw_headers = [h for h in (reader.fieldnames or []) if h is not None]
    if not raw_headers:
        raise ValueError("CSV file has no header row.")

    canonical_map, decoded_headers = map_csv_headers(raw_headers)
    missing_required = [col for col in REQUIRED_COLUMNS if col not in canonical_map]
    if missing_required:
        raise ValueError(
            f"CSV is missing required column(s): {', '.join(missing_required)}. "
            f"Detected headers: {', '.join(raw_headers)}"
        )
    if not any(col in canonical_map for col in PRICE_COLUMNS):
        raise ValueError(
            f"CSV has no price columns (expected Min/Max/Modal Price). Detected headers: {', '.join(raw_headers)}"
        )

    total_rows = 0
    invalid_rows: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    deduped_records: dict[tuple[str, ...], dict[str, Any]] = {}
    duplicate_in_file_count = 0
    now = datetime.now(timezone.utc)
    qty_header = canonical_map.get("quantity", "")

    for row_idx, raw_row in enumerate(reader, start=2):
        # Skip completely blank lines
        if not raw_row or all(not clean_text(v) for v in raw_row.values()):
            continue
        total_rows += 1

        def get_val(canonical: str) -> str:
            raw_col = canonical_map.get(canonical)
            return clean_text(raw_row.get(raw_col)) if raw_col else ""

        state = get_val("state")
        district = get_val("district")
        market = get_val("market")
        commodity_raw = get_val("commodity")
        variety_raw = get_val("variety")
        grade_raw = get_val("grade")
        date_raw = get_val("arrival_date")

        row_errors: list[str] = []
        if not state:
            row_errors.append("missing_state")
        if not district:
            row_errors.append("missing_district")
        if not market:
            row_errors.append("missing_market")
        if not commodity_raw:
            row_errors.append("missing_commodity")

        parsed_date = parse_arrival_date(date_raw)
        if not parsed_date:
            row_errors.append(f"invalid_arrival_date:{date_raw or 'empty'}")

        min_price, min_err = parse_price(get_val("min_price"))
        max_price, max_err = parse_price(get_val("max_price"))
        modal_price, modal_err = parse_price(get_val("modal_price"))
        for err in (min_err, max_err, modal_err):
            if err:
                row_errors.append(err)

        if min_price is None and max_price is None and modal_price is None:
            row_errors.append("no_valid_price")
        if min_price is not None and max_price is not None and min_price > max_price:
            row_errors.append("min_price_greater_than_max_price")

        if row_errors:
            invalid_rows.append({
                "rowNumber": row_idx,
                "reasons": row_errors,
                "market": market or None,
                "commodity": commodity_raw or None,
                "arrivalDate": date_raw or None,
            })
            continue

        assert parsed_date is not None
        arrival_date_iso, arrival_date_dt = parsed_date

        variety = variety_raw or "Unspecified"
        grade = grade_raw or "Unspecified"
        commodity_normalized, crop_id = normalize_commodity(commodity_raw)

        row_warnings: list[str] = []
        if commodity_raw.lower() == "raddish":
            row_warnings.append("commodity_typo_normalized:Raddish->Radish")
        if not variety_raw:
            row_warnings.append("missing_variety_set_to_unspecified")
        if not grade_raw:
            row_warnings.append("missing_grade_set_to_unspecified")
        if modal_price is None:
            row_warnings.append("missing_modal_price")
        if min_price is not None and max_price is not None and modal_price is not None:
            if modal_price < min_price or modal_price > max_price:
                row_warnings.append("modal_price_outside_min_max_range")

        quantity, quantity_unit = (
            parse_quantity(get_val("quantity"), qty_header)
            if "quantity" in canonical_map
            else (None, None)
        )

        state_key = normalize_key(state)
        district_key = normalize_key(district)
        market_key = normalize_key(market)
        commodity_key = normalize_key(commodity_raw)
        variety_key = normalize_key(variety)
        grade_key = normalize_key(grade)

        uniq_tuple = (
            state_key,
            district_key,
            market_key,
            commodity_key,
            variety_key,
            grade_key,
            arrival_date_iso,
        )
        record_key = compute_record_key(*uniq_tuple)

        doc: dict[str, Any] = {
            "recordKey": record_key,
            "state": state,
            "stateKey": state_key,
            "district": district,
            "districtKey": district_key,
            "market": market,
            "marketKey": market_key,
            "commodity": commodity_raw,
            "commodityKey": commodity_key,
            "commodityNormalized": commodity_normalized,
            "commodityNormalizedKey": normalize_key(commodity_normalized),
            "cropId": crop_id,
            "variety": variety,
            "varietyKey": variety_key,
            "grade": grade,
            "gradeKey": grade_key,
            "arrivalDate": arrival_date_iso,
            "arrivalDateRaw": date_raw,
            "arrivalDateObj": arrival_date_dt,
            "minPrice": min_price,
            "maxPrice": max_price,
            "modalPrice": modal_price,
            "priceUnit": PRICE_UNIT,
            "quantity": quantity,
            "quantityUnit": quantity_unit,
            "dataSource": data_source,
            "dataSourceLabel": source_label,
            "sourceFile": path.name,
            "dataWarnings": row_warnings,
            "importedAt": now,
            "updatedAt": now,
        }

        if uniq_tuple in deduped_records:
            duplicate_in_file_count += 1
            prev = deduped_records[uniq_tuple]
            if (prev["minPrice"], prev["maxPrice"], prev["modalPrice"]) != (min_price, max_price, modal_price):
                row_warnings.append("duplicate_in_file_with_different_price_latest_kept")
                warnings.append({
                    "rowNumber": row_idx,
                    "warning": "duplicate_in_file_with_different_price_latest_kept",
                    "market": market,
                    "commodity": commodity_raw,
                    "arrivalDate": arrival_date_iso,
                })
        elif row_warnings:
            for w in row_warnings:
                warnings.append({
                    "rowNumber": row_idx,
                    "warning": w,
                    "market": market,
                    "commodity": commodity_raw,
                    "arrivalDate": arrival_date_iso,
                })

        deduped_records[uniq_tuple] = doc

    return {
        "fileName": path.name,
        "encoding": encoding_used,
        "detectedHeaders": raw_headers,
        "decodedHeaders": decoded_headers,
        "mappedColumns": canonical_map,
        "totalRows": total_rows,
        "validRecords": list(deduped_records.values()),
        "duplicateInFileCount": duplicate_in_file_count,
        "invalidCount": len(invalid_rows),
        "invalidRows": invalid_rows,
        "warningCount": len(warnings),
        "warnings": warnings,
    }


def _record_differs(existing: dict[str, Any], incoming: dict[str, Any]) -> bool:
    """Return True when meaningful market data fields changed compared to stored document."""
    fields = (
        "state",
        "district",
        "market",
        "commodity",
        "commodityNormalized",
        "cropId",
        "variety",
        "grade",
        "minPrice",
        "maxPrice",
        "modalPrice",
        "priceUnit",
        "quantity",
        "quantityUnit",
        "dataSource",
        "dataSourceLabel",
        "dataWarnings",
    )
    return any(existing.get(f) != incoming.get(f) for f in fields)


def import_mandi_csv_to_db(
    csv_path: Path | str,
    db: Database,
    source_label: str = DEFAULT_DATA_SOURCE_LABEL,
    data_source: str = DEFAULT_DATA_SOURCE,
    dry_run: bool = False,
    batch_size: int = 500,
) -> dict[str, Any]:
    """Parse an AGMARKNET CSV and idempotently upsert valid records into 'mandi_prices'."""
    parsed = parse_mandi_csv(csv_path, source_label=source_label, data_source=data_source)
    records = parsed["validRecords"]

    inserted = 0
    updated = 0
    unchanged = 0
    bulk_errors = 0

    if not dry_run:
        ensure_mandi_indexes(db)
        col = db[COLLECTION_NAME]
        step = max(1, int(batch_size))

        for start in range(0, len(records), step):
            batch = records[start : start + step]
            keys = [doc["recordKey"] for doc in batch]
            existing_by_key: dict[str, dict[str, Any]] = {}
            for existing in col.find({"recordKey": {"$in": keys}}):
                existing_by_key[existing["recordKey"]] = existing

            pending_writes: list[tuple[dict[str, Any], dict[str, Any], bool]] = []
            for doc in batch:
                compound_filter = {
                    "stateKey": doc["stateKey"],
                    "districtKey": doc["districtKey"],
                    "marketKey": doc["marketKey"],
                    "commodityKey": doc["commodityKey"],
                    "varietyKey": doc["varietyKey"],
                    "gradeKey": doc["gradeKey"],
                    "arrivalDate": doc["arrivalDate"],
                }
                existing = existing_by_key.get(doc["recordKey"])
                if existing is None:
                    update_fields = {k: v for k, v in doc.items() if k != "importedAt"}
                    pending_writes.append(
                        (
                            compound_filter,
                            {
                                "$set": update_fields,
                                "$setOnInsert": {"importedAt": doc["importedAt"]},
                            },
                            True,
                        )
                    )
                elif _record_differs(existing, doc):
                    update_fields = {k: v for k, v in doc.items() if k != "importedAt"}
                    pending_writes.append((compound_filter, {"$set": update_fields}, False))
                else:
                    unchanged += 1

            if pending_writes:
                if isinstance(col, PyMongoCollection):
                    ops = [UpdateOne(filt, upd, upsert=is_upsert) for filt, upd, is_upsert in pending_writes]
                    try:
                        res = col.bulk_write(ops, ordered=False)
                        inserted += int(res.upserted_count or 0)
                        updated += int(res.modified_count or 0)
                    except BulkWriteError as bwe:
                        details = bwe.details or {}
                        inserted += int(details.get("nUpserted", 0) or 0)
                        updated += int(details.get("nModified", 0) or 0)
                        write_errors = details.get("writeErrors", [])
                        bulk_errors += len(write_errors)
                        logger.warning("Bulk write reported %d errors during mandi CSV import.", len(write_errors))
                    except PyMongoError as exc:
                        logger.error("MongoDB error during mandi CSV import: %s", type(exc).__name__)
                        raise
                else:
                    # mongomock compatibility (PyMongo 4.10+ passes 'sort' to BulkOperationBuilder.add_update)
                    for filt, upd, is_upsert in pending_writes:
                        try:
                            res = col.update_one(filt, upd, upsert=is_upsert)
                            if res.upserted_id is not None:
                                inserted += 1
                            elif res.modified_count:
                                updated += 1
                        except DuplicateKeyError:
                            unchanged += 1
                        except PyMongoError as exc:
                            logger.error("MongoDB error during mandi CSV import: %s", type(exc).__name__)
                            raise

        total_in_collection = col.count_documents({})
    else:
        total_in_collection = None

    summary = {
        "fileName": parsed["fileName"],
        "encoding": parsed["encoding"],
        "databaseName": db.name if not dry_run else None,
        "collectionName": COLLECTION_NAME,
        "dryRun": dry_run,
        "detectedHeaders": parsed["detectedHeaders"],
        "mappedColumns": parsed["mappedColumns"],
        "totalRows": parsed["totalRows"],
        "validUniqueRows": len(records),
        "duplicateInFileCount": parsed["duplicateInFileCount"],
        "invalidCount": parsed["invalidCount"],
        "invalidRows": parsed["invalidRows"][:25],
        "warningCount": parsed["warningCount"],
        "warnings": parsed["warnings"][:25],
        "inserted": inserted,
        "updated": updated,
        "unchanged": unchanged,
        "bulkErrors": bulk_errors,
        "totalInCollection": total_in_collection,
        "dataSource": data_source,
        "dataSourceLabel": source_label,
    }
    logger.info(
        "Mandi CSV import %s | File: %s | Rows: %d | Valid: %d | Inserted: %d | Updated: %d | Unchanged: %d | Invalid: %d | In-file dups: %d",
        "dry-run complete" if dry_run else "complete",
        summary["fileName"],
        summary["totalRows"],
        summary["validUniqueRows"],
        summary["inserted"],
        summary["updated"],
        summary["unchanged"],
        summary["invalidCount"],
        summary["duplicateInFileCount"],
    )
    return summary
