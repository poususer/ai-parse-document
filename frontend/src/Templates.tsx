import { useEffect, useState } from "react";
import { AnimatePresence, motion } from "motion/react";
import { ArrowDown, Check, ChevronDown, ChevronRight, FileCheck2, GitBranch, Network, SlidersHorizontal } from "lucide-react";
import { digest, list, read, write } from "./api";
import { formatBusinessValue, selectedItem, type Mapping, type Rule, type Task, type Template, type TemplateDetail } from "./domain";
import { fieldName, pathName, standardPaths, templateName, transforms } from "./mapping";
import { Progress } from "./Tasks";
import { Unavailable, useSelection, Button, Choice, Dialog, FilePicker, Loading, Switch, TextBox, rise, statusText, useData, useRequest } from "./ui";

export function Templates({ admin, initial }: { admin: boolean; initial: string }) {
  const [id, setId] = useState(initial);
  const [panel, setPanel] = useState<"list" | "import" | null>(null);
  const [importId, setImportId] = useState("");
  const library = useData("templates", () => list<Template>(admin ? "/templates" : "/templates?status=PUBLISHED"));
  const current = selectedItem(library.data ?? [], id, t => t.template_id);
  useEffect(() => { if (!id && current) setId(current.template_id); }, [id, current]);
  useSelection("templates", { template_id: id || current?.template_id }, !!library.data);
  if (!library.data) return <Loading {...library} />;
  const all = library.data;
  if (!current && id && !importId) return <Unavailable label="模板" reset={() => setId("")} />;
  const family = all.filter(t => t.template_key === current?.template_key).sort((a,b) => a.version_no - b.version_no);
  const choose = (next: string) => { setId(next); setPanel(null); };
  const refresh = (next: string) => { choose(next); library.reload(); };
  return <>
    <header className="top">
      <div><Button title="模板列表" onClick={() => setPanel("list")}><h1>{current ? templateName(current) : "模板管理"}</h1><ChevronDown /></Button>
        <small>{current ? `${current.page_count ?? 0} 页 · ${current.field_count} 域 · ${statusText(current.status)}` : "暂无模板"}</small></div>
      <div className="row tools">
        <Button onClick={() => setPanel("list")}>全部模板</Button>
        {admin && <Button className="light" onClick={() => setPanel("import")}>导入模板</Button>}
      </div>
    </header>
    {importId ? <div className="loading"><Progress id={importId} cancel done={() => { setImportId(""); library.reload(); }} /></div> :
      current ? <Blueprint key={current.template_id} {...{ current, family, admin, choose, refresh }} />
        : <div className="loading">暂无可浏览的模板</div>}
    <AnimatePresence>
      {panel === "list" && <Dialog title="模板与版本" close={() => setPanel(null)}>
        <div className="scroll">{all.map(item => <Button key={item.template_id} className="line" aria-pressed={current === item}
          onClick={() => choose(item.template_id)}>
          <div>{templateName(item)}<small>{statusText(item.status)} · {item.created_at.slice(0,10)}</small></div><ChevronRight />
        </Button>)}</div>
        <Button className="light" onClick={() => { setPanel(null); library.reload(); }}>刷新清单</Button>
      </Dialog>}
      {admin && panel === "import" && <ImportTemplate close={() => setPanel(null)} created={(next, task) => {
        choose(next); setImportId(task);
      }} />}
    </AnimatePresence>
  </>;
}

function ImportTemplate({ close, created }: { close: () => void; created: (id: string, task: string) => void }) {
  const [file, setFile] = useState<File>();
  const [name, setName] = useState("");
  const { pending, message, run } = useRequest();
  return <Dialog title="导入空白表单" close={() => { if (!pending) close(); }}>
    <TextBox label="模板名称" value={name} change={setName} />
    <FilePicker accept=".pdf" label="选择空白 PDF" onPick={files => setFile(files[0])} />
    {message && <p role="alert">{message}</p>}
    <Button className="primary" disabled={pending || !file || !name.trim()} onClick={() => void run(async () => {
      const form = new FormData();
      form.append("template_key", name.trim());
      form.append("file", file!);
      form.append("sha256", await digest(file!));
      const result = await write<Task & Template>("/templates", form);
      created(result.template_id, result.task_id);
    })}>导入并解析</Button>
  </Dialog>;
}

