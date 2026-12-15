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

export function Stepper({ index, count, onChange, unit }: {
  index: number; count: number; onChange: (index: number) => void; unit: string;
}) {
  return <div className="stepper">
    <Button title={"上一" + unit} onClick={() => onChange((index + count - 1) % count)}><ChevronLeft /></Button>
    <span><b>{String(index + 1).padStart(2, "0")}</b> / {String(count).padStart(2, "0")}</span>
    <Button title={"下一" + unit} onClick={() => onChange((index + 1) % count)}><ChevronRight /></Button>
  </div>;
}

export function Dialog({ title, close, children, wide = false }: {
  title: string; close: () => void; children: ReactNode; wide?: boolean;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const node = dialog.current!;
    node.showModal();
    return () => node.close();
  }, []);
  return <motion.dialog ref={dialog} aria-label={title} className={wide ? "wide" : ""}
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

export function useRequest() {
  const [pending, setPending] = useState(false);
  const [message, setMessage] = useState("");
  async function run(request: () => Promise<void>) {
    if (pending) return;
    setPending(true);
    setMessage("");
    try {
      await request();
    } catch {
      setMessage("操作未完成，请检查连接与权限后重试。");
    } finally {
      setPending(false);
    }
  }
  return { pending, message, setMessage, run };
}

export function percent(value?: number | null) {
  return value == null ? "暂无" : Number((value * 100).toFixed(2)) + "%";
}

export function displayValue(value: string | null) {
  return value === "N" ? "否" : value === "Y" ? "是" : value ?? "留空";
}

const labels: Record<string, string> = {
  a001: "申请服务类型", a004: "申请保额（美元）", a006: "期望生效日期",
  b001: "公司法定名称", b003: "公司类型", b006: "注册成立日期", b007: "已经营年数",
  b010: "公司联邦税号", b011: "海关进口商编码", b017: "实际街道地址", b019: "公司所在城市",
  b023: "非居民进口商", c003: "联系人邮箱", c006: "授权签字人", c010: "股东持股与住址",
  d028: "报关行及申报编码", e001: "是否涉及递延消费税", f001: "既往担保是否被拒或撤销",
  j002: "是否提供税号证明",
};

export function fieldName(field: { field_id: string }) {
  return labels[field.field_id] ?? "其他申请信息";
}
