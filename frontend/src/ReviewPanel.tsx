import { useEffect, useRef, useState } from "react";
import { useReducedMotion } from "motion/react";
import { Check, Circle, Download, ShieldAlert } from "lucide-react";
import { download, get, list, read, write } from "./api";
import { applicationChanges, applicationPaths, buildDocumentLabels, centerBboxScroll, correctionEvidence, correctionTarget, formatBusinessValue, profileEvidence, reviewWarning,
  type ReviewFilter, type ReviewQueues,
  type Application, type Batch, type BatchDocument, type DocumentLabel, type Mapping, type Task, type Conflict, type Located, type Preview, type Profile, type Sheet, type Source } from "./domain";
import type { Book } from "./Workbench";
import { SheetProofViewport, useSheetViewport } from "./Paper";
import { fieldName, pathName, standardPaths, templateName } from "./mapping";
import { Button, Choice, Dialog, Loading, Stepper, Switch, TextBox, percent, safeText, useData, useRequest } from "./ui";

export type Panel = "tasks" | "preview" | "zoom" | "catalog" | "defaults" | "sign" | "edit" | "application" | "report" | "source";
interface Props {
  panel: Panel; book: Book; field?: Located; sheet?: Sheet; source: number; alerts: string[];
  defaults: Located[]; operator: boolean; companyName: string; upload?: () => void;
  close: () => void; open: (id: string) => void; select: (item: Located, filter?: ReviewFilter) => void;
  category: ReviewFilter; records: Source[];
}
export function ReviewFilters({ queues, selected, change, catalog = false }: {
  queues: ReviewQueues; selected: ReviewFilter; change: (category: ReviewFilter) => void; catalog?: boolean;
}) {
  const filters = Object.keys(queues) as ReviewFilter[];
  const visible = filters.filter(name => catalog || name === selected || name === "需核对" ||
    (queues[name].length > 0 && name !== "已填" && name !== "留空"));
  return <div className="review-filters" role="group" aria-label="筛选字段">
    {visible.map(name => <Button key={name} aria-pressed={selected === name}
      onClick={() => change(name)}>{name} <b>{queues[name].length}</b></Button>)}
  </div>;
}