function Blueprint({ current, family, choose, admin, refresh }: {
  current: Template; family: Template[]; choose: (id: string) => void; admin: boolean; refresh: (id: string) => void;
}) {
  const [focus, setFocus] = useState("");
  const [tab, setTab] = useState("");
  const [dialog, setDialog] = useState<"edit" | "publish" | null>(null);
  const path = "/templates/" + current.template_id;
  const record = useData(path, async () => {
    const { data: detail, etag } = await read<TemplateDetail>(path);
    const fields = await list<Mapping>(path + "/fields");
    return { detail, etag, fields };
  });
  const labels = Object.fromEntries((record.data?.fields ?? []).map((f,i) => [f.template_field_id, fieldName(f,i)]));
  const { pending, message, conflict, run, setMessage, issues } = useRequest(labels);
  if (!record.data) return <Loading {...record} />;
  const { detail, etag, fields } = record.data;
  const draft = detail.status === "DRAFT";
  const editable = admin && detail.mode === "ACROFORM" && (draft || detail.status === "PUBLISHED");
  const waiting = fields.filter(f => f.mapping_status !== "APPROVED");
  const defaults = fields.filter(f => f.default_rule);
  const filter = tab || (defaults.length ? "默认项" : waiting.length ? "待审校" : "全部");
  const shown = filter === "默认项" ? defaults : filter === "待审校" ? waiting : fields;
  const field = shown.find(f => f.template_field_id === focus) ?? shown[0];
  const rule = field?.default_rule;
  const name = (f: Mapping) => fieldName(f, fields.indexOf(f));
  const dismiss = () => { if (!pending) { setDialog(null); setMessage(""); } };
  const notice = message && <div className="grid"><p role="alert">{message}</p>
    {fields.filter(f => issues.some(e => e.ref_id === f.template_field_id)).map(f =>
      <Button key={f.template_field_id} className="light" onClick={() => {
        dismiss(); setTab("全部"); setFocus(f.template_field_id);
      }}>定位到第 {f.page} 页 · {name(f)}</Button>)}
    {conflict && <Button className="light" onClick={() => refresh(current.template_id)}>重新调阅最新版本</Button>}</div>;
  return <>
    <div className="stage secondary">
      <section className="desk">
        <div className="blueprint">
          <div className="row spread"><span className="row"><Network />映射路径</span>第 {current.version_no} 版</div>
          <motion.div className="diagram" key={field?.field_id ?? filter} {...rise}>
            {field ? <>
              <div className="origins">{field.field_paths.length ? field.field_paths.map((p,i) =>
                <span key={i}>{standardPaths[p] ?? name(field)}</span>) :
                <span>{field.parameters.ad_hoc ? "模板专属补抽" : "未映射"}</span>}</div>
              <div className="stem" />
              <div className="transform"><SlidersHorizontal />{transforms[field.transform_id ?? "identity"] ?? "规则转换"}</div>
              <div className="stem"><ArrowDown /></div>
              <div className="output">
                <small>第 {field.page} 页 · {field.required ? "必填" : "选填"}
                  {field.constraints.max_length && " · 最多 " + field.constraints.max_length + " 字符"}</small>
                <h2>{name(field)}</h2>
                {rule && <Switch label={"默认填入「" + formatBusinessValue(rule.value) + "」"} checked={rule.enabled}
                  disabled={!editable || !draft || pending} onChange={enabled => void run(async () => {
                    await write(path + "/fields/" + field.template_field_id, {
                      ...mappingBody(field), mapping_status: field.mapping_status, default_rule: { ...rule, enabled },
                    }, etag, "PATCH");
                    record.reload();
                  })} />}
              </div>
            </> : <p>本组暂无映射</p>}
          </motion.div>
          <div className="row spread"><span>{statusText(detail.status)}</span><span>{current.created_at?.slice(0,10)}</span></div>
        </div>
      </section>
      <section className="reading">
        <div className="row spread"><strong className="row subtitle"><GitBranch />版本演进</strong>
          {editable && draft && <Button className="dark" disabled={pending || !fields.length} onClick={() => setDialog("publish")}>
            <FileCheck2 />发布草稿</Button>}</div>
        <div className="versions">{family.map(t => <Button key={t.template_id} className="version" aria-pressed={t === current}
          disabled={pending} onClick={() => choose(t.template_id)}>
          第 {t.version_no} 版<small>{statusText(t.status)}</small>
        </Button>)}</div>
        <h2>映射审校</h2><p>{fields.length} 个表单域，{waiting.length} 项待审校。</p>
        <div className="segments">{["默认项","待审校","全部"].map(label => <Button key={label} aria-pressed={filter === label}
          onClick={() => { setTab(label); setFocus(""); }}>{label}</Button>)}</div>
        <motion.div key={filter} className="maplist" {...rise}>
          {shown.map(item => <Button className="line" key={item.template_field_id} aria-pressed={field === item}
            onClick={() => setFocus(item.template_field_id)}>
            <div>{name(item)}<small>第 {item.page} 页 · {item.default_rule ?
              item.default_rule.enabled ? "默认开启" : "默认关闭" : pathName(item.field_paths[0] ?? "")}</small></div>
            {item.mapping_status === "APPROVED" ? <Check /> : <span className="warn">待审</span>}<ChevronRight />
          </Button>)}
          {!shown.length && <p>暂无相应条目</p>}
        </motion.div>
        {editable && field && <Button className="primary" disabled={pending} onClick={() => setDialog("edit")}>
          {draft ? "编辑并确认映射" : "修订并派生草稿"}</Button>}
        {!dialog && notice}
      </section>
    </div>
    <AnimatePresence>
      {dialog === "publish" && editable && draft && <Dialog title="发布模板草稿" close={dismiss}>
        <p>将锁定第 {current.version_no} 版，共 {fields.length} 项映射，其中 {waiting.length} 项待审校。
          发布时系统将一并确认建议映射。</p>{notice}
        <Button className="primary" disabled={pending || !!message && conflict} onClick={() => void run(async () => {
          await write(path + "/publish", { rule_version: detail.rule_version }, etag);
          refresh(current.template_id);
        })}>确认发布</Button>
      </Dialog>}
      {dialog === "edit" && field && editable && <MappingEditor {...{ field, fields, draft, pending, notice }}
        title={name(field)} close={dismiss} save={body => void run(async () => {
          if (draft) {
            await write(path + "/fields/" + field.template_field_id, { ...body, mapping_status: "APPROVED" }, etag, "PATCH");
            setDialog(null);
            record.reload();
          } else {
            const created = await write<Template>(path + "/corrections", { ...body, template_field_id: field.template_field_id }, etag);
            refresh(created.template_id);
          }
        })} />}
    </AnimatePresence>
  </>;
}

