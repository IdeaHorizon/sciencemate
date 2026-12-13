"""Lightweight, dependency-free biomedical & genomics asset inspectors (#1189)."""
from __future__ import annotations

import gzip
import re
from pathlib import Path
from typing import Any

BIOMEDICAL_FORMAT_SPECS: tuple[dict[str, Any], ...] = (
    {
        "format": "fastq",
        "suffixes": (".fastq", ".fq", ".fastq.gz", ".fq.gz"),
        "asset_kind": "dataset",
        "data_model_kind": "sequence_reads",
        "adapter": "biomedical",
    },
    {
        "format": "fasta",
        "suffixes": (".fasta", ".fa", ".fna", ".faa", ".fasta.gz", ".fa.gz"),
        "asset_kind": "dataset",
        "data_model_kind": "sequence",
        "adapter": "biomedical",
    },
    {
        "format": "vcf",
        "suffixes": (".vcf", ".vcf.gz", ".bcf"),
        "asset_kind": "dataset",
        "data_model_kind": "genomic_variants",
        "adapter": "biomedical",
    },
    {
        "format": "genomic_intervals",
        "suffixes": (".bed", ".gtf", ".gff", ".gff3", ".bed.gz", ".gtf.gz", ".gff3.gz"),
        "asset_kind": "dataset",
        "data_model_kind": "genomic_intervals",
        "adapter": "biomedical",
    },
    {
        "format": "sequence_alignment",
        "suffixes": (".sam", ".bam", ".cram"),
        "asset_kind": "dataset",
        "data_model_kind": "sequence_alignment",
        "adapter": "biomedical",
    },
    {
        "format": "single_cell_matrix",
        "suffixes": (".h5ad", ".loom"),
        "asset_kind": "dataset",
        "data_model_kind": "single_cell_matrix",
        "adapter": "biomedical",
    },
)

CLINICAL_COLUMN_MARKERS = frozenset({
    "patient_id", "subject_id", "sample_id", "donor_id", "cohort", "diagnosis",
    "icd10", "survival_time", "os_months", "pfs_months", "vital_status",
    "treatment_arm", "gene_id", "ensembl_id", "hgnc_symbol", "cell_type",
})


def _open_text_lines(path: Path, max_lines: int = 400) -> list[str]:
    is_gz = path.name.lower().endswith(".gz")
    opener = gzip.open if is_gz else open
    lines: list[str] = []
    with opener(path, "rt", encoding="utf-8", errors="replace") as fh:
        for _ in range(max_lines):
            line = fh.readline()
            if not line:
                break
            lines.append(line.rstrip("\r\n"))
    return lines


def detect_biomedical_format(path: Path) -> str | None:
    lower = path.name.lower()
    for spec in BIOMEDICAL_FORMAT_SPECS:
        for suffix in spec["suffixes"]:
            if lower.endswith(suffix):
                return str(spec["format"])
    return None


