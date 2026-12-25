import { objectQuery } from "./domain";
import { ApiError, errorText } from "./api";
import { useEffect, useRef, useState, type ReactNode } from "react";
import { motion, type HTMLMotionProps } from "motion/react";
import { ChevronLeft, ChevronRight, X } from "lucide-react";

export const spring = { type: "spring", stiffness: 330, damping: 32 } as const;
export const rise = {
  initial: { opacity: 0, y: 14 },
  animate: { opacity: 1, y: 0 },
  exit: { opacity: 0, y: -8, transition: { duration: 0.13 } },
  transition: spring,
};

export function Button({ className = "", ...props }: HTMLMotionProps<"button">) {
  return <motion.button type="button" className={"btn " + className}
    whileTap={props.disabled ? {} : { scale: 0.96 }} transition={spring} {...props} />;
}

export function Stepper({ index, count, onChange, unit, loop = true }: {
  index: number; count: number; onChange: (index: number) => void; unit: string; loop?: boolean;
}) {
  return <div className="stepper">
    <Button title={"上一" + unit} disabled={!loop && index === 0} onClick={() => onChange((index + count - 1) % count)}><ChevronLeft /></Button>
    <span><b>{String(index + 1).padStart(2, "0")}</b> / {String(count).padStart(2, "0")}</span>
    <Button title={"下一" + unit} disabled={!loop && index === count - 1} onClick={() => onChange((index + 1) % count)}><ChevronRight /></Button>
  </div>;
}

export type DialogSize = "default" | "medium" | "wide" | "large" | "document";

export function Dialog({ title, close, children, wide = false, size }: {
  title: string; close: () => void; children: ReactNode; wide?: boolean; size?: DialogSize;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const node = dialog.current!;
    node.showModal();
    return () => node.close();
  }, []);
  const resolvedSize = size ?? (wide ? "wide" : "default");
  return <motion.dialog ref={dialog} aria-label={title} className={resolvedSize === "default" ? "" : resolvedSize}
    onCancel={event => { event.preventDefault(); close(); }}
    onClick={event => { if (event.target === event.currentTarget) close(); }}
    {...rise}>
    <div className="modal">
      <div className="row spread"><h2>{title}</h2>
        <Button className="round" title="关闭" onClick={close}><X /></Button>
      </div>
      {children}
    </div>
  </motion.dialog>;
}

export function useRequest(names?: Record<string, string>) {
  const [issues, setIssues] = useState<ApiError["issues"]>([]);
  const [conflict, setConflict] = useState(false);
  const [pending, setPending] = useState(false);
  const [message, setMessage] = useState("");
  async function run(request: () => Promise<void>) {
    if (pending) return;
    setPending(true);
    setConflict(false);
    setIssues([]);
    setMessage("");
    try {
      await request();
    } catch (error) {
      setConflict(error instanceof ApiError && error.status === 412);
      if (error instanceof ApiError) setIssues(error.issues);
      setMessage(errorText(error, names));
    } finally {
      setPending(false);
    }
  }
  return { conflict, issues, pending, message, setMessage, run };
}

export function percent(value?: number | null) {
  return value == null ? "暂无" : Number((value * 100).toFixed(2)) + "%";
}

export function displayValue(value: string | null) {
  return value === "N" ? "否" : value === "Y" ? "是" : value ?? "留空";
}

export function useData<T>(key: string, load: () => Promise<T>) {
  const [version, setVersion] = useState(0);
  const [result, setResult] = useState<{ key: string; data?: T; error?: string }>();
  const id = key + ":" + version;
  useEffect(() => {
    let active = true;
    // StrictMode's initial cleanup happens before the first microtask.
    void Promise.resolve().then(async () => {
      if (!active) return;
      try {
        const data = await load();
        if (active) setResult({ key: id, data });
      } catch (error) {
        if (active) setResult({ key: id, error: errorText(error) });
      }
    });
    return () => { active = false; };
  }, [id]);
  return { ...(result?.key === id && result), reload: () => setVersion(v => v + 1) };
}

