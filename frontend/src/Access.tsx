import { useState } from "react";
import { AnimatePresence, motion } from "motion/react";
import { ArrowRight, Check, Download, Eye, Fingerprint, History, Stamp } from "lucide-react";
import { auditTrack, objectQuery, grantPayload } from "./domain";
import { list, read, write, type User } from "./api";
import { Button, Choice, Dialog, Loading, rise, safeText, spring, Switch, TextBox, useData, useRequest } from "./ui";

import { actions, actionName, allowed, batchOptions, decisions, directory, reasonLabel, resourceName, timestamp,
  type Audit, type Grant } from "./audit";

const filters = { 预览: "PREVIEW_PAGE_VIEW", 签发: "DOWNLOAD_ISSUED", 下载: "PDF_DOWNLOAD_EXPORT", 全部: "" };
type Filter = keyof typeof filters;
function trail(filter: Filter, cursor = "", limit = 18) {
  const params = new URLSearchParams({ limit: String(limit) });
  if (filters[filter]) params.set("action", filters[filter]);
  if (cursor) params.set("cursor", cursor);
  return read<{ items: Audit[] }>("/audit-logs?" + params);
}
const noFilters = { action: "", actor_id: "", company_id: "", resource_id: "", decision: "", created_from: "", created_to: "" };
function AuditTrail({ initial, close }: { initial: Filter; close: () => void }) {
  const [filter, setFilter] = useState({ ...noFilters, action: filters[initial] });
  const [draft, setDraft] = useState<typeof filter>();
  const [page, setPage] = useState(0);
  const index = useData("directory", directory);
  const { company_id, created_from, created_to, ...params } = filter;
  const query = objectQuery({ ...params, created_from: created_from && new Date(created_from).toISOString(),
    created_to: created_to && new Date(created_to).toISOString() });
  const records = useData(query, () => list<Audit>("/audit-logs?" + query));
  const rows = records.data?.filter(r => !company_id || r.company_id === company_id) ?? [];
  const users = index.data?.users ?? {};
  const companies = { ...index.data?.companies };
  const objects: Record<string,string> = {};
  for (const entry of records.data ?? []) {
    if (entry.company_id) companies[entry.company_id] ??= "公司 · 审计流水 " + entry.seq;
    if (entry.resource_id) objects[entry.resource_id] ??= resourceName(entry) + " · " + timestamp(entry) + " · 流水 " + entry.seq;
  }
  const apply = (next: typeof filter) => { setFilter(next); setPage(0); setDraft(undefined); };
  const invalid = draft && draft.created_from && draft.created_to && draft.created_from >= draft.created_to;
  return <Dialog size="large" title="审计轨迹" close={close}>
    <div className="row spread wrap">
      <div className="segments">{(Object.keys(filters) as Filter[]).map(f => <Button key={f}
        aria-pressed={filter.action === filters[f]} onClick={() => apply({ ...filter, action: filters[f] })}>{f}</Button>)}</div>
      <Button className="light" onClick={() => setDraft(draft ? undefined : filter)}>{draft ? "收起筛选" : "筛选记录"}</Button>
      <Button onClick={() => apply(noFilters)}>清除筛选</Button>
    </div>
    {!index.data ? <Loading {...index} /> : draft && <motion.div className="filters" {...rise}>
      <Choice label="操作者" value={draft.actor_id} change={actor_id => setDraft({ ...draft, actor_id })}
        options={{ "": "全部人员", ...users }} />
      <Choice label="公司" value={draft.company_id} change={company_id => setDraft({ ...draft, company_id })}
        options={{ "": "全部公司", ...companies }} />
      <Choice label="关联资源" value={draft.resource_id} change={resource_id => setDraft({ ...draft, resource_id })}
        options={{ "": "全部资源", ...objects }} />
      <Choice label="操作" value={draft.action} change={action => setDraft({ ...draft, action })}
        options={{ "": "全部操作", ...actions }} />
      <Choice label="决策" value={draft.decision} change={decision => setDraft({ ...draft, decision })}
        options={{ "": "全部决策", ...decisions }} />
      <TextBox label="起始时间" type="datetime-local" value={draft.created_from} change={created_from => setDraft({ ...draft, created_from })} />
      <TextBox label="截止时间（不含）" type="datetime-local" value={draft.created_to} change={created_to => setDraft({ ...draft, created_to })} />
      <Button className="primary" disabled={!!invalid} onClick={() => apply(draft)}>{invalid ? "截止时间须晚于起始时间" : "应用筛选"}</Button>
    </motion.div>}
    {!records.data ? <Loading {...records} /> : <motion.div className="scroll chronology" key={query + page} {...rise}>
      {!rows.length && <p>暂无记录</p>}
      {rows.slice(page*18, (page+1)*18).map(entry =>
        <div className="row spread wrap" key={entry.audit_id} data-track={auditTrack(entry.action)}>
          <div><strong>{actionName(entry)} · {users[entry.actor_id ?? ""] ?? "系统或未登录人员"}</strong>
            <small>{timestamp(entry)}　{companies[entry.company_id ?? ""]}　{reasonLabel(entry.reason_code)}</small>
            {entry.resource_id ? <Button onClick={() => apply({ ...filter, resource_id: entry.resource_id! })}>
              {objects[entry.resource_id]}<ArrowRight /></Button> : <small>{resourceName(entry)}</small>}
          </div>
          <span className={allowed(entry.decision) ? "" : "bad"}>{decisions[entry.decision] ?? "已记录"}</span>
        </div>)}
    </motion.div>}
    <div className="row spread">
      <Button disabled={!page} onClick={() => setPage(page-1)}>上一页</Button>
      <small>共 {rows.length} 条</small>
      <Button disabled={(page+1)*18 >= rows.length} onClick={() => setPage(page+1)}>下一页</Button>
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
        {entry && (allowed(entry.decision) ? <Check /> : <span className="bad">未放行</span>)}
        <ArrowRight />
      </Button>;
    })}
  </div>;
}

