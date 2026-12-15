import { useState } from "react";
import { AnimatePresence, motion } from "motion/react";
import { ArrowRight, Check, Download, Eye, Fingerprint, History, Stamp } from "lucide-react";
import { auditTrack } from "./domain";
import { read, write } from "./api";
import { Button, Choice, Dialog, Loading, rise, spring, TextBox, useData, useRequest } from "./ui";

interface Audit {
  audit_id: string; action: string; decision: string; created_at: string;
}
const actions: Record<string,string> = {
  ROLE_GRANTED: "授予角色", ROLE_REVOKED: "撤销角色", PREVIEW_PAGE_VIEW: "查看水印页", PDF_DOWNLOAD_EXPORT: "成品导出",
  CUTOVER_APPROVED: "批准切流", VERSION_ROLLED_BACK: "回滚版本", TEMPLATE_PUBLISHED: "发布模板",
  AUTH_LOGIN: "账号登录", AUTH_REFRESH: "会话续期", AUTH_LOGOUT: "账号退出", COMPANY_DATA_READ: "调阅档案",
  PROFILE_READ: "调阅档案", PROFILE_FIELDS_READ: "核对档案", PROFILE_CORRECTED: "档案纠错",
  COMPANY_RESOLVED: "确认公司归属", BATCH_CREATED: "新建批次", BATCH_SEALED: "封存批次",
  EVAL_FROZEN: "冻结数据集", EVAL_EXECUTED: "执行评测", GATE_EVALUATED: "门禁判定",
  TASK_CANCELLED: "取消任务", DOWNLOAD_ISSUED: "签发下载凭证", DOWNLOAD_ACCESSED: "访问下载",
  FEEDBACK_REVIEWED: "复核反馈", FEEDBACK_EXPORTED: "导出反馈", SHADOW_SAMPLED: "抽取影子样本",
  JUDGE_EVALUATED: "模型裁判", ROUTE_DENIED: "解析路由受限", POLICY_EGRESS_DENIED: "外发受限",
};

const filters = { 预览: "PREVIEW_PAGE_VIEW", 签发: "DOWNLOAD_ISSUED", 下载: "PDF_DOWNLOAD_EXPORT", 全部: "" };
type Filter = keyof typeof filters;
function trail(filter: Filter, cursor = "", limit = 18) {
  const params = new URLSearchParams({ limit: String(limit) });
  if (filters[filter]) params.set("action", filters[filter]);
  if (cursor) params.set("cursor", cursor);
  return read<{ items: Audit[] }>("/audit-logs?" + params);
}
function timestamp(entry: Audit) {
  return new Date(entry.created_at).toLocaleString("zh-CN", { hour12: false });
}
function AuditTrail({ initial, close }: { initial: Filter; close: () => void }) {
  const [filter, setFilter] = useState(initial);
  const [cursors, setCursors] = useState([""]);
  const cursor = cursors.at(-1)!;
  const records = useData(filter + cursor, () => trail(filter, cursor));
  const next = records.data?.next;
  return <Dialog title="审计轨迹" close={close}>
    <div className="segments">{(Object.keys(filters) as Filter[]).map(f => <Button key={f} aria-pressed={filter === f}
      onClick={() => { setFilter(f); setCursors([""]); }}>{f}</Button>)}</div>
    {!records.data ? <Loading {...records} /> : <motion.div className="scroll chronology" key={filter + cursor} {...rise}>
      {!records.data.data.items.length && <p>暂无记录</p>}
      {records.data.data.items.map(entry => <div className="row spread" key={entry.audit_id} data-track={auditTrack(entry.action)}>
        <div><strong>{actions[entry.action] ?? "业务操作"}</strong><small>{timestamp(entry)}</small></div>
        {entry.decision === "ALLOW" ? "允许" : <span className="bad">未放行</span>}
      </div>)}
    </motion.div>}
    <div className="row spread">
      <Button disabled={cursors.length === 1} onClick={() => setCursors(cursors.slice(0,-1))}>上一页</Button>
      <Button disabled={!next} onClick={() => next && setCursors([...cursors,next])}>下一页</Button>
    </div>
  </Dialog>;
}

function Tracks({ inspect }: { inspect: (f: Filter) => void }) {
  const records = useData("audit", () => Promise.all([trail("预览","",1), trail("签发","",1), trail("下载","",1)]));
  if (!records.data) return <Loading {...records} />;
  return <div className="audit-ribbons">
    {(["预览","签发","下载"] as const).map((name, i) => {
      const entry = records.data?.[i]?.data.items[0];
      return <Button key={name} className="audit-event" data-track={name} onClick={() => inspect(name)}
        initial={{ x: 24, opacity: 0 }} animate={{ x: 0, opacity: 1 }} transition={{ ...spring, delay: i*.09 }}
        whileHover={{ x: 6 }}>
        <i>{!i ? <Eye /> : i === 1 ? <Stamp /> : <Download />}</i>
        <div><strong>{["水印预览","签发下载凭证","正式下载"][i]}</strong>
          <small>{entry ? timestamp(entry) : "暂无记录"}</small></div>
        {entry && (entry.decision === "ALLOW" ? <Check /> : <span className="bad">未放行</span>)}
        <ArrowRight />
      </Button>;
    })}
  </div>;
}