function mappingBody(field: Mapping) {
  return { field_paths: field.field_paths, transform_id: field.transform_id ?? "identity", parameters: field.parameters,
    required: field.required, default_rule: field.default_rule };
}

function MappingEditor({ field, fields, title, save, close, draft, pending, notice }: {
  field: Mapping; fields: Mapping[]; title: string; save: (body: object) => void; close: () => void;
  draft: boolean; pending: boolean; notice: React.ReactNode;
}) {
  const [body, setBody] = useState(mappingBody(field));
  const [reason, setReason] = useState("");
  const choices = { ...standardPaths };
  fields.forEach((f,i) => f.field_paths.forEach(p => { choices[p] ??= fieldName(f,i); }));
  const paths = body.field_paths;
  const rule = body.default_rule;
  const update = (next: string[]) => setBody({ ...body, field_paths: next, default_rule: null });
  const changeRule = (value: Rule | null) => setBody({ ...body, default_rule: value });
  return <Dialog title={title} close={close}>
    {field.parameters.ad_hoc ? <p>模板专属补抽</p> : <>
      {paths.map((p,i) => <div key={i} className="grid">
        <Choice label={"来源 " + (i+1)} options={choices} value={p}
          change={next => { if (p !== next) update(paths.map((v,j) => i === j ? next : v)); }} />
        {paths.length > 1 && <Button onClick={() => update(paths.filter((_,j) => j !== i))}>移除此来源</Button>}
      </div>)}
      <Button className="light" onClick={() => update([...paths,""])}>添加档案来源</Button>
    </>}
    <Choice label="转换方式" options={transforms} value={body.transform_id}
      change={transform_id => setBody({ ...body, transform_id })} />
    <Switch label="必填" checked={body.required} onChange={required => setBody({ ...body, required })} />
    {paths.length > 0 && paths.every(p => p.startsWith("compliance.")) && <>
      <Switch label="启用合规默认值" checked={!!rule?.enabled} onChange={enabled => changeRule(rule ? { ...rule, enabled } :
        { enabled, value: "N", rule_id: "default." + field.field_id, rule_version: "defaults@1",
          conditions: { forbid_if_paths_truthy: paths } })} />
      {rule && <TextBox label="默认填入值" value={rule.value} change={value => changeRule({ ...rule, value })} />}
    </>}
    {!draft && <TextBox label="修订理由" value={reason} change={setReason} />}
    {notice}
    <Button className="primary" disabled={pending || (!draft && !reason.trim()) || paths.includes("") ||
      (!field.parameters.ad_hoc && !paths.length) || (rule?.enabled && !rule.value.trim())}
      onClick={() => save(draft ? body : { ...body, reason: reason.trim() })}>
      {draft ? "保存并确认映射" : "创建修订草稿"}</Button>
  </Dialog>;
}
