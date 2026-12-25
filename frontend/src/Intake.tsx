import { useEffect, useMemo, useState } from "react";
import { AnimatePresence, motion } from "motion/react";
import { ArrowRight, Building2, Check, ChevronRight, FilePlus2, FolderOpen, Inbox, Lock, Plus, ScanLine } from "lucide-react";
import { digest, get, list, request, write, type User } from "./api";
import { applicationPaths, correctionTarget, hasResult, matchDocuments, pendingTask, profileEvidence, selectedItem, type Application, type Batch, type Company, type DocumentLabel, type Mapping, type Profile, type Task, type Template } from "./domain";
import { pathName, standardPaths, templateName } from "./mapping";
import { Folder } from "./Paper";
import { ApplicationDialog, Correction, loadDocumentLabels, needsReview, SourcePreview, type ProfileField } from "./ReviewPanel";
import { Progress } from "./Tasks";
import { Unavailable, useSelection, Button, Choice, Dialog, FilePicker, Loading, Stepper, TextBox, displayValue, rise, safeText, spring, statusText, useData, useRequest } from "./ui";

type FillSource = { batch_id: string } | { base_profile_version_id: string };
interface Props {
  user: User; open: (id: string) => void; initial: URLSearchParams;
}

export function Intake({ user, initial, open }: Props) {
  const operator = user.capabilities.can_upload_batch;
  const reviewer = user.capabilities.can_correct_profile;
  const tabs = ["公司档案", "资料入库", ...(user.capabilities.can_resolve_company ? ["处理归属"] : [])];
  const [batch, setBatch] = useState(initial.get("batch_id") ?? "");
  const [tab, setTab] = useState(initial.get("tab") === "resolve" ? "处理归属" :
    batch || initial.get("tab") === "upload" ? "资料入库" : "公司档案");
  const [companyId, choose] = useState(initial.get("company_id") ?? (initial.get("auto") ? "" : undefined));
  const [templateId, setTemplate] = useState(initial.get("template_id") ?? "");
  const [uploading, setUploading] = useState("");
  const [source, setSource] = useState<FillSource>();
  const [create, setCreate] = useState(false);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  const { pending, message, run, setMessage } = useRequest();
  const shelf = useData("shelf", async () => {
    const [companies, templates] = await Promise.all([
      list<Company>("/companies"), list<Template>("/templates?status=PUBLISHED"),
    ]);
    return { companies, templates };
  });
  const { companies = [], templates = [] } = shelf.data ?? {};
  const company = selectedItem(companies, companyId ?? "", c => c.company_id);
  const template = selectedItem(templates, templateId, t => t.template_id)?.template_id;
  const upload = tab === "资料入库";
  const selected = upload && companyId === "" ? "" : company?.company_id ?? "";
  const mappings = useData(template ?? "", async () => template ? list<Mapping>("/templates/" + template + "/fields") : []);
  const batches = useData(tab + batch, async () => tab === "公司档案" || (batch && upload) ? [] : list<Batch>("/batches"));
  useEffect(() => {
    if (!templateId && template) setTemplate(template);
    if (companyId === undefined && selected && !batch) choose(selected);
  }, [templateId, template, companyId, selected, batch]);
  useSelection("intake", {
    company_id: batch && upload ? companyId : selected || companyId, template_id: templateId || template, batch_id: batch || uploading,
    tab: upload ? "upload" : tab === "处理归属" ? "resolve" : "profiles",
    auto: upload && !selected ? "1" : undefined,
  }, !!shelf.data);
  if (!shelf.data) return <Loading {...shelf} />;
  if (companyId && !company) return <Unavailable label="公司" reset={() => choose(undefined)} />;
  if (templateId && !template) return <Unavailable label="模板" reset={() => setTemplate("")} />;
  const choices = Object.fromEntries(companies.map(c => [c.company_id, safeText(c.display_name)]));
  const change = (next: string) => {
    setUploading("");
    if (next !== tab && next === "公司档案") {
      setBatch("");
      if (!companyId) choose(undefined);
    }
    setTab(next); setNotice(""); setMessage("");
  };
  const createFill = async (source: FillSource, application: Application = {}) => {
    const result = await write<Task>("/fill-tasks", {
      ...source, template_id: template, application, ...("batch_id" in source ? {} : { company_id: selected }),
    });
    open(result.task_id);
  };
  const start = (source: FillSource) => {
    if (applicationPaths(mappings.data ?? []).length) setSource(source);
    else void run(() => createFill(source));
  };
  const picker = <Choice label={upload ? "资料归属" : "公司"} value={selected}
    change={id => { choose(id); setNotice(""); setMessage(""); }}
    options={upload ? { "": "自动识别归属", ...choices } : choices} />;
  const fill = user.capabilities.can_fill && <>
    <Choice label="填表模板" value={template ?? ""} change={setTemplate}
      options={Object.fromEntries(templates.map(t => [t.template_id, templateName(t)]))} />
    {mappings.error && <Loading {...mappings} />}
  </>;
  const disabled = pending || !template || !mappings.data;
  const supplement = operator ? () => { setBatch(""); change("资料入库"); } : undefined;
  return <>
    <header className="top">
      <div><h1>收件与档案</h1><small>可调阅 {companies.length} 家公司</small></div>
      <div className="row tools">
        {user.capabilities.can_create_company && <Button disabled={busy || pending} onClick={() => setCreate(true)}><Plus />新建公司</Button>}
        <div className="segments">{tabs.map(t => <Button key={t} disabled={busy || pending}
          aria-pressed={tab === t} onClick={() => change(t)}>{t}</Button>)}</div>
      </div>
    </header>
    <AnimatePresence mode="wait">
      <motion.section key={tab} className="stage archive" {...rise}>
        {tab === "公司档案" ? <Profiles key={selected} company={company} reviewer={reviewer} picker={picker}
          fill={fill} disabled={disabled} mappings={mappings.data ?? []}
          refill={disabled ? undefined : profile => createFill({ base_profile_version_id: profile.profile_version_id })}
          start={id => start({ base_profile_version_id: id })}
          upload={supplement} notice={message || notice} saved={version => {
            setNotice("修正已存入第 " + version + " 版档案"); shelf.reload();
          }} /> : upload ? batch ?
          <BatchView key={batch} id={batch} companies={companies} disabled={disabled} fill={fill}
            operator={operator} lock={setBusy} bound={choose} start={() => start({ batch_id: batch })}
            next={() => { setBatch(""); setMessage(""); }} message={message} /> :
          <Upload company={selected} picker={picker} opened={id => { setUploading(""); setBatch(id); }} created={setUploading} lock={setBusy}
            batches={batches} operator={operator} choices={choices} /> :
          <Resolve company={selected} picker={picker} batch={batch} setBatch={setBatch}
            batches={batches} choices={choices} lock={setBusy} saved={() => {
            change("公司档案"); setNotice("已更新批次归属"); shelf.reload();
          }} />}
      </motion.section>
    </AnimatePresence>
    <AnimatePresence>{source && mappings.data && <ApplicationDialog maps={mappings.data}
      submit={values => createFill(source, values)} close={() => setSource(undefined)} />}</AnimatePresence>
    <AnimatePresence>{create && <CompanyForm close={() => setCreate(false)} saved={id => {
      choose(id); setCreate(false); change("公司档案"); shelf.reload();
    }} />}</AnimatePresence>
  </>;
}

