import { useEffect, useState } from "react";
import { AnimatePresence, motion } from "motion/react";
import { ArrowRight, Check, RefreshCw, StopCircle } from "lucide-react";
import { ApiError, get, list, read, request, write, type User } from "./api";
import { hasResult, taskDestination, objectQuery, type Company, latestSnapshot, pendingTask, progressUpdate, taskPosition, type Snapshot, type Task } from "./domain";
import { Button, Choice, Dialog, TextBox, Unavailable, useSelection, safeText, Loading, Stepper, rise, spring, statusText, useData, useRequest } from "./ui";

async function watch(id: string, signal: AbortSignal, notify: (task: Snapshot) => void) {
  const path = "/tasks/" + id;
  let attempts = 0;
  const snapshot = async () => (await read<Snapshot>(path, { signal })).data;
  while (!signal.aborted) {
    try {
      let task = await snapshot();
      if (signal.aborted) return;
      notify(task);
      if (!pendingTask(task.status)) return;

      if (attempts < 3) {
        const controller = new AbortController();
        let timer = window.setTimeout(() => controller.abort(), 45000);
        try {
          const res = await request(path + "/events", {
            headers: { Accept: "text/event-stream", "Last-Event-ID": task.last_event_id },
            signal: AbortSignal.any([signal, controller.signal]),
          });
          const reader = res.body?.pipeThrough(new TextDecoderStream()).getReader();
          if (!reader) {
            notify(await snapshot());
            return;
          }
          let buffer = "";
          while (true) {
            const { done, value } = await reader.read();
            if (done) break;
            clearTimeout(timer);
            timer = window.setTimeout(() => controller.abort(), 45000);
            buffer += value;
            const frames = buffer.replaceAll("\r\n","\n").split("\n\n");
            buffer = frames.pop()!;
            for (const frame of frames) {
              const update = progressUpdate(frame, task);
              if (!update) continue;
              if (!pendingTask(update.status)) {
                notify(await snapshot());
                return;
              }
              task = update;
              notify(task);
            }
          }
        } finally {
          clearTimeout(timer);
          controller.abort();
        }
      }
    } catch (error) {
      if (error instanceof ApiError && [401,403,404].includes(error.status)) throw error;
    }
    attempts++;
    if (signal.aborted) return;
    const delay = attempts < 3 ? attempts * 3000 : Math.min(10000, 2000 * (attempts - 2));
    await new Promise(resolve => setTimeout(resolve, delay));
  }
}

export function Progress({ id, done, cancel = false }: { id: string; done: () => void; cancel?: boolean }) {
  const [task, setTask] = useState<Task>();
  const [failed, setFailed] = useState(false);
  const { pending, run, message } = useRequest();
  useEffect(() => {
    setTask(undefined);
    setFailed(false);
    const controller = new AbortController();
    void watch(id, controller.signal, current => {
      if (controller.signal.aborted) return;
      setTask(current);
      if (!pendingTask(current.status)) done();
    }).catch(() => { if (!controller.signal.aborted) setFailed(true); });
    return () => controller.abort();
  }, [id]);
  return <div className="grid">
    <p role="status">{failed ? "无法读取进度，请重新核对身份。" : task ?
      `${statusText(task.status)} · ${task.completed_units} / ${task.total_units}${task.cancel_requested ? " · 已申请取消" : ""}` : "正在查询进度"}</p>
    {cancel && task && pendingTask(task.status) && !task.cancel_requested && <Button className="light" disabled={pending}
      onClick={() => void run(async () => {
        await write("/tasks/" + id + "/cancel", { reason: "USER_REQUEST" });
        const next = await get<Task>("/tasks/" + id);
        setTask(next);
        if (!pendingTask(next.status)) done();
      })}>取消我的任务</Button>}
    {message && <p role="alert">{message}</p>}
  </div>;
}

const kinds = { PARSE: "资料解析", FILL: "智能填表", TEMPLATE_IMPORT: "模板导入", PARSER_EVAL: "解析基准", LLM_EVAL: "模型评测" };
const stageLabels: Record<string, string> = {
  VALIDATE: "校验", PARSE: "解析", CLASSIFY: "分类", INSPECT: "检查", EXTRACT: "提取", FUSE: "融合",
  MAP: "映射", RENDER: "写入", VERIFY: "核验", STORE: "存档", SCORE: "评分", REPORT: "报告",
};
interface CenterProps {
  user: User;
  openFill: (id: string) => void;
  openRun: (id: string, model: boolean) => void;
  templates: (id: string) => void;
  intake: (id: string) => void;
  initial: URLSearchParams;
}
interface Filters { kind: string; status: string; company_id: string; keyword: string }
const empty: Filters = { kind: "", status: "", company_id: "", keyword: "" };