export function ReviewPanel({ panel, book, field, sheet, source, records, category, alerts, defaults, operator, companyName, upload, close, open, select }: Props) {
  const { task, report, sheets, fields, queues } = book;
  const redFields = panel === "sign" ? fields.filter(f => f.alert_level === "RED") : [];
  const [confirmed, confirmIdentity] = useState(false);
  const [checked, setChecked] = useState<number[]>([]);
  const [page, setPage] = useState(sheet ? sheets.indexOf(sheet) : 0);
  const [query, setQuery] = useState("");
  const [filter, setFilter] = useState(category);
  const { pending, message, run, setMessage } = useRequest();
  const dismiss = () => { if (!pending) close(); };
  if (panel === "catalog") {
    const key = query.trim().toLowerCase();
    const filtered = key ? queues[filter].filter(item => item.name.toLowerCase().includes(key)) : queues[filter];
    return <Dialog title={`复核清单 · ${filtered.length} 项`} close={close} size="large">
      <ReviewFilters queues={queues} selected={filter} change={setFilter} catalog />
      <TextBox label="查找表单项" placeholder={"在“" + filter + "”中搜索"} value={query} change={setQuery} />
      {!filtered.length && <div className="row wrap">当前分类没有匹配项
        {query && <Button className="light" onClick={() => setQuery("")}>清空搜索</Button>}
        {filter !== "全部字段" && <Button className="light" onClick={() => setFilter("全部字段")}>查全部字段</Button>}
      </div>}
      <div className="scroll">{filtered.map(item => <Button className="line" key={item.field_id} aria-pressed={field === item}
        onClick={() => select(item, filter)}>
        <div>{item.name}<small>第 {item.page} 页 · {formatBusinessValue(item.output_value)}</small></div>
        {item.alert_level === "RED" ? <ShieldAlert className="bad" /> : <span>{percent(item.confidence_score)}</span>}
      </Button>)}</div>
    </Dialog>;
  }
  if (panel === "report") return <Dialog title="成品质检报告" size="large" close={close}>
    <h3 className={alerts.length ? "bad" : ""}>可信度 {percent(task.task_trust_score)} · {alerts.length} 项红警</h3>
    <p>已核验 {report.summary.verified_count} 项，留空 {report.summary.blank_count} 项，写入失败 {report.summary.failed_count} 项。
      另有 {report.uncovered_documents.length} 份资料未覆盖。</p>
    {queues.需核对.length > 0 && <div className="notice">需核对的字段
      {queues.需核对.map(f => <Button className="line" key={f.field_id} onClick={() => select(f, "需核对")}>
        <div>{f.name}<small>{f.render_status === "FAILED" ? "写入失败" : book.missing.has(f) ?
          "缺少必填资料" : reviewWarning(f, book.checks) || formatBusinessValue(f.output_value)}</small></div>
        {f.alert_level === "RED" && <ShieldAlert className="bad" />}
      </Button>)}
    </div>}
    <h3>资料差异 · {report.conflicts.length} 组</h3>
    {report.conflicts.map((group,i) => <div className="notice" key={i}>
      <strong>{pathName(group.field_path)} · {group.selected_value == null ? "尚未选用" : "选用 " + formatBusinessValue(group.selected_value)}</strong>
      {group.candidates.map((item,j) => {
        const doc = book.docLabels[item.doc_id];
        return <p key={j} className={item.normalized_value !== group.selected_value ? "warn" : ""} title={doc?.fullName}>
          {doc ? `${doc.label} · ` : ""}第 {item.page} 页 · {formatBusinessValue(item.normalized_value ?? item.evidence_snippet)}</p>;
      })}
    </div>)}
  </Dialog>;
  if (panel === "defaults") return <Dialog title={task.defaults_applied ? "派生记录" : "套用模板默认项"} close={dismiss}>
    <p>{task.defaults_applied ? "以下内容由本次派生写入。" : "系统会逐项核验条件，只在没有相反证据时补齐空项，并生成独立成品。"}</p>
    {defaults.filter(f => !task.defaults_applied || f.value_source_tier === "TEMPLATE_DEFAULT").map(item =>
      <div className="row spread" key={item.field_id}><strong>{item.name}</strong>
        {formatBusinessValue(item.mapping!.default_rule!.value)}</div>)}
    {!defaults.length && <p>没有可用的默认项。</p>}
    {message && <p role="alert">{message}</p>}
    {task.source_task_id && <Button className="light" onClick={() => open(task.source_task_id!)}>调阅原稿</Button>}
    {!task.defaults_applied && operator && <Button className="primary" disabled={!defaults.length || !task.pdf_available || pending}
      onClick={() => void run(async () => {
        const next = await write<{task_id: string}>(book.path + "/apply-defaults", { confirmed: true });
        open(next.task_id);
      })}>确认并生成派生稿</Button>}
  </Dialog>;
  if (panel === "sign") return <Dialog title="签发成品" close={dismiss}>
    <div className="notice"><strong>{companyName || "尚未确认公司归属"}</strong>
      {templateName(book.template)}
      <Switch label="已核对公司与模板版本" checked={confirmed} disabled={pending || !companyName} onChange={confirmIdentity} />
    </div>
    {alerts.length > 0 && <h3 className="row bad"><ShieldAlert />请逐项核查红警 · {checked.length} / {alerts.length}</h3>}
    <div className="scroll">{alerts.map((label,i) => {
      const item = redFields[i];
      return <div className="alert-check" key={i}>
        <Button className="line" aria-pressed={checked.includes(i)} disabled={pending}
          onClick={() => setChecked(old => old.includes(i) ? old.filter(n => n !== i) : [...old,i])}>
          {checked.includes(i) ? <Check /> : <Circle />}<div>{formatBusinessValue(label, "")}</div>
        </Button>
        {item && <Button className="light" disabled={pending} onClick={() => select(item)}>查看并处理</Button>}
      </div>;
    })}</div>
    {!!alerts.length && upload && <Button disabled={pending} onClick={upload}>去补传资料</Button>}
    <p>签发后将下载正式 PDF，系统会记录本次导出。</p>
    {message && <p role="status">{message}</p>}
    <Button className="dark" disabled={!confirmed || !companyName || !task.pdf_available || pending || alerts.length !== checked.length}
      onClick={() => void run(async () => {
        await download(task.task_id, alerts.length > 0);
        setMessage("文件校验通过，已开始下载。");
      })}><Download />签发并下载</Button>
  </Dialog>;
  if (panel === "source" && field) return <Evidence records={records} initial={source} docLabels={book.docLabels} close={close} />;
  const refill = async (application: Application) => {
    const next = await write<Task>(book.path + "/application", { application, use_latest_profile: true }, undefined, "PATCH");
    open(next.task_id);
  };
  if (panel === "application") return <ApplicationDialog maps={book.maps} current={task.application ?? {}}
    priority={field?.mapping && applicationPaths([field.mapping])}
    submit={refill} close={close} upload={upload} />;
  if (panel === "edit" && field && task.company_id) return <Correction company={task.company_id}
    paths={profilePaths(field)} title={field.name} close={close} upload={upload} refill={() => refill({})} />;
  if (!sheets[page]) return null;
  return <ProofDialog sheets={sheets} page={page} setPage={setPage} path={book.path}
    fullscreen={panel === "zoom"} close={close} />;
}

