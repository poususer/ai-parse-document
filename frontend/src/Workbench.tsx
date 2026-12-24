import { useEffect, useRef, useState } from "react";
import { AnimatePresence, motion, useReducedMotion } from "motion/react";
import { ChevronDown, ClipboardCheck, Eye, ListFilter, Maximize2, PanelLeftClose, PanelLeftOpen, Search, Sparkles, Stamp } from "lucide-react";
import { get, list, pages, type User } from "./api";
import { applicationPaths, buildDocumentLabels, defaultItems, geometry, hasResult, indexReviewChecks, pendingTask, redAlerts, reviewQueues, reviewSources, type ReviewFilter,
  type Batch, type Company, type Field, type Fill, type Located, type Mapping, type Preview, type Report, type Task, type Template } from "./domain";
import { Button, Dialog, Loading, useSelection, Stepper, safeText, statusText, useData } from "./ui";
import { Clip, Folder, Page, Traces, useSheetViewport, ZoomControls } from "./Paper";
import { ReviewFilters, ReviewPanel, type Panel } from "./ReviewPanel";
import { EmptyReview, ReviewCard } from "./ReviewCard";
import { Progress } from "./Tasks";
import { fieldName, templateName } from "./mapping";

async function loadBook(task: Fill) {
  const path = "/fill-tasks/" + task.task_id;
  const [template, maps, report, preview, batch] = await Promise.all([
    get<Template>("/templates/" + task.template_id), list<Mapping>(`/templates/${task.template_id}/fields`),
    pages<Field, Report>(path + "/report"),
    task.pdf_available ? get<Preview>(path + "/preview") : null,
    task.batch_id ? get<Batch>("/batches/" + encodeURIComponent(task.batch_id)).catch(() => null) : null,
  ]);
  const batchDocs = [...(batch?.documents ?? [])];
  const knownDocIds = new Set(batchDocs.map(d => d.doc_id));
  const referencedDocIds = new Set<string>();
  for (const entry of report.items) {
    for (const ev of entry.evidence ?? []) referencedDocIds.add(ev.doc_id);
    for (const conf of entry.conflicts ?? []) {
      for (const cand of conf.candidates ?? []) referencedDocIds.add(cand.doc_id);
    }
  }
  if (task.company_id && [...referencedDocIds].some(docId => !knownDocIds.has(docId))) {
    const companyBatches = await list<Batch>("/batches?company_id=" + encodeURIComponent(task.company_id)).catch(() => []);
    for (const b of companyBatches) {
      for (const doc of b.documents ?? []) {
        if (!knownDocIds.has(doc.doc_id)) {
          knownDocIds.add(doc.doc_id);
          batchDocs.push(doc);
        }
      }
    }
  }
  const docLabels = buildDocumentLabels(batchDocs);
  const byMap = new Map(maps.map(m => [m.template_field_id, m]));
  const sheets = preview?.pages ?? [];
  const byPage = new Map(sheets.map(s => [s.page, s]));
  const pageFields = new Map<number, Located[]>();
  const fields: Located[] = report.items.map((entry, i) => {
    const mapping = byMap.get(entry.template_field_id);
    const sheet = mapping && byPage.get(mapping.page);
    return { ...entry, mapping,
      name: mapping ? fieldName(mapping, i) : "表单项 " + (i+1), page: mapping?.page ?? 1,
      pct_rect: mapping && sheet ? geometry(mapping, sheet, preview!.default_dpi) : undefined };
  });
  const queues = reviewQueues(fields, report.missing_required);
  for (const field of fields) {
    const group = pageFields.get(field.page);
    if (group) group.push(field);
    else pageFields.set(field.page, [field]);
  }
  return {
    task, path, maps, template, report, fields, queues, sheets, docLabels, pageFields,
    checks: indexReviewChecks(report), missing: new Set(queues.必填缺失),
    defaults: defaultItems(fields), alerts: redAlerts(task, report, fields),
    hasApplication: applicationPaths(maps).length > 0 || Object.keys(task.application ?? {}).length > 0,
  };
}
export type Book = Awaited<ReturnType<typeof loadBook>>;
type Props = { intake: (company?: string, template?: string) => void; user: User; choose: (id: string) => void };
type Shelf = { companies: Company[]; tasks: Task[] };

