import { useState } from "react";
import { AnimatePresence, motion } from "motion/react";
import { ArrowUpRight, RotateCcw, ShieldCheck } from "lucide-react";
import { get, list, pages, write } from "./api";
import { canPromote, hasResult, pendingTask, type GateReport, type Task, type Version } from "./domain";
import { Button, Choice, Dialog, Loading, Stepper, TextBox, percent, rise, safeText, statusText, useData, useRequest } from "./ui";
import { Datasets } from "./Datasets";
import { Progress } from "./Tasks";

function Gauge({ score, passed, title, note }: { score: number | null; passed: boolean; title: string; note: string }) {
  const color = passed ? "#335dfa" : "#d44b33";
  return <div className="gauge">
    <svg viewBox="0 0 400 400" aria-hidden="true">
      <circle cx="200" cy="200" r="192" fill="none" stroke="#e3e5ea" />
      {Array.from({ length: 121 }, (_, index) => <line key={index} x1="200" x2="200" y1="20"
        y2={index % 12 ? 27 : 35} stroke={index % 12 ? "#bbc0ca" : "#363f53"} strokeWidth={index % 12 ? 1 : 2}
        transform={`rotate(${index * 2.5 - 150} 200 200)`} />)}
      <path d="M 124 331.64 A 152 152 0 1 1 276 331.64" fill="none" stroke="#e5e8ee" strokeWidth="12" strokeLinecap="round" />
      <motion.path d="M 124 331.64 A 152 152 0 1 1 276 331.64" stroke={color} fill="none" strokeWidth="12"
        strokeLinecap="round" initial={{ pathLength: 0 }} animate={{ pathLength: (score ?? 0) / 100 }}
        transition={{ type: "spring", stiffness: 45, damping: 15 }} />
      <circle cx="200" cy="200" r="128" fill="none" stroke="#dce0e7" strokeDasharray="1 4" />
    </svg>
    <div><small>{title}</small><strong>{score?.toFixed(2) ?? "—"}</strong>
      <span style={{ color }}>{note}</span></div>
  </div>;
}


export const purposes: Record<string, string> = { CLASSIFY: "资料分类", EXTRACT: "信息提取", MAP: "模板映射", JUDGE: "模型裁判" };
export interface Run extends Task {
  created_at: string; mode: string; dataset_id: string;
}
interface Combination {
  model_name: string; model_revision?: string; parser_version: string; prompt_version: string; purpose: string;
}
interface Metric extends Combination {
  combination_key: string; gate_status: string; total_score?: number; rule_score?: number; golden_score?: number;
  judge_score?: number; abstention_precision?: number; hallucination_rate?: number; grounding_accuracy?: number;
  field_f1?: number; fill_accuracy?: number; non_null_fill_accuracy?: number; page_p50_ms?: number;
  page_p95_ms?: number; cost_per_page?: string; currency?: string; duration_ms?: number; error_code?: string;
}
interface Evaluation extends GateReport {
  total_score: number | null;
  coverage: { paired: number; attempted: number; failed: number };
  items: Metric[];
}
interface State {
  active_versions: Record<string, Version | null>;
  approved_versions: Record<string, Version[]>;
  cutovers: { candidate_version: Version; approved_at: string }[];
  rollbacks: { restored_version: Version; executed_at: string }[];
}
interface Point extends Combination {
  task_id: string; total_score: number | null; combination_key: string; created_at: string;
}
const reasons: Record<string,string> = {
  CRITICAL_HALLUCINATION_DETECTED: "关键字段缺少依据", ABSTENTION_BELOW_GATE: "留空准确率低于门槛",
  HALLUCINATION_RATE_EXCEEDED: "无依据生成率超限", BASELINE_MISSING: "缺少基线",
  INSUFFICIENT_COVERAGE: "样本覆盖不足", TOTAL_SCORE_BELOW_GATE: "总分不足",
};
function versionLabel(v?: Version | null) {
  if (!v) return "尚未启用";
  return safeText(v.model_name + " · " + v.model_revision + " · " + v.prompt_version);
}
function date(value: string) {
  return new Date(value).toLocaleString("zh-CN", { hour12: false });
}