export function Tasks(props: CenterProps) {
  const [filters, setFilters] = useState<Filters>({ ...empty, company_id: props.initial.get("company_id") ?? "" });
  const [selected, setSelected] = useState(props.initial.get("task_id") ?? "");
  const [draft, setDraft] = useState<Filters>();
  const { kind, status, company_id, keyword } = filters;
  const query = objectQuery({ kind, status, company_id });
  const path = "/tasks" + (query ? "?" + query : "");
  const library = useData(path, async () => {
    const [tasks, companies] = await Promise.all([list<Snapshot>(path), list<Company>("/companies")]);
    return { tasks, companies: Object.fromEntries(companies.map(c => [c.company_id, safeText(c.display_name)])) };
  });
  const apply = (next: Filters) => { setFilters(next); setDraft(undefined); setSelected(""); };
  if (!library.data) return <Loading {...library} />;
  const { tasks, companies } = library.data;
  if (company_id && !companies[company_id]) return <Unavailable label="公司" reset={() => apply(empty)} />;
  const filtered = !!(kind || status || company_id || keyword);
  return <>
    <Center key={path + keyword} {...props} {...{ selected, setSelected, filters, path, companies, tasks, filtered }}
      edit={() => setDraft(filters)} reload={library.reload} />
    <AnimatePresence>{draft && <Dialog title="筛选任务" close={() => setDraft(undefined)}>
      <Choice label="业务类型" options={{ "": "所有类型", ...kinds }} value={draft.kind}
        change={kind => setDraft({ ...draft, kind })} />
      <Choice label="任务状态" value={draft.status} change={status => setDraft({ ...draft, status })}
        options={{ "": "所有状态", QUEUED: "排队中", RUNNING: "处理中", SUCCEEDED: "已完成",
          PARTIAL_SUCCESS: "部分完成", FAILED: "处理失败", CANCELLED: "已取消" }} />
      <Choice label="公司" value={draft.company_id} options={{ "": "所有公司", ...companies }}
        change={company_id => setDraft({ ...draft, company_id })} />
      <TextBox label="关键词" placeholder="公司、类型、阶段、状态或日期" value={draft.keyword}
        change={keyword => setDraft({ ...draft, keyword })} />
      <Button className="primary" onClick={() => apply(draft)}>应用筛选</Button>
      <Button onClick={() => apply(empty)}>清除筛选</Button>
    </Dialog>}</AnimatePresence>
  </>;
}