function CompanyForm({ close, saved }: { close: () => void; saved: (id: string) => void }) {
  const [name, setName] = useState("");
  const [reference, setReference] = useState("");
  const { pending, message, run } = useRequest();
  return <Dialog title="新建公司" close={() => { if (!pending) close(); }}>
    <TextBox label="公司名称" maxLength={256} value={name} change={setName} />
    <TextBox label="业务编号" value={reference} change={setReference} />
    {message && <p role="alert">{message}</p>}
    <Button className="primary" disabled={!name.trim() || !reference.trim() || pending} onClick={() => void run(async () => {
      const created = await write<Company>("/companies", { external_ref: reference.trim(), display_name: name.trim() });
      saved(created.company_id);
    })}>创建公司</Button>
  </Dialog>;
}

type BatchList = ReturnType<typeof useData<Batch[]>>;
function batchLabel(batch: Batch, choices: Record<string,string>) {
  const company = choices[batch.company_id ?? ""] || "待归属";
  const file = safeText(batch.documents[0]?.filename);
  return [company, file, new Date(batch.created_at).toLocaleString("zh-CN")].join(" · ");
}

function Resolve({ batch, setBatch, batches, choices, company, picker, saved, lock }: {
  batch: string; setBatch: (id: string) => void; batches: BatchList; choices: Record<string,string>; company: string; picker: React.ReactNode; saved: () => void; lock: (value: boolean) => void;
}) {
  const sealed = batches.data?.filter(b => b.status === "SEALED") ?? [];
  const current = sealed.find(b => b.batch_id === batch);
  const [action, setAction] = useState("REBIND");
  const [reason, setReason] = useState("");
  const { pending, message, run, conflict } = useRequest();
  return <>
    <Packet title={action === "REBIND" ? "更正归属" : "合并证据"} count={0} />
    <div className="reading grid">
      <h2>复核批次归属</h2>
      {!batches.data ? <Loading {...batches} /> : <Choice label="已封存批次" value={batch} change={setBatch}
        options={Object.fromEntries(sealed.map(b => [b.batch_id, batchLabel(b, choices)]))} />}
      {batch && batches.data && !current && <p role="alert">所选批次不可用，请选择已封存批次。</p>}
      {picker}
      <Choice label="处理方式" value={action} options={{ REBIND: "更正归属", MERGE: "合并证据" }} change={setAction} />
      <TextBox label="处理理由" value={reason} change={setReason} />
      {message && <p role="alert">{message}</p>}
      {conflict && <Button className="light" onClick={batches.reload}>重新调阅批次</Button>}
      <Button className="dark" disabled={pending || !current || !reason.trim() || !company}
        onClick={() => void run(async () => {
          lock(true);
          try {
            const path = "/batches/" + encodeURIComponent(batch.trim());
            if (!current) return;
            await write(path + "/resolve-company", { action, target_company_id: company,
              binding_revision: current.binding_revision, reason: reason.trim() });
            saved();
          } finally { lock(false); }
        })}>确认{action === "REBIND" ? "更正归属" : "合并证据"}</Button>
    </div>
  </>;
}

