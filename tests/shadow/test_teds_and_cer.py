"""Tests for hard-case-only CER/WER, structure vs content TEDS, and cell accuracy."""

from __future__ import annotations

from apd.contracts import (
    ElementKind,
    ErrorCode,
    IRElement,
    IRFailedPage,
    IRPage,
    IRTable,
    IRTableCell,
    PageKind,
    ParseIR,
    ParseRoute,
)
from apd.shadow import (
    LocalShadowEvalService,
    compute_hard_case_cer_wer,
    compute_table_teds_pair,
    score_tables_teds,
)


def _make_ir_with_tables(
    *,
    doc_id: str,
    tables_by_page: dict[int, list[IRTable]],
    table_bboxes_by_id: dict[str, tuple[float, float, float, float]] | None = None,
    failed_pages: list[int] | None = None,
    page_count: int = 1,
) -> ParseIR:
    failed_set = set(failed_pages or [])
    pages: list[IRPage] = []
    elem_counter = 1
    for p_num in range(1, page_count + 1):
        if p_num in failed_set:
            continue
        p_tables = tables_by_page.get(p_num, [])
        elements: list[IRElement] = []
        for idx, tbl in enumerate(p_tables, start=1):
            bbox = (
                table_bboxes_by_id.get(tbl.table_id)
                if table_bboxes_by_id is not None
                else (0.1, 0.2, 0.9, 0.5)
            )
            elements.append(
                IRElement(
                    element_id=tbl.element_id,
                    kind=ElementKind.TABLE,
                    order=idx,
                    bbox=bbox,
                    text="TABLE",
                    confidence=0.95,
                )
            )
            elem_counter += 1
        pages.append(
            IRPage(
                page=p_num,
                page_kind=PageKind.PHYSICAL,
                width=600.0,
                height=800.0,
                source_ref=f"page-ref-{p_num}",
                markdown="",
                elements=elements,
                tables=p_tables,
                duration_ms=50,
            )
        )
    return ParseIR(
        doc_id=doc_id,
        sha256="a" * 64,
        media_type="application/pdf",
        page_count=page_count,
        parser_version="local-cpu@1",
        route=ParseRoute.LOCAL,
        pages=pages,
        failed_pages=[
            IRFailedPage(page=p, error_code=ErrorCode.PARSE_PAGE_FAILED)
            for p in sorted(failed_set)
        ],
        duration_ms=50,
    )


def test_hard_case_only_cer_and_wer_rules() -> None:
    # Non-hard-case must skip CER/WER
    cer_skip, wer_skip = compute_hard_case_cer_wer(
        "SYNTHETIC EXAMPLE LLC",
        "SYNTHETIC EXAMPLE LLC",
        is_hard_case=False,
        succeeded=True,
    )
    assert cer_skip.applicable is False
    assert cer_skip.value is None
    assert cer_skip.reason == "HARD_CASE_ONLY_SKIPPED"
    assert wer_skip.applicable is False

    # Hard-case NFKC + whitespace normalization
    cer_ok, wer_ok = compute_hard_case_cer_wer(
        "ＡＢＣ   123",
        "ABC 124",
        is_hard_case=True,
        succeeded=True,
    )
    assert cer_ok.applicable is True
    assert cer_ok.numerator == 1.0
    assert cer_ok.denominator == 7.0
    assert cer_ok.value == round(1.0 / 7.0, 6)
    assert wer_ok.applicable is True
    assert wer_ok.numerator == 1.0
    assert wer_ok.denominator == 2.0
    assert wer_ok.value == 0.5

    # Failed hard-case sample remains in denominator (CER = 1.0, WER = 1.0)
    cer_fail, wer_fail = compute_hard_case_cer_wer(
        "ABC 123",
        None,
        is_hard_case=True,
        succeeded=False,
    )
    assert cer_fail.applicable is True
    assert cer_fail.value == 1.0
    assert cer_fail.denominator == 7.0
    assert wer_fail.applicable is True
    assert wer_fail.value == 1.0
    assert wer_fail.denominator == 2.0