export async function loadDocumentLabels(options: {
  batchId?: string | null;
  companyId?: string | null;
  docIds: Iterable<string>;
}): Promise<Record<string, DocumentLabel>> {
  const referenced = [...new Set(options.docIds)].filter(Boolean);
  if (!referenced.length) return {};
  const docs: BatchDocument[] = [];
  const known = new Set<string>();
  const collect = (batch: Batch | null | undefined) => {
    for (const doc of batch?.documents ?? []) {
      if (!known.has(doc.doc_id)) {
        known.add(doc.doc_id);
        docs.push(doc);
      }
    }
  };
  if (options.batchId) {
    collect(await get<Batch>("/batches/" + encodeURIComponent(options.batchId)).catch(() => null));
  }
  if (options.companyId && referenced.some(id => !known.has(id))) {
    const companyBatches = await list<Batch>("/batches?company_id=" + encodeURIComponent(options.companyId)).catch(() => []);
    for (const batch of companyBatches) collect(batch);
  }
  return buildDocumentLabels(docs);
}

function ProofDialog({ sheets, page, setPage, path, fullscreen, close }: {
  sheets: Sheet[]; page: number; setPage: (page: number) => void; path: string; fullscreen: boolean; close: () => void;
}) {
  const sheet = sheets[page]!;
  const viewport = useSheetViewport(sheet, { initialPreset: "fit-width", fullscreen });
  return <Dialog title="水印预览" close={close} size="document">
    <SheetProofViewport sheet={sheet} path={path} viewport={viewport} large={fullscreen} />
    <Stepper index={page} count={sheets.length} unit="页" onChange={setPage} />
  </Dialog>;
}

function Evidence({ records, initial, docLabels, close }: {
  records: Source[]; initial: number; docLabels?: Record<string, DocumentLabel>; close: () => void;
}) {
  const [index, setIndex] = useState(initial);
  return <Dialog title="原件溯源" close={close} size="document">
    <SourcePreview records={records} index={index} setIndex={setIndex} docLabels={docLabels} />
  </Dialog>;
}

export function SourcePreview({ records, index, setIndex, docLabels }: {
  records: Source[]; index: number; setIndex: (index: number) => void; docLabels?: Record<string, DocumentLabel>;
}) {
  const source = records[index] ?? records[0];
  const doc = source ? docLabels?.[source.doc_id] : undefined;
  const path = source ? "/documents/" + source.doc_id : "";
  const sourceKey = source
    ? `${path}:${source.page}:${index}:${source.artifact_id ?? ""}:${source.element_id ?? ""}`
    : "empty";
  const data = useData(sourceKey, async () => {
    if (!source) return {};
    const params = source.artifact_id ? "?artifact_id=" + encodeURIComponent(source.artifact_id) : "";
    const [preview, page] = await Promise.all([
      get<Preview>(path + "/preview"),
      get<{ elements: { element_id: string; bbox?: number[] }[] }>(path + "/pages/" + source.page + params),
    ]);
    return {
      sheet: preview.preview_supported ? preview.pages.find(s => s.page === source.page) : undefined,
      bbox: source.bbox ?? page.elements.find(e => e.element_id === source.element_id)?.bbox,
    };
  });
  const sheet = data.data?.sheet;
  const bbox = data.data?.bbox;
  const viewport = useSheetViewport(sheet, { initialPreset: "fit-width" });
  const reduced = useReducedMotion();
  const autoCenteredKeyRef = useRef("");
  const focusKey = sheet && viewport.paperWidth
    ? `${sourceKey}:${bbox?.length === 4 ? bbox.join(",") : "top"}`
    : "";

  useEffect(() => {
    if (!focusKey || autoCenteredKeyRef.current === focusKey) return;
    const raf = window.requestAnimationFrame(() => {
      const vp = viewport.viewportRef.current;
      if (!vp) return;
      if (!bbox || bbox.length !== 4) {
        autoCenteredKeyRef.current = focusKey;
        vp.scrollTo({ left: 0, top: 0, behavior: reduced ? "auto" : "smooth" });
        return;
      }
      const paper = vp.querySelector<HTMLElement>(".paper");
      if (!paper) return;
      const target = centerBboxScroll(
        paper.getBoundingClientRect(),
        vp.getBoundingClientRect(),
        vp,
        bbox,
      );
      if (!target) return;
      autoCenteredKeyRef.current = focusKey;
      vp.scrollTo({ left: target.left, top: target.top, behavior: reduced ? "auto" : "smooth" });
    });
    return () => window.cancelAnimationFrame(raf);
  }, [focusKey, bbox, viewport.viewportRef, reduced]);

  if (!source) return null;

  return <>
    <div className="row spread"><strong title={doc?.fullName}>{doc ? `${doc.label} · ` : ""}第 {source.page} 页</strong>
      <Stepper index={index} count={records.length} unit="份" onChange={setIndex} /></div>
    <blockquote>{safeText(source.evidence_snippet ?? source.normalized_value)}</blockquote>
    {!data.data ? <Loading {...data} /> : sheet ? <SheetProofViewport
      sheet={sheet}
      path={path}
      bbox={bbox}
      viewport={viewport}
    /> : <p>此原件暂不支持水印预览。</p>}
  </>;
}

