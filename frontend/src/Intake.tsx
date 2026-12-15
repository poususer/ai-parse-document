import { useState } from "react";
import { digest, get, list, request, write, type User } from "./api";
import { hasResult, pendingTask, type Company, type Profile, type Task, type Template } from "./domain";
import { templateName } from "./mapping";
import { Progress } from "./Tasks";
import { Button, Choice, Dialog, FilePicker, Loading, TextBox, safeText, statusText, useData, useRequest } from "./ui";

interface Batch {
  batch_id: string; binding_revision: number; part_size_bytes: number;
  documents: { doc_id: string; client_ref: string; task_id?: string; received_parts?: number[] }[];
}
interface Props {
  user: User; companies: Company[]; templates: Template[]; open: (id: string) => void; close: () => void;
}

export function Intake({ user, companies, templates, open, close }: Props) {
  const operator = user.roles.includes("OPERATOR");
  const reviewer = user.roles.includes("REVIEWER");
  const [mode, setMode] = useState(operator ? "复用档案" : "处理归属");
  const [company, setCompany] = useState(companies[0]?.company_id ?? "");
  const [template, setTemplate] = useState(templates[0]?.template_id ?? "");
  const [name, setName] = useState("");
  const [reference, setReference] = useState("");
  const [batch, setBatch] = useState("");
  const [action, setAction] = useState("REBIND");
  const [reason, setReason] = useState("");
  const [opened, setOpened] = useState("");
  const { pending, message, run, setMessage } = useRequest();
  const choices = Object.fromEntries(companies.map(c => [c.company_id,safeText(c.display_name)]));
  const modes = [...(operator ? ["复用档案","上传资料","新建公司"] : []), ...(reviewer ? ["处理归属"] : [])];
  const submit = async (source: { batch_id: string } | { base_profile_version_id: string }) => {
    const result = await write<Task>("/fill-tasks", {
      ...source, template_id: template, ...("batch_id" in source ? {} : { company_id: company }),
    });
    open(result.task_id);
  };
  return <Dialog title="资料与填表" close={() => { if (!pending) close(); }}>
    <div className="segments wrap">{modes.map(m => <Button key={m} disabled={pending || !!opened}
      aria-pressed={mode === m} onClick={() => { setMode(m); setMessage(""); }}>{m}</Button>)}</div>
    {mode === "新建公司" ? <>
      <TextBox label="公司名称" value={name} change={setName} />
      <TextBox label="业务编号" value={reference} change={setReference} />
      <Button className="primary" disabled={!name.trim() || !reference.trim() || pending} onClick={() => void run(async () => {
        await write("/companies", { external_ref: reference.trim(), display_name: name.trim() });
        open("");
      })}>创建公司</Button>
    </> : <>
      {!opened && <Choice label={mode === "处理归属" ? "目标公司" : "公司"} value={company} change={setCompany}
        options={mode === "上传资料" ? { "": "自动识别归属", ...choices } : choices} />}
      {mode === "处理归属" ? <>
        <TextBox label="待复核批次编号" type="password" autoComplete="off" value={batch} change={setBatch} />
        <Choice label="处理方式" value={action} options={{ REBIND: "更正归属", MERGE: "合并证据" }} change={setAction} />
        <TextBox label="处理理由" value={reason} change={setReason} />
        <Button className="dark" disabled={pending || !batch.trim() || !reason.trim() || !company}
          onClick={() => void run(async () => {
            const path = "/batches/" + encodeURIComponent(batch.trim());
            const current = await get<Batch>(path);
            await write(path + "/resolve-company", { action, target_company_id: company,
              binding_revision: current.binding_revision, reason: reason.trim() });
            open("");
          })}>确认{action === "REBIND" ? "更正归属" : "合并证据"}</Button>
      </> : <>
        <Choice label="填表模板" value={template} change={setTemplate}
          options={Object.fromEntries(templates.map(t => [t.template_id,templateName(t)]))} />
        {mode === "复用档案" ? company && <Profiles key={company} company={company}
          disabled={pending || !template} start={id => void run(() => submit({ base_profile_version_id: id }))} /> :
          opened ? <BatchView id={opened} disabled={!template || pending}
            start={() => void run(() => submit({ batch_id: opened }))} /> :
            <Upload company={company} opened={setOpened} />}
      </>}
    </>}
    {message && <p role="alert">{message}</p>}
  </Dialog>;
}