export function Access({ admin, reviewer, user }: { admin: boolean; reviewer: boolean; user: User }) {
  const [tab, setTab] = useState("");
  const [filter, setFilter] = useState<Filter>();
  const [revision, setRevision] = useState(0);
  const [marked, setMarked] = useState("");
  const open = setTab;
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
            {admin && <Button onClick={() => open("管理授权")}>管理授权</Button>}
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
      {tab === "副本复核" ? <ReleaseQueue close={() => open("")} /> : tab && <Grants user={user} tab={tab} close={() => open("")}
        saved={action => { setMarked(action); setRevision(n => n+1); open(""); }} />}
    </AnimatePresence>
  </>;
}

interface QueueItem {
  dataset_id: string; dataset_key: string; dataset_version_no: number; sample_id: string; sample_ref: string;
  split: string; has_gold: boolean; has_gold_pdf: boolean; can_review: boolean; created_at: string;
}
function ReleaseQueue({ close }: { close: () => void }) {
  const queue = useData("pending", () => list<QueueItem>("/eval/release-queue?status=PENDING"));
  const [selected, choose] = useState<QueueItem>();
  const [reason, setReason] = useState("");
  const [notice, setNotice] = useState("");
  const { run, pending, message } = useRequest();
  const review = (decision: string) => void run(async () => {
    if (!selected?.can_review) return;
    await write("/eval/datasets/" + selected.dataset_id + "/samples/" + selected.sample_id + "/release",
      { decision, reason: reason.trim() });
    setNotice(decision === "APPROVE" ? "已批准副本" : "已驳回副本");
    choose(undefined); setReason(""); queue.reload();
  });
  return <Dialog size="medium" title="待复核副本" close={() => { if (!pending) close(); }}>
    {notice && <p role="status">{notice}</p>}
    {!queue.data ? <Loading {...queue} /> : <div className="scroll">
      {!queue.data.length && <p>暂无待复核副本</p>}
      {queue.data.map(item => <Button key={item.sample_id} className="line" aria-pressed={selected === item}
        disabled={pending || !item.can_review} onClick={() => { choose(item); setReason(""); setNotice(""); }}>
        <div>{safeText(item.sample_ref)}<small>{safeText(item.dataset_key)} · 第 {item.dataset_version_no} 版 · {timestamp(item)}</small></div>
        {item.can_review ? "核对" : "须由其他复核员处理"}</Button>)}
    </div>}
    {selected && <motion.div key={selected.sample_id} className="grid" {...rise}>
      <div className="notice"><strong>{safeText(selected.sample_ref)}</strong>
        {selected.split === "HOLDOUT" ? "留出集" : "其他分组"} · {selected.has_gold ? "已标注" : "缺少标注"} · {selected.has_gold_pdf ? "有标准成品" : "未附标准成品"}
      </div>
      <TextBox label="复核理由" value={reason} change={setReason} disabled={pending} />
      <div className="row spread">
        <Button className="red" disabled={pending || !reason.trim()} onClick={() => review("REJECT")}>驳回</Button>
        <Button className="primary" disabled={pending || !reason.trim()} onClick={() => review("APPROVE")}>批准副本</Button>
      </div>
    </motion.div>}
    {message && <p role="alert">{message}</p>}
  </Dialog>;
}