export interface ProfileField {
  profile_field_id: string;
  field_path: string;
  normalized_value: unknown;
  alert_level: string;
  confirmation_status: string;
  conflicts: Conflict[];
  evidence: Source[];
}

export function profilePaths(field: Located) {
  return [...new Set([...field.inputs.map(i => i.field_path), ...field.mapping?.field_paths ?? []])]
    .filter(path => correctionTarget(path));
}

export function ApplicationDialog({ maps, current, priority = [], submit, close, upload }: {
  maps: Mapping[]; current?: Application; submit: (values: Application) => Promise<void>;
  close: () => void; upload?: () => void; priority?: string[];
}) {
  const paths = [...new Set([...priority, ...applicationPaths(maps), ...Object.keys(current ?? {})])];
  const [edits, change] = useState<Record<string, string>>({});
  const labels = Object.fromEntries(paths.map(path => {
    const field = maps.find(m => m.field_paths.includes(path));
    return [path, standardPaths[path] ?? (field ? fieldName(field, maps.indexOf(field)) : pathName(path))];
  }));
  const { run, pending, message } = useRequest(labels);
  const values = applicationChanges(edits);
  return <Dialog title="本次申请资料" close={() => { if (!pending) close(); }}>
    <p>仅用于本次成品。{current ? "留空沿用原值，修改后按最新档案重填。" : "请补齐模板所需的申请信息。"}</p>
    {paths.map(path => <TextBox key={path} label={labels[path]!} disabled={pending}
      placeholder={formatBusinessValue(current?.[path]?.value, "待补录")} value={edits[path] ?? ""}
      change={value => change({ ...edits, [path]: value })} />)}
    {message && <p role="alert">{message}</p>}
    {upload && <Button disabled={pending} onClick={upload}>去补传资料</Button>}
    <Button className="primary" disabled={pending || (!!current && !Object.keys(values).length)}
      onClick={() => void run(() => submit(values))}>{current ? "更新申请并重填" : "确认发起填表"}</Button>
  </Dialog>;
}

export function needsReview(item: ProfileField) {
  return item.alert_level !== "GREEN" || ["LOW_CONFIDENCE","MISSING","CONFLICT"].includes(item.confirmation_status);
}