def inspect_biomedical_asset(path: Path, fmt: str | None = None) -> dict[str, Any]:
    """Return deterministic, bounded structural facts for a biomedical asset."""
    resolved_fmt = fmt or detect_biomedical_format(path) or "unknown"
    out: dict[str, Any] = {
        "format": resolved_fmt,
        "domain": "biomedical",
        "readable": False,
        "warnings": [],
    }
    if not path.is_file():
        out["warnings"].append("file_missing")
        return out
    size = path.stat().st_size
    out["size_bytes"] = size
    if size == 0:
        out["warnings"].append("empty_file")
        return out

    try:
        if resolved_fmt == "fastq":
            lines = _open_text_lines(path, max_lines=400)
            valid_records = 0
            seq_lengths: list[int] = []
            for idx in range(0, len(lines) - 3, 4):
                hdr, seq, plus, qual = lines[idx:idx + 4]
                if hdr.startswith("@") and plus.startswith("+") and len(seq) == len(qual):
                    valid_records += 1
                    seq_lengths.append(len(seq))
            out["readable"] = valid_records > 0
            out["sampled_reads"] = valid_records
            if seq_lengths:
                out["min_read_length"] = min(seq_lengths)
                out["max_read_length"] = max(seq_lengths)
            if not out["readable"]:
                out["warnings"].append("fastq_record_structure_invalid")
            return out

        if resolved_fmt == "fasta":
            lines = _open_text_lines(path, max_lines=1000)
            headers = 0
            seq_chars = 0
            sample_seq = []
            for line in lines:
                if line.startswith(">"):
                    headers += 1
                elif line.strip():
                    clean = line.strip()
                    seq_chars += len(clean)
                    if len(sample_seq) < 200:
                        sample_seq.append(clean.upper())
            joined = "".join(sample_seq)
            alphabet = "unknown"
            if joined:
                chars = set(joined)
                if chars <= set("ACGTN"):
                    alphabet = "dna"
                elif chars <= set("ACGUN"):
                    alphabet = "rna"
                elif chars <= set("ACDEFGHIKLMNPQRSTVWYBZX*"):
                    alphabet = "protein"
            out["readable"] = headers > 0 and seq_chars > 0
            out["sampled_sequences"] = headers
            out["sampled_bases_or_residues"] = seq_chars
            out["alphabet_hint"] = alphabet
            if not out["readable"]:
                out["warnings"].append("fasta_headers_or_sequences_missing")
            return out

        if resolved_fmt == "vcf":
            if path.name.lower().endswith(".bcf"):
                head = path.read_bytes()[:4]
                out["readable"] = head[:2] == b"\x1f\x8b" or head[:3] == b"BCF"
                out["binary_format"] = "bcf"
                return out
            lines = _open_text_lines(path, max_lines=500)
            fileformat = ""
            samples: list[str] = []
            variant_rows = 0
            for line in lines:
                if line.startswith("##fileformat="):
                    fileformat = line.split("=", 1)[1].strip()
                elif line.startswith("#CHROM"):
                    cols = line.split("\t")
                    if len(cols) > 9:
                        samples = cols[9:]
                elif line and not line.startswith("#"):
                    variant_rows += 1
            out["readable"] = bool(fileformat) or bool(samples) or variant_rows > 0
            out["vcf_version"] = fileformat or None
            out["sample_count"] = len(samples)
            out["sample_names_preview"] = samples[:10]
            out["sampled_variants"] = variant_rows
            return out

        if resolved_fmt == "genomic_intervals":
            lines = _open_text_lines(path, max_lines=400)
            records = 0
            chroms: set[str] = set()
            col_counts: set[int] = set()
            for line in lines:
                if not line or line.startswith("#") or line.startswith("track ") or line.startswith("browser "):
                    continue
                parts = line.split("\t")
                if len(parts) >= 3:
                    records += 1
                    chroms.add(parts[0])
                    col_counts.add(len(parts))
            out["readable"] = records > 0
            out["sampled_intervals"] = records
            out["chromosomes_preview"] = sorted(chroms)[:10]
            out["column_counts"] = sorted(col_counts)
            return out

        if resolved_fmt == "sequence_alignment":
            lower = path.name.lower()
            head = path.read_bytes()[:8]
            if lower.endswith(".bam"):
                # BGZF-compressed BAM starts with gzip magic \x1f\x8b.
                out["readable"] = head[:2] == b"\x1f\x8b"
                out["binary_format"] = "bam"
                return out
            if lower.endswith(".cram"):
                out["readable"] = head[:4] == b"CRAM"
                out["binary_format"] = "cram"
                return out
            lines = _open_text_lines(path, max_lines=200)
            has_header = any(l.startswith(("@HD", "@SQ", "@RG", "@PG")) for l in lines)
            aligns = sum(1 for l in lines if l and not l.startswith("@") and len(l.split("\t")) >= 11)
            out["readable"] = has_header or aligns > 0
            out["sampled_alignments"] = aligns
            return out

        if resolved_fmt == "single_cell_matrix":
            head = path.read_bytes()[:8]
            # HDF5 signature: \x89HDF\r\n\x1a\n
            is_hdf5 = head == b"\x89HDF\r\n\x1a\n"
            out["readable"] = is_hdf5
            out["hdf5_signature_valid"] = is_hdf5
            if not is_hdf5:
                out["warnings"].append("invalid_hdf5_signature")
            return out
    except OSError as exc:
        out["warnings"].append(f"read_error:{type(exc).__name__}")
        return out

    return out


def is_clinical_or_omics_table(columns: list[str]) -> bool:
    norm = {re.sub(r"[^a-z0-9]+", "_", str(c or "").strip().lower()).strip("_") for c in columns}
    return bool(norm & CLINICAL_COLUMN_MARKERS)
