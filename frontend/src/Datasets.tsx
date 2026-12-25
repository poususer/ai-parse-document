import { useEffect, useState } from "react";
import { AnimatePresence, motion, useReducedMotion } from "motion/react";
import { ArrowUpRight, ChevronDown, FilePlus2, Lock, Plus, ScanText, Sparkles } from "lucide-react";
import { get, list, write, type User } from "./api";
import { batchOptions, reasonLabel, type Audit } from "./audit";
import { sampleNeedsReview, selectedItem, pendingTask, type Task, type Template, type Version } from "./domain";
import { templateName } from "./mapping";
import type { Run } from "./Quality";
import { Progress } from "./Tasks";
import { useSelection, Unavailable, Switch, Button, Choice, Dialog, FilePicker, Loading, TextBox, rise, safeText, spring, statusText, useData, useRequest } from "./ui";

interface Dataset {
  frozen_at?: string; kind: string;
  dataset_id: string; dataset_key: string; version_no: number; sample_count: number; status: string;
}
interface Sample {
  sample_id: string; sample_ref: string; has_gold: boolean; split: string; template_id?: string;
  release_decision?: string; release_status: string; redacted_copy: boolean; sensitivity_level: string;
}
type OpenRun = (id: string, model: boolean) => void;
const root = "/eval/datasets";
type Mode = "样本" | "冻结" | "添加样本" | "解析基准" | "模型回归";
export function Datasets({ open, initial, user }: { open: OpenRun; initial: string; user: User }) {
  const [id, setId] = useState(initial);
  const [dialog, setDialog] = useState<"新建" | "切换" | Mode>();
  const [name, setName] = useState("");
  const { pending, message, run, setMessage } = useRequest();
  const reduced = useReducedMotion();
  const library = useData("sets", async () => {
    const [sets, templates, llm, parser, state] = await Promise.all([
      list<Dataset>(root), list<Template>("/templates?status=PUBLISHED"), list<Run>("/eval/llm-runs"),
      list<Run>("/eval/parser-runs"), get<{ active_versions: Record<string, Version | null> }>("/eval/cutovers"),
    ]);
    return { sets, templates, llm, parser, deployed: state.active_versions };
  });
  const selected = selectedItem(library.data?.sets ?? [], id, s => s.dataset_id);
  useEffect(() => { if (!id && selected) setId(selected.dataset_id); }, [id, selected]);
  useSelection("datasets", { dataset_id: id || selected?.dataset_id }, !!library.data);
  if (!library.data) return <Loading {...library} />;
  const { sets, templates, llm, parser, deployed } = library.data;
  if (id && !selected) return <Unavailable label="数据集" reset={() => setId("")} />;
  const draft = selected?.status === "DRAFT";
  const kinds: Record<string, string> = { GOLDEN: "黄金集", TEST: "测试集", SHADOW: "影子集" };
  const close = () => { if (!pending) { setDialog(undefined); setMessage(""); } };
  const refresh = () => { setDialog(undefined); library.reload(); };
  return <>
    <header className="top">
      <div><Button onClick={() => setDialog("切换")}><h1>评测数据集</h1><ChevronDown /></Button>
        <small>共 {sets.length} 个版本</small></div>
      <div className="row tools"><Button onClick={library.reload}>同步状态</Button>
        <Button className="light" onClick={() => setDialog("新建")}><Plus />新建黄金集</Button></div>
    </header>
    {selected ? <motion.section key={selected.dataset_id} {...rise} className="baseline">
      <div className="bundle">
        <Button className="sample-pack" onClick={() => setDialog("样本")} whileHover="fan" aria-label="查看样本">
          {[2,1,0].map(n => <motion.span key={n} className="sample-leaf" initial={{ y: 40, opacity: 0 }}
            animate={{ y: -n*8, rotate: n*3, opacity: 1 }} variants={{ fan: { rotate: n*7, y: -n*14 } }}
            transition={{ ...spring, delay: n*.04 }} />)}
          <span className="wrapper">
            <span className="row spread">{kinds[selected.kind] ?? "样本集"} · 第 {selected.version_no} 版
              <motion.i initial={{ rotate: -22, scale: 2, opacity: 0 }} animate={{ rotate: -7, scale: 1, opacity: 1 }}
                transition={{ ...spring, delay: .24 }}>{!draft && <Lock />}{statusText(selected.status)}</motion.i>
            </span>
            <strong>{safeText(selected.dataset_key)}</strong>
            <span className="sample-count"><b>{selected.sample_count}</b> 份样本</span>
            <span className="row spread">{selected.frozen_at ? new Date(selected.frozen_at).toLocaleDateString("zh-CN") + " 冻结" : "样本清单"}<ArrowUpRight /></span>
          </span>
        </Button>
        <Button onClick={() => setDialog("切换")}>切换数据集<ChevronDown /></Button>
      </div>
      <svg className="fork" viewBox="0 0 160 400" preserveAspectRatio="none" aria-hidden="true">
        {[100,300].map((y,i) => <motion.path key={y} d={`M0 200 H28 C105 200 46 ${y} 134 ${y} H160`}
          fill="none" stroke={draft ? "#b9c3d5" : i ? "#705abe" : "#345cf4"} strokeWidth="2"
          initial={{ pathLength: reduced ? 1 : 0 }} animate={{ pathLength: 1 }} transition={{ duration: .68, delay: i*.1 }} />)}
      </svg>
      <div className="lanes">
        {(["解析基准","模型回归"] as const).map((label, i) => {
          const model = i === 1;
          const item = (model ? llm : parser).find(r => r.dataset_id === selected.dataset_id &&
            r.mode === (model ? "REGRESSION" : "BENCHMARK"));
          return <motion.div className="lane" key={label} initial={{ x: -24, opacity: 0 }}
            animate={{ x: 0, opacity: 1 }} transition={{ ...spring, delay: i*.11 }}>
            <div className="row spread"><h2 className="row">{model ? <Sparkles /> : <ScanText />}{label}</h2>
              <span className="tag">{draft ? "等待冻结" : item ? statusText(item.status) : "尚未运行"}</span></div>
            {item && pendingTask(item.status) ? <Progress id={item.task_id} done={library.reload} /> :
              <p>{item ? new Date(item.created_at).toLocaleString("zh-CN") : model ? "对照基线，复核模型提取结果" : "固定提取模型，对比解析版本"}</p>}
            <div className="row spread">
              {item && <Button onClick={() => open(item.task_id, model)}>评测详情<ArrowUpRight /></Button>}
              <Button className="light" disabled={draft} onClick={() => setDialog(label)}>发起{label}</Button>
            </div>
          </motion.div>;
        })}
      </div>
      {draft && <div className="row draft-tools">
        <Button className="light" onClick={() => setDialog("添加样本")}><FilePlus2 />添加样本</Button>
        <Button className="primary" disabled={!selected.sample_count} onClick={() => setDialog("冻结")}><Lock />冻结版本</Button>
      </div>}
    </motion.section> : <div className="loading"><Button className="primary" onClick={() => setDialog("新建")}>创建第一个黄金集</Button></div>}
    <AnimatePresence>
      {dialog === "新建" ? <Dialog title="新建黄金集" close={close}>
        <TextBox label="黄金数据集名称" value={name} change={setName} />
        {message && <p role="alert">{message}</p>}
        <Button className="primary" disabled={pending || !name.trim()} onClick={() => void run(async () => {
          const created = await write<Dataset>(root, { dataset_key: name.trim(), kind: "GOLDEN" });
          setId(created.dataset_id); setName(""); refresh();
        })}>新建黄金集</Button>
      </Dialog> : dialog === "切换" ? <Dialog size="medium" title="全部数据集" close={close}>
        <div className="scroll">{sets.map(s => <Button className="line" key={s.dataset_id} aria-pressed={selected === s}
          onClick={() => { setId(s.dataset_id); close(); }}><div>{safeText(s.dataset_key)}
          <small>第 {s.version_no} 版 · {s.sample_count} 份样本</small></div>{statusText(s.status)}</Button>)}
          {!sets.length && <p>暂无数据集</p>}</div>
      </Dialog> : selected && dialog && <DatasetDetail dataset={selected} mode={dialog}
        {...{ user, templates, llm, deployed, refresh, close, started: open }} />}
    </AnimatePresence>
  </>;
}

