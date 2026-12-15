import { useState } from "react";
import { read, write } from "./api";
import { Button, Choice, Loading, TextBox, useData, useRequest } from "./ui";

interface Audit {
  action: string; decision: string; created_at: string;
}
const actions: Record<string,string> = {
  ROLE_GRANTED: "授予角色", ROLE_REVOKED: "撤销角色", PREVIEW_PAGE_VIEW: "查看水印页", PDF_DOWNLOAD_EXPORT: "成品导出",
  CUTOVER_APPROVED: "批准切流", VERSION_ROLLED_BACK: "回滚版本", TEMPLATE_PUBLISHED: "发布模板",
  AUTH_LOGIN: "账号登录", AUTH_REFRESH: "会话续期", AUTH_LOGOUT: "账号退出", COMPANY_DATA_READ: "调阅档案",
};
function AuditTrail() {
  const [cursor, setCursor] = useState("");
  const records = useData(cursor, () => read<{items: Audit[]}>("/audit-logs?limit=20" + (cursor ? "&cursor="+encodeURIComponent(cursor) : "")));
  if (!records.data) return <Loading {...records} />;
  return <div className="scroll">
    {records.data.data.items.map((entry,i) => <div className="line" key={i}>
      <div>{actions[entry.action] ?? "业务操作"}<small>{new Date(entry.created_at).toLocaleString("zh-CN")}</small></div>
      {entry.decision === "ALLOW" ? "允许" : "未放行"}
    </div>)}
    {records.data.next && <Button onClick={() => setCursor(records.data!.next!)}>下一页</Button>}
  </div>;
}

export function Access({ admin, reviewer }: { admin: boolean; reviewer: boolean }) {
  const [tab, setTab] = useState("");
  const [person, setPerson] = useState("");
  const [company, setCompany] = useState("");
  const [grant, setGrant] = useState("");
  const [role, setRole] = useState("OPERATOR");
  const [reason, setReason] = useState("");
  const [decision, setDecision] = useState("");
  const { pending, message, setMessage, run } = useRequest();
  const tabs = [...(admin ? ["审计","授权","撤销"] : []), ...(reviewer ? ["副本复核"] : [])];
  const release = tab === "副本复核";
  const grantRole = tab === "授权";
  const submit = async () => {
    const id = encodeURIComponent(person.trim());
    const ref = encodeURIComponent(grant.trim());
    if (release) {
      await write(`/eval/datasets/${id}/samples/${ref}/release`, { decision, reason: reason.trim() });
    } else if (grantRole) {
      const result = await write<{grant_id: string}>(`/users/${id}/roles`, { code: role, company_id: company.trim() || null, permissions: [] });
      setGrant(result.grant_id);
    } else {
      await write(`/users/${id}/roles/${ref}/revoke`, { reason: reason.trim() });
    }
    setMessage("操作已记录。");
  };
  return <>
    <div className="segments wrap">{tabs.map(name => <Button key={name} disabled={pending} aria-pressed={tab === name}
      onClick={() => {
        setTab(name === tab ? "" : name);
        if (release || name === "副本复核") { setGrant(""); setPerson(""); }
        setReason(""); setMessage("");
      }}>{name}</Button>)}</div>
    {tab === "审计" ? <AuditTrail /> : tab && <div className="grid">
      <TextBox label={release ? "数据集编号" : "目标用户编号"} type="password" autoComplete="off" value={person}
        change={v => { setPerson(v); setGrant(""); }} />
      {grantRole ? <>
        <Choice label="角色" value={role} options={{ OPERATOR: "业务员", REVIEWER: "复核员", ADMIN: "管理员" }} change={setRole} />
        <TextBox label="公司编号（留空为组织级授权）" type="password" autoComplete="off" value={company} change={setCompany} />
      </> : <>
        <TextBox label={release ? "脱敏样本编号" : "授权记录编号"} type="password" autoComplete="off" value={grant} change={setGrant} />
        {release && <Choice label="独立复核决定" value={decision} options={{ APPROVE: "批准", REJECT: "驳回" }} change={setDecision} />}
        <TextBox label="操作理由" value={reason} change={setReason} />
      </>}
      <Button className="light" disabled={pending || !person.trim() || (!grantRole && (!grant.trim() || !reason.trim())) ||
        (release && !decision)} onClick={() => void run(submit)}>确认{tab}</Button>
      {message && <p role="status">{message}</p>}
    </div>}
  </>;
}
