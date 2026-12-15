import { useEffect, useState } from "react";
import { AnimatePresence, motion } from "motion/react";
import { Check, CircleAlert, Clock, Eye, FileText, LockKeyhole, Search, ShieldCheck } from "lucide-react";
import type { VariantProps, WorkbenchFieldItem } from "../shared/types";
import { Page } from "./Paper";
import { Button, Dialog, displayValue, fieldName, percent, rise, Stepper, useRequest } from "./ui";

const titles = {
  catalog: "复核清单", preview: "免下载预览", zoom: "查看稿面", levels: "四级证据", source: "原文证据",
  edit: "人工复核", defaults: "默认项派生", sign: "正式签发",
};
export type Panel = keyof typeof titles;
type Field = WorkbenchFieldItem;
type ReviewProps = VariantProps & {
  panel: Panel; setPanel: (panel: Panel | null) => void; field: Field; ordered: Field[]; defaults: Field[];
  source: number; select: (field: Field) => void; reviewed: string[]; mark: (id: string) => void;
};

function Catalog({ workbench, ordered, reviewed, select, templatesState }: ReviewProps) {
  const [overview, setOverview] = useState(false);
  const [group, setGroup] = useState("");
  const [search, setSearch] = useState("");
  const { task, summary } = workbench;
  const count = task.render_check;
  const results = ordered.filter(item => (fieldName(item) + (item.output_value ?? "")).toLowerCase().includes(search.trim().toLowerCase()));
  return <>
    <p>{count?.page_count} 页原稿 · 已核验 {count?.verified_count} 域 · 留空 {count?.blank_count} 域 · 可信度 {percent(task.task_trust_score)}
      <br />样例精选 {ordered.length} 域，初始需关注 {summary.needs_review_count} 项。{task.defaults_applied && `派生稿另补 ${summary.defaults_applied_count} 项。`}</p>
    <div className="segments">
      <Button aria-pressed={!overview} onClick={() => setOverview(false)}>重点域 · {ordered.length}</Button>
      <Button aria-pressed={overview} onClick={() => setOverview(true)}>全表分组 · {templatesState.groups.length}</Button>
    </div>
    {overview ? <motion.div className="scroll" {...rise}>
      {templatesState.groups.map(section => {
        const samples = ordered.filter(item => item.group_key === section.group_key);
        const expanded = group === section.group_key;
        return <div key={section.group_key}>
          <Button className="line" aria-expanded={expanded} onClick={() => setGroup(expanded ? "" : section.group_key)}>
            {section.title.slice(section.title.search(/[\u4e00-\u9fff]/))}<span>{section.field_count} 域</span>
          </Button>
          <AnimatePresence>{expanded && <motion.div className="group-detail" initial={{ height: 0 }} animate={{ height: "auto" }} exit={{ height: 0 }}>
            {samples.length === 0 && <small>此组仅提供统计数据。</small>}
            {samples.map(item => <Button key={item.field_id} className="line" onClick={() => select(item)}>
              {fieldName(item)}<small>第 {item.page} 页</small>
            </Button>)}
          </motion.div>}</AnimatePresence>
        </div>;
      })}
    </motion.div> : <>
      <label className="search"><Search /><input aria-label="查找字段" placeholder="按名称或内容查找" value={search} onChange={event => setSearch(event.target.value)} /></label>
      <div className="scroll">
      {results.map(item => <Button className="line" key={item.field_id} onClick={() => select(item)}>
        <div><strong>{fieldName(item)}</strong><small>第 {item.page} 页 · {displayValue(item.output_value)}</small></div>
        <span className={item.alert_level === "RED" ? "bad" : ""}>
          {item.red_alert_signoff ? item.red_alert_signoff.status === "PENDING" ? "红警" : "已签认"
            : reviewed.includes(item.field_id) || item.confirmation_status === "HUMAN_CONFIRMED" ? "已复核"
            : item.conflicts.length ? "异文" : item.output_value ? "已填" : item.is_default_applicable ? "可派生" : item.required ? "必填待补" : "留空"}
        </span>
      </Button>)}
      {!results.length && <p>重点域中没有匹配项。</p>}
      </div>
    </>}
  </>;
}

function Preview({ workbench, field, panel }: ReviewProps) {
  const { pages, task, fields } = workbench;
  const [position, setPosition] = useState(pages.findIndex(item => item.page === field.page));
  const [time] = useState(() => new Date().toISOString().slice(0, 16).replace("T", " "));
  const [large, setLarge] = useState(panel === "zoom");
  const watermark = `内部预览 · 演示复核员 · 担保申请第 ${task.template_version_no} 版 · ${time} UTC`;
  return <>
    <div className="row spread">
      <small className="row"><LockKeyhole />仅展示 {pages.length} 页样例 · 不签发文件</small>
      <Stepper index={position} count={pages.length} unit="页" onChange={setPosition} />
      <Button className="light" onClick={() => setLarge(!large)}>{large ? "适应窗口" : "放大"}</Button>
    </div>
    <div className={"proof" + (large ? " large" : "")} key={position}>
      <motion.div {...rise}><Page page={pages[position]!} fields={fields} watermark={watermark} /></motion.div>
    </div>
  </>;
}