function Center({ user, openFill, openRun, templates, intake, tasks: initial, reload, path, filters, companies,
  selected, setSelected, edit, filtered }: CenterProps & {
  tasks: Snapshot[]; reload: () => void; path: string; filters: Filters; companies: Record<string,string>;
  selected: string; setSelected: (id: string) => void; edit: () => void; filtered: boolean;
}) {
  const [rows, setTasks] = useState(initial);
  const [failed, setFailed] = useState(false);
  const { pending, message, run, setMessage } = useRequest();
  const keyword = filters.keyword.trim().toLowerCase();
  const tasks = rows.filter(t => (!filters.status || t.status === filters.status) &&
    [companies[t.company_id ?? ""], kinds[t.kind], stageLabels[t.stage], statusText(t.status), t.created_at]
      .join(" ").toLowerCase().includes(keyword));
  const live = tasks.filter(t => pendingTask(t.status));
  const chosen = tasks.find(t => t.task_id === selected);
  const [running, setActive] = useState(chosen ? pendingTask(chosen.status) : live.length > 0);
  const active = chosen ? pendingTask(chosen.status) : running;
  const group = active ? live : tasks.filter(t => !pendingTask(t.status));
  const current = selected ? chosen : group[0];
  const id = current?.task_id;
  useSelection("tasks", { task_id: selected || id, company_id: filters.company_id });
  const observe = (next: Snapshot) => {
    setTasks(before => before.map(t => t.task_id === next.task_id ? latestSnapshot(t, next) : t));
  };
  useEffect(() => {
    if (!id || !active) return;
    const controller = new AbortController();
    setSelected(id);
    void watch(id, controller.signal, next => {
      if (!controller.signal.aborted) observe(next);
    }).catch(() => { if (!controller.signal.aborted) setFailed(true); });
    return () => controller.abort();
  }, [id, active]);
  useEffect(() => {
    // Keep the empty active tab up to date when a job starts on another device.
    if (!active && !live.length) return;
    let closed = false;
    let timer: number;
    async function sync() {
      try {
        const all = await list<Snapshot>(path);
        if (closed) return;
        setTasks(before => {
          const known = new Map(before.map(t => [t.task_id, t]));
          return all.map(t => latestSnapshot(known.get(t.task_id) ?? t, t));
        });
        setFailed(false);
      } catch { if (!closed) setFailed(true); }
      if (!closed) timer = window.setTimeout(sync, 8000);
    }
    timer = window.setTimeout(sync, 8000);
    return () => { closed = true; clearTimeout(timer); };
  }, [active, live.length > 0, path]);
  if (selected && !chosen) return <Unavailable label="任务（或已移出筛选结果）" reset={() => setSelected("")} />;
  const pick = (next: string) => { setSelected(next); setMessage(""); };
  const resource = current && taskDestination(current);
  const target = resource && {
    FILL: ["前往填表", () => openFill(resource)],
    PARSE: ["前往收件", () => intake(resource)],
    TEMPLATE_IMPORT: ["查看模板", () => templates(resource)],
    PARSER_EVAL: ["查看解析评测", () => openRun(resource, false)],
    LLM_EVAL: ["查看模型评测", () => openRun(resource, true)],
  } as const;
  const destination = current && target && target[current.kind];
  const canCancel = current && (["FILL","PARSE"].includes(current.kind) ? user.roles.includes("OPERATOR") : user.roles.includes("ADMIN"));
  const index = current ? group.indexOf(current) : 0;
  const first = Math.floor(index / 4) * 4;
  return <>
    <header className="top">
      <div><h1>任务中心</h1><small>{live.length ? live.length + " 项正在流转" : "当前无进行中的任务"}</small></div>
      <div className="row tools">
        <Button className="light" disabled={pending} onClick={edit}>{filtered ? "修改筛选" : "筛选任务"}</Button>
        <Button disabled={pending} onClick={reload}><RefreshCw />刷新</Button></div>
    </header>
    <section className="dispatch">
      <div className="row spread wrap">
        <div className="segments">{[true, false].map(running =>
          <Button key={String(running)} disabled={pending} aria-pressed={running === active}
            onClick={() => { setActive(running); pick(tasks.find(t => pendingTask(t.status) === running)?.task_id ?? ""); }}>
            {running ? "进行中" : "已结束"}　{running ? live.length : tasks.length - live.length}
          </Button>)}</div>
        {group.length > 1 && <Stepper index={index} count={group.length} unit="项任务" onChange={i => pick(group[i]!.task_id)} />}
      </div>
      <AnimatePresence mode="wait">
        {current ? <motion.div key={id} {...rise} className="signal">
          <div className="row spread wrap">
            <div><small>任务 {tasks.length - tasks.indexOf(current)}　/　{current.cancel_requested && active ? "已申请取消" : statusText(current.status)}</small>
              <h2>{kinds[current.kind]}</h2>
              <small>{companies[current.company_id ?? ""]}　{new Date(current.created_at).toLocaleString("zh-CN")}</small></div>
            <div className="counter" role="status"><small>已处理单元</small>
              <motion.strong key={current.completed_units} {...rise}>{current.completed_units}</motion.strong> / {current.total_units}</div>
          </div>
          <Rail task={current} />
          <div className="row spread wrap">
            <span className={current.status === "FAILED" ? "bad" : current.status === "PARTIAL_SUCCESS" ? "warn" : ""}>
              {current.status === "PARTIAL_SUCCESS" ? "部分完成，请核对结果" : statusText(current.status)}
              {" · "}{stageLabels[current.stage]}</span>
            <div className="row wrap">
              {active && canCancel && !current.cancel_requested && <Button disabled={pending} onClick={() => void run(async () => {
                observe(await write<Snapshot>("/tasks/" + current.task_id + "/cancel", { reason: "USER_REQUEST" }));
              })}><StopCircle />取消我的任务</Button>}
              {!destination && <small role="alert">关联对象已失效或无法访问</small>}
              {destination && <Button className="primary" onClick={destination[1]}>{destination[0]}<ArrowRight /></Button>}
            </div>
          </div>
        </motion.div> : <motion.div key="empty" className="signal loading" {...rise}>暂无{active ? "进行中" : "已结束"}的任务</motion.div>}
      </AnimatePresence>
      {(failed || message) && <p role="alert">{message || "进度同步中断，请刷新。"}</p>}
      <div className="tickets">
        {group.slice(first, first + 4).map((t, i) => <Button key={t.task_id} onClick={() => pick(t.task_id)}
          aria-pressed={current === t} initial={{ opacity: 0, y: 18 }} animate={{ opacity: 1, y: 0 }}
          transition={{ ...spring, delay: i * .05 }} whileHover={{ y: -5 }}>
          <small>任务 {tasks.length - tasks.indexOf(t)} · {statusText(t.status)}</small>
          <strong>{kinds[t.kind]}</strong>
          <span><motion.i animate={{ scaleX: taskPosition(t).position }} /></span>
        </Button>)}
      </div>
    </section>
  </>;
}

function Rail({ task }: { task: Snapshot }) {
  const { index, position, stages } = taskPosition(task);
  return <div className="stage-rail">
    <motion.div className="length" initial={{ scaleX: 0 }} animate={{ scaleX: position }} />
    <motion.div className="runner" initial={{ left: 0 }} animate={{ left: position * 100 + "%" }}
      transition={{ type: "spring", stiffness: 95, damping: 19 }} />
    {stages.map((stage, i) => <motion.div className="stop" key={stage} aria-current={index === i ? "step" : undefined}
      initial={{ y: 10, opacity: 0 }} animate={{ y: 0, opacity: 1 }} transition={{ ...spring, delay: i * .055 }}>
      <i className={i < index || hasResult(task.status) ? "passed" : ""}>
        {(i < index || hasResult(task.status)) && <Check />}
      </i><span>{stageLabels[stage]}</span>
    </motion.div>)}
  </div>;
}
