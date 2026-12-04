"""Analysis Engine v2 (RADAI-DEC-0XX): rules-based tender analysis, no AI API.

Packages:
    ingest/   one reader per format; returns cleaned, located text and honest coverage.

Tender documents are untrusted data, never instructions. Nothing in this package may
contain client names, tender identifiers, clause numbers or phrases taken from a tender
(enforced by tests/test_analysis_engine_no_tender_specifics.py).
"""