function Correction({ workbench, field, actions, currentUser, dataSource, select, ordered, mark }: ReviewProps) {
  const { profile, conflict412: race } = workbench;
  const conflict = field.conflicts[0]!;
  const [value, setValue] = useState(race.active ? race.local_unsaved_value : conflict.selected_value ?? "");
  const [reason, setReason] = useState("");
  const [latest, setLatest] = useState(false);
  const { pending, message, run, setMessage } = useRequest();
  const able = currentUser.roles.includes("REVIEWER") && dataSource === "mock" && field.evidence.length > 0;
  const submit = async () => {
    if (!able || !value.trim() || !reason.trim()) return;
    const result = await actions.onSubmitCorrection({
      fieldPath: field.field_path, profileFieldId: field.profile_field_id, newValue: value.trim(),
      reason: reason.trim(), ifMatch: latest ? race.current_server_etag : profile.etag,
    });
    if (!result.ok) {
      setMessage(result.errorCode === "REQ_VERSION_CONFLICT" ? "基版已更新，请先同步再提交。你的草稿仍在。" : "提交未完成，请核查权限和证据。");
      return;
    }
    mark(field.field_id);
    select(ordered[(ordered.indexOf(field) + 1) % ordered.length]!);
  };
  return <>
    {race.active ? <div className="notice">
      <h3>档案已从第 {profile.version_no} 版更新到第 {race.server_version_no} 版</h3>
      <p>服务器记录为 {race.server_new_value}。可保留本地草稿，或采用服务器记录。</p>
      <div className="row">
        <Button className="light" onClick={() => { setLatest(true); setMessage(""); }}>同步并保留草稿</Button>
        <Button onClick={() => { setLatest(true); setValue(race.server_new_value); setMessage(""); }}>采用新版值</Button>
      </div>
    </div> : <p>对照证据确认公司所在城市。提交仅更新档案，新成品需重新发起填表。</p>}
    <div className="row">
      {[...new Set(conflict.candidates.map(item => item.normalized_value))].map(item => item &&
        <Button key={item} className={value === item ? "dark" : "light"} onClick={() => setValue(item)}>{item}</Button>)}
    </div>
    <label>{fieldName(field)} · 第 {latest ? race.server_version_no : profile.version_no} 版
      <input value={value} onChange={event => setValue(event.target.value)} maxLength={100} />
    </label>
    <label>复核依据<input value={reason} placeholder="请说明采用此项的依据" onChange={event => setReason(event.target.value)} maxLength={220} /></label>
    {message && <p role="alert">{message}</p>}
    <Button className="primary" disabled={pending || !reason.trim() || !value.trim() || !able}
      onClick={() => void run(submit)}>{latest ? "按新版重新提交" : "提交复核"}</Button>
  </>;
}