export function Access({ admin, reviewer }: { admin: boolean; reviewer: boolean }) {
  const [tab, setTab] = useState("");
  const [filter, setFilter] = useState<Filter>();
  const [grant, setGrant] = useState("");
  const [person, setPerson] = useState("");
  const [revision, setRevision] = useState(0);
  const [marked, setMarked] = useState("");
  const open = (next: string) => {
    if (next === "副本复核" || tab === "副本复核") { setGrant(""); setPerson(""); }
    setTab(next);
  };
  return <>
    <header className="top">
      <div><h1>{admin ? "权限与审计" : "副本复核"}</h1><small>{admin ? "身份授权与文件流转" : "独立复核脱敏样本"}</small></div>
      <div className="row tools">
        {admin && reviewer && <Button onClick={() => open("副本复核")}>副本复核</Button>}
        {admin && <Button className="light" onClick={() => setFilter("全部")}><History />全部记录</Button>}
      </div>
    </header>
    <section className="stage registry">
      <div className="desk">
        <motion.div className="certificate" initial={{ rotate: -8, y: 40 }} animate={{ rotate: -3, y: 0 }}>
          <div className="row spread"><Fingerprint />{admin ? "公司与组织" : "脱敏样本"}</div>
          <Button className="imprint" onClick={() => open(admin ? "授权" : "副本复核")} aria-label={admin ? "授予角色" : "复核样本"}
            key={revision} initial={{ scale: 1.55, opacity: 0, rotate: 12 }} animate={{ scale: 1, opacity: 1, rotate: -7 }}
            transition={{ type: "spring", stiffness: 300, damping: 19, delay: .12 }} whileHover={{ rotate: 0, scale: 1.04 }}>
            <svg viewBox="0 0 240 240" aria-hidden="true">
              {Array.from({ length: 60 }, (_,i) => <ellipse key={i} cx="120" cy="120" rx="113" ry="78" transform={"rotate(" + i*3 + " 120 120)"} />)}
            </svg>
            <Stamp /><strong>{admin ? "身份授权" : "独立复核"}</strong>
          </Button>
          <div className="row spread">
            <Button onClick={() => open(admin ? "授权" : "副本复核")}>{admin ? "授予角色" : "复核副本"}<ArrowRight /></Button>
            {admin && <Button onClick={() => open("撤销")}>撤销授权</Button>}
          </div>
        </motion.div>
        {marked && <p role="status">{marked}已记录</p>}
      </div>
      {admin ? <section className="reading grid">
        <div className="focus"><small>最近一次操作</small><h2 className="medium">文件流转轨迹</h2>
          <p>水印预览免下载。正式导出分别记录凭证签发与文件下载。</p></div>
        <Tracks key={revision} inspect={setFilter} />
      </section> : <section className="reading grid"><h2>样本副本复核</h2><p>核对数据集和脱敏样本，记录批准或驳回的理由。</p>
        <Button className="primary" onClick={() => open("副本复核")}>开始复核</Button></section>}
    </section>
    <AnimatePresence>
      {filter && <AuditTrail initial={filter} close={() => setFilter(undefined)} />}
      {tab && <Action {...{ tab, person, setPerson, grant, setGrant }} close={() => open("")}
        saved={() => { setMarked(tab); setRevision(n => n+1); open(""); }} />}
    </AnimatePresence>
  </>;
}

function Action({ tab, person, setPerson, grant, setGrant, close, saved }: {
  tab: string; person: string; setPerson: (v: string) => void; grant: string; setGrant: (v: string) => void;
  close: () => void; saved: () => void;
}) {
  const [scope, setScope] = useState("公司");
  const [company, setCompany] = useState("");
  const [role, setRole] = useState("OPERATOR");
  const [reason, setReason] = useState("");
  const [decision, setDecision] = useState("");
  const { pending, message, run } = useRequest();
  const release = tab === "副本复核";
  const grantRole = tab === "授权";
  const submit = async () => {
    const id = encodeURIComponent(person.trim());
    const ref = encodeURIComponent(grant.trim());
    if (release) {
      await write(`/eval/datasets/${id}/samples/${ref}/release`, { decision, reason: reason.trim() });
    } else if (grantRole) {
      const result = await write<{grant_id: string}>(`/users/${id}/roles`, { code: role, company_id: scope === "公司" ? company.trim() : null, permissions: [] });
      setGrant(result.grant_id);
    } else {
      await write(`/users/${id}/roles/${ref}/revoke`, { reason: reason.trim() });
    }
    saved();
  };
  return <Dialog title={tab} close={() => { if (!pending) close(); }}>
    <div className="grid" inert={pending}>
      <TextBox label={release ? "数据集编号" : "目标用户编号"} type="password" autoComplete="off" value={person}
        change={v => { setPerson(v); setGrant(""); }} />
      {grantRole ? <>
        <Choice label="角色" value={role} options={{ OPERATOR: "业务员", REVIEWER: "复核员", ADMIN: "管理员" }} change={setRole} />
        <Choice label="授权范围" value={scope} change={setScope} options={{ 公司: "仅指定公司", 组织: "整个组织" }} />
        {scope === "公司" && <TextBox label="公司编号" type="password" autoComplete="off" value={company} change={setCompany} />}
      </> : <>
        <TextBox label={release ? "脱敏样本编号" : "授权记录编号"} type="password" autoComplete="off" value={grant} change={setGrant} />
        {release && <Choice label="独立复核决定" value={decision} options={{ APPROVE: "批准", REJECT: "驳回" }} change={setDecision} />}
        <TextBox label="操作理由" value={reason} change={setReason} />
      </>}
      <Button className={tab === "撤销" ? "red" : "primary"} disabled={pending || !person.trim() || (grantRole && scope === "公司" && !company.trim()) || (!grantRole && (!grant.trim() || !reason.trim())) ||
        (release && !decision)} onClick={() => void run(submit)}>确认{tab}</Button>
      {message && <p role="status">{message}</p>}
    </div>
  </Dialog>;
}