const roles: Record<string,string> = { OPERATOR: "业务员", REVIEWER: "复核员", ADMIN: "管理员" };
function localTime(value: string | null) {
  if (!value) return "";
  const d = new Date(value);
  return new Date(d.getTime() - d.getTimezoneOffset()*60000).toISOString().slice(0,16);
}

function Grants({ user, tab, close, saved }: {
  user: User; tab: string; close: () => void; saved: (action: string) => void;
}) {
  const data = useData("grants", directory);
  const [person, setPerson] = useState("");
  const [editing, edit] = useState<Grant>();
  const [creating, create] = useState(tab === "授权");
  const [revoking, revoke] = useState<Grant>();
  const [reason, setReason] = useState("");
  const { pending, run, message, setMessage } = useRequest();
  const grants = data.data?.grants.filter(g => g.user_id === person && g.is_active) ?? [];
  const people = data.data?.people.filter(p => !creating || (p.status === "ACTIVE" && !p.is_service_account)) ?? [];
  const root = "/users/" + person + "/roles";
  return <Dialog title={creating ? "授予角色" : "管理授权"} close={() => { if (!pending) close(); }}>
    {!data.data ? <Loading {...data} /> : <div className="grid" inert={pending}>
      <Choice label="目标用户" searchable value={person}
        options={Object.fromEntries(people.map(p => [p.user_id, data.data!.users[p.user_id]!]))}
        change={id => { setPerson(id); edit(undefined); revoke(undefined); setReason(""); setMessage(""); }} />
      {person && <>
        {grants.map(g => <div className="notice" key={g.grant_id}>
          <strong>{roles[g.role]} · {safeText(g.company_display_name) || (g.batch_ids.length ? g.batch_ids.length + " 个指定批次" : "整个组织")}</strong>
          <small>{g.extra_permissions.includes("sensitive.download") && "敏感下载 · "}
            {g.extra_permissions.includes("eval.trace.read") && "原始评测记录 · "}
            {g.expires_at ? new Date(g.expires_at).toLocaleString("zh-CN") + " 到期" : "长期有效"}</small>
          <div className="row spread">
            <Button onClick={() => { edit(g); create(false); revoke(undefined); setMessage(""); }}>修改授权</Button>
            <Button className="bad" onClick={() => { revoke(g); edit(undefined); create(false); setReason(""); setMessage(""); }}>撤销</Button>
          </div>
        </div>)}
        {!creating && !revoking && !editing && (grants.length ? null : <p>暂无有效授权</p>)}
        {!creating && data.data.people.some(p => p.user_id === person && !p.is_service_account && p.status === "ACTIVE") &&
          <Button className="light" onClick={() => { edit(undefined); revoke(undefined); create(true); setMessage(""); }}>新增授权</Button>}
        {revoking ? <>
          <TextBox label={"撤销" + roles[revoking.role] + "的理由"} value={reason} change={setReason} />
          <Button className="red" disabled={!reason.trim()} onClick={() => void run(async () => {
            await write(root + "/" + revoking.grant_id + "/revoke", { reason: reason.trim() });
            saved("撤销授权");
          })}>确认撤销</Button>
        </> : (creating || editing) && <GrantForm key={person + (editing?.grant_id ?? "")} user={user}
          grant={editing} companies={data.data.companies} submit={body => void run(async () => {
            if (editing) await write(root + "/" + editing.grant_id, body, undefined, "PATCH");
            else await write(root, body);
            saved(editing ? "修改授权" : "授予角色");
          })} />}
      </>}
    </div>}
    {message && <p role="alert">{message}</p>}
  </Dialog>;
}