export function Workbench({ user, initial, intake }: Omit<Props, "choose"> & { initial: string }) {
  const [taskId, choose] = useState(initial);
  const shelf = useData("fill-shelf", async () => {
    const [companies, tasks] = await Promise.all([
      list<Company>("/companies"), list<Task>("/tasks?kind=FILL"),
    ]);
    return { companies, tasks };
  });
  const id = taskId || shelf.data?.tasks[0]?.task_id || "";
  useEffect(() => { if (!taskId && id) choose(id); }, [taskId, id]);
  useSelection("workbench", { task_id: id }, !!shelf.data);
  if (!shelf.data) return <Loading {...shelf} />;
  return <Volume {...{ user, intake, choose }} key={id} id={id} shelf={shelf.data} reload={shelf.reload} />;
}

function Volume({ intake, id, shelf, user, choose, reload }: Props & { id: string; shelf: Shelf; reload: () => void }) {
  const [panel, setPanel] = useState<Panel | null>(null);
  const [category, setCategory] = useState<ReviewFilter>("需核对");
  const [positions, setPositions] = useState<Partial<Record<ReviewFilter, string>>>({});
  const reading = useRef<HTMLElement>(null);
  const [page, setPage] = useState(0);
  const [source, setSource] = useState(0);
  const [tracing, setTracing] = useState<number | null>(null);
  const [expanded, setExpanded] = useState(false);
  const selectOriginRef = useRef<"panel" | "paper">("panel");
  const reduced = useReducedMotion();
  const result = useData(id, async () => {
    const task = id ? await get<Fill>("/fill-tasks/" + id) : null;
    return { task, book: task && hasResult(task.status) ? await loadBook(task) : null };
  });
  const operator = user.capabilities.can_fill;
  const { book, task } = result.data ?? {};
  const company = shelf.companies.find(c => c.company_id === task?.company_id);
  const queue = book?.queues[category] ?? [];
  const field = queue.find(item => item.field_id === positions[category]) ?? queue[0];
  const index = field ? queue.indexOf(field) : -1;
  const sheet = book?.sheets.find(p => p.page === (page || field?.page)) ?? book?.sheets[0];
  const active = field?.page === sheet?.page ? field : undefined;
  const viewport = useSheetViewport(sheet, { initialPreset: "fit-width", expanded });
  const defaults = book?.defaults ?? [];
  const alerts = book?.alerts ?? [];
  const evidence = field ? reviewSources(field) : undefined;
  const select = (next: Located, filter?: ReviewFilter, origin: "panel" | "paper" = "panel") => {
    const target = filter ?? (queue.includes(next) ? category : "全部字段");
    selectOriginRef.current = origin;
    setCategory(target);
    setPositions(old => ({ ...old, [target]: next.field_id }));
    setTracing(null);
    setPage(next.page);
    setPanel(null);
  };
  const changeCategory = (target: ReviewFilter) => {
    const items = book!.queues[target];
    const next = field && items.includes(field) ? field :
      items.find(item => item.field_id === positions[target]) ?? items[0];
    if (next) select(next, target);
    else {
      setTracing(null);
      setCategory(target);
    }
  };
  const move = (i: number) => {
    const next = queue[i];
    if (next) select(next);
  };
  useEffect(() => {
    if (panel || !field) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.defaultPrevented || event.isComposing || event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) return;
      if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
      if (event.target instanceof Element && event.target.closest("input, textarea, select, [contenteditable], dialog, .desk, .choice")) return;
      event.preventDefault();
      move(index + (event.key === "ArrowLeft" ? -1 : 1));
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  });
  useEffect(() => {
    reading.current?.scrollTo({ top: 0 });
  }, [field?.field_id, category]);
  useEffect(() => {
    if (!sheet) return;
    const raf = window.requestAnimationFrame(() => {
      const vp = viewport.viewportRef.current;
      if (!vp) return;
      if (!field?.pct_rect || field.page !== sheet.page) {
        vp.scrollTo({ left: 0, top: 0, behavior: reduced ? "auto" : "smooth" });
        return;
      }
      const paper = vp.querySelector<HTMLElement>(".paper");
      if (!paper) return;
      const vpRect = vp.getBoundingClientRect();
      const paperRect = paper.getBoundingClientRect();
      if (vpRect.width <= 0 || vpRect.height <= 0 || paperRect.width <= 0 || paperRect.height <= 0) return;
      const rect = field.pct_rect;
      const cx = paperRect.left + paperRect.width * (rect.xPct + rect.wPct / 2) / 100;
      const cy = paperRect.top + paperRect.height * (rect.yPct + rect.hPct / 2) / 100;
      if (selectOriginRef.current === "paper") {
        const margin = 36;
        if (cx >= vpRect.left + margin && cx <= vpRect.right - margin &&
          cy >= vpRect.top + margin && cy <= vpRect.bottom - margin) return;
      }
      const targetLeft = vp.scrollLeft + (cx - vpRect.left) - vp.clientWidth / 2;
      const targetTop = vp.scrollTop + (cy - vpRect.top) - vp.clientHeight / 2;
      vp.scrollTo({
        left: Math.max(0, targetLeft),
        top: Math.max(0, targetTop),
        behavior: reduced ? "auto" : "smooth",
      });
    });
    return () => window.cancelAnimationFrame(raf);
  }, [field?.field_id, sheet?.page, reduced, viewport.viewportRef]);
  const upload = user.capabilities.can_upload_batch ? () => intake(task?.company_id ?? "", task?.template_id) : undefined;
  const hasApplication = book?.hasApplication;
  const open = (next: string) => {
    setPanel(null);
    choose(next);
    reload();
  };
  return <>
    <header className="top">
      <div>
        <Button onClick={() => setPanel("tasks")} title="切换填表任务">
          <h1>{safeText(company?.display_name) || "智能填表工作台"}</h1><ChevronDown />
        </Button>
        <small>{book && templateName(book.template) + " · "}{task && (task.defaults_applied ? "派生稿 · " : "原稿 · ")}
          {task ? statusText(task.status) : "填表任务"}</small>
      </div>
      <div className="row tools">
        <Button onClick={() => setPanel("tasks")}><ListFilter />任务 {shelf.tasks.length}</Button>
        {operator && <Button onClick={() => intake()}>新建填表</Button>}
        {hasApplication && operator && <Button onClick={() => setPanel("application")}>本次申请</Button>}
        {book && <>
          <Button onClick={() => setPanel("defaults")}><Sparkles />{task?.defaults_applied ? "派生记录" : "套用默认"}<b>{defaults.length}</b></Button>
          <Button className={alerts.length ? "bad" : ""} onClick={() => setPanel("report")}>
            <ClipboardCheck />质检报告{book.report.uncovered_documents.length > 0 &&
              <b>{book.report.uncovered_documents.length} 份未覆盖</b>}
          </Button>
          <Button className="light" disabled={!sheet} onClick={() => setPanel("preview")}><Eye />预览</Button>
          <Button className={alerts.length ? "red" : "dark"} disabled={!task?.pdf_available} onClick={() => setPanel("sign")}>
            <Stamp />签发{alerts.length > 0 && <b>{alerts.length}</b>}
          </Button>
        </>}
      </div>
    </header>
    {!result.data ? <Loading {...result} /> : !book ? <div className="loading">
      {task && pendingTask(task.status) ? <Progress id={id} done={reload} cancel={user.roles.includes("OPERATOR")} />
        : <><h2>{task ? statusText(task.status) : "尚无填表任务"}</h2>
          {operator && <Button className="primary" onClick={() => intake()}>新建填表</Button>}</>}
    </div> : <div className={"stage workbench" + (expanded ? " expanded" : "")}>
      <section className="desk" aria-label="申请书稿面">
        {sheet && <div className="desk-toolbar">
          <ZoomControls
            zoomMode={viewport.zoomMode}
            zoomPercent={viewport.zoomPercent}
            dpi={viewport.dpi}
            onSelect={viewport.selectPreset}
          />
          <div className="desk-actions">
            <Button className="light compact" aria-pressed={expanded}
              onClick={() => setExpanded(prev => !prev)}
              title={expanded ? "还原默认分栏比例" : "展开左栏看超密表格"}>
              {expanded ? <PanelLeftClose /> : <PanelLeftOpen />}
              {expanded ? "还原分栏" : "展开大图"}
            </Button>
            <Button className="light compact" title="全屏放大查看" onClick={() => setPanel("zoom")}>
              <Maximize2 />全屏
            </Button>
          </div>
        </div>}
        {sheet ? <div
          {...viewport.viewportProps}
          className={"desk-viewport" + (viewport.pannable ? " pannable" : "") + (viewport.dragging ? " dragging" : "")}>
          <motion.div className="stack" initial={{ opacity: 0 }} animate={{ opacity: 1 }}
            style={viewport.paperWidth ? { width: viewport.paperWidth } : undefined}>
            <Folder />
            <Page path={book.path} sheet={sheet} fields={book.pageFields.get(sheet.page)} active={active}
              select={item => select(item, undefined, "paper")} dpi={viewport.dpi} />
            <Clip />
          </motion.div>
        </div> : <h2>暂无可预览成品</h2>}
        <div className="dock">
          {sheet && <>
            <Stepper unit="页" index={book.sheets.indexOf(sheet)} count={book.sheets.length}
              onChange={i => { selectOriginRef.current = "panel"; setPage(book.sheets[i]!.page); setTracing(null); }} />
            {viewport.pannable && <span className="desk-hint">拖移平移 · Ctrl+滚轮缩放</span>}
          </>}
        </div>
      </section>
      <div className="trace-gutter" aria-hidden="true" />
      <section className="reading" aria-label="字段复核" ref={reading}>
        <ReviewFilters queues={book.queues} selected={category} change={changeCategory} />
        <div className="row spread wrap review-tools">
          <Button className="catalog" onClick={() => setPanel("catalog")}><Search />找字段</Button>
          {queue.length > 1 && <Stepper index={index} count={queue.length} unit="项" loop={false} onChange={move} />}
          {queue.length === 1 && <small>仅 1 项</small>}
        </div>
        {field && evidence ? <>
          {sheet && !active && field.mapping && <Button className="eyebrow" onClick={() => select(field)}>
            回到第 {field.page} 页当前项
          </Button>}
          <ReviewCard key={field.field_id} {...{ field, book, evidence, setTracing, upload, user, setPanel }}
            showSource={i => { setSource(i); setPanel("source"); }}
            next={index < queue.length - 1 ? () => move(index + 1) : undefined}
            back={category !== "需核对" ? () => changeCategory("需核对") : undefined} />
        </> : <EmptyReview book={book} setPanel={setPanel} showAll={() => changeCategory("全部字段")} />}
      </section>
      {active?.pct_rect && <Traces active={active} tracing={tracing}
        zoomSignature={viewport.paperWidth ?? viewport.zoomPercent} expanded={expanded} />}
    </div>}
    <AnimatePresence>
      {panel === "tasks" ? <Dialog key="tasks" title="填表任务" close={() => setPanel(null)}>
        <TaskList shelf={shelf} id={id} open={open} />
        <Button className="light" onClick={reload}>刷新任务</Button>
      </Dialog>
        : panel && book && <ReviewPanel key={panel} {...{ book, field, sheet, panel, source, category, select, defaults, alerts, operator, upload, open }}
          records={evidence?.records ?? []}
          companyName={safeText(company?.display_name)}
          close={() => setPanel(null)} />}
    </AnimatePresence>
  </>;
}