export function Correction({ company, paths, title, close, refill, saved, upload }: {
  company: string; paths: string[]; title: string; close: () => void; upload?: () => void;
  refill?: (profile: Profile) => Promise<void>; saved?: (profile: Profile) => void;
}) {
  const root = "/companies/" + company;
  const data = useData(company, async () => {
    const { data: profile, etag } = await read<Profile>(root + "/profile");
    const fields = await list<ProfileField>(root + "/profile-versions/" + profile.profile_version_id + "/fields");
    const eligible = paths.filter(path => {
      const existing = fields.find(f => f.field_path === path);
      return correctionTarget(path) && (!existing || needsReview(existing));
    });
    return { profile, etag, fields, eligible };
  });
  const current = data.data;
  const [choice, choose] = useState("");
  const target = choice || current?.eligible[0] || "";
  const item = current?.fields.find(f => f.field_path === target);
  const [index, setIndex] = useState(0);
  const [manual, setManual] = useState(false);
  const [doc, setDoc] = useState("");
  const [page, setPage] = useState("1");
  const [snippet, setSnippet] = useState("");
  const [value, setValue] = useState("");
  const [reason, setReason] = useState("");
  const [done, setDone] = useState<Profile>();
  const { pending, message, run, conflict, setMessage } = useRequest({ [target]: pathName(target) });
  const records = item ? profileEvidence(item) : [];
  const custom = manual || !records.length;
  const batch = current?.profile.batch_id;
  const documents = useData(batch ?? "", async () => batch ? (await get<Batch>("/batches/" + batch)).documents : []);
  const docLabels = buildDocumentLabels(documents.data ?? []);
  const options = Object.fromEntries((documents.data ?? []).map((d,i) => [d.doc_id, safeText(d.filename) || "资料 " + (i+1)]));
  for (const f of current?.fields ?? []) {
    for (const e of f.evidence) options[e.doc_id] ??= "档案原件 " + (Object.keys(options).length + 1);
  }
  const sourceId = doc || (documents.data || documents.error ? Object.keys(options)[0] : undefined);
  const manualSource = sourceId && options[sourceId] && /^[1-9]\d*$/.test(page)
    ? { doc_id: sourceId, page: Number(page), evidence_snippet: snippet.trim() } : undefined;
  const source: Source | undefined = custom ? manualSource : records[index];
  const destination = correctionTarget(target, item?.profile_field_id);
  const dismiss = () => {
    if (pending) return;
    if (done) saved?.(done);
    close();
  };
  const save = async () => {
    if (!current?.eligible.includes(target) || !destination || !source) return;
    const result = await write<Profile>(root + "/corrections", {
      base_profile_version_id: current.profile.profile_version_id, ...destination,
      new_value: value.trim(), reason: reason.trim(), evidence: [correctionEvidence(source)],
    }, current.etag);
    setDone(result);
  };
  return <Dialog wide title={done ? "新版档案已保存" : title} close={dismiss}>
    {!current ? <Loading {...data} /> : done ? <>
      <p>已保存为第 {done.version_no} 版档案。{refill && "重填后，修改才会出现在新的申请表里。"}</p>
      {refill && <Button className="primary" disabled={pending} onClick={() => void run(() => refill(done))}>用新版档案重填</Button>}
      <Button disabled={pending} onClick={dismiss}>完成</Button>
    </> : !current.eligible.includes(target) ? <>
      <p>该项在当前档案中已确认，请核对新版档案或补传资料。</p>
      {refill && <Button className="primary" disabled={pending} onClick={() => void run(() => refill(current.profile))}>用新版档案重填</Button>}
    </> :
      <div className="comparison" inert={pending}>
        <div className="grid">
          {source && <SourcePreview key={source.doc_id + ":" + source.page} records={custom ? [source] : records}
            index={custom ? 0 : index} setIndex={i => { setIndex(i); setValue(""); }} docLabels={docLabels} />}
          {custom && <>
            {!documents.data && <Loading {...documents} />}
            <Choice label="原件" options={options} value={sourceId ?? ""} change={id => { setDoc(id); setPage("1"); setSnippet(""); }} />
            <TextBox label="证据页码" inputMode="numeric" value={page} change={v => { setPage(v); setSnippet(""); }} />
            <TextBox label="原文摘录" value={snippet} change={setSnippet} />
          </>}
          {!!records.length && <Button onClick={() => setManual(!manual)}>{custom ? "使用已有依据" : "另选原件"}</Button>}
        </div>
        <div className="grid">
          <small>当前档案 · 第 {current.profile.version_no} 版</small>
          <Choice label="纠错或补录项" options={Object.fromEntries(current.eligible.map((path,i) =>
            [path, standardPaths[path] ?? title + " · 第 " + (i+1) + " 项"]))}
            value={target} change={path => { choose(path); setIndex(0); setValue(""); setManual(false); setSnippet(""); }} />
          <p>当前值　{formatBusinessValue(item?.normalized_value)}</p>
          {source?.normalized_value && <Button className="light" onClick={() => setValue(String(source.normalized_value))}>用这个值</Button>}
          <TextBox label={item ? "修正为" : "补录值"} value={value} change={setValue} />
          <TextBox label="处理理由" value={reason} change={setReason} />
          {conflict && message ? <Button className="light" onClick={() => {
            choose(target); setIndex(0); setDoc(""); data.reload(); setMessage("");
          }}>保留输入并对照新版</Button> :
            <Button className="primary" disabled={!source || (custom && !snippet.trim()) || !value.trim() || !reason.trim()}
              onClick={() => void run(save)}>保存为新版档案</Button>}
        </div>
      </div>}
    {message && <p role="alert">{message}</p>}
    {upload && !done && <Button disabled={pending} onClick={upload}>去补传资料</Button>}
  </Dialog>;
}
