import { useState } from "react";
import { list, write } from "./api";
import type { Task, Template, Version } from "./domain";
import { templateName } from "./mapping";
import type { Run } from "./Quality";
import { Button, Choice, Dialog, FilePicker, Loading, TextBox, safeText, statusText, useData, useRequest } from "./ui";

interface Dataset {
  dataset_id: string; dataset_key: string; version_no: number; sample_count: number; status: string;
}
interface Sample {
  sample_ref: string; has_gold: boolean; split: string;
}
interface Props {
  llm: Run[];
  deployed: Record<string, Version | null>;
  started: (id: string, model: boolean) => void;
  close: () => void;
}
const root = "/eval/datasets";
export function Datasets({ llm, deployed, started, close }: Props) {
  const [id, setId] = useState("");
  const [mode, setMode] = useState("查看");
  const [name, setName] = useState("");
  const { pending, message, run } = useRequest();
  const library = useData("sets", async () => {
    const [sets, templates] = await Promise.all([list<Dataset>(root), list<Template>("/templates?status=PUBLISHED")]);
    return { sets, templates };
  });
  const sets = library.data?.sets ?? [];
  const selected = sets.find(s => s.dataset_id === id) ?? sets[0];
  return <Dialog title="评测数据集" close={() => { if (!pending) close(); }}>
    {!library.data ? <Loading {...library} /> : <>
      <div className="segments">{["查看","新建"].map(label => <Button key={label} aria-pressed={mode === label}
        onClick={() => setMode(label)}>{label}</Button>)}</div>
      {mode === "新建" ? <>
        <TextBox label="黄金数据集名称" value={name} change={setName} />
        <Button className="primary" disabled={pending || !name.trim()} onClick={() => void run(async () => {
          const created = await write<Dataset>(root, { dataset_key: name.trim(), kind: "GOLDEN" });
          setId(created.dataset_id); setMode("查看"); library.reload();
        })}>新建黄金集</Button>
      </> : selected ? <>
        <Choice label="数据集" value={selected.dataset_id} change={setId}
          options={Object.fromEntries(sets.map(s => [s.dataset_id, safeText(s.dataset_key) + " · 第 " + s.version_no + " 版"]))} />
        <DatasetDetail key={selected.dataset_id} dataset={selected} templates={library.data.templates}
          {...{ llm, deployed, started }} refresh={library.reload} />
      </> : <p>暂无数据集</p>}
    </>}
    {message && <p role="alert">{message}</p>}
  </Dialog>;
}

function DatasetDetail({ dataset, templates, refresh, llm, deployed, started }:
  Omit<Props,"close"> & { dataset: Dataset; templates: Template[]; refresh: () => void }) {
  const path = root + "/" + dataset.dataset_id;
  const samples = useData(path, () => list<Sample>(path + "/samples"));
  const [mode, setMode] = useState("样本");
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
    form.append("metadata", JSON.stringify({ sample_ref: name.trim(), batch_id: batch.trim(), template_id: template,
      split: "HOLDOUT" }));
    if (gold) form.append("gold", gold);
    if (pdf) form.append("gold_pdf", pdf);
    await write(path + "/samples", form);
    refresh();
  };
  return <>
    <p>{statusText(dataset.status)} · {dataset.sample_count} 份样本</p>
    <div className="segments">{(draft ? ["样本","添加样本","冻结"] : ["样本","解析基准","模型回归"]).map(label =>
      <Button key={label} disabled={pending} aria-pressed={mode === label} onClick={() => setMode(label)}>{label}</Button>)}</div>
    {mode === "样本" ? !samples.data ? <Loading {...samples} /> : <div className="scroll">
      {samples.data.map((s,i) => <div className="line" key={i}>
        <div>{safeText(s.sample_ref)}<small>{s.split === "HOLDOUT" ? "留出集" : "其他分组"}</small></div>
        {s.has_gold ? "已标注" : "未附真值"}</div>)}</div> : mode === "冻结" ?
      <Button className="dark" disabled={pending || !dataset.sample_count} onClick={() => void run(async () => {
        await write(path + "/freeze", { expected_sample_count: dataset.sample_count }); refresh();
      })}>确认冻结 {dataset.sample_count} 份样本并锁定版本</Button> : <>
      {!regression && <Choice label="已发布模板" value={template} change={setTemplate}
        options={Object.fromEntries(templates.map(t => [t.template_id,templateName(t)]))} />}
      {draft ? <>
        <TextBox label="样本名称" value={name} change={setName} />
        <TextBox label="授权封包编号" type="password" autoComplete="off" value={batch} change={setBatch} />
        <FilePicker label="选择真值标注" accept=".json" onPick={f => setGold(f[0])} />
        <FilePicker label="选择人工标准 PDF" accept=".pdf" onPick={f => setPdf(f[0])} />
        <Button className="primary" disabled={pending || !template || !name.trim() || !batch.trim() || !(gold || pdf)}
          onClick={() => void run(add)}>加入留出集</Button>
      </> : <>
        <TextBox label={regression ? "解析版本" : "解析版本（多个用英文逗号分隔）"} value={parser} change={setParser} />
        <TextBox label="提取模型" value={model} change={setModel} />
        <TextBox label="模型版本" value={revision} change={setRevision} />
        <TextBox label="提示词版本" value={prompt} change={setPrompt} />
        <TextBox label="业务日期（年-月-日）" value={date} change={setDate} />
        {regression && <>
          <TextBox label="已批准的门禁策略版本" value={policy} change={setPolicy} />
          <Choice label="回归基线" value={baseline} change={setBaseline}
            options={{ "": "首次评测", ...Object.fromEntries(llm.filter(r => r.mode === "REGRESSION" && r.status === "SUCCEEDED")
              .map(r => [r.task_id,new Date(r.created_at).toLocaleString("zh-CN")])) }} />
        </>}
        <Button className="primary" disabled={pending || !model.trim() || !prompt.trim() || !parser.trim() ||
          !revision.trim() || !date || (regression ? !policy.trim() : !template)} onClick={() => void run(start)}>发起{mode}</Button>
      </>}
    </>}
    {message && <p role="alert">{message}</p>}
  </>;
}
