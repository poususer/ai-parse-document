import { useState } from "react";
import { AnimatePresence, motion } from "motion/react";
import { ArrowUpRight, Check, CircleAlert, LockKeyhole, RotateCcw, ShieldCheck } from "lucide-react";
import type { DeploymentVersionRef, VariantProps } from "../shared/types";
import { Button, Dialog, percent, rise, useRequest } from "./ui";

function Gauge({ score, passed }: { score: number | null; passed: boolean }) {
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
    <div><small>离线回归总分</small><strong>{score?.toFixed(2) ?? "—"}</strong>
      <span style={{ color }}>{passed ? "门禁通过" : "暂不可放行"}</span></div>
  </div>;
}

function versionLabel(version?: DeploymentVersionRef | null) {
  if (!version) return "无可用版本";
  const date = version.model_revision?.match(/(\d{4})(\d\d)(\d\d)/);
  return (version.model_name === "baseline-model" ? "基线模型" : "通义千问") +
    (date ? ` · ${date[1]}.${date[2]}.${date[3]}` : "");
}

const reasons: Record<string, string> = {
  CRITICAL_HALLUCINATION_DETECTED: "检测到关键字段无依据生成",
  ABSTENTION_BELOW_GATE: "留空准确率低于 99%",
  HALLUCINATION_RATE_EXCEEDED: "无依据生成率超过 1%",
};