function Profiles({ company, disabled, start }: { company: string; disabled: boolean; start: (id: string) => void }) {
  const [id, setId] = useState("");
  const versions = useData(company, () => list<Profile>("/companies/" + company + "/profile-versions"));
  if (!versions.data) return <Loading {...versions} />;
  const selected = id || versions.data[0]?.profile_version_id || "";
  return <>
    <Choice label="基础档案" value={selected} change={setId} options={Object.fromEntries(versions.data.map(v =>
      [v.profile_version_id, `第 ${v.version_no} 版 · ${v.as_of_date}`]))} />
    <Button className="primary" disabled={!selected || disabled} onClick={() => start(selected)}>发起填表</Button>
  </>;
}

const partSize = 8 * 1024 * 1024;
function Upload({ company, opened }: { company: string; opened: (id: string) => void }) {
  const [level, setLevel] = useState("");
  const [files, setFiles] = useState<File[]>([]);
  const [progress, setProgress] = useState("");
  const [key, setKey] = useState(() => crypto.randomUUID());
  const { pending, message, run } = useRequest();
  const upload = async () => {
    const documents = [];
    for (const [i,file] of files.entries()) {
      documents.push({ client_ref: "file-" + i, filename: file.name, media_type: file.type,
        size_bytes: file.size, part_count: Math.ceil(file.size/partSize), sha256: await digest(file) });
    }
    const batch = await write<Batch>(company ? `/companies/${company}/batches` : "/batches",
      { sensitivity_level: level, documents }, undefined, "POST", key);
    const root = "/batches/" + batch.batch_id;
    const actual = await get<Batch>(root);
    for (const [i,file] of files.entries()) {
      const item = documents[i]!;
      const doc = actual.documents.find(d => d.client_ref === item.client_ref)!;
      const path = root + "/documents/" + doc.doc_id;
      for (let n = 1; n <= item.part_count; n++) {
        if (doc.received_parts?.includes(n)) continue;
        setProgress(`第 ${i+1} 份 · 分片 ${n} / ${item.part_count}`);
        const offset = (n-1)*batch.part_size_bytes;
        const part = file.slice(offset, offset + batch.part_size_bytes);
        await request(path + "/parts/" + n, { method: "PUT", body: part, headers: {
          "Content-Type": "application/octet-stream", "X-Part-SHA256": await digest(part),
          "Content-Range": `bytes ${offset}-${offset + part.size - 1}/${file.size}`,
        } });
      }
      await write(path + "/complete", { part_count: item.part_count, sha256: item.sha256 }, undefined, "POST", key);
    }
    await write(root + "/seal", { route: "LOCAL" }, undefined, "POST", key);
    opened(batch.batch_id);
  };
  return <>
    {pending ? <p>{progress || "正在核验文件"}</p> : <>
      <Choice label="资料密级" value={level} change={v => { setLevel(v); setKey(crypto.randomUUID()); }}
        options={{ SENSITIVE: "敏感", NON_SENSITIVE: "非敏感" }} />
      <FilePicker multiple label="选择资料" accept=".pdf,.png,.jpg,.jpeg,.docx,.xlsx,.txt"
        onPick={f => { setFiles(f); setKey(crypto.randomUUID()); }} />
    </>}
    {message && <p role="alert">{message}</p>}
    <Button className="primary" disabled={pending || !files.length || !level} onClick={() => void run(upload)}>封包并在本地解析</Button>
  </>;
}

function BatchView({ id, disabled, start }: { id: string; disabled: boolean; start: () => void }) {
  const { pending, message, run } = useRequest();
  const result = useData(id, async () => {
    const batch = await get<Batch>("/batches/" + id);
    return Promise.all(batch.documents.map(async doc => ({
      ...doc, parse: await get<Task & {page_count: number}>("/documents/" + doc.doc_id + "/parse"),
    })));
  });
  if (!result.data) return <Loading {...result} />;
  const active = result.data.find(d => pendingTask(d.parse.status));
  return <>
    {result.data.map(({ doc_id, parse }, i) => <div key={doc_id} className="row spread">
      <span>资料 {i+1} · {statusText(parse.status)} · {parse.page_count ?? 0} 页</span>
      {!pendingTask(parse.status) && <Button disabled={pending} onClick={() => void run(async () => {
        await write("/documents/" + doc_id + "/parse-jobs", { route: "LOCAL", supersedes_task_id: parse.task_id });
        result.reload();
      })}>重新解析</Button>}
    </div>)}
    {active && <Progress id={active.parse.task_id} done={result.reload} cancel />}
    {message && <p role="alert">{message}</p>}
    <Button className="primary" disabled={disabled || pending || !!active || !result.data.some(d => hasResult(d.parse.status))}
      onClick={start}>按此批次填表</Button>
  </>;
}
