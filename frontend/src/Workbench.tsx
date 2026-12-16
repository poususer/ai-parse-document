import { useEffect, useRef, useState } from "react";
import { AnimatePresence, motion, useReducedMotion } from "motion/react";
import { ArrowRight, ChevronDown, CircleAlert, Eye, FileText, ListFilter, Maximize2, PanelLeftClose, PanelLeftOpen, Pencil, ScanLine, Sparkles, Stamp } from "lucide-react";
import { get, list, pages, type User } from "./api";
import { applicationPaths, buildDocumentLabels, defaultItems, formatBusinessValue, geometry, hasResult, order, pendingTask, redAlerts, sources,
  type Batch, type Company, type Field, type Fill, type Located, type Mapping, type Preview, type Report, type Task, type Template } from "./domain";
import { Button, Dialog, Loading, useSelection, Stepper, percent, rise, safeText, statusText, useData } from "./ui";
import { Clip, Folder, Page, Traces, useSheetViewport, ZoomControls } from "./Paper";
import { profilePaths, ReviewPanel, type Panel } from "./ReviewPanel";
import { Progress } from "./Tasks";
import { fieldName, templateName } from "./mapping";

async function loadBook(task: Fill) {
  const path = "/fill-tasks/" + task.task_id;
  const [template, maps, report, values, preview, batch] = await Promise.all([
    get<Template>("/templates/" + task.template_id), list<Mapping>(`/templates/${task.template_id}/fields`),
    pages<Field, Report>(path + "/report"), list<Field>(path + "/fields"),
    task.pdf_available ? get<Preview>(path + "/preview") : null,
    task.batch_id ? get<Batch>("/batches/" + encodeURIComponent(task.batch_id)).catch(() => null) : null,
  ]);
  const batchDocs = [...(batch?.documents ?? [])];
  const knownDocIds = new Set(batchDocs.map(d => d.doc_id));
  const referencedDocIds = new Set<string>();
  for (const entry of [...report.items, ...values]) {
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
  const byValue = new Map(values.map(v => [v.template_field_id, v]));
  const fields: Located[] = report.items.map((entry, i) => {
    const mapping = byMap.get(entry.template_field_id);
    const sheet = preview?.pages.find(p => p.page === mapping?.page);
    return { ...byValue.get(entry.template_field_id), ...entry, mapping,
      name: mapping ? fieldName(mapping, i) : "表单项 " + (i+1), page: mapping?.page ?? 1,
      pct_rect: mapping && sheet ? geometry(mapping, sheet, preview!.default_dpi) : undefined };
  });
  fields.sort((a,b) => order(a) - order(b));
  return { task, path, maps, template, report, fields, sheets: preview?.pages ?? [], docLabels };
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
  const [focus, setFocus] = useState("");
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
  const fields = book?.fields ?? [];
  const field = focus ? fields.find(f => f.field_id === focus) : page ? fields.find(f => f.page === page) : fields[0];
  const sheet = book?.sheets.find(p => p.page === (page || field?.page)) ?? book?.sheets[0];
  const viewport = useSheetViewport(sheet, { initialPreset: "fit-width", expanded });
  const index = field ? fields.indexOf(field) : -1;
  const evidence = field ? sources(field) : [];
  const defaults = defaultItems(fields);
  const alerts = book ? redAlerts(book.task, book.report, fields) : [];
  const heading = formatBusinessValue(field?.output_value ?? null);
  const select = (next: Located, origin: "panel" | "paper" = "panel") => {
    selectOriginRef.current = origin;
    setTracing(null); setFocus(next.field_id); setPage(next.page); setPanel(null);
  };
  const selectFromPaper = (next: Located) => select(next, "paper");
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
  const hasApplication = !!book && (applicationPaths(book.maps).length > 0 || Object.keys(book.task.application ?? {}).length > 0);
  const resolve = (item: Located) => {
    select(item);
    if (item.mapping && applicationPaths([item.mapping]).length) setPanel("application");
    else if (task?.company_id && profilePaths(item).length && user.capabilities.can_correct_profile) setPanel("edit");
    else if (upload) upload();
    else setPanel("report");
  };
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
          {task ? statusText(task.status) : "填表任务"}{book && " · 可信度 " + percent(task?.task_trust_score)}</small>
      </div>
      <div className="row tools">
        <Button onClick={() => setPanel("tasks")}><ListFilter />任务 {shelf.tasks.length}</Button>
        {operator && <Button onClick={() => intake()}>新建填表</Button>}
        {hasApplication && operator && <Button onClick={() => setPanel("application")}>本次申请</Button>}
        {book && <>
          <Button onClick={() => setPanel("defaults")}><Sparkles />{task?.defaults_applied ? "派生记录" : "套用默认"}<b>{defaults.length}</b></Button>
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
            <Page path={book.path} sheet={sheet} fields={fields} active={field}
              select={selectFromPaper} dpi={viewport.dpi} />
            <Clip />
          </motion.div>
        </div> : <h2>暂无可预览成品</h2>}
        <div className="dock">
          {sheet && <>
            <Stepper unit="页" index={book.sheets.indexOf(sheet)} count={book.sheets.length}
              onChange={i => { selectOriginRef.current = "panel"; setFocus(""); setPage(book.sheets[i]!.page); setTracing(null); }} />
            {viewport.pannable && <span className="desk-hint">拖移平移 · Ctrl+滚轮缩放</span>}
          </>}
          <Button className="catalog" onClick={() => setPanel("catalog")}><ListFilter />全部 {fields.length} 域<ChevronDown /></Button>
        </div>
      </section>
      <div className="trace-gutter" aria-hidden="true" />
      <section className="reading">
        <div className="row spread">
          <Button className="eyebrow" onClick={() => setPanel("catalog")}><ScanLine />重点复核<ChevronDown /></Button>
          {index >= 0 && <Stepper index={index} count={fields.length} unit="项" onChange={i => select(fields[i]!)} />}
        </div>
        {!field ? <div className="focus"><h2>本页无表单域</h2><p>可翻页或打开复核清单。</p></div> : <>
          <motion.div key={field.field_id} className="focus" {...rise} aria-live="polite">
            <div className="row subtitle"><strong>{field.name}</strong>
              <span className={"tag " + (field.alert_level === "RED" ? "bad" : field.alert_level === "YELLOW" ? "warn" : "")}>
                {field.alert_level === "RED" ? "红色预警" : field.conflicts.length ? "异文" : field.alert_level === "YELLOW" ? "待核实" : "已核验"}
              </span></div>
            <h2 className={heading.length > 24 ? "long" : heading.length > 14 ? "medium" : ""}>{heading}</h2>
            <p>{explain(field)}</p>
          </motion.div>
          <div className="row spread caption">
            <Button onClick={() => setPanel("report")}>质检报告 · 异文 {book.report.conflicts.length}<CircleAlert /></Button>
            <span>置信度 <b>{percent(field.confidence_score)}</b></span>
          </div>
          <div key={field.field_id + "-sources"} className="evidence">
            {evidence.slice(0,3).map((item,i) => {
              const mismatch = item.normalized_value != null && field.conflicts.length > 0 &&
                !field.conflicts.some(group => group.selected_value === item.normalized_value);
              const doc = book.docLabels[item.doc_id];
              const title = doc ? (mismatch ? `异文候选 · ${doc.label}` : doc.label) : (mismatch ? "异文候选" : "原件证据");
              return <Button className="slip" key={i} data-trace={mismatch ? "warn" : "match"}
                title={doc?.fullName}
                onHoverStart={() => setTracing(i)} onHoverEnd={() => setTracing(null)}
                onFocus={() => setTracing(i)} onBlur={() => setTracing(null)}
                initial={{ opacity: 0 }} animate={{ opacity: 1 }} transition={{ delay: i * .07 }}
                onClick={() => { setSource(i); setPanel("source"); }}>
                <i className="seal"><FileText /></i>
                <div><strong className="ellipsis" style={{ display: "block" }}>{title}</strong>
                  <small>第 {item.page} 页{item.authority_level && " · " + item.authority_level + " 级依据"}</small></div>
                <b className="ellipsis">{formatBusinessValue(item.normalized_value ?? item.evidence_snippet, "") || "查看原件"}</b><Eye />
              </Button>;
            })}
            {!evidence.length && <div className="slip" data-trace={field.alert_level === "RED" ? "warn" : "match"}>
              <i className="seal"><FileText /></i>
              <div><strong>{field.value_source_tier === "TEMPLATE_DEFAULT" ? "来自模板默认规则" :
                field.inputs.length ? "来自档案输入" : "缺少原文依据"}</strong>
                <small>{field.mapping?.required ? "必填" : "选填"} · 第 {field.page} 页</small></div>
            </div>}
          </div>
          <div className="row decision wrap">
            <Button className="primary" onClick={() => select(fields[(index+1) % fields.length]!)}>查看下一项<ArrowRight /></Button>
            {(field.alert_level === "RED" || !field.output_value || field.conflicts.length || field.alert_level === "YELLOW") &&
              <Button className="light" onClick={() => resolve(field)}><Pencil />{field.alert_level === "RED" ? "原地解决" : "纠错或补录"}</Button>}
            {upload && (field.alert_level === "RED" || !field.output_value) &&
              <Button onClick={upload}>去补传资料</Button>}
          </div>
        </>}
      </section>
      {sheet && field?.pct_rect && <Traces active={field} tracing={tracing}
        zoomSignature={viewport.paperWidth ?? viewport.zoomPercent} expanded={expanded} />}
    </div>}
    <AnimatePresence>
      {panel === "tasks" ? <Dialog key="tasks" title="填表任务" close={() => setPanel(null)}>
        <TaskList shelf={shelf} id={id} open={open} />
        <Button className="light" onClick={reload}>刷新任务</Button>
      </Dialog>
        : panel && book && <ReviewPanel key={panel} {...{ book, field, sheet, panel, source, select, defaults, alerts, operator, upload, resolve, open }}
          companyName={safeText(company?.display_name)}
          close={() => setPanel(null)} />}
    </AnimatePresence>
  </>;
}

function explain(field: Located) {
  if (field.conflicts.length) return "多份依据存在异文，请比对下方候选值及原件。";
  if (field.render_status === "FAILED") return "此项写入未通过校验，请查看质检报告。";
  if (field.value_source_tier === "TEMPLATE_DEFAULT") return "本次派生稿按已启用的模板规则补入默认值。";
  if (field.value_source_tier === "RULE_DERIVED") return "由档案信息按规则推导，请核对来源。";
  if (field.output_value == null) return field.mapping?.required ? "这项必填资料缺少依据，请补齐后重新填表。" : "原件未提供可用值，本项留空。";
  if (field.reason === "BELOW_CONFIRMATION_THRESHOLD") return "提取结果未达到自动确认标准，请对照原件核实。";
  return "从原件中提取，可打开下方证据查看对应页。";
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