function fieldValue(value: unknown) {
  if (typeof value === "boolean") return value ? "是" : "否";
  if (typeof value === "number") return String(value);
  return typeof value === "string" ? safeText(displayValue(value)) : value == null ? "留空" : "查看原件";
}

function evidenceFor(item: ProfileField) {
  return profileEvidence(item);
}

function Profiles({ company, reviewer, picker, fill, start, disabled, upload, notice, saved, mappings, refill }: {
  mappings: Mapping[]; refill?: (profile: Profile) => Promise<void>;
  company?: Company; reviewer: boolean; picker: React.ReactNode; fill: React.ReactNode; start: (id: string) => void;
  disabled: boolean; upload?: () => void; notice: string; saved: (version: number) => void;
}) {
  const [version, setVersion] = useState("");
  const [edit, setEdit] = useState<string[]>();
  const [field, setField] = useState<ProfileField>();
  const root = "/companies/" + company?.company_id;
  const versions = useData(root, () => company ? list<Profile>(root + "/profile-versions") : Promise.resolve([]));
  const all = versions.data ?? [];
  const selected = all.find(v => v.profile_version_id === (version || company?.active_profile_version_id)) ?? all[0];
  const id = selected?.profile_version_id;
  const current = !!id && id === company?.active_profile_version_id;
  const details = useData(id ?? "", async () => {
    if (!id) return { fields: [] as ProfileField[], docLabels: {} as Record<string, DocumentLabel> };
    const items = await list<ProfileField>(root + "/profile-versions/" + id + "/fields");
    const rank = (i: ProfileField) => Number(needsReview(i)) * 2 + Number(!!evidenceFor(i).length);
    items.sort((a,b) => rank(b) - rank(a));
    const docIds = items.flatMap(item => [
      ...item.evidence.map(e => e.doc_id),
      ...item.conflicts.flatMap(c => c.candidates.map(cand => cand.doc_id)),
    ]);
    const docLabels = await loadDocumentLabels({
      batchId: selected?.batch_id,
      companyId: company?.company_id,
      docIds,
    }).catch(() => ({}));
    return { fields: items, docLabels };
  });
  const records = details.data?.fields ?? [];
  const docLabels = details.data?.docLabels ?? {};
  const exceptions = records.filter(needsReview);
  const missing = [...new Set([...mappings.flatMap(m => m.field_paths), ...Object.keys(standardPaths)])]
    .filter(path => correctionTarget(path) && !records.some(f => f.field_path === path));
  return <>
    <section className="desk">
      <div className="archive-file">
        <Folder />
        <AnimatePresence mode="wait">
          <motion.div className="file-leaf" key={id ?? "empty"} initial={{ rotate: 8, y: -55, opacity: 0 }}
            animate={{ rotate: 0, y: 0, opacity: 1 }} exit={{ x: -65, rotate: -9, opacity: 0 }} transition={{ ...spring, damping: 24 }}>
            <div className="row spread"><Building2 />{selected && <strong>第 {selected.version_no} 版</strong>}</div>
            <h2>{safeText(company?.display_name) || "公司档案"}</h2>
            <small>{selected ? selected.as_of_date + (current ? "　当前版" : "　历史版") : "尚无基础档案"}</small>
            {!versions.data ? <Loading {...versions} /> : !details.data ? <Loading {...details} /> :
              <div className="field-index">
                {records.map((item,i) => <Button key={item.profile_field_id} className="line"
                  disabled={!evidenceFor(item).length && !(current && reviewer && needsReview(item))}
                  onClick={() => current && reviewer && needsReview(item) ? setEdit([item.field_path]) : setField(item)}
                  initial={{ x: 14, opacity: 0 }} animate={{ x: 0, opacity: 1 }} transition={{ ...spring, delay: Math.min(i,6)*.035 }}>
                  <div><small>{pathName(item.field_path)}</small><strong>{fieldValue(item.normalized_value)}</strong></div>
                  {needsReview(item) && <span className={item.alert_level === "RED" ? "bad" : "warn"}>待核</span>}
                  {evidenceFor(item).length > 0 && <ChevronRight />}
                </Button>)}
              </div>}
          </motion.div>
        </AnimatePresence>
      </div>
      {selected && <div className="dock"><Stepper unit="版" index={all.indexOf(selected)} count={all.length}
        onChange={i => setVersion(all[i]!.profile_version_id)} /></div>}
    </section>
    <section className="reading grid">
      {picker}
      <div className="focus">
        <small>企业档案　/　共 {all.length} 版</small>
        <h2 className="medium">{!selected ? "等待资料入库" : exceptions.length ? exceptions.length + " 项待核对" : "档案已归集"}</h2>
        <p>{selected ? "共 " + records.length + " 项，选择有依据的条目对照原件。" : "封存一批资料并发起填表后，可在这里翻阅档案。"}</p>
      </div>
      {selected && <>
        {records.some(item => evidenceFor(item).length) &&
          <Button className="light" onClick={() => setField(records.find(item => evidenceFor(item).length))}>
            <ScanLine />对照原件</Button>}
        {current && reviewer && details.data && <div className="row wrap">
          {!!exceptions.length && <Button className="light" onClick={() => setEdit(exceptions.map(f => f.field_path))}>原地纠错</Button>}
          {!!missing.length && <Button className="light" onClick={() => setEdit(missing)}>补录缺失项</Button>}
          {upload && <Button onClick={upload}>去补传资料</Button>}
        </div>}
        {fill}
      </>}
      {notice && <p role="status">{notice}</p>}
      {fill && (selected ? <Button className="primary" disabled={disabled} onClick={() => start(selected.profile_version_id)}>
        {notice.includes("修正已存入") && current ? "用新版档案重填" : "用第 " + selected.version_no + " 版填表"}<ArrowRight /></Button> :
        upload && <Button className="primary" onClick={upload}><FilePlus2 />资料入库</Button>)}
    </section>
    <AnimatePresence>
      {field && <Compare key={field.profile_field_id} field={field} docLabels={docLabels} close={() => setField(undefined)} />}
      {edit && company && <Correction company={company.company_id} paths={edit} title="档案纠错与补录"
        close={() => setEdit(undefined)} saved={profile => saved(profile.version_no)} refill={refill} upload={upload} />}
    </AnimatePresence>
  </>;
}