export function Loading({ error, reload }: { error?: string; reload: () => void }) {
  return <div className="loading" role="status">{error
    ? <><p>{error}</p><Button className="light" onClick={reload}>重新读取</Button></>
    : <><i />正在调阅</>}</div>;
}

export function Switch({ label, checked, onChange, disabled }: {
  label: string; checked: boolean; onChange: (value: boolean) => void; disabled?: boolean;
}) {
  return <div className="row spread">{label}
    <Button role="switch" aria-label={label} aria-checked={checked} className="switch"
      disabled={disabled} onClick={() => onChange(!checked)}>
      <motion.i animate={{ x: checked ? 20 : 0 }} />
    </Button>
  </div>;
}

type TextBoxProps = React.InputHTMLAttributes<HTMLInputElement> & { label: string } & (
  { value: string; change: (value: string) => void } | { value?: never; change?: never }
);

export function TextBox({ label, value, change, ...props }: TextBoxProps) {
  return <label>{label}<input className="entry" value={value}
    onChange={change && (event => change(event.target.value))} {...props} /></label>;
}

export function Choice({ label, value, options, change, searchable = false }: {
  label: string; value: string; options: Record<string, string>; change: (value: string) => void; searchable?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  return <div className="choice">
    <Button className="line" aria-expanded={open} onClick={() => { setOpen(!open); setQuery(""); }}>
      <small>{label}</small><div>{options[value] ?? "请选择"}</div><ChevronRight />
    </Button>
    {open && <motion.div {...rise} className="options">
      {(searchable || Object.keys(options).length > 8) && <TextBox label="搜索" value={query} change={setQuery} />}
      {Object.entries(options).filter(([, name]) => name.toLowerCase().includes(query.toLowerCase())).map(([id,name]) =>
        <Button key={id} className="line" aria-pressed={id === value}
          onClick={() => { change(id); setOpen(false); }}>{name}</Button>)}
      {!Object.keys(options).length && <small>暂无可选项</small>}
    </motion.div>}
  </div>;
}

export function FilePicker({ label, accept, onPick, multiple = false, selection }: {
  label: string; accept: string; onPick: (files: File[]) => void; multiple?: boolean; selection?: File[];
}) {
  const ref = useRef<HTMLInputElement>(null);
  const [files, setFiles] = useState<File[]>([]);
  return <div>
    <input hidden type="file" ref={ref} accept={accept} multiple={multiple} onChange={event => {
      const next = Array.from(event.target.files ?? []);
      event.target.value = "";
      setFiles(next);
      onPick(next);
    }} />
    <Button className="light line" onClick={() => ref.current?.click()}>{label}<ChevronRight /></Button>
    {(selection ?? files).map((file,i) => <small key={i}>{safeText(file.name)}</small>)}
  </div>;
}

export function statusText(status: string) {
  const labels: Record<string, string> = {
    SUCCEEDED: "已完成", PARTIAL_SUCCESS: "部分完成", QUEUED: "排队中", RUNNING: "处理中",
    FAILED: "处理失败", CANCELLED: "已取消", DRAFT: "草稿", PUBLISHED: "已发布", RETIRED: "已停用",
    FROZEN: "已冻结", PASS: "已通过", FAIL: "未通过", INSUFFICIENT: "依据不足", NOT_APPLICABLE: "仅出报告",
  };
  return labels[status] ?? "待确认";
}
export function safeText(value?: string | null) {
  if (value && /^\s*(?:\{\s*"|\[\s*[{"\d])/.test(value)) return "结构化内容";
  return value?.replace(/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}/gi, "（编号已隐藏）") ?? "";
}

// Only the mounted page may update its selection during animated route transitions.
export function useSelection(view: string, values: Record<string, string | undefined>, ready = true) {
  const query = objectQuery(values);
  useEffect(() => {
    if (ready && location.pathname === "/" + view) {
      history.replaceState(null, "", "/" + view + (query ? "?" + query : ""));
    }
  }, [view, query, ready]);
}

export function Unavailable({ label, reset }: { label: string; reset: () => void }) {
  return <div className="loading">
    <p role="alert">所选{label}已失效或超出当前授权范围。</p>
    <Button className="light" onClick={reset}>返回可用列表</Button>
  </div>;
}