async function loadQuality() {
  const [parser, llm, points, state] = await Promise.all([
    list<Run>("/eval/parser-runs"), list<Run>("/eval/llm-runs"),
    list<Point>("/eval/llm-dashboard"), get<State>("/eval/cutovers"),
  ]);
  return { parser, llm, points, state };
}
type Library = Awaited<ReturnType<typeof loadQuality>>;
type Section = "模型回归" | "解析对比" | "门禁依据";
export function Quality() {
  const library = useData("quality", loadQuality);
  const [section, setSection] = useState<Section>();
  const [selected, setSelected] = useState("");
  if (!library.data) return <Loading {...library} />;
  const data = library.data;
  const tab = section ?? (data.llm.length ? "模型回归" : "解析对比");
  const runs = tab === "解析对比" ? data.parser : data.llm;
  const active = runs.find(r => r.task_id === selected) ?? runs.find(r => r.mode === "REGRESSION") ?? runs[0];
  return <Reading key={active?.task_id ?? tab} {...{ data, active, tab, runs }} reload={library.reload}
    change={setSection} choose={setSelected} />;
}

function Reading({ data, active, runs, tab, reload, change, choose }: {
  data: Library; active?: Run; runs: Run[]; tab: Section; reload: () => void;
  change: (value: Section) => void; choose: (id: string) => void;
}) {
  const { state, points } = data;
  const parser = tab === "解析对比";
  const [panel, setPanel] = useState<"approve" | "rollback" | "runs" | "samples" | "sets" | "history" | null>(null);
  const [index, setIndex] = useState(0);
  const [reason, setReason] = useState("");
  const [scope, setScope] = useState("EXTRACT");
  const [target, setTarget] = useState("");
  const { message, pending, run, setMessage, conflict } = useRequest();
  const result = useData(active?.task_id ?? "", async () => {
    if (!active) return {};
    const root = (parser ? "/eval/parser-runs/" : "/eval/llm-runs/") + active.task_id;
    const detail = await get<Run & { matrix?: Combination[] }>(root);
    if (!hasResult(detail.status)) return { detail };
    const report = await pages<Metric, Evaluation>(root + "/report");
    return { detail, report };
  });
  const { detail, report } = result.data ?? {};
  const item = report?.items[index];
  const verdict = report?.gate_verdict;
  const purpose = item?.purpose ?? scope;
  const deployed = state.active_versions[purpose];
  const approved = state.approved_versions[purpose] ?? [];
  const rollback = approved.filter(v => v.rollbackable && v.version_id !== deployed?.version_id);
  const historyTarget = rollback.find(v => v.version_id === target) ?? rollback[0];
  const combo = detail?.matrix?.find(m => m.model_name === item?.model_name && m.purpose === purpose &&
    m.parser_version === item?.parser_version && m.prompt_version === item?.prompt_version);
  const point = points.find(p => p.task_id === active?.task_id && p.combination_key === item?.combination_key);
  const revision = point?.model_revision ?? combo?.model_revision;
  const candidate = deployed && combo && revision ? {
    ...deployed, version_id: `release-${active!.task_id}-${index}`, prompt_version: combo.prompt_version,
    model_name: combo.model_name, model_revision: revision, parser_version: combo.parser_version,
  } : null;
  const promote = !parser && candidate && deployed?.rollbackable && candidate.version_id !== deployed.version_id &&
    canPromote(report, item?.gate_status) && active?.task_id === report?.task_id;
  const coverage = report?.coverage;
  const score = parser ? (item?.fill_accuracy == null ? null : item.fill_accuracy * 100) : report?.total_score ?? null;
  const metrics = parser ? [
    ["字段综合分", percent(item?.field_f1)], ["填表准确率", percent(item?.fill_accuracy)], ["有值准确率", percent(item?.non_null_fill_accuracy)],
    ["中位耗时", item?.page_p50_ms == null ? "暂无" : item.page_p50_ms+" ms"],
    ["较慢页耗时", item?.page_p95_ms == null ? "暂无" : item.page_p95_ms+" ms"],
    ["每页费用", item?.cost_per_page == null ? "暂无" : Number(item.cost_per_page)+" "+item.currency],
  ] : [
    ["规则评分", percent(item?.rule_score)], ["标准答案", percent(item?.golden_score)], ["模型裁判", percent(item?.judge_score)],
    ["留空准确率", percent(item?.abstention_precision)], ["无依据生成率", percent(item?.hallucination_rate)], ["证据一致率", percent(item?.grounding_accuracy)],
  ];
  const close = () => { if (!pending) { setPanel(null); setMessage(""); setReason(""); } };
  const execute = async () => {
    if (!deployed || !reason.trim()) return;
    if (panel === "approve" && promote && report) {
      await write("/eval/cutovers/approve", { offline_report_task_id: report.task_id, candidate_version: candidate,
        rollback_target: deployed, reason: reason.trim() });
    } else if (panel === "rollback" && historyTarget) {
      await write("/eval/cutovers/rollback", { from_version: deployed, target_version: historyTarget,
        trigger_source: "MANUAL_ADMIN", reason: reason.trim() });
    } else return;
    reload();
  };
  const gateReasons = verdict ? [...verdict.hard_failure_reasons, ...verdict.threshold_failure_reasons, ...verdict.insufficient_reasons] : [];
  return <>
    <header className="top">
      <div><h1>评测与门禁</h1><small>{active ? date(active.created_at) + " · " + statusText(detail?.status ?? active.status) : "暂无本类运行"}</small></div>
      <div className="row tools"><Button onClick={() => setPanel("history")}><ShieldCheck />生效历史</Button>
        <Button className="light" onClick={() => setPanel("runs")}>评测记录</Button>
        <Button className="dark" onClick={() => setPanel("sets")}>数据集与评测</Button></div>
    </header>
    <div className="stage secondary">
      <section className="desk">
        <Gauge score={score} passed={parser || report?.gate_status !== "FAIL"}
          title={parser ? "填表准确率（%）" : report?.mode === "ONLINE" ? "在线质检总分" : "离线回归总分"}
          note={report ? parser ? "解析评测" : statusText(report.gate_status) : "等待报告"} />
        {coverage && <p>配对 {coverage.paired} / {coverage.attempted} 份样本　·　失败 {coverage.failed} 份</p>}
      </section>
      <section className="reading">
        <div className="segments">{(["模型回归","解析对比","门禁依据"] as const).map(label =>
          <Button key={label} aria-pressed={tab === label} onClick={() => change(label)}>{label}</Button>)}</div>
        <motion.div key={tab+index} className="metrics" {...rise}>
          {!result.data ? <Loading {...result} /> : detail && pendingTask(detail.status) ?
            <Progress id={detail.task_id} done={reload} cancel /> :
            tab === "门禁依据" ? <>
              <h3>{report?.gate_mode === "ENFORCE" ? "强制执行" : report ? "仅出报告" : "暂无回归判定"}</h3>
              <p>{promote ? "离线回归通过，可审批切流。" : "审批需通过强制门禁的离线回归报告、完整候选配置和可回滚基线。"}</p>
              {gateReasons.map((r,i) => <strong className="bad" key={i}>{reasons[r.split(" ")[0]!] ?? "评测条件未满足"}</strong>)}
            </> : item ? <>
              <div className="row spread"><strong>{safeText(parser ? item.parser_version : item.model_name)}</strong>
                <Stepper index={index} count={report!.items.length} unit="组" onChange={setIndex} /></div>
              <div className="numbers">{metrics.map(([label,value]) => <div key={label}><small>{label}</small>
                <strong>{value}</strong></div>)}</div>
              <Button className="eyebrow" onClick={() => setPanel("samples")}>查看逐样本指标<ArrowUpRight /></Button>
            </> : <p>{parser ? "暂无解析指标" : "暂无模型评测结果，可从已冻结的数据集发起回归。"}</p>}
        </motion.div>
        <div className="deployment">
          <div className="row spread"><small>当前生效 · {purposes[purpose]}</small>
            {!item?.purpose && <Button onClick={() => setPanel("history")}>切换用途</Button>}</div>
          <h2>{versionLabel(deployed)}</h2>
          <p>候选版本　{versionLabel(candidate)}</p>
          <div className="row decision">
            <Button className="primary" disabled={!promote} onClick={() => setPanel("approve")}>审批切流<ArrowUpRight /></Button>
            <Button className="light" disabled={!deployed || !historyTarget} onClick={() => setPanel("rollback")}><RotateCcw />回滚</Button>
          </div>
        </div>
      </section>
    </div>
    <AnimatePresence>
      {panel === "runs" && <Dialog title="评测记录与近期得分" close={close}>
        <div className="scroll">{runs.map(r => <Button key={r.task_id} className="line" aria-pressed={active === r}
          onClick={() => { choose(r.task_id); close(); }}>
          <div>{date(r.created_at)}<small>{parser ? "解析评测" : r.mode === "ONLINE" ? "在线质检" : "离线回归"}</small></div>
          {statusText(r.status)}</Button>)}</div>
        {!parser && points.map((p,i) => <p key={i}>{date(p.created_at)} · {safeText(p.model_name)} · {p.total_score ?? "暂无评分"}</p>)}
        <Button className="light" onClick={reload}>刷新记录</Button>
      </Dialog>}
      {panel === "history" && <Dialog title="用途与生效历史" close={close}>
        {!item?.purpose && <Choice label="用途" value={scope} change={setScope} options={purposes} />}
        <h3>{purposes[purpose]} · {versionLabel(deployed)}</h3>
        <p>切流 {state.cutovers.length} 次，回滚 {state.rollbacks.length} 次。</p>
        {state.cutovers.map((c,i) => <p key={i}>{date(c.approved_at)} · 启用 {versionLabel(c.candidate_version)}</p>)}
        {state.rollbacks.map((r,i) => <p key={i}>{date(r.executed_at)} · 恢复 {versionLabel(r.restored_version)}</p>)}
        <Button className="light" onClick={reload}>同步最新状态</Button>
      </Dialog>}
      {panel === "samples" && active && <SampleResults id={active.task_id} parser={parser} close={close} />}
      {panel === "sets" && <Datasets close={close} llm={data.llm} deployed={state.active_versions}
        started={(id, model) => { choose(id); change(model ? "模型回归" : "解析对比"); reload(); }} />}
      {(panel === "approve" || panel === "rollback") && <Dialog title={panel === "approve" ? "审批切流" : "回滚至已批准版本"} close={close}>
        {panel === "rollback" && <Choice label="历史版本" value={historyTarget?.version_id ?? ""} change={setTarget}
          options={Object.fromEntries(rollback.map(v => [v.version_id,versionLabel(v)]))} />}
        <p>{versionLabel(deployed)} → {versionLabel(panel === "approve" ? candidate : historyTarget)}</p>
        <TextBox label="操作理由" maxLength={512} value={reason} change={setReason} />
        {message && <p role="alert">{message}</p>}
        {conflict ? <Button className="light" onClick={reload}>同步最新基线</Button> :
          <Button className="primary" disabled={pending || !reason.trim()} onClick={() => void run(execute)}>
            {panel === "approve" ? "确认切流" : "确认回滚"}
          </Button>}
      </Dialog>}
    </AnimatePresence>
  </>;
}

function SampleResults({ id, parser, close }: { id: string; parser: boolean; close: () => void }) {
  const metrics = useData(id, () => list<Metric>(parser ? `/eval/parser-runs/${id}/metrics` : `/eval/llm-runs/${id}/scores`));
  return <Dialog title="逐样本指标" close={close}>
    {!metrics.data ? <Loading {...metrics} /> : metrics.data.map((m,i) =>
      <div className="notice" key={i}><strong>样本 {i+1} · {m.error_code ? "执行失败" : "已计分"}</strong>
        {parser ? <p>{safeText(m.parser_version)} · 耗时 {m.duration_ms} 毫秒</p> :
          <p>规则 {percent(m.rule_score)} · 真值 {percent(m.golden_score)} · 总分 {m.total_score ?? "暂无"}</p>}
      </div>)}
  </Dialog>;
}