def test_teds_structure_vs_content_and_cell_accuracy() -> None:
    gold_table = IRTable(
        element_id="e-gold-1",
        table_id="t1",
        html=(
            "<table><thead><tr><th>Field</th><th>Value</th></tr></thead>"
            "<tbody><tr><td>EIN</td><td>12-3456789</td></tr></tbody></table>"
        ),
        cells=[
            IRTableCell(row=0, col=0, text="Field"),
            IRTableCell(row=0, col=1, text="Value"),
            IRTableCell(row=1, col=0, text="EIN"),
            IRTableCell(row=1, col=1, text="12-3456789"),
        ],
    )
    # Same structure, one cell content mismatch
    pred_content_diff = IRTable(
        element_id="e-pred-1",
        table_id="t1",
        html=(
            "<table><tr><td>Field</td><td>Value</td></tr>"
            "<tr><td>EIN</td><td>99-9999999</td></tr></table>"
        ),
        cells=[
            IRTableCell(row=0, col=0, text="Field"),
            IRTableCell(row=0, col=1, text="Value"),
            IRTableCell(row=1, col=0, text="EIN"),
            IRTableCell(row=1, col=1, text="99-9999999"),
        ],
    )
    s_teds, c_teds = compute_table_teds_pair(pred_content_diff, gold_table)
    assert s_teds == 1.0
    assert 0.0 < c_teds < 1.0

    # Structural mismatch (colspan=2 merges row 1 into 1 cell)
    pred_struct_diff = IRTable(
        element_id="e-pred-2",
        table_id="t1",
        html=(
            "<table><tr><td>Field</td><td>Value</td></tr>"
            '<tr><td colspan="2">EIN 12-3456789</td></tr></table>'
        ),
        cells=[
            IRTableCell(row=0, col=0, text="Field"),
            IRTableCell(row=0, col=1, text="Value"),
            IRTableCell(row=1, col=0, colspan=2, text="EIN 12-3456789"),
        ],
    )
    s_diff, c_diff = compute_table_teds_pair(pred_struct_diff, gold_table)
    assert 0.0 < s_diff < 1.0
    assert c_diff <= s_diff

    gold_ir = _make_ir_with_tables(doc_id="d-gold", tables_by_page={1: [gold_table]})
    pred_ir = _make_ir_with_tables(doc_id="d-pred", tables_by_page={1: [pred_content_diff]})

    # Hard-case evaluates TEDS
    detail_hard = score_tables_teds(pred_ir, gold_ir, is_hard_case=True)
    assert detail_hard.hard_case_only is True
    assert detail_hard.gold_table_count == 1
    assert detail_hard.missing_table_count == 0
    assert detail_hard.structure_teds.value == 1.0
    assert detail_hard.content_teds.value is not None and detail_hard.content_teds.value < 1.0
    assert detail_hard.cell_accuracy.numerator == 3.0
    assert detail_hard.cell_accuracy.denominator == 4.0
    assert detail_hard.cell_accuracy.value == 0.75

    # Non-hard-case skips TEDS (structure_teds & content_teds are None / non-applicable)
    detail_easy = score_tables_teds(pred_ir, gold_ir, is_hard_case=False)
    assert detail_easy.structure_teds.applicable is False
    assert detail_easy.structure_teds.value is None
    assert detail_easy.structure_teds.reason == "HARD_CASE_ONLY_SKIPPED"
    assert detail_easy.content_teds.applicable is False
    assert detail_easy.content_teds.value is None


def test_missing_table_or_failed_page_counts_zero_in_teds_and_cells() -> None:
    gold_table = IRTable(
        element_id="e-g1",
        table_id="t1",
        html="<table><tr><td>A</td><td>B</td></tr></table>",
        cells=[
            IRTableCell(row=0, col=0, text="A"),
            IRTableCell(row=0, col=1, text="B"),
        ],
    )
    gold_ir = _make_ir_with_tables(doc_id="d-gold", tables_by_page={1: [gold_table]})
    pred_failed_ir = _make_ir_with_tables(
        doc_id="d-pred-fail", tables_by_page={}, failed_pages=[1], page_count=1
    )

    service = LocalShadowEvalService()
    teds, layout = service.score_layout_and_tables(pred_failed_ir, gold_ir, is_hard_case=True)
    assert teds.gold_table_count == 1
    assert teds.missing_table_count == 1
    assert teds.structure_teds.value == 0.0
    assert teds.content_teds.value == 0.0
    assert teds.cell_accuracy.numerator == 0.0
    assert teds.cell_accuracy.denominator == 2.0
    assert teds.cell_accuracy.value == 0.0
    assert layout.element_f1.value == 0.0
