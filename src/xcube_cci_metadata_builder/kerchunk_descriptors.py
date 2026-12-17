"""Build Kerchunk descriptor artifacts from collected reference metadata."""

from __future__ import annotations

import fnmatch
import json
import logging
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import fsspec
import xarray as xr
from xcube.core.store.descriptor import new_data_descriptor

from .descriptors import (
    descriptor_to_dict,
    safe_descriptor_file_name,
    write_descriptor_file,
)
from .jsonio import read_json

LOG = logging.getLogger(__name__)
_TIME_ATTR_NAMES = (
    "time_coverage_start",
    "time_start",
    "start_time",
    "start_date",
    "time_coverage_end",
    "time_stop",
    "time_end",
    "stop_time",
    "end_time",
    "stop_date",
    "end_date",
)
_COMPACT_DATETIME_PATTERN = re.compile(
    r"^(\d{8})T(\d{2})(\d{2})(\d{1,2})Z$",
    re.IGNORECASE,
)
_COMPACT_DATE_PATTERN = re.compile(r"^\d{8}$")


@dataclass(frozen=True)
class BuildKerchunkDescriptorsSummary:
    """Summary of Kerchunk descriptor generation."""

    described: int
    skipped: int
    errors: int


def build_kerchunk_descriptors(
    *,
    references_path: Path | str,
    descriptors_dir: Path | str,
    data_ids: Iterable[str] | None = None,
    name_pattern: str | None = None,
    limit: int | None = None,
    resume: bool = True,
) -> BuildKerchunkDescriptorsSummary:
    """Build Kerchunk descriptors from a collected reference JSON artifact."""

    requested_data_ids = set(data_ids) if data_ids is not None else None
    output_dir = Path(descriptors_dir)
    described = 0
    skipped = 0
    errors = 0

    references = list(
        _matching_references(
            references_path=references_path,
            data_ids=requested_data_ids,
            name_pattern=name_pattern,
        )
    )
    total = len(references)
    for index, reference in enumerate(references, start=1):
        if limit is not None and described >= limit:
            break

        data_id = reference["data_id"]
        reference_path = reference["reference_path"]
        descriptor_path = output_dir / safe_descriptor_file_name(data_id)
        if resume and descriptor_path.exists():
            skipped += 1
            continue

        LOG.info(
            "Building Kerchunk descriptor %s/%s: %s",
            index,
            total,
            data_id,
        )
        try:
            descriptor = describe_kerchunk_reference(
                data_id=data_id,
                reference_path=reference_path,
            )
            write_descriptor_file(
                output_dir,
                data_id,
                descriptor_to_dict(descriptor),
            )
            described += 1
        except Exception:
            LOG.exception("Failed building Kerchunk descriptor for %s", data_id)
            errors += 1

    skipped += _count_unmatched_references(
        references_path=references_path,
        data_ids=requested_data_ids,
        name_pattern=name_pattern,
    )
    return BuildKerchunkDescriptorsSummary(
        described=described,
        skipped=skipped,
        errors=errors,
    )


def describe_kerchunk_reference(*, data_id: str, reference_path: str):
    """Open a Kerchunk reference and return an xcube data descriptor."""

    with fsspec.open(reference_path, mode="rt") as reference_file:
        reference = json.load(reference_file)
    ref_mapping = fsspec.get_mapper("reference://", fo=reference)
    dataset = xr.open_zarr(ref_mapping, consolidated=False)
    try:
        return new_data_descriptor(data_id, normalize_kerchunk_time_attrs(dataset))
    finally:
        dataset.close()


def normalize_kerchunk_time_attrs(dataset: xr.Dataset) -> xr.Dataset:
    """Return *dataset* with compact global time attributes in ISO format."""

    normalized_attrs = {}
    for name in _TIME_ATTR_NAMES:
        value = dataset.attrs.get(name)
        if not isinstance(value, str):
            continue
        normalized = _normalize_compact_time(value)
        if normalized != value:
            normalized_attrs[name] = normalized
    return dataset.assign_attrs(normalized_attrs) if normalized_attrs else dataset


def _normalize_compact_time(value: str) -> str:
    if _COMPACT_DATE_PATTERN.fullmatch(value):
        try:
            return datetime.strptime(value, "%Y%m%d").date().isoformat()
        except ValueError:
            return value
    match = _COMPACT_DATETIME_PATTERN.fullmatch(value)
    if not match:
        return value
    date, hour, minute, second = match.groups()
    try:
        timestamp = datetime.strptime(
            f"{date}{hour}{minute}{second.zfill(2)}",
            "%Y%m%d%H%M%S",
        )
    except ValueError:
        return value
    return timestamp.strftime("%Y-%m-%dT%H:%M:%SZ")


def _matching_references(
    *,
    references_path: Path | str,
    data_ids: set[str] | None,
    name_pattern: str | None,
) -> Iterator[dict[str, str]]:
    for reference in _read_references(references_path):
        data_id = reference["data_id"]
        if data_ids is not None and data_id not in data_ids:
            continue
        if not _data_id_matches_pattern(data_id, name_pattern):
            continue
        yield reference


def _count_unmatched_references(
    *,
    references_path: Path | str,
    data_ids: set[str] | None,
    name_pattern: str | None,
) -> int:
    count = 0
    for reference in _read_references(references_path):
        data_id = reference["data_id"]
        if data_ids is not None and data_id not in data_ids:
            count += 1
        elif not _data_id_matches_pattern(data_id, name_pattern):
            count += 1
    return count


def _read_references(references_path: Path | str) -> list[dict[str, str]]:
    payload = read_json(Path(references_path))
    references = payload.get("references")
    if not isinstance(references, list):
        raise ValueError(f"Kerchunk references file has no references list: {references_path}")
    return references


def _data_id_matches_pattern(data_id: str, pattern: str | None) -> bool:
    if not pattern:
        return True
    return fnmatch.fnmatchcase(data_id, pattern) or fnmatch.fnmatchcase(
        data_id,
        f"*{pattern}*",
    )