function TaskList({ shelf, id, open }: { shelf: Shelf; id: string; open: (id: string) => void }) {
  const size = 6;
  const [index, setIndex] = useState(Math.max(0, Math.floor(shelf.tasks.findIndex(t => t.task_id === id) / size)));
  const count = Math.ceil(shelf.tasks.length / size);
  const slice = shelf.tasks.slice(index * size, (index+1) * size);
  const records = useData(String(index), () => Promise.all(slice.map(t => get<Fill>("/fill-tasks/" + t.task_id))));
  if (!count) return <p>暂无填表任务</p>;
  return <>
    <div className="scroll">{slice.map((entry, i) => {
      const task = records.data?.[i];
      const company = shelf.companies.find(c => c.company_id === task?.company_id);
      return <Button key={entry.task_id} className="line" aria-pressed={id === entry.task_id} onClick={() => open(entry.task_id)}>
        <div>{safeText(company?.display_name) || "填表任务"}
          <small>卷宗 {shelf.tasks.length - index*size - i} · {task ?
            task.as_of_date + (task.defaults_applied ? " · 派生稿" : " · 原稿") :
            `${entry.completed_units} / ${entry.total_units} 项`}</small>
        </div>
        <span className={task?.has_red_alerts ? "bad" : ""}>{statusText(entry.status)}</span>
      </Button>;
    })}</div>
    {records.error && <small role="alert">{records.error}</small>}
    {count > 1 && <Stepper index={index} count={count} unit="组" onChange={setIndex} />}
  </>;
}