function DatasetDetail({ user, dataset, templates, refresh, llm, deployed, started, mode, close }: {
  user: User; dataset: Dataset; templates: Template[]; refresh: () => void; llm: Run[];
  deployed: Record<string, Version | null>; started: OpenRun; mode: Mode; close: () => void;
}) {
  const path = root + "/" + dataset.dataset_id;
  const samples = useData(path, async () => mode === "样本" || mode === "冻结" ? list<Sample>(path + "/samples") : []);
  const [replacement, setReplacement] = useState<Sample>();
  const [removing, setRemoving] = useState<Sample>();
  const [redacted, setRedacted] = useState<File>();
  const [mark, setMark] = useState(false);
  const [upload, setUpload] = useState(true);
  const batches = useData(String(upload), async () => upload ? null : batchOptions(user, true));
  const [template, setTemplate] = useState(templates[0]?.template_id ?? "");
  const [name, setName] = useState("");
  const [batch, setBatch] = useState("");
  const [gold, setGold] = useState<File>();
  const [pdf, setPdf] = useState<File>();
  const [policy, setPolicy] = useState("wave3-report-only@1");
  const [baseline, setBaseline] = useState("");
  const active = deployed.EXTRACT;
  const [model, setModel] = useState(active?.model_name ?? "");
  const [parser, setParser] = useState(active?.parser_version ?? "local-cpu@1");
  const [revision, setRevision] = useState(active?.model_revision ?? "");
  const [prompt, setPrompt] = useState(active?.prompt_version ?? "");
  const [date, setDate] = useState(new Date().toLocaleDateString("sv-SE"));
  const { pending, message, run } = useRequest();
  const draft = dataset.status === "DRAFT";
  const regression = mode === "模型回归";
  const start = async () => {
    const settings = { prompt_version: prompt.trim(), model_name: model.trim(), model_revision: revision.trim() };
    const created = regression ? await write<Task>("/eval/llm-runs", {
      mode: "REGRESSION", dataset_id: dataset.dataset_id, gate_policy: policy.trim(), as_of_date: date,
      baseline_run_id: baseline || null,
      matrix: [{ ...settings, parser_version: parser.trim(), purpose: "EXTRACT" }],
    }) : await write<Task>("/eval/parser-runs", {
      mode: "BENCHMARK", dataset_id: dataset.dataset_id, parser_versions: parser.split(",").map(v => v.trim()),
      fixed_pipeline: { ...settings, template_id: template, as_of_date: date, rule_version: active?.rule_version ?? "rules@1" },
    });
    started(created.task_id, regression);
  };
  const add = async () => {
    const form = new FormData();
    form.append("metadata", JSON.stringify({
      sample_ref: name.trim(), template_id: template, split: replacement?.split ?? "HOLDOUT",
      redacted_copy: upload || mark, ...(!upload && { batch_id: batch }),
    }));
    if (upload && redacted) form.append("redacted_file", redacted);
    if (gold) form.append("gold", gold);
    if (pdf) form.append("gold_pdf", pdf);
    if (replacement) await write(path + "/samples/" + replacement.sample_id, form, undefined, "PUT");
    else await write(path + "/samples", form);
    refresh();
  };
  const blocked = samples.data?.filter(sampleNeedsReview) ?? [];
  const listing = !replacement && (mode === "样本" || mode === "冻结");
  const restricted = batches.data?.sensitive.has(batch);
  const replace = (sample: Sample) => {
    setReplacement(sample); setName(sample.sample_ref); setTemplate(sample.template_id ?? "");
  };
  return <Dialog size={listing ? "medium" : undefined} title={replacement ? "替换样本" : mode} close={() => { if (!pending) close(); }}>
    <p>{safeText(dataset.dataset_key)} · 第 {dataset.version_no} 版 · {dataset.sample_count} 份样本</p>
    {listing ? !samples.data ? <Loading {...samples} /> : removing ? <>
      <p>确认从草稿移除「{safeText(removing.sample_ref)}」？</p>
      <Button disabled={pending} onClick={() => setRemoving(undefined)}>保留样本</Button>
      <Button className="red" disabled={pending} onClick={() => void run(async () => {
        await write(path + "/samples/" + removing.sample_id, {}, undefined, "DELETE"); refresh();
      })}>确认移除</Button>
    </> : <>
      {!!blocked.length && <p className="warn">有 {blocked.length} 份副本待复核或已被驳回。替换副本后须重新复核。</p>}
      <div className="scroll grid" inert={pending}>
        {!samples.data.length && <p>暂无样本</p>}
        {samples.data.map(s => <div className="notice" key={s.sample_id}>
          <strong>{safeText(s.sample_ref)} · {s.has_gold ? "已标注" : "未附真值"}</strong>
          <small>{s.split === "HOLDOUT" ? "留出集" : "其他分组"} · {!s.redacted_copy ? "原始样本" :
            s.release_decision === "APPROVE" ? "副本已批准" : s.release_decision === "REJECT" ? "副本被驳回" : "副本待复核"}</small>
          {s.release_decision === "REJECT" && <Rejection id={s.sample_id} />}
          {draft && <div className="row wrap">
            {!s.redacted_copy && s.sensitivity_level === "NON_SENSITIVE" &&
              <Button onClick={() => void run(async () => {
                await write(path + "/samples/" + s.sample_id, { redacted_copy: true }, undefined, "PATCH");
                samples.reload();
              })}>标记脱敏并送审</Button>}
            <Button onClick={() => replace(s)}>替换样本</Button>
            <Button className="bad" onClick={() => setRemoving(s)}>移除</Button>
          </div>}
        </div>)}
      </div>
      {mode === "冻结" && <Button className="dark" disabled={pending || !dataset.sample_count || !!blocked.length}
        onClick={() => void run(async () => {
          await write(path + "/freeze", { expected_sample_count: dataset.sample_count }); refresh();
        })}>确认冻结 {dataset.sample_count} 份样本并锁定版本</Button>}
    </> : <div className="grid" inert={pending}>
      {!regression && <Choice label="已发布模板" value={template} change={setTemplate}
        options={Object.fromEntries(templates.map(t => [t.template_id,templateName(t)]))} />}
      {draft ? <>
        <TextBox label="样本名称" value={name} change={setName} />
        <div className="segments">
          <Button aria-pressed={upload} onClick={() => setUpload(true)}>上传脱敏副本</Button>
          <Button aria-pressed={!upload} onClick={() => setUpload(false)}>使用已封存批次</Button>
        </div>
        {upload ? <>
          <p>请使用已独立脱敏并定级为非敏感的副本，提交后将转交复核员。</p>
          <FilePicker label="选择脱敏副本" selection={redacted ? [redacted] : []} accept=".pdf,.txt,.png,.jpg,.jpeg,.docx,.xlsx" onPick={f => setRedacted(f[0])} />
        </> : !batches.data ? <Loading {...batches} /> : <>
          <Choice label="单份资料封包" value={batch} options={batches.data.options} change={id => { setBatch(id); setMark(false); }} />
          {restricted ? <small>敏感原件须另行上传脱敏副本。</small> :
            <Switch label="已独立脱敏，提交副本复核" checked={mark} onChange={setMark} />}
        </>}
        <FilePicker label="选择真值标注" accept=".json" onPick={f => setGold(f[0])} />
        <FilePicker label="选择人工标准 PDF" accept=".pdf" onPick={f => setPdf(f[0])} />
        <Button className="primary" disabled={pending || !template || !name.trim() || (upload ? !redacted : !batches.data?.options[batch]) || !(gold || pdf)}
          onClick={() => void run(add)}>{replacement ? "确认替换样本" : "加入留出集"}</Button>
      </> : <>
        <TextBox label={regression ? "解析版本" : "解析版本（多个用英文逗号分隔）"} value={parser} change={setParser} />
        <TextBox label="提取模型" value={model} change={setModel} />
        <TextBox label="模型版本" value={revision} change={setRevision} />
        <TextBox label="提示词版本" value={prompt} change={setPrompt} />
        <TextBox label="业务日期（年-月-日）" value={date} change={setDate} />
        {regression && <>
          <TextBox label="已批准的门禁策略版本" value={policy} change={setPolicy} />
          <Choice label="回归基线" value={baseline} change={setBaseline}
            options={{ "": "首次评测", ...Object.fromEntries(llm.filter(r => r.dataset_id === dataset.dataset_id && r.mode === "REGRESSION" && r.status === "SUCCEEDED")
              .map(r => [r.task_id,new Date(r.created_at).toLocaleString("zh-CN")])) }} />
        </>}
        <Button className="primary" disabled={pending || !model.trim() || !prompt.trim() || !parser.trim() ||
          !revision.trim() || !date || (regression ? !policy.trim() : !template)} onClick={() => void run(start)}>发起{mode}</Button>
      </>}
    </div>}
    {message && <p role="alert">{message}</p>}
  </Dialog>;
}

function Rejection({ id }: { id: string }) {
  const history = useData(id, () => list<Audit>("/audit-logs?resource_id=" + id + "&decision=DENY"));
  if (!history.data) return <Loading {...history} />;
  const review = history.data.find(e => e.action === "FEEDBACK_REVIEWED" || e.action === "EVAL_SAMPLE_RELEASE_REVIEW");
  return <p className="bad">驳回原因 · {reasonLabel(review?.reason_code ?? null)}</p>;
}