function Compare({ field, docLabels, close }: {
  field: ProfileField; docLabels?: Record<string, DocumentLabel>; close: () => void;
}) {
  const [index, setIndex] = useState(0);
  return <Dialog size="document" title="原件对照" close={close}>
    <strong>{pathName(field.field_path)} · {fieldValue(field.normalized_value)}</strong>
    <SourcePreview records={evidenceFor(field)} index={index} setIndex={setIndex} docLabels={docLabels} />
  </Dialog>;
}

function Packet({ title, count, sealed = false, drop }: {
  title: string; count: number; sealed?: boolean; drop?: (files: File[]) => void;
}) {
  const [over, setOver] = useState(false);
  return <section className="desk">
    <motion.div className="packet" initial={{ rotate: -8, y: 35 }} animate={{ rotate: sealed ? 0 : -3, y: 0 }}
      whileHover={{ rotate: 0, y: -7 }}
      onDragOver={event => {
        event.preventDefault();
        event.dataTransfer.dropEffect = drop ? "copy" : "none";
        setOver(!!drop);
      }}
      onDragLeave={event => {
        if (!event.currentTarget.contains(event.relatedTarget as Node | null)) setOver(false);
      }}
      onDrop={event => {
        event.preventDefault();
        setOver(false);
        if (event.dataTransfer.files.length) drop?.(Array.from(event.dataTransfer.files));
      }}>
      <Folder />
      {[2,1,0].map(i => <motion.div className="manifest" key={i}
        animate={{ rotate: sealed ? 0 : 3 + i*4, y: sealed ? 38 : -i*11 - (over ? 60 : count ? 30 : 0) }}
        transition={{ ...spring, delay: i*.055 }}>
        {!i && <><div className="row spread"><Inbox />{count > 0 && count + " 份资料"}</div><h2>{over ? "松开投递" : title}</h2></>}
      </motion.div>)}
      <motion.div className="pocket" animate={{ rotateX: sealed ? 0 : over ? -34 : -15 }} style={{ transformPerspective: 750 }}>
        <motion.i key={String(sealed)} initial={{ scale: 1.7, opacity: 0 }} animate={{ scale: 1, opacity: 1 }}>
          {sealed ? <Lock /> : <FolderOpen />}
        </motion.i>
      </motion.div>
    </motion.div>
  </section>;
}

