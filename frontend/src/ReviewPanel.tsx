import { useState } from "react";
import { Check, Circle, Download, ShieldAlert } from "lucide-react";
import { download, get, list, read, write } from "./api";
import { formatBusinessValue, sources, type Conflict, type Located, type Preview, type Profile, type Sheet, type Source } from "./domain";
import type { Book } from "./Workbench";
import { Page } from "./Paper";
import { pathName } from "./mapping";
import { Button, Choice, Dialog, Loading, Stepper, TextBox, percent, safeText, useData, useRequest } from "./ui";

export type Panel = "tasks" | "preview" | "zoom" | "catalog" | "defaults" | "sign" | "edit" | "report" | "source";
interface Props {
  panel: Panel; book: Book; field?: Located; sheet?: Sheet; source: number; alerts: string[];
  defaults: Located[]; operator: boolean; reviewer: boolean;
  close: () => void; open: (id: string) => void; select: (item: Located) => void;
}
export function ReviewPanel({ panel, book, field, sheet, source, alerts, defaults, operator, reviewer, close, open, select }: Props) {
  const { task, report, sheets, fields } = book;
  const [checked, setChecked] = useState<number[]>([]);
  const [page, setPage] = useState(sheet ? sheets.indexOf(sheet) : 0);
  const [query, setQuery] = useState("");
  const [filter, setFilter] = useState("全部");
  const { pending, message, run, setMessage } = useRequest();
  const dismiss = () => { if (!pending) close(); };
  if (panel === "catalog") {
    const options = ["全部", "红警", "异文", "已填", "留空"];
    const filtered = fields.filter(item => item.name.toLowerCase().includes(query.trim().toLowerCase()) &&
      (filter === "全部" || (filter === "红警" && item.alert_level === "RED") ||
        (filter === "异文" && item.conflicts.length) || (filter === "已填" && item.output_value != null) ||
        (filter === "留空" && item.output_value == null)));
    return <Dialog title={`复核清单 · ${filtered.length} 项`} close={close}>
      <TextBox label="查找表单项" value={query} change={setQuery} />
      <div className="segments">{options.map(name => <Button key={name} aria-pressed={name === filter}
        onClick={() => setFilter(name)}>{name}</Button>)}</div>
      <div className="scroll">{filtered.map(item => <Button className="line" key={item.field_id} aria-pressed={field === item}
        onClick={() => select(item)}>
        <div>{item.name}<small>第 {item.page} 页 · {formatBusinessValue(item.output_value)}</small></div>
        {item.alert_level === "RED" ? <ShieldAlert className="bad" /> : <span>{percent(item.confidence_score)}</span>}
      </Button>)}</div>
    </Dialog>;
  }
  if (panel === "report") return <Dialog title="成品质检报告" close={close}>
    <h3>可信度 {percent(task.task_trust_score)} · {alerts.length} 项红警</h3>
    <p>已核验 {report.summary.verified_count} 项，留空 {report.summary.blank_count} 项，写入失败 {report.summary.failed_count} 项。
      另有 {report.uncovered_documents.length} 份资料未覆盖。</p>
    {report.missing_required.length > 0 && <div className="notice">缺少必填资料
      {fields.filter(f => report.missing_required.includes(f.field_id)).map(f =>
        <Button className="line" key={f.field_id} onClick={() => select(f)}>{f.name}</Button>)}
    </div>}
    <h3>异文 · {report.conflicts.length} 组</h3>
    {report.conflicts.map((group,i) => <div className="notice" key={i}>
      <strong>{pathName(group.field_path)} · 采纳 {formatBusinessValue(group.selected_value)}</strong>
      {group.candidates.map((item,j) => <p key={j} className={item.normalized_value !== group.selected_value ? "warn" : ""}>
        第 {item.page} 页 · {formatBusinessValue(item.normalized_value ?? item.evidence_snippet)}</p>)}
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
    {alerts.length > 0 && <h3 className="row bad"><ShieldAlert />请逐项核查红警 · {checked.length} / {alerts.length}</h3>}
    <div className="scroll">{alerts.map((label,i) =>
      <Button className="line" key={i} aria-pressed={checked.includes(i)} disabled={pending}
        onClick={() => setChecked(old => old.includes(i) ? old.filter(n => n !== i) : [...old,i])}>
        {checked.includes(i) ? <Check /> : <Circle />}<div>{formatBusinessValue(label, "")}</div>
      </Button>)}</div>
    <p>签发后将下载正式 PDF，系统会记录本次导出。</p>
    {message && <p role="status">{message}</p>}
    <Button className="dark" disabled={!task.pdf_available || pending || alerts.length !== checked.length}
      onClick={() => void run(async () => {
        await download(task.task_id, alerts.length > 0);
        setMessage("文件校验通过，已开始下载。");
      })}><Download />签发并下载</Button>
  </Dialog>;
  if (panel === "source" && field) return <Evidence records={sources(field)} initial={source} close={close} />;
  if (panel === "edit" && reviewer && field && task.company_id) return <Correction company={task.company_id} field={field} close={close} />;
  if (!sheets[page]) return null;
  return <Dialog title="水印预览" close={close} wide>
    <div className={"proof" + (panel === "zoom" ? " large" : "")}>
      <Page sheet={sheets[page]} path={book.path} />
    </div>
    <Stepper index={page} count={sheets.length} unit="页" onChange={setPage} />
  </Dialog>;
}

function Evidence({ records, initial, close }: { records: Source[]; initial: number; close: () => void }) {
  const [index, setIndex] = useState(initial);
  return <Dialog title="原件溯源" close={close} wide>
    <SourcePreview records={records} index={index} setIndex={setIndex} />
  </Dialog>;
}

export function SourcePreview({ records, index, setIndex }: {
  records: Source[]; index: number; setIndex: (index: number) => void;
}) {
  const source = records[index]!;
  const path = "/documents/" + source.doc_id;
  const data = useData(path + ":" + index, async () => {
    const params = source.artifact_id ? "?artifact_id=" + encodeURIComponent(source.artifact_id) : "";
    const [preview, page] = await Promise.all([
      get<Preview>(path + "/preview"),
      get<{ elements: { element_id: string; bbox?: number[] }[] }>(path + "/pages/" + source.page + params),
    ]);
    return { sheet: preview.preview_supported && preview.pages.find(s => s.page === source.page),
      bbox: source.bbox ?? page.elements.find(e => e.element_id === source.element_id)?.bbox };
  });
  return <>
    <div className="row spread"><strong>第 {source.page} 页</strong>
      <Stepper index={index} count={records.length} unit="份" onChange={setIndex} /></div>
    <blockquote>{safeText(source.evidence_snippet ?? source.normalized_value)}</blockquote>
    {!data.data ? <Loading {...data} /> : data.data.sheet ? <div className="proof">
      <Page sheet={data.data.sheet} path={path} bbox={data.data.bbox} />
    </div> : <p>此原件暂不支持水印预览。</p>}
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
function Correction({ company, field, close }: { company: string; field: Located; close: () => void }) {
  const path = "/companies/" + company;
  const data = useData(company, async () => {
    const { data: profile, etag } = await read<Profile>(path + "/profile");
    const inputs = await list<ProfileField>(`${path}/profile-versions/${profile.profile_version_id}/fields`);
    return { profile, etag, inputs: inputs.filter(input => field.inputs.some(i => i.field_path === input.field_path) &&
      (input.alert_level !== "GREEN" || ["LOW_CONFIDENCE","MISSING","CONFLICT"].includes(input.confirmation_status))) };
  });
  const [target, setTarget] = useState(field.inputs[0]?.field_path ?? "");
  const [candidate, setCandidate] = useState<Source>();
  const [value, setValue] = useState("");
  const [reason, setReason] = useState("");
  const [done, setDone] = useState(0);
  const { pending, message, run, conflict, setMessage } = useRequest();
  const current = data.data;
  const item = current?.inputs.find(input => input.field_path === target);
  const alternatives = item?.conflicts.flatMap(c => c.candidates)
    .filter(c => c.evidence_snippet && c.normalized_value != null) ?? [];
  const evidence = candidate ? [{
    doc_id: candidate.doc_id, page: candidate.page, element_id: candidate.element_id,
    evidence_snippet: candidate.evidence_snippet,
  }] : item?.evidence.length ? item.evidence : field.evidence;
  return <Dialog title="复核当前档案" close={() => { if (!pending) close(); }}>
    {!current ? <Loading {...data} /> : done ? <p>已保存为第 {done} 版档案。重新发起填表可生成新成品。</p> : <>
      <h3>第 {current.profile.version_no} 版 · {field.name}</h3>
      <Choice label="修正项" options={Object.fromEntries(current.inputs.map(i => [i.field_path,pathName(i.field_path)]))}
        value={target} change={next => { setTarget(next); setValue(""); setCandidate(undefined); }} />
      {item && <p>当前值　{typeof item.normalized_value === "string" ? formatBusinessValue(item.normalized_value) : "请核对原件"}</p>}
      {alternatives.length > 0 && <div className="notice">
        <strong>选用异文依据</strong>
        {alternatives.map((record, i) => <Button key={i} className="line" aria-pressed={candidate === record}
          onClick={() => { setCandidate(record); setValue(record.normalized_value!); }}>
          <div>{formatBusinessValue(record.normalized_value)}<small>第 {record.page} 页 · {safeText(record.evidence_snippet)}</small></div>
        </Button>)}
        {candidate && <Button onClick={() => setCandidate(undefined)}>恢复档案依据</Button>}
      </div>}
      {evidence.map((e,i) => <blockquote key={i}>{safeText(e.evidence_snippet)}</blockquote>)}
      <TextBox label="修正为" value={value} change={setValue} />
      <TextBox label="修正依据" value={reason} change={setReason} />
      {message && <p role="alert">{message}</p>}
      {conflict && message ? <Button className="light" onClick={() => { setCandidate(undefined); data.reload(); setMessage(""); }}>保留输入并对照新版</Button> :
        <Button className="primary" disabled={pending || !item || !value.trim() || !reason.trim() || !evidence.length}
          onClick={() => void run(async () => {
            const result = await write<Profile>(path + "/corrections", {
              base_profile_version_id: current.profile.profile_version_id, profile_field_id: item!.profile_field_id,
              new_value: value.trim(), reason: reason.trim(), evidence,
            }, current.etag);
            setDone(result.version_no);
          })}>确认修正</Button>}
    </>}
  </Dialog>;
}
