"""Wave 3 layout scoring: IoU>=0.5 1-to-1 element F1, reading order, header/footer & links."""

from __future__ import annotations

import math

from apd.contracts import (
    BBox,
    ElementKind,
    IRElement,
    LayoutMetricDetail,
    MetricValue,
    ParseIR,
)
from apd.shadow.teds import align_page_tables, make_metric_value, not_applicable_metric

_HEADER_FOOTER_KINDS = frozenset({ElementKind.HEADER, ElementKind.FOOTER})


def compute_bbox_iou(box_a: BBox, box_b: BBox) -> float:
    """Compute intersection-over-union for two normalized [x0, y0, x1, y1] bounding boxes."""
    ix0 = max(box_a[0], box_b[0])
    iy0 = max(box_a[1], box_b[1])
    ix1 = min(box_a[2], box_b[2])
    iy1 = min(box_a[3], box_b[3])
    iw = max(0.0, ix1 - ix0)
    ih = max(0.0, iy1 - iy0)
    inter = iw * ih
    if inter <= 0.0:
        return 0.0
    area_a = (box_a[2] - box_a[0]) * (box_a[3] - box_a[1])
    area_b = (box_b[2] - box_b[0]) * (box_b[3] - box_b[1])
    union = area_a + area_b - inter
    return inter / union if union > 0.0 else 0.0


def _match_page_elements_one_to_one(
    pred_elements: list[IRElement],
    gold_elements: list[IRElement],
    *,
    iou_threshold: float,
) -> dict[str, IRElement]:
    """Match same-kind elements 1-to-1 on a single page with IoU >= iou_threshold."""
    candidates: list[tuple[float, int, int, str, str]] = []
    pred_by_id = {elem.element_id: elem for elem in pred_elements}

    for g_elem in gold_elements:
        if g_elem.bbox is None:
            continue
        for p_elem in pred_elements:
            if p_elem.kind != g_elem.kind or p_elem.bbox is None:
                continue
            iou = compute_bbox_iou(p_elem.bbox, g_elem.bbox)
            if iou >= iou_threshold:
                candidates.append(
                    (iou, g_elem.order, p_elem.order, g_elem.element_id, p_elem.element_id)
                )

    candidates.sort(key=lambda item: (-item[0], item[1], item[2], item[3], item[4]))

    matched_gold_to_pred: dict[str, IRElement] = {}
    used_pred_ids: set[str] = set()
    for _, _, _, g_id, p_id in candidates:
        if g_id in matched_gold_to_pred or p_id in used_pred_ids:
            continue
        matched_gold_to_pred[g_id] = pred_by_id[p_id]
        used_pred_ids.add(p_id)
    return matched_gold_to_pred


