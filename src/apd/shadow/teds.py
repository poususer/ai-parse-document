"""Hard-case-only CER/WER and ordered HTML tree-edit-distance TEDS & cell metrics."""

from __future__ import annotations

import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, field
from html.parser import HTMLParser

from apd.contracts import (
    BBox,
    IRPage,
    IRTable,
    MetricValue,
    ParseIR,
    TedsMetricDetail,
)


def normalize_eval_text(text: str) -> str:
    """Apply frozen NFKC + whitespace-collapse normalization for CER/WER/TEDS."""
    nfkc = unicodedata.normalize("NFKC", text)
    return " ".join(nfkc.split())


def levenshtein_distance(seq_a: Sequence[str] | str, seq_b: Sequence[str] | str) -> int:
    """Compute exact Levenshtein edit distance over character or token sequences."""
    len_a, len_b = len(seq_a), len(seq_b)
    if len_a == 0:
        return len_b
    if len_b == 0:
        return len_a
    prev = list(range(len_b + 1))
    for i, item_a in enumerate(seq_a, start=1):
        curr = [i]
        for j, item_b in enumerate(seq_b, start=1):
            cost = 0 if item_a == item_b else 1
            curr.append(min(curr[-1] + 1, prev[j] + 1, prev[j - 1] + cost))
        prev = curr
    return prev[-1]


def make_metric_value(
    numerator: float,
    denominator: float,
    *,
    empty_reason: str = "NO_DENOMINATOR",
) -> MetricValue:
    """Build a MetricValue with explicit applicability and rounded rational value."""
    if denominator <= 0.0:
        return MetricValue(
            numerator=None,
            denominator=0.0,
            value=None,
            applicable=False,
            reason=empty_reason,
        )
    return MetricValue(
        numerator=round(float(numerator), 6),
        denominator=round(float(denominator), 6),
        value=round(float(numerator) / float(denominator), 6),
        applicable=True,
        reason=None,
    )


def not_applicable_metric(reason: str) -> MetricValue:
    """Construct a non-applicable MetricValue with an explicit reason."""
    return MetricValue(
        numerator=None,
        denominator=None,
        value=None,
        applicable=False,
        reason=reason,
    )


def compute_hard_case_cer_wer(
    gold_transcript: str | None,
    predicted_text: str | None,
    *,
    is_hard_case: bool,
    succeeded: bool = True,
) -> tuple[MetricValue, MetricValue]:
    """Compute CER and WER strictly on hard-case samples; failed samples stay in denominator."""
    if not is_hard_case:
        skipped = not_applicable_metric("HARD_CASE_ONLY_SKIPPED")
        return skipped, skipped
    if gold_transcript is None:
        missing = not_applicable_metric("NO_TRANSCRIPT_GOLD")
        return missing, missing

    gold_norm = normalize_eval_text(gold_transcript)
    if not gold_norm:
        missing = not_applicable_metric("NO_TRANSCRIPT_GOLD")
        return missing, missing

    gold_words = gold_norm.split(" ")
    if not succeeded or predicted_text is None:
        cer_val = make_metric_value(len(gold_norm), len(gold_norm))
        wer_val = make_metric_value(len(gold_words), len(gold_words))
        return cer_val, wer_val

    hyp_norm = normalize_eval_text(predicted_text)
    hyp_words = hyp_norm.split(" ") if hyp_norm else []
    cer_edits = levenshtein_distance(gold_norm, hyp_norm)
    wer_edits = levenshtein_distance(gold_words, hyp_words)
    return (
        make_metric_value(cer_edits, len(gold_norm)),
        make_metric_value(wer_edits, len(gold_words)),
    )


@dataclass
class _HtmlTreeNode:
    tag: str
    rowspan: int = 1
    colspan: int = 1
    text: str = ""
    children: list[_HtmlTreeNode] = field(default_factory=list)


def _parse_positive_span(raw: str | None) -> int:
    if raw is None:
        return 1
    try:
        parsed = int(raw.strip())
    except ValueError:
        return 1
    return parsed if parsed >= 1 else 1