export function Quality({ qualityState, currentUser, actions, dataSource }: VariantProps) {
  const { llm_runs, parser_runs, cutover_state: state, guardrail } = qualityState;
  const [panel, setPanel] = useState<"approve" | "rollback" | null>(null);
  const [tab, setTab] = useState("模型回归");
  const [reason, setReason] = useState("");
  const { pending, run, message, setMessage } = useRequest();
  const report = llm_runs.find(item => item.mode === "REGRESSION");
  const verdict = report?.gate_verdict;
  const item = report?.items?.[0];
  const parser = parser_runs[0];
  const [local, external] = parser?.items ?? [];
  if (!currentUser.roles.includes("ADMIN") || !guardrail.is_admin) return <div className="restricted">仅管理员可查看评测与门禁。</div>;
  if (!report || !verdict || !item) return <div className="restricted">尚无完整的离线回归报告，暂不可审批。</div>;
  const purpose = item.purpose;
  const active = state.active_versions[purpose];
  const versions = state.approved_versions[purpose] ?? [];
  const candidate = versions.find(version => version.model_name === item.model_name &&
    version.prompt_version === item.prompt_version && version.parser_version === item.parser_version);
  const last = state.cutovers.find(entry => entry.candidate_version.purpose === purpose);
  const target = last?.candidate_version.version_id === active?.version_id ? last?.rollback_target :
    active?.version_id === candidate?.version_id ? last?.candidate_version : null;
  const rollback = versions.find(version => version.rollbackable && target?.version_id === version.version_id);
  const enforce = report.gate_mode === "ENFORCE" && verdict.gate_mode === "ENFORCE" && guardrail.is_enforce_mode;
  const passed = report.status === "SUCCEEDED" && report.gate_status === "PASS" && verdict.gate_status === "PASS"
    && item.gate_status === "PASS" && guardrail.is_gate_pass;
  const blocked = guardrail.blocking_reasons.length > 0;
  const canAct = !!active && enforce && passed && !blocked && dataSource === "mock" && verdict.run_id === report.task_id;
  const canApprove = canAct && verdict.can_cutover && guardrail.can_approve_cutover && candidate && candidate.version_id !== active.version_id;
  const canRollback = canAct && guardrail.can_rollback && rollback && rollback.version_id !== active.version_id;
  const incoming = panel === "approve" ? candidate : rollback;
  const errors = [...new Set([...verdict.hard_failure_reasons, ...verdict.insufficient_reasons, ...verdict.threshold_failure_reasons,
    ...item.reasons].map(code => reasons[code.split(" ")[0]!] ?? "当前评测未满足策略要求"))];
  const metrics = tab === "模型回归" ? [
    ["规则评分", item.rule_score], ["标准答案", item.golden_score], ["模型裁判", item.judge_score],
    ["留空准确率", item.abstention_precision], ["无依据生成率", item.hallucination_rate], ["证据一致率", item.grounding_accuracy],
  ] as const : [
    ["本地填表准确率", local?.fill_accuracy], ["外部填表准确率", external?.fill_accuracy],
    ["本地字段综合分", local?.field_f1], ["外部字段综合分", external?.field_f1],
  ] as const;
  const execute = async () => {
    if (!reason.trim() || !incoming || (panel === "approve" ? !canApprove : !canRollback)) return;
    const result = panel === "approve" ?
      await actions.onApproveCutover({ candidateVersion: incoming, offlineReportTaskId: report.task_id, reason: reason.trim() }) :
      await actions.onRollbackVersion({ purpose, targetVersionId: incoming.version_id, reason: reason.trim() });
    if (!result.ok) return setMessage("未完成切换，请同步最新版本并重新核查授权。");
    setPanel(null);
    setReason("");
    setMessage("当前生效版本已更新。");
  };
  return <>
    <header className="top">
      <div><h1>评测与门禁</h1><small>信息提取　/　离线回归</small></div>
      <span className="row"><ShieldCheck />管理员 · {enforce ? "强制执行" : "仅出报告"}</span>
    </header>
    <div className="stage secondary">
      <section className="desk">
        <Gauge score={report.total_score} passed={passed} />
        <p>配对 {report.coverage.paired} / {report.coverage.attempted} 份样本　·　失败 {report.coverage.failed} 份</p>
      </section>
      <section className="reading">
        <div className="segments">{["模型回归", "解析对比", "门禁依据"].map(name =>
          <Button key={name} aria-pressed={tab === name} onClick={() => setTab(name)}>{name}</Button>)}</div>
        <motion.div key={tab} className="metrics" {...rise}>
          {tab === "门禁依据" ? <>
            {["管理员审批权限", enforce ? "强制执行策略" : "策略仅出报告", passed ? "离线评测通过" : "离线评测未通过"].map((text, index) =>
              <div className="row" key={text}>{[true, enforce, passed][index] ? <Check /> : <CircleAlert />}{text}</div>)}
            {errors.map(text => <strong className="bad" key={text}>{text}</strong>)}
          </> : <>
            <div className="numbers">{metrics.map(([label, score]) => <div key={label}>
              <small>{label}</small><strong>{percent(score)}</strong>
            </div>)}</div>
            {tab === "解析对比" && <p>本地与外部引擎配对评测 · 已处理 {parser?.completed_units ?? 0} 份样本</p>}
          </>}
        </motion.div>
        {(errors.length > 0 || blocked) && <Button className="bad attention" onClick={() => setTab("门禁依据")}>
          <LockKeyhole />{errors.length ? errors[0] + " · 查看门禁依据" : "生效版本已变化，请先同步基线"}</Button>}
        <div className="deployment">
          <small>当前生效</small><h2>{versionLabel(active)}</h2>
          <p>候选版本　{versionLabel(candidate)}</p>
          <div className="row decision">
            <Button className="primary" disabled={!canApprove} onClick={() => { setMessage(""); setPanel("approve"); }}>审批切流<ArrowUpRight /></Button>
            <Button className="light" disabled={!canRollback} onClick={() => { setMessage(""); setPanel("rollback"); }}><RotateCcw />回滚</Button>
          </div>
        </div>
        {!panel && message && <p role="status">{message}</p>}
      </section>
    </div>
    <AnimatePresence>{panel && <Dialog title={panel === "approve" ? "审批切流" : "回滚至已批准版本"}
      close={() => { if (!pending) { setPanel(null); setReason(""); } }}>
      <p>{versionLabel(active)} → {versionLabel(incoming)}</p>
      <label>操作理由<input maxLength={200} placeholder="填写理由，随审批记录保存" value={reason} onChange={event => setReason(event.target.value)} /></label>
      {message && <p role="alert">{message}</p>}
      <Button className="primary" disabled={pending || !reason.trim()} onClick={() => void run(execute)}>
        {panel === "approve" ? "确认切流" : "确认回滚"}
      </Button>
    </Dialog>}</AnimatePresence>
  </>;
}
