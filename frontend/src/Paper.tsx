import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { AnimatePresence, motion, useReducedMotion } from "motion/react";
import { request } from "./api";
import { formatBusinessValue, type Located, type Sheet } from "./domain";
import { Button, spring } from "./ui";

export function Folder() {
  return <div className="folder" aria-hidden="true">
    <div className="tab" />
    <svg className="waves" viewBox="0 0 500 600" preserveAspectRatio="none">
      {Array.from({ length: 58 }, (_, index) => <path key={index}
        d={`M -20 ${510 - index * 5} C 100 ${530 + index * 4} 34 ${150 + index * 9} 520 ${200 + index * 10}`} />)}
    </svg>
    <span>溯页　 /　 DOCUMENTS</span>
    <i />
  </div>;
}

export function Clip() {
  return <svg className="clip" viewBox="0 0 45 110" fill="none" aria-hidden="true">
    <defs>
      <linearGradient id="folio-metal" x1="0" x2="0.3" y1="0" y2="1">
        {["#8d9aab", "#fbfcff", "#8691a3", "#e9f4ff", "#77818d", "#fff", "#9aa3aa"].map((color, index) =>
          <stop key={index} offset={index / 6} stopColor={color} />)}
      </linearGradient>
    </defs>
    <path d="M5 28V21a17 17 0 0 1 34 0v62a13.5 13.5 0 0 1-27 0V33a9 9 0 0 1 18 0v42"
      stroke="url(#folio-metal)" strokeWidth="4.4" strokeLinecap="round" />
  </svg>;
}


function Raster({ path, title }: { path: string; title: string }) {
  const [url, setUrl] = useState("");
  const [failed, setFailed] = useState(false);
  const [retry, setRetry] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    let objectUrl = "";
    void request(path, { signal: controller.signal }).then(response => response.blob()).then(blob => {
      if (controller.signal.aborted) return;
      objectUrl = URL.createObjectURL(blob);
      setUrl(objectUrl);
    }).catch(() => { if (!controller.signal.aborted) setFailed(true); });
    return () => {
      controller.abort();
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [path, retry]);
  if (failed) return <Button className="light retry" onClick={() => {
    setFailed(false); setUrl(""); setRetry(retry + 1);
  }}>重新加载此页</Button>;
  return url ? <img src={url} alt={title} draggable={false} onError={() => setFailed(true)} />
    : <div className="loading">正在调阅水印页</div>;
}

export function Page({ path, sheet, fields = [], active, select, bbox }: {
  path: string; sheet: Sheet; fields?: Located[]; active?: Located;
  select?: (field: Located) => void; bbox?: number[];
}) {
  const rect = active?.pct_rect;
  return <div className="paper" style={{ aspectRatio: sheet.width / sheet.height }}>
    <AnimatePresence initial={false}>
      <motion.div className="leaf" key={path + sheet.page}
        initial={{ opacity: 0, rotate: 3, x: 28 }} animate={{ opacity: 1, rotate: 0, x: 0 }}
        exit={{ opacity: 0, rotate: -6, x: -45 }} transition={{ ...spring, stiffness: 220 }}>
        <Raster path={`${path}/preview/pages/${sheet.page}`} title={`水印预览，第 ${sheet.page} 页`} />
        {bbox?.length === 4 && <span className="source-box" style={{
          left: bbox[0]! * 100 + "%", top: bbox[1]! * 100 + "%",
          width: (bbox[2]! - bbox[0]!) * 100 + "%", height: (bbox[3]! - bbox[1]!) * 100 + "%",
        }} />}
        {select && fields.map((field, i) => {
          if (!field.pct_rect || field.page !== sheet.page) return null;
          const { xPct, yPct, wPct, hPct } = field.pct_rect;
          return <Button key={i} style={{ left: xPct+"%", top: yPct+"%", width: wPct+"%", height: hPct+"%" }}
            title={field.name} aria-pressed={field === active} onClick={() => select(field)}
            className={"hit " + (field.alert_level === "RED" ? "danger" : field.output_value ? "" : "empty")} />;
        })}
      </motion.div>
    </AnimatePresence>
    {active && rect && <motion.div className={"lens" + (active.alert_level === "RED" ? " alarm" : "")}
      initial={false} animate={{ top: rect.yPct + rect.hPct / 2 + "%" }}
      transition={{ ...spring, stiffness: 195, damping: 25 }}>
      <motion.strong key={active.field_id} initial={{ opacity: 0 }} animate={{ opacity: 1 }}>
        {active.output_value != null
          ? formatBusinessValue(active.output_value)
          : active.mapping?.default_rule?.enabled ? "待校验默认值" : "暂无依据 · 已留空"}
      </motion.strong><span />
    </motion.div>}
  </div>;
}

type Link = { start: number; top: number; end: number; bottom: number; warning: boolean };

export function Traces({ active, tracing }: { active: Located; tracing: number | null }) {
  const [paths, setPaths] = useState<Link[]>([]);
  const svg = useRef<SVGSVGElement>(null);
  const reduced = useReducedMotion();
  useLayoutEffect(() => {
    const root = svg.current!.parentElement!;
    const paper = root.querySelector(".paper")!;
    const targets = root.querySelectorAll<HTMLElement>("[data-trace]");
    const read = () => {
      if (!svg.current) return;
      const origin = svg.current!.getBoundingClientRect();
      const sheet = paper.getBoundingClientRect();
      const start = sheet.right - origin.left;
      const top = sheet.top - origin.top + sheet.height * (active.pct_rect!.yPct + active.pct_rect!.hPct / 2) / 100;
      setPaths(Array.from(targets, target => {
        const box = target.getBoundingClientRect();
        return { start, top, end: box.left - origin.left, bottom: box.top - origin.top + box.height / 2,
          warning: target.dataset.trace === "warn" };
      }));
    };
    const observer = new ResizeObserver(read);
    observer.observe(root);
    observer.observe(paper);
    targets.forEach(target => observer.observe(target));
    read();
    return () => observer.disconnect();
  }, [active]);
  return <svg ref={svg} className="traces" aria-hidden="true">
    {paths.map(({ start, top, end, bottom, warning }, index) => {
      const gap = end - start;
      const curve = `M ${start} ${top} C ${start + gap * 0.55} ${top} ${end - gap * 0.56} ${bottom} ${end} ${bottom}`;
      const color = warning ? "#e77c2a" : "#315fff";
      return <motion.g key={index} animate={{ opacity: tracing == null || tracing === index ? 1 : 0.2 }}>
        <motion.path stroke={color} fill="none"
          initial={{ d: curve, pathLength: 0, strokeWidth: 1.6 }}
          animate={{ d: curve, pathLength: 1, strokeWidth: tracing === index ? 3 : 1.6 }}
          transition={{ ...spring, stiffness: 195, damping: 25, pathLength: { duration: 0.66, delay: index * 0.08 } }}
          opacity={warning ? 0.74 : 0.66} />
        {!reduced && <circle r="3" fill={color} key={curve}>
          <animateMotion dur="2.8s" begin={-index * 0.66 + "s"} path={curve} repeatCount="indefinite" />
        </circle>}
        <motion.circle animate={{ cx: end, cy: bottom }} initial={false} r="4" fill="white" strokeWidth="2" stroke={color} />
      </motion.g>;
    })}
  </svg>;
}