const mediaTypes: Record<string,string> = {
  pdf: "application/pdf", png: "image/png", jpg: "image/jpeg", jpeg: "image/jpeg", txt: "text/plain",
  docx: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
  xlsx: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
};
function mediaType(file: File) {
  return mediaTypes[file.name.split(".").at(-1)!.toLowerCase()];
}
const partSize = 8 * 1024 * 1024;
function Upload({ company, opened, lock, picker, batches, operator, choices, resume, created }: {
  batches?: BatchList; operator: boolean; choices: Record<string,string>; resume?: Batch; created?: (id: string) => void;
  company: string; opened: (id: string) => void; lock: (busy: boolean) => void; picker: React.ReactNode;
}) {
  const [level, setLevel] = useState("");
  const [files, setFiles] = useState<File[]>([]);
  const [progress, setProgress] = useState("");
  const [ratio, setRatio] = useState(0);
  const [recover, setRecover] = useState(!operator);
  const [status, setStatus] = useState(operator ? "OPEN" : "SEALED");
  const entries = batches?.data?.filter(b => b.status === status);
  const missing = resume?.documents.filter(d => d.upload_status !== "READY") ?? [];
  const matches = resume && matchDocuments(resume.documents, files);
  const key = useMemo(() => crypto.randomUUID(), [files, company, level]);
  const { pending, message, run } = useRequest();
  const invalid = files.some(file => !file.size || !mediaType(file));
  const upload = async () => {
    setRatio(0);
    setProgress("正在核验文件");
    const bytes = files.reduce((n, file) => n + file.size, 0);
    let sent = 0;
    const documents = [];
    for (const [i,file] of files.entries()) {
      documents.push({ client_ref: "file-" + i, filename: file.name, media_type: mediaType(file),
        size_bytes: file.size, part_count: Math.ceil(file.size/partSize), sha256: await digest(file) });
    }
    const batch = resume ?? await write<Batch>(company ? `/companies/${company}/batches` : "/batches",
      { sensitivity_level: level, documents }, undefined, "POST", key);
    created?.(batch.batch_id);
    const root = "/batches/" + batch.batch_id;
    const actual = await get<Batch>(root);
    if (actual.status === "SEALED") return opened(batch.batch_id);
    for (const [i,file] of files.entries()) {
      const item = documents[i]!;
      const doc = actual.documents.find(d => resume ? d.doc_id === matches?.[i]?.doc_id : d.client_ref === item.client_ref)!;
      const path = root + "/documents/" + doc.doc_id;
      for (let n = 1; n <= doc.part_count; n++) {
        setProgress(`第 ${i+1} 份 · 分片 ${n} / ${doc.part_count}`);
        const offset = (n-1)*batch.part_size_bytes;
        const part = file.slice(offset, offset + batch.part_size_bytes);
        if (!doc.received_parts.includes(n) && doc.upload_status !== "READY") await request(path + "/parts/" + n, { method: "PUT", body: part, headers: {
          "Content-Type": "application/octet-stream", "X-Part-SHA256": await digest(part),
          "Content-Range": `bytes ${offset}-${offset + part.size - 1}/${file.size}`,
        } });
        sent += part.size;
        setRatio(sent / bytes);
      }
      if (doc.upload_status !== "READY") await write(path + "/complete", { part_count: doc.part_count, sha256: item.sha256 }, undefined, "POST", key);
    }
    setProgress("正在封存批次");
    await write(root + "/seal", { route: "LOCAL" }, undefined, "POST", key);
    opened(batch.batch_id);
  };
  return <>
    <Packet title={recover ? "调阅封包" : pending ? progress : files.length ? "待封存" : "拖放资料到这里"}
      count={recover ? 0 : files.length} sealed={pending && ratio === 1} drop={recover || pending ? undefined : setFiles} />
    <div className="reading grid">
      <div className="row spread"><h2>{recover ? "调阅封包" : resume ? "继续上传" : "投递资料"}</h2>
        {resume ? <Button disabled={pending} onClick={() => opened("")}>返回收件</Button> :
          operator && <Button disabled={pending} onClick={() => { setRecover(!recover); batches?.reload(); }}>
            {recover ? "新建批次" : "待补传 / 已封存"}</Button>}</div>
      {recover && batches ? <>
        <div className="segments">{["OPEN","SEALED"].map(value =>
          <Button key={value} aria-pressed={status === value} onClick={() => setStatus(value)}>
            {value === "OPEN" ? "待补传" : "已封存"}</Button>)}</div>
        {!entries ? <Loading {...batches} /> : <motion.div className="batch-list grid" key={status} {...rise}>
          {!entries.length && <p>此组暂无批次</p>}
          {entries.map(b => <Button className="line" key={b.batch_id} onClick={() => opened(b.batch_id)}>
            <div>{batchLabel(b, choices)}<small>{b.documents.length} 份资料 · {b.status === "OPEN" ?
              (operator ? "继续上传" : "查看进度") : "查看回执"}</small></div><ChevronRight />
          </Button>)}
        </motion.div>}
      </> : <>
        <div className="grid" inert={pending}>
          {resume ? <>
            <p>{batchLabel(resume, choices)}</p>
            <div className="manifest-files">
              {missing.map(d => <small key={d.doc_id}>{safeText(d.filename)} · 已收 {d.received_parts.length} / {d.part_count} 片</small>)}
            </div>
            {missing.length > 0 && <p>请重新选择待补传的原文件，已接收的分片将自动跳过。</p>}
            {!!files.length && !matches && <p role="alert">原文件名、大小或数量不符，请核对待补传清单。</p>}
          </> : <>
            {picker}
            <Choice label="资料密级" value={level} change={setLevel}
              options={{ SENSITIVE: "敏感", NON_SENSITIVE: "非敏感" }} />
          </>}
          <div className="manifest-files">
            <FilePicker multiple label="选择资料" accept=".pdf,.png,.jpg,.jpeg,.docx,.xlsx,.txt" selection={files} onPick={setFiles} />
          </div>
          {invalid && <p role="alert">请移除空文件或不支持的格式，可投递 PDF、图片、Word、Excel 和纯文本。</p>}
        </div>
        {pending && <div className="transfer" role="status"><motion.i animate={{ scaleX: ratio }} />{progress}</div>}
        {message && <p role="alert">{message}</p>}
        <Button className="primary" disabled={pending || invalid || (resume ? !matches : !files.length || !level)}
          onClick={() => void run(async () => {
            lock(true);
            try { await upload(); } finally { lock(false); }
          })}><Lock />{resume ? "续传并封存" : "封包并在本地解析"}</Button>
      </>}
    </div>
  </>;
}

