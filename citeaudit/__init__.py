"""
citeaudit — Zero-dependency bibliography hallucination, retraction & DOI auditor.
MIT License · Copyright (c) 2026 iloara (https://iloara.com/citeaudit)
"""

from .core import (
    CitationRecord,
    AuditMatch,
    AuditResult,
    audit_bibliography,
    audit_reference,
    extract_doi,
    format_audit_report,
    is_valid_doi_syntax,
    parse_bibtex,
    parse_references,
    summarize_results,
)

__version__ = "1.0.0"

__all__ = [
    "__version__",
    "CitationRecord",
    "AuditMatch",
    "AuditResult",
    "audit_bibliography",
    "audit_reference",
    "extract_doi",
    "format_audit_report",
    "is_valid_doi_syntax",
    "parse_bibtex",
    "parse_references",
    "summarize_results",
]
