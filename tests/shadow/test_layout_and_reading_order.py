"""Tests for IoU>=0.5 1-to-1 layout F1, reading order pairs, header/footer & continuation."""

from __future__ import annotations

from apd.contracts import (
    ElementKind,
    IRElement,
    IRPage,
    IRTable,
    IRTableCell,
    PageKind,
    ParseIR,
    ParseRoute,
)
from apd.shadow import LocalShadowEvalService, compute_bbox_iou


def _page(
    page_num: int,
    elements: list[IRElement],
    tables: list[IRTable] | None = None,
) -> IRPage:
    return IRPage(
        page=page_num,
        page_kind=PageKind.PHYSICAL,
        width=600.0,
        height=800.0,
        source_ref=f"src-p{page_num}",
        markdown="",
        elements=elements,
        tables=tables or [],
        duration_ms=40,
    )


def _ir(doc_id: str, pages: list[IRPage]) -> ParseIR:
    return ParseIR(
        doc_id=doc_id,
        sha256="b" * 64,
        media_type="application/pdf",
        page_count=len(pages),
        parser_version="local-cpu@1",
        route=ParseRoute.LOCAL,
        pages=pages,
        duration_ms=sum(p.duration_ms for p in pages),
    )


def test_bbox_iou_and_one_to_one_same_kind_matching() -> None:
    box_a = (0.0, 0.0, 0.4, 0.4)
    box_same = (0.0, 0.0, 0.4, 0.4)
    box_disjoint = (0.5, 0.5, 0.9, 0.9)
    assert compute_bbox_iou(box_a, box_same) == 1.0
    assert compute_bbox_iou(box_a, box_disjoint) == 0.0

    # Gold has 1 TITLE and 1 TEXT; pred has 2 TEXT boxes overlapping gold TEXT (1-to-1)
    # and 1 TEXT box overlapping gold TITLE (wrong kind) plus 1 low-IoU TITLE (IoU < 0.5).
    gold = _ir(
        "d-gold",
        [
            _page(
                1,
                [
                    IRElement(
                        element_id="g1",
                        kind=ElementKind.TITLE,
                        order=1,
                        bbox=(0.1, 0.1, 0.5, 0.2),
                        text="Heading",
                    ),
                    IRElement(
                        element_id="g2",
                        kind=ElementKind.TEXT,
                        order=2,
                        bbox=(0.1, 0.3, 0.5, 0.5),
                        text="Body",
                    ),
                ],
            )
        ],
    )
    pred = _ir(
        "d-pred",
        [
            _page(
                1,
                [
                    # Wrong kind on g1 bbox -> must not match TITLE
                    IRElement(
                        element_id="p1",
                        kind=ElementKind.TEXT,
                        order=1,
                        bbox=(0.1, 0.1, 0.5, 0.2),
                        text="Heading",
                    ),
                    # Two TEXT boxes overlapping g2 -> only 1 can match 1-to-1
                    IRElement(
                        element_id="p2",
                        kind=ElementKind.TEXT,
                        order=2,
                        bbox=(0.1, 0.3, 0.5, 0.5),
                        text="Body",
                    ),
                    IRElement(
                        element_id="p3",
                        kind=ElementKind.TEXT,
                        order=3,
                        bbox=(0.1, 0.31, 0.5, 0.49),
                        text="Dup Body",
                    ),
                ],
            )
        ],
    )

    service = LocalShadowEvalService()
    _, layout = service.score_layout_and_tables(pred, gold)
    assert layout.iou_threshold == 0.5
    assert layout.matched_elements == 1
    assert layout.predicted_elements == 3
    assert layout.gold_elements == 2
    assert layout.element_f1.numerator == 2.0
    assert layout.element_f1.denominator == 5.0
    assert layout.element_f1.value == 0.4