def score_layout_metrics(
    predicted: ParseIR,
    reference: ParseIR | None = None,
    *,
    iou_threshold: float = 0.5,
) -> LayoutMetricDetail:
    """Compute IoU>=0.5 element F1, reading order pairs, header/footer F1 & continuation F1."""
    if not math.isfinite(iou_threshold) or not (0.5 <= iou_threshold <= 1.0):
        raise ValueError("iou_threshold must be a finite float in [0.5, 1.0]")

    pred_pages = {p.page: p for p in predicted.pages}
    predicted_elements_total = sum(len(p.elements) for p in predicted.pages)

    if reference is None:
        unlabeled = not_applicable_metric("NO_GROUND_TRUTH")
        return LayoutMetricDetail(
            iou_threshold=iou_threshold,
            element_f1=unlabeled,
            reading_order_pair_accuracy=unlabeled,
            header_footer_f1=unlabeled,
            continuation_f1=unlabeled,
            matched_elements=0,
            predicted_elements=predicted_elements_total,
            gold_elements=0,
            missed_reading_order_pairs=0,
        )

    gold_pages = {p.page: p for p in reference.pages}
    all_page_nums = sorted(set(gold_pages) | set(pred_pages))

    matched_elements = 0
    gold_elements_total = 0
    hf_tp = 0
    hf_pred_total = 0
    hf_gold_total = 0
    total_order_pairs = 0
    correct_order_pairs = 0
    missed_order_pairs = 0

    pred_to_gold_table_id: dict[str, str] = {}

    for page_num in all_page_nums:
        pred_page = pred_pages.get(page_num)
        gold_page = gold_pages.get(page_num)
        pred_elems = list(pred_page.elements) if pred_page is not None else []
        gold_elems = list(gold_page.elements) if gold_page is not None else []

        gold_elements_total += len(gold_elems)
        hf_pred_total += sum(1 for e in pred_elems if e.kind in _HEADER_FOOTER_KINDS)
        hf_gold_total += sum(1 for e in gold_elems if e.kind in _HEADER_FOOTER_KINDS)

        gold_to_pred = _match_page_elements_one_to_one(
            pred_elems,
            gold_elems,
            iou_threshold=iou_threshold,
        )
        matched_elements += len(gold_to_pred)
        hf_tp += sum(
            1
            for g_elem in gold_elems
            if g_elem.element_id in gold_to_pred and g_elem.kind in _HEADER_FOOTER_KINDS
        )

        ordered_gold = sorted(gold_elems, key=lambda elem: (elem.order, elem.element_id))
        for idx_i in range(len(ordered_gold)):
            g_i = ordered_gold[idx_i]
            p_i = gold_to_pred.get(g_i.element_id)
            for idx_j in range(idx_i + 1, len(ordered_gold)):
                g_j = ordered_gold[idx_j]
                if g_i.order >= g_j.order:
                    continue
                total_order_pairs += 1
                p_j = gold_to_pred.get(g_j.element_id)
                if p_i is None or p_j is None or p_i.order >= p_j.order:
                    missed_order_pairs += 1
                else:
                    correct_order_pairs += 1

        for p_table, g_table in align_page_tables(
            pred_page, gold_page, iou_threshold=iou_threshold
        ):
            if p_table is not None and g_table is not None:
                pred_to_gold_table_id[p_table.table_id] = g_table.table_id

    # Cross-page table continuation link F1
    gold_links = {
        (table.continued_from, table.table_id)
        for page in reference.pages
        for table in page.tables
        if table.continued_from is not None
    }
    pred_links = [
        (table.continued_from, table.table_id)
        for page in predicted.pages
        for table in page.tables
        if table.continued_from is not None
    ]
    matched_gold_links: set[tuple[str, str]] = set()
    cont_tp = 0
    for p_prev, p_curr in pred_links:
        g_prev = pred_to_gold_table_id.get(p_prev)
        g_curr = pred_to_gold_table_id.get(p_curr)
        if (
            g_prev is not None
            and g_curr is not None
            and (g_prev, g_curr) in gold_links
            and (g_prev, g_curr) not in matched_gold_links
        ):
            matched_gold_links.add((g_prev, g_curr))
            cont_tp += 1

    element_f1: MetricValue = make_metric_value(
        2 * matched_elements,
        predicted_elements_total + gold_elements_total,
        empty_reason="NO_LAYOUT_ELEMENTS",
    )
    reading_order_acc: MetricValue = make_metric_value(
        correct_order_pairs,
        total_order_pairs,
        empty_reason="NO_READING_ORDER_PAIRS",
    )
    header_footer_f1: MetricValue = make_metric_value(
        2 * hf_tp,
        hf_pred_total + hf_gold_total,
        empty_reason="NO_HEADER_FOOTER_ELEMENTS",
    )
    continuation_f1: MetricValue = make_metric_value(
        2 * cont_tp,
        len(pred_links) + len(gold_links),
        empty_reason="NO_CONTINUATION_LINKS",
    )

    return LayoutMetricDetail(
        iou_threshold=iou_threshold,
        element_f1=element_f1,
        reading_order_pair_accuracy=reading_order_acc,
        header_footer_f1=header_footer_f1,
        continuation_f1=continuation_f1,
        matched_elements=matched_elements,
        predicted_elements=predicted_elements_total,
        gold_elements=gold_elements_total,
        missed_reading_order_pairs=missed_order_pairs,
    )


__all__ = [
    "compute_bbox_iou",
    "score_layout_metrics",
]