class _CanonicalTableHTMLParser(HTMLParser):
    """Parse table HTML into a canonical ordered tree (`table -> tr -> td`)."""

    _IGNORED_WRAPPERS = frozenset({"thead", "tbody", "tfoot", "colgroup", "col", "caption"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root: _HtmlTreeNode | None = None
        self._stack: list[_HtmlTreeNode] = []
        self._text_parts: list[str] = []

    def _current_cell(self) -> _HtmlTreeNode | None:
        for node in reversed(self._stack):
            if node.tag == "td":
                return node
        return None

    def _close_until(self, target_tag: str) -> None:
        while self._stack:
            node = self._stack.pop()
            if node.tag == "td":
                node.text = normalize_eval_text("".join(self._text_parts))
                self._text_parts.clear()
            if node.tag == target_tag:
                break

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if lower in self._IGNORED_WRAPPERS:
            return
        if lower == "table":
            if self.root is None:
                node = _HtmlTreeNode(tag="table")
                self.root = node
                self._stack.append(node)
            return
        if lower == "tr":
            if self.root is None:
                self.root = _HtmlTreeNode(tag="table")
                self._stack.append(self.root)
            if any(n.tag == "td" for n in self._stack):
                self._close_until("td")
            if any(n.tag == "tr" for n in self._stack):
                self._close_until("tr")
            row_node = _HtmlTreeNode(tag="tr")
            self._stack[-1].children.append(row_node)
            self._stack.append(row_node)
            return
        if lower in ("td", "th"):
            if self.root is None:
                self.root = _HtmlTreeNode(tag="table")
                self._stack.append(self.root)
            if any(n.tag == "td" for n in self._stack):
                self._close_until("td")
            if not any(n.tag == "tr" for n in self._stack):
                row_node = _HtmlTreeNode(tag="tr")
                self._stack[-1].children.append(row_node)
                self._stack.append(row_node)
            attr_map = {k.lower(): v for k, v in attrs}
            cell_node = _HtmlTreeNode(
                tag="td",
                rowspan=_parse_positive_span(attr_map.get("rowspan")),
                colspan=_parse_positive_span(attr_map.get("colspan")),
            )
            self._stack[-1].children.append(cell_node)
            self._stack.append(cell_node)
            self._text_parts.clear()
            return
        if lower == "br" and self._current_cell() is not None:
            self._text_parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower in self._IGNORED_WRAPPERS:
            return
        mapped = "td" if lower == "th" else lower
        if any(n.tag == mapped for n in self._stack):
            self._close_until(mapped)

    def handle_data(self, data: str) -> None:
        if self._current_cell() is not None:
            self._text_parts.append(data)


def _tree_from_table_cells(table: IRTable) -> _HtmlTreeNode | None:
    if not table.cells:
        return None
    rows: dict[int, list[tuple[int, int, int, str]]] = {}
    for cell in table.cells:
        rows.setdefault(cell.row, []).append(
            (cell.col, cell.rowspan, cell.colspan, normalize_eval_text(cell.text))
        )
    root = _HtmlTreeNode(tag="table")
    for row_idx in sorted(rows):
        tr = _HtmlTreeNode(tag="tr")
        for _, rowspan, colspan, text in sorted(rows[row_idx], key=lambda item: item[0]):
            tr.children.append(
                _HtmlTreeNode(tag="td", rowspan=rowspan, colspan=colspan, text=text)
            )
        root.children.append(tr)
    return root


def parse_canonical_table_tree(table: IRTable) -> _HtmlTreeNode | None:
    """Parse an IRTable into a canonical ordered tree (`table -> tr -> td`)."""
    if table.html and table.html.strip():
        parser = _CanonicalTableHTMLParser()
        parser.feed(table.html)
        parser.close()
        if parser.root is not None and parser.root.children:
            return parser.root
    return _tree_from_table_cells(table)


def _index_postorder(
    root: _HtmlTreeNode,
) -> tuple[list[_HtmlTreeNode | None], list[int], list[int]]:
    nodes: list[_HtmlTreeNode | None] = [None]
    leftmost: list[int] = [0]

    def _visit(node: _HtmlTreeNode) -> int:
        child_lefts: list[int] = []
        for child in node.children:
            child_lefts.append(_visit(child))
        idx = len(nodes)
        nodes.append(node)
        l_idx = child_lefts[0] if child_lefts else idx
        leftmost.append(l_idx)
        return l_idx

    _visit(root)
    last_for_left: dict[int, int] = {}
    for idx in range(1, len(leftmost)):
        last_for_left[leftmost[idx]] = idx
    keyroots = sorted(last_for_left.values())
    return nodes, leftmost, keyroots


def _relabel_cost(node_a: _HtmlTreeNode, node_b: _HtmlTreeNode, *, include_content: bool) -> float:
    if (node_a.tag, node_a.rowspan, node_a.colspan) != (
        node_b.tag,
        node_b.rowspan,
        node_b.colspan,
    ):
        return 1.0
    if not include_content or node_a.tag != "td":
        return 0.0
    if node_a.text == node_b.text:
        return 0.0
    max_len = max(len(node_a.text), len(node_b.text))
    if max_len == 0:
        return 0.0
    return levenshtein_distance(node_a.text, node_b.text) / float(max_len)


def compute_tree_edit_distance(
    tree_a: _HtmlTreeNode | None,
    tree_b: _HtmlTreeNode | None,
    *,
    include_content: bool,
) -> tuple[float, int]:
    """Compute exact Zhang-Shasha ordered tree edit distance and max(|T_a|, |T_b|)."""
    if tree_a is None and tree_b is None:
        return 0.0, 0
    if tree_a is None:
        nodes_b, _, _ = _index_postorder(tree_b)  # type: ignore[arg-type]
        size_b = len(nodes_b) - 1
        return float(size_b), size_b
    if tree_b is None:
        nodes_a, _, _ = _index_postorder(tree_a)
        size_a = len(nodes_a) - 1
        return float(size_a), size_a

    nodes_a, l1, keyroots_a = _index_postorder(tree_a)
    nodes_b, l2, keyroots_b = _index_postorder(tree_b)
    n1 = len(nodes_a) - 1
    n2 = len(nodes_b) - 1

    td: list[list[float]] = [[0.0] * (n2 + 1) for _ in range(n1 + 1)]

    for i in keyroots_a:
        li = l1[i]
        for j in keyroots_b:
            lj = l2[j]
            rows = i - li + 2
            cols = j - lj + 2
            fd: list[list[float]] = [[0.0] * cols for _ in range(rows)]
            for r in range(1, rows):
                fd[r][0] = fd[r - 1][0] + 1.0
            for c in range(1, cols):
                fd[0][c] = fd[0][c - 1] + 1.0

            for r in range(1, rows):
                i1 = li + r - 1
                node_a = nodes_a[i1]
                assert node_a is not None
                for c in range(1, cols):
                    j1 = lj + c - 1
                    node_b = nodes_b[j1]
                    assert node_b is not None
                    del_cost = fd[r - 1][c] + 1.0
                    ins_cost = fd[r][c - 1] + 1.0
                    if l1[i1] == li and l2[j1] == lj:
                        sub_cost = fd[r - 1][c - 1] + _relabel_cost(
                            node_a,
                            node_b,
                            include_content=include_content,
                        )
                        val = min(del_cost, ins_cost, sub_cost)
                        fd[r][c] = val
                        td[i1][j1] = val
                    else:
                        prev_r = l1[i1] - li
                        prev_c = l2[j1] - lj
                        sub_cost = fd[prev_r][prev_c] + td[i1][j1]
                        fd[r][c] = min(del_cost, ins_cost, sub_cost)

    return td[n1][n2], max(n1, n2)


def compute_table_teds_pair(
    pred_table: IRTable | None,
    gold_table: IRTable | None,
) -> tuple[float, float]:
    """Compute `(structure_teds, content_teds)` in `[0.0, 1.0]` for one aligned table pair."""
    tree_pred = parse_canonical_table_tree(pred_table) if pred_table is not None else None
    tree_gold = parse_canonical_table_tree(gold_table) if gold_table is not None else None
    if tree_pred is None and tree_gold is None:
        return 1.0, 1.0
    struct_dist, max_nodes = compute_tree_edit_distance(
        tree_pred, tree_gold, include_content=False
    )
    content_dist, _ = compute_tree_edit_distance(
        tree_pred, tree_gold, include_content=True
    )
    if max_nodes <= 0:
        return 1.0, 1.0
    struct_teds = max(0.0, min(1.0, 1.0 - struct_dist / float(max_nodes)))
    content_teds = max(0.0, min(1.0, 1.0 - content_dist / float(max_nodes)))
    return struct_teds, content_teds


def extract_table_cell_map(table: IRTable) -> dict[tuple[int, int, int, int], str]:
    """Extract normalized `(row, col, rowspan, colspan) -> text` cell map."""
    if table.cells:
        return {
            (c.row, c.col, c.rowspan, c.colspan): normalize_eval_text(c.text)
            for c in table.cells
        }
    tree = parse_canonical_table_tree(table)
    if tree is None:
        return {}
    cell_map: dict[tuple[int, int, int, int], str] = {}
    occupied: set[tuple[int, int]] = set()
    for row_idx, tr in enumerate(tree.children):
        col_idx = 0
        for td in tr.children:
            while (row_idx, col_idx) in occupied:
                col_idx += 1
            for dr in range(td.rowspan):
                for dc in range(td.colspan):
                    occupied.add((row_idx + dr, col_idx + dc))
            cell_map[(row_idx, col_idx, td.rowspan, td.colspan)] = td.text
            col_idx += td.colspan
    return cell_map


def _bbox_iou(box_a: BBox | None, box_b: BBox | None) -> float:
    if box_a is None or box_b is None:
        return 0.0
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


def align_page_tables(
    pred_page: IRPage | None,
    gold_page: IRPage | None,
    *,
    iou_threshold: float = 0.5,
) -> list[tuple[IRTable | None, IRTable | None]]:
    """Align tables on one page by table_id, then bbox IoU, then page order."""
    pred_tables = list(pred_page.tables) if pred_page is not None else []
    gold_tables = list(gold_page.tables) if gold_page is not None else []
    if not pred_tables and not gold_tables:
        return []

    pred_bboxes = (
        {e.element_id: e.bbox for e in pred_page.elements} if pred_page is not None else {}
    )
    gold_bboxes = (
        {e.element_id: e.bbox for e in gold_page.elements} if gold_page is not None else {}
    )

    used_pred: set[int] = set()
    used_gold: set[int] = set()
    pairs: list[tuple[IRTable | None, IRTable | None]] = []

    # 1. Exact table_id match
    pred_by_id = {t.table_id: idx for idx, t in enumerate(pred_tables)}
    for g_idx, g_table in enumerate(gold_tables):
        p_idx = pred_by_id.get(g_table.table_id)
        if p_idx is not None and p_idx not in used_pred:
            used_pred.add(p_idx)
            used_gold.add(g_idx)
            pairs.append((pred_tables[p_idx], g_table))

    # 2. BBox IoU >= iou_threshold match
    iou_candidates: list[tuple[float, int, int]] = []
    for g_idx, g_table in enumerate(gold_tables):
        if g_idx in used_gold:
            continue
        g_box = gold_bboxes.get(g_table.element_id)
        for p_idx, p_table in enumerate(pred_tables):
            if p_idx in used_pred:
                continue
            iou = _bbox_iou(pred_bboxes.get(p_table.element_id), g_box)
            if iou >= iou_threshold:
                iou_candidates.append((iou, g_idx, p_idx))
    iou_candidates.sort(key=lambda item: (-item[0], item[1], item[2]))
    for _, g_idx, p_idx in iou_candidates:
        if g_idx not in used_gold and p_idx not in used_pred:
            used_gold.add(g_idx)
            used_pred.add(p_idx)
            pairs.append((pred_tables[p_idx], gold_tables[g_idx]))

    # 3. Remaining positional order fallback only when either side lacks bbox
    rem_pred = [idx for idx in range(len(pred_tables)) if idx not in used_pred]
    rem_gold = [idx for idx in range(len(gold_tables)) if idx not in used_gold]
    for g_idx in rem_gold:
        g_box = gold_bboxes.get(gold_tables[g_idx].element_id)
        for p_idx in rem_pred:
            if p_idx in used_pred:
                continue
            p_box = pred_bboxes.get(pred_tables[p_idx].element_id)
            if p_box is None or g_box is None:
                used_pred.add(p_idx)
                used_gold.add(g_idx)
                pairs.append((pred_tables[p_idx], gold_tables[g_idx]))
                break

    for g_idx, g_table in enumerate(gold_tables):
        if g_idx not in used_gold:
            pairs.append((None, g_table))
    for p_idx, p_table in enumerate(pred_tables):
        if p_idx not in used_pred:
            pairs.append((p_table, None))

    return pairs


def score_tables_teds(
    predicted: ParseIR,
    reference: ParseIR | None = None,
    *,
    is_hard_case: bool = True,
    iou_threshold: float = 0.5,
) -> TedsMetricDetail:
    """Score structure TEDS, content TEDS, and cell accuracy across ParseIR pages."""
    if reference is None:
        unlabeled = not_applicable_metric("NO_GROUND_TRUTH")
        return TedsMetricDetail(
            structure_teds=unlabeled,
            content_teds=unlabeled,
            cell_accuracy=unlabeled,
            gold_table_count=0,
            missing_table_count=0,
            hard_case_only=True,
        )

    gold_pages = {p.page: p for p in reference.pages}
    pred_pages = {p.page: p for p in predicted.pages}
    all_page_nums = sorted(set(gold_pages) | set(pred_pages))

    gold_table_count = 0
    missing_table_count = 0
    struct_sum = 0.0
    content_sum = 0.0
    teds_eval_count = 0
    cell_hits = 0
    cell_total = 0

    for page_num in all_page_nums:
        aligned = align_page_tables(
            pred_pages.get(page_num),
            gold_pages.get(page_num),
            iou_threshold=iou_threshold,
        )
        for p_table, g_table in aligned:
            if g_table is not None:
                gold_table_count += 1
                if p_table is None:
                    missing_table_count += 1

                gold_cells = extract_table_cell_map(g_table)
                cell_total += len(gold_cells)
                if p_table is not None and gold_cells:
                    pred_cells = extract_table_cell_map(p_table)
                    for key, gold_val in gold_cells.items():
                        if pred_cells.get(key) == gold_val:
                            cell_hits += 1

            s_teds, c_teds = compute_table_teds_pair(p_table, g_table)
            struct_sum += s_teds
            content_sum += c_teds
            teds_eval_count += 1

    if gold_table_count == 0:
        no_tables = not_applicable_metric("NO_GOLD_TABLES")
        return TedsMetricDetail(
            structure_teds=no_tables,
            content_teds=no_tables,
            cell_accuracy=no_tables,
            gold_table_count=0,
            missing_table_count=0,
            hard_case_only=True,
        )

    cell_metric = make_metric_value(cell_hits, cell_total, empty_reason="NO_GOLD_CELLS")
    if not is_hard_case:
        skipped = not_applicable_metric("HARD_CASE_ONLY_SKIPPED")
        return TedsMetricDetail(
            structure_teds=skipped,
            content_teds=skipped,
            cell_accuracy=cell_metric,
            gold_table_count=gold_table_count,
            missing_table_count=missing_table_count,
            hard_case_only=True,
        )

    return TedsMetricDetail(
        structure_teds=make_metric_value(
            struct_sum, teds_eval_count, empty_reason="NO_GOLD_TABLES"
        ),
        content_teds=make_metric_value(
            content_sum, teds_eval_count, empty_reason="NO_GOLD_TABLES"
        ),
        cell_accuracy=cell_metric,
        gold_table_count=gold_table_count,
        missing_table_count=missing_table_count,
        hard_case_only=True,
    )


__all__ = [
    "align_page_tables",
    "compute_hard_case_cer_wer",
    "compute_table_teds_pair",
    "compute_tree_edit_distance",
    "extract_table_cell_map",
    "levenshtein_distance",
    "make_metric_value",
    "normalize_eval_text",
    "not_applicable_metric",
    "parse_canonical_table_tree",
    "score_tables_teds",
]