function Sign({ workbench, actions, dataSource, currentUser, setPanel, select }: ReviewProps) {
  const { fields, task, batch } = workbench;
  const alerts = fields.filter(item => item.red_alert_signoff?.required);
  const todo = alerts.filter(item => item.red_alert_signoff?.status !== "SIGNED_OFF");
  const [notes, setNotes] = useState<Record<string, string>>({});
  const [expires, setExpires] = useState(0);
  const [now, setNow] = useState(Date.now);
  const { pending, message, run, setMessage } = useRequest();
  const canSign = dataSource === "mock" && currentUser.roles.includes("REVIEWER");
  const canIssue = dataSource === "mock" && task.pdf_available && !todo.length &&
    (!task.has_red_alerts || alerts.length > 0) &&
    (batch.sensitivity_level !== "SENSITIVE" || currentUser.permissions.includes("sensitive.download"));
  const remaining = Math.ceil((expires - now) / 1000);
  useEffect(() => {
    if (!expires || expires <= Date.now()) return;
    const timer = window.setInterval(() => {
      setNow(Date.now());
      if (Date.now() >= expires) window.clearInterval(timer);
    }, 500);
    return () => window.clearInterval(timer);
  }, [expires]);
  const issue = async () => {
    if (!canIssue) return;
    const ticket = await actions.onRequestDownload(task.task_id, "BUSINESS_REVIEW");
    if (!ticket || ticket.has_red_alerts !== task.has_red_alerts) return setMessage("状态已变化，请重新核验成品。");
    setNow(Date.now());
    setExpires(Date.parse(ticket.expires_at));
  };
  return <>
    <p>成品仍有待补项。正式签发会记录高风险下载审计。<Button onClick={() => setPanel("preview")}><Eye />先看水印预览</Button></p>
    {alerts.length > 0 && <h3 className="bad">红色预警 · {todo.length} 项待签认</h3>}
    {alerts.map(item => {
      const id = item.field_id;
      const note = notes[id]?.trim();
      return <div className="notice" key={id}>
        <Button onClick={() => select(item)}><CircleAlert />{fieldName(item)} · {displayValue(item.output_value)}</Button>
        <p>{item.field_id === "a004" ? "保额缺少原文依据" : "护照已过期"}</p>
        {item.red_alert_signoff?.status === "SIGNED_OFF" ?
          <strong className="row"><Check />已签认 · {item.red_alert_signoff.note}</strong> :
          <div className="row">
            <input aria-label={fieldName(item) + "签认说明"} placeholder="填写核查说明" maxLength={180}
              value={notes[id] ?? ""} onChange={event => setNotes({ ...notes, [id]: event.target.value })} />
            <Button disabled={!note || !canSign || pending} className="light"
              onClick={() => void run(() => actions.onSignOffRedAlert(id, note!))}>签认此项</Button>
          </div>}
      </div>;
    })}
    {message && <p role="alert">{message}</p>}
    {remaining > 0 ? <motion.div className="notice" {...rise}><h3 className="row"><Clock />演示票据已签发 · {remaining} 秒</h3>
      <p>仅模拟短时授权，不会下载文件。</p></motion.div>
      : <Button className="dark" disabled={pending || !canIssue} onClick={() => void run(issue)}>
        <ShieldCheck />{todo.length ? "逐条签认后可签发" : expires ? "票据已过期，重新签发" : "确认签发下载票据"}
      </Button>}
  </>;
}

export function ReviewPanel(props: ReviewProps) {
  const { panel, setPanel, defaults, workbench, actions, field, currentUser, source, dataSource } = props;
  const { pending, message, run } = useRequest();
  const evidence = (field.conflicts[0]?.candidates ?? field.evidence)[source];
  const close = () => { if (!pending) setPanel(null); };
  const applied = workbench.task.defaults_applied;
  const preview = panel === "preview" || panel === "zoom";
  return <Dialog title={titles[panel]} close={close} wide={preview}>
    {preview && <Preview {...props} />}
    {panel === "catalog" && <Catalog {...props} />}
    {panel === "sign" && <Sign {...props} />}
    {panel === "edit" && <Correction {...props} />}
    {panel === "levels" && <>
      <p>按资料权威性分级，并结合主体、日期与独立来源交叉判断。</p>
      {["一级 · 税号通知书、公司章程", "二级 · 政府回执、护照机读区", "三级 · 邮政地址核验", "四级 · 客户文字备注"].map(text =>
        <div key={text} className="line row"><FileText />{text}</div>)}
    </>}
    {panel === "source" && evidence && <>
      <h3>{("doc_label" in evidence && evidence.doc_label) || fieldName(field)} · 第 {evidence.page} 页</h3>
      <blockquote>{evidence.evidence_snippet?.replace("[CREDENTIAL_REDACTED]", "（已脱敏）") ?? "暂无原文片段"}</blockquote>
      {field.conflicts.length > 0 && <p>原裁决采用 {field.conflicts[0]?.selected_value}，保留全部异文记录。</p>}
      {field.conflicts[0]?.field_path === field.field_path && currentUser.roles.includes("REVIEWER") && !props.reviewed.includes(field.field_id)
        && dataSource === "mock" && <Button className="primary" onClick={() => setPanel("edit")}>人工复核</Button>}
    </>}
    {panel === "defaults" && <>
      <p>{applied ? "已生成派生稿，原成品与档案保持不变。" : "仅补齐没有相反证据的合规空项，生成新任务并重新质检。原成品与档案均保留。"}</p>
      {defaults.map(item => <Button className="line" key={item.field_id} onClick={() => props.select(item)}>
        {fieldName(item)}<strong>{applied ? "已填" : "留空 → "}{displayValue(item.default_candidate_value)}</strong>
      </Button>)}
      {!applied && <Button className="primary" disabled={pending || dataSource !== "mock" || !currentUser.roles.includes("OPERATOR")
        || !workbench.task.pdf_available || !defaults.some(item => item.output_value === null)}
        onClick={() => void run(() => actions.onApplyDefaults(workbench.task.task_id))}>确认派生新稿</Button>}
      {applied && <Button className="primary" onClick={() => setPanel("preview")}>查看派生稿</Button>}
    </>}
    {message && <p role="alert">{message}</p>}
  </Dialog>;
}