function GrantForm({ user, grant, companies, submit }: {
  user: User; grant?: Grant; companies: Record<string,string>; submit: (body: object) => void;
}) {
  const [role, setRole] = useState(grant?.role ?? "OPERATOR");
  const [scope, setScope] = useState(!grant || grant.company_id ? "company" : grant.batch_ids.length ? "batch" : "org");
  const [company, setCompany] = useState(grant?.company_id ?? "");
  const [ids, setIds] = useState(grant?.batch_ids ?? []);
  const [extra, setExtra] = useState(!!grant?.extra_permissions.length);
  const [until, setUntil] = useState(localTime(grant?.expires_at ?? null));
  const batches = useData(scope, async () => scope === "batch" ? (await batchOptions(user, false)).options : {});
  const scopes: Record<string,string> = { org: "整个组织" };
  if (role !== "ADMIN") scopes.company = "仅指定公司";
  if (role === "REVIEWER" && !grant?.company_id) scopes.batch = "仅指定批次";
  const invalidDate = !!until && !(Date.parse(until) > Date.now());
  const valid = (scope !== "company" || !!company) && (scope !== "batch" || !!ids.length) && !invalidDate;
  return <motion.div className="grid" {...rise}>
    {grant ? <strong>修改{roles[role]} · {safeText(grant.company_display_name)}</strong> :
      <Choice label="角色" value={role} options={roles} change={next => {
        setRole(next); setScope(next === "ADMIN" ? "org" : "company"); setIds([]); setExtra(false);
      }} />}
    {(!grant || (role === "REVIEWER" && !grant.company_id)) &&
      <Choice label="授权范围" value={scope} options={grant ? { org: scopes.org!, batch: scopes.batch! } : scopes} change={setScope} />}
    {scope === "company" && !grant && <Choice label="公司" value={company} options={companies} change={setCompany} />}
    {scope === "batch" && (!batches.data ? <Loading {...batches} /> : <>
      {ids.map((id,i) => <Button className="line" key={id} onClick={() => setIds(ids.filter(b => b !== id))}>
        {batches.data?.[id] ?? "已授权批次 " + (i+1)} · 移除</Button>)}
      <Choice label="添加复核批次" value="" options={Object.fromEntries(Object.entries(batches.data).filter(([id]) => !ids.includes(id)))}
        change={id => setIds([...ids, id])} />
    </>)}
    <Switch label={role === "ADMIN" ? "查看评测原始记录" : "敏感文件下载"} checked={extra} onChange={setExtra} />
    <TextBox label="到期时间（留空长期有效）" type="datetime-local" value={until} change={setUntil} />
    {invalidDate && <p role="alert">到期时间须晚于现在。</p>}
    <Button className="primary" disabled={!valid} onClick={() => submit(grantPayload(role, scope, company, ids, extra, until, !!grant))}>
      {grant ? "保存授权" : "确认授予"}</Button>
  </motion.div>;
}