const bindings: Record<string,string> = {
  EXPLICIT: "指定公司", EIN: "税号匹配", NAME_STATE: "名称与注册州匹配", CREATED: "新建公司",
  PENDING: "等待归属识别", REBIND: "已更正归属", MERGE: "已合并证据",
};

function BatchView({ id, companies, disabled, start, fill, next, message, operator, lock, bound }: {
  bound: (id: string) => void; operator: boolean; lock: (busy: boolean) => void;
  id: string; companies: Company[]; disabled: boolean; start: () => void; fill: React.ReactNode; next: () => void; message: string;
}) {
  const rerun = useRequest();
  const result = useData(id, async () => {
    const batch = await get<Batch>("/batches/" + id);
    const documents = batch.status !== "SEALED" ? [] : await Promise.all(batch.documents.map(async doc => ({
      ...doc, parse: await get<Task & { page_count: number }>("/documents/" + doc.doc_id + "/parse"),
    })));
    return { batch, documents };
  });
  const { documents = [], batch } = result.data ?? {};
  useEffect(() => {
    if (batch) bound(batch.company_id ?? "");
  }, [batch, bound]);
  const active = documents.find(d => pendingTask(d.parse.status));
  const company = companies.find(c => c.company_id === batch?.company_id);
  const rejected = batch?.documents.some(d => d.upload_status === "REJECTED");
  if (batch?.status === "OPEN" && operator && !rejected && Date.parse(batch.expires_at) > Date.now()) {
    return <Upload operator company={batch.company_id ?? ""} picker={null} resume={batch} lock={lock}
      choices={Object.fromEntries(companies.map(c => [c.company_id, safeText(c.display_name)]))}
      opened={value => value ? result.reload() : next()} />;
  }
  return <>
    <Packet title={batch?.status === "SEALED" ? "已封存" : "调阅批次"} count={documents.length} sealed={batch?.status === "SEALED"} />
    <div className="reading grid">
      <div className="row spread"><h2>批次回执</h2><Button disabled={rerun.pending} onClick={next}>返回收件</Button></div>
      {!batch ? <Loading {...result} /> : batch.status !== "SEALED" ? <>
        {rejected || batch.status === "EXPIRED" || Date.parse(batch.expires_at) <= Date.now() ?
          <p role="alert">{rejected ? "资料校验失败" : "批次已过期"}，请返回收件重新投递。</p> :
          batch.documents.map(d => <small key={d.doc_id}>{safeText(d.filename)} · 已收 {d.received_parts.length} / {d.part_count} 片</small>)}
      </> : <>
        <p className={batch.resolution.alert_level === "RED" ? "bad" : ""}>
          {safeText(company?.display_name)}　{bindings[batch.resolution.method]}
          {batch.resolution.alert_level === "RED" && " · 请复核归属"}</p>
        <div className="manifest-files grid">{documents.map(({ doc_id, parse }, i) => <div key={doc_id} className="row spread">
          <span className="row">{hasResult(parse.status) && <Check />}资料 {i+1} · {statusText(parse.status)} · {parse.page_count ?? 0} 页</span>
          {operator && !pendingTask(parse.status) && <Button disabled={rerun.pending || !!active} onClick={() => void rerun.run(async () => {
            await write("/documents/" + doc_id + "/parse-jobs", { route: "LOCAL", supersedes_task_id: parse.task_id });
            result.reload();
          })}>重新解析</Button>}
        </div>)}</div>
        {active && <Progress id={active.parse.task_id} done={result.reload} cancel={operator} />}
        {fill}
        {(message || rerun.message) && <p role="alert">{message || rerun.message}</p>}
        <Button className="primary" disabled={disabled || rerun.pending || !!active || !documents.some(d => hasResult(d.parse.status))}
          onClick={start}>按此批次填表<ArrowRight /></Button>
      </>}
    </div>
  </>;
}