def test_multicolumn_reading_order_and_missing_element_penalties() -> None:
    # 2-column page: left column (1, 2), right column (3, 4) -> 6 reference order pairs
    gold_elems = [
        IRElement(
            element_id="g-l1",
            kind=ElementKind.TEXT,
            order=1,
            bbox=(0.05, 0.1, 0.45, 0.3),
            text="Col1-Top",
        ),
        IRElement(
            element_id="g-l2",
            kind=ElementKind.TEXT,
            order=2,
            bbox=(0.05, 0.35, 0.45, 0.55),
            text="Col1-Bot",
        ),
        IRElement(
            element_id="g-r1",
            kind=ElementKind.TEXT,
            order=3,
            bbox=(0.55, 0.1, 0.95, 0.3),
            text="Col2-Top",
        ),
        IRElement(
            element_id="g-r2",
            kind=ElementKind.TEXT,
            order=4,
            bbox=(0.55, 0.35, 0.95, 0.55),
            text="Col2-Bot",
        ),
    ]
    gold = _ir("d-gold", [_page(1, gold_elems)])

    # Case 1: Row-major misread (L1=1, R1=2, L2=3, R2=4) -> pair (L2, R1) is inverted (5/6)
    pred_row_major = _ir(
        "d-pred-row",
        [
            _page(
                1,
                [
                    IRElement(
                        element_id="p-l1",
                        kind=ElementKind.TEXT,
                        order=1,
                        bbox=(0.05, 0.1, 0.45, 0.3),
                        text="Col1-Top",
                    ),
                    IRElement(
                        element_id="p-r1",
                        kind=ElementKind.TEXT,
                        order=2,
                        bbox=(0.55, 0.1, 0.95, 0.3),
                        text="Col2-Top",
                    ),
                    IRElement(
                        element_id="p-l2",
                        kind=ElementKind.TEXT,
                        order=3,
                        bbox=(0.05, 0.35, 0.45, 0.55),
                        text="Col1-Bot",
                    ),
                    IRElement(
                        element_id="p-r2",
                        kind=ElementKind.TEXT,
                        order=4,
                        bbox=(0.55, 0.35, 0.95, 0.55),
                        text="Col2-Bot",
                    ),
                ],
            )
        ],
    )
    service = LocalShadowEvalService()
    _, layout_row = service.score_layout_and_tables(pred_row_major, gold)
    assert layout_row.missed_reading_order_pairs == 1
    assert layout_row.reading_order_pair_accuracy.numerator == 5.0
    assert layout_row.reading_order_pair_accuracy.denominator == 6.0

    # Case 2: Missing element g-r1 -> all 3 pairs involving g-r1 are counted wrong (3/6 = 0.5)
    pred_missing = _ir(
        "d-pred-miss",
        [
            _page(
                1,
                [
                    IRElement(
                        element_id="p-l1",
                        kind=ElementKind.TEXT,
                        order=1,
                        bbox=(0.05, 0.1, 0.45, 0.3),
                        text="Col1-Top",
                    ),
                    IRElement(
                        element_id="p-l2",
                        kind=ElementKind.TEXT,
                        order=2,
                        bbox=(0.05, 0.35, 0.45, 0.55),
                        text="Col1-Bot",
                    ),
                    IRElement(
                        element_id="p-r2",
                        kind=ElementKind.TEXT,
                        order=3,
                        bbox=(0.55, 0.35, 0.95, 0.55),
                        text="Col2-Bot",
                    ),
                ],
            )
        ],
    )
    _, layout_miss = service.score_layout_and_tables(pred_missing, gold)
    assert layout_miss.missed_reading_order_pairs == 3
    assert layout_miss.reading_order_pair_accuracy.numerator == 3.0
    assert layout_miss.reading_order_pair_accuracy.denominator == 6.0
    assert layout_miss.reading_order_pair_accuracy.value == 0.5


def test_header_footer_and_cross_page_continuation_f1() -> None:
    gold = _ir(
        "d-gold-cont",
        [
            _page(
                1,
                [
                    IRElement(
                        element_id="gh1",
                        kind=ElementKind.HEADER,
                        order=1,
                        bbox=(0.1, 0.02, 0.9, 0.08),
                        text="CONFIDENTIAL HEADER",
                    ),
                    IRElement(
                        element_id="gt1",
                        kind=ElementKind.TABLE,
                        order=2,
                        bbox=(0.1, 0.2, 0.9, 0.8),
                        text="Table 1",
                    ),
                ],
                tables=[
                    IRTable(
                        element_id="gt1",
                        table_id="gold-t1",
                        html="<table><tr><td>R1</td></tr></table>",
                        cells=[IRTableCell(row=0, col=0, text="R1")],
                    )
                ],
            ),
            _page(
                2,
                [
                    IRElement(
                        element_id="gf2",
                        kind=ElementKind.FOOTER,
                        order=1,
                        bbox=(0.1, 0.92, 0.9, 0.98),
                        text="Page 2",
                    ),
                    IRElement(
                        element_id="gt2",
                        kind=ElementKind.TABLE,
                        order=2,
                        bbox=(0.1, 0.15, 0.9, 0.5),
                        text="Table 1 cont",
                    ),
                ],
                tables=[
                    IRTable(
                        element_id="gt2",
                        table_id="gold-t2",
                        continued_from="gold-t1",
                        html="<table><tr><td>R2</td></tr></table>",
                        cells=[IRTableCell(row=0, col=0, text="R2")],
                    )
                ],
            ),
        ],
    )

    # Predicted uses distinct table_ids matched via bbox IoU>=0.5 and misses page 2 footer
    pred = _ir(
        "d-pred-cont",
        [
            _page(
                1,
                [
                    IRElement(
                        element_id="ph1",
                        kind=ElementKind.HEADER,
                        order=1,
                        bbox=(0.1, 0.02, 0.9, 0.08),
                        text="CONFIDENTIAL HEADER",
                    ),
                    IRElement(
                        element_id="pt1",
                        kind=ElementKind.TABLE,
                        order=2,
                        bbox=(0.1, 0.2, 0.9, 0.8),
                        text="Table 1",
                    ),
                ],
                tables=[
                    IRTable(
                        element_id="pt1",
                        table_id="pred-t1",
                        html="<table><tr><td>R1</td></tr></table>",
                        cells=[IRTableCell(row=0, col=0, text="R1")],
                    )
                ],
            ),
            _page(
                2,
                [
                    IRElement(
                        element_id="pt2",
                        kind=ElementKind.TABLE,
                        order=1,
                        bbox=(0.1, 0.15, 0.9, 0.5),
                        text="Table 1 cont",
                    ),
                ],
                tables=[
                    IRTable(
                        element_id="pt2",
                        table_id="pred-t2",
                        continued_from="pred-t1",
                        html="<table><tr><td>R2</td></tr></table>",
                        cells=[IRTableCell(row=0, col=0, text="R2")],
                    )
                ],
            ),
        ],
    )

    service = LocalShadowEvalService()
    _, layout = service.score_layout_and_tables(pred, gold)
    # 1 of 2 header/footer matched, 1 predicted -> F1 = 2*1 / (1+2) = 2/3
    assert layout.header_footer_f1.numerator == 2.0
    assert layout.header_footer_f1.denominator == 3.0
    assert layout.header_footer_f1.value == round(2.0 / 3.0, 6)
    # Continuation link matched via bbox table alignment
    assert layout.continuation_f1.numerator == 2.0
    assert layout.continuation_f1.denominator == 2.0
    assert layout.continuation_f1.value == 1.0
