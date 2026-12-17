import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { AnimatePresence, motion, useReducedMotion } from "motion/react";
import { request } from "./api";
import {
  clampTraceAnchor, clampZoomScale, formatBusinessValue, previewDpi, zoomScaleForPreset,
  type Located, type Sheet, type ZoomMode, type ZoomPreset,
} from "./domain";
import { Button, spring } from "./ui";

const MAX_RASTER_CACHE = 24;
const rasterCache = new Map<string, string>();
const inflightRasters = new Map<string, Promise<string>>();
const activeRefs = new Map<string, number>();
const pendingRevoke = new Set<string>();
let cacheVersion = 0;

function retainUrl(url: string) {
  if (!url) return;
  activeRefs.set(url, (activeRefs.get(url) ?? 0) + 1);
}

function releaseUrl(url: string) {
  if (!url) return;
  const next = (activeRefs.get(url) ?? 0) - 1;
  if (next > 0) {
    activeRefs.set(url, next);
    return;
  }
  activeRefs.delete(url);
  if (pendingRevoke.has(url)) {
    pendingRevoke.delete(url);
    URL.revokeObjectURL(url);
  }
}

function retireUrl(url: string) {
  if ((activeRefs.get(url) ?? 0) > 0) pendingRevoke.add(url);
  else URL.revokeObjectURL(url);
}

function clearRasterCache() {
  cacheVersion += 1;
  inflightRasters.clear();
  for (const [key, url] of rasterCache) {
    rasterCache.delete(key);
    retireUrl(url);
  }
}

if (typeof window !== "undefined") {
  window.addEventListener("signed-out", clearRasterCache);
}

function getCachedRaster(path: string) {
  const hit = rasterCache.get(path);
  if (!hit) return "";
  rasterCache.delete(path);
  rasterCache.set(path, hit);
  return hit;
}

function loadRaster(path: string) {
  const hit = getCachedRaster(path);
  if (hit) return Promise.resolve(hit);
  const existing = inflightRasters.get(path);
  if (existing) return existing;
  const version = cacheVersion;
  const promise = request(path)
    .then(response => response.blob())
    .then(blob => {
      const objectUrl = URL.createObjectURL(blob);
      if (version !== cacheVersion) {
        URL.revokeObjectURL(objectUrl);
        throw new DOMException("Aborted", "AbortError");
      }
      rasterCache.set(path, objectUrl);
      while (rasterCache.size > MAX_RASTER_CACHE) {
        const oldest = rasterCache.entries().next().value;
        if (!oldest) break;
        rasterCache.delete(oldest[0]);
        retireUrl(oldest[1]);
      }
      return objectUrl;
    })
    .finally(() => {
      if (inflightRasters.get(path) === promise) inflightRasters.delete(path);
    });
  inflightRasters.set(path, promise);
  return promise;
}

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

function Raster({ path, title, fallbackUrl, onReady }: {
  path: string; title: string; fallbackUrl?: string; onReady?: (url: string) => void;
}) {
  const [loaded, setLoaded] = useState<{ path: string; url: string }>(() => {
    const cached = getCachedRaster(path);
    return { path: cached ? path : "", url: cached };
  });
  const [failed, setFailed] = useState(false);
  const [retry, setRetry] = useState(0);

  useEffect(() => {
    const url = loaded.url;
    if (!url) return;
    retainUrl(url);
    return () => releaseUrl(url);
  }, [loaded.url]);

  useEffect(() => {
    const url = fallbackUrl ?? "";
    if (!url) return;
    retainUrl(url);
    return () => releaseUrl(url);
  }, [fallbackUrl]);

  useEffect(() => {
    let active = true;
    const cached = getCachedRaster(path);
    if (cached) {
      setFailed(false);
      setLoaded({ path, url: cached });
      onReady?.(cached);
      return;
    }
    setFailed(false);
    void loadRaster(path).then(objectUrl => {
      if (!active) return;
      setLoaded({ path, url: objectUrl });
      onReady?.(objectUrl);
    }).catch(() => {
      if (active) setFailed(true);
    });
    return () => { active = false; };
  }, [path, retry, onReady]);

  const isExact = loaded.path === path && !!loaded.url;
  const displayUrl = loaded.url || fallbackUrl || "";
  const isCrossPageFallback = !loaded.url && !!fallbackUrl;

  if (failed && !displayUrl) {
    return <Button className="light retry" onClick={() => {
      setFailed(false); setRetry(r => r + 1);
    }}>重新加载此页</Button>;
  }
  if (!displayUrl) return <div className="loading">正在调阅水印页</div>;

  return <>
    <img src={displayUrl} alt={title} draggable={false}
      className={isCrossPageFallback ? "is-placeholder" : undefined}
      onError={() => setFailed(true)} />
    {failed ? <Button className="light raster-retry" onClick={() => {
      setFailed(false); setRetry(r => r + 1);
    }}>刷新高清页</Button>
      : !isExact && <span className="raster-status" role="status">
        {isCrossPageFallback ? "正在调阅" : "高清刷新中"}
      </span>}
  </>;
}

export function Page({ path, sheet, fields = [], active, select, bbox, dpi = 240 }: {
  path: string; sheet: Sheet; fields?: Located[]; active?: Located;
  select?: (field: Located) => void; bbox?: number[]; dpi?: 240 | 300;
}) {
  const rect = active?.pct_rect;
  const [lastDoc, setLastDoc] = useState<{ path: string; url: string }>({ path: "", url: "" });
  const fallbackUrl = lastDoc.path === path ? lastDoc.url : "";
  const handleReady = useCallback((url: string) => {
    setLastDoc({ path, url });
  }, [path]);

  return <div className="paper" style={{ aspectRatio: sheet.width / sheet.height }}>
    <AnimatePresence initial={false}>
      <motion.div className="leaf" key={path + ":" + sheet.page}
        initial={{ opacity: 0, rotate: 3, x: 28 }} animate={{ opacity: 1, rotate: 0, x: 0 }}
        exit={{ opacity: 0, rotate: -6, x: -45 }} transition={{ ...spring, stiffness: 220 }}>
        <Raster
          path={`${path}/preview/pages/${sheet.page}?dpi=${dpi}`}
          title={`水印预览，第 ${sheet.page} 页`}
          fallbackUrl={fallbackUrl}
          onReady={handleReady}
        />
        {bbox?.length === 4 && <span className="source-box" style={{
          left: bbox[0]! * 100 + "%", top: bbox[1]! * 100 + "%",
          width: (bbox[2]! - bbox[0]!) * 100 + "%", height: (bbox[3]! - bbox[1]!) * 100 + "%",
        }} />}
        {select && fields.map((field, i) => {
          if (!field.pct_rect || field.page !== sheet.page) return null;
          const { xPct, yPct, wPct, hPct } = field.pct_rect;
          return <Button key={field.field_id || i} style={{ left: xPct + "%", top: yPct + "%", width: wPct + "%", height: hPct + "%" }}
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

export const ZOOM_PRESETS: [ZoomPreset, string][] = [
  ["fit-page", "整页"],
  ["fit-width", "适宽"],
  ["125", "125%"],
  ["150", "150%"],
  ["200", "200%"],
];

export function useSheetViewport(
  sheet?: Sheet,
  options?: { initialPreset?: ZoomPreset; expanded?: boolean; fullscreen?: boolean },
) {
  const viewportRef = useRef<HTMLDivElement>(null);
  const [zoomMode, setZoomMode] = useState<ZoomMode>(options?.initialPreset ?? "fit-width");
  const [customScale, setCustomScale] = useState(1);
  const [viewportSize, setViewportSize] = useState({ width: 0, height: 0 });
  const [dragging, setDragging] = useState(false);
  const [pannable, setPannable] = useState(false);
  const currentScaleRef = useRef(1);
  const wheelAnchorRef = useRef<{ fx: number; fy: number; clientX: number; clientY: number } | null>(null);
  const suppressClickRef = useRef(false);

  const measureViewport = useCallback(() => {
    const vp = viewportRef.current;
    if (!vp) return;
    const cs = getComputedStyle(vp);
    const padX = parseFloat(cs.paddingLeft) + parseFloat(cs.paddingRight);
    const padY = parseFloat(cs.paddingTop) + parseFloat(cs.paddingBottom);
    const width = Math.max(0, vp.clientWidth - padX);
    const height = Math.max(0, vp.clientHeight - padY);
    setViewportSize(prev => (Math.abs(prev.width - width) < 1 && Math.abs(prev.height - height) < 1 ? prev : { width, height }));
    setPannable(vp.scrollWidth > vp.clientWidth + 2 || vp.scrollHeight > vp.clientHeight + 2);
  }, []);

  useLayoutEffect(() => {
    const vp = viewportRef.current;
    if (!vp) return;
    measureViewport();
    const observer = new ResizeObserver(measureViewport);
    observer.observe(vp);
    const paper = vp.querySelector(".paper");
    if (paper) observer.observe(paper);
    return () => observer.disconnect();
  }, [measureViewport, sheet?.page, sheet?.width, sheet?.height, options?.expanded, options?.fullscreen]);

  const effectiveScale = zoomMode === "custom"
    ? customScale
    : zoomScaleForPreset(zoomMode, viewportSize, sheet ?? { width: 1275, height: 1650 });

  currentScaleRef.current = effectiveScale;

  const paperWidth = viewportSize.width > 0
    ? Math.max(240, Math.floor(viewportSize.width * effectiveScale))
    : undefined;

  const dpi = previewDpi({
    scale: effectiveScale,
    expanded: options?.expanded,
    fullscreen: options?.fullscreen,
  });

  useLayoutEffect(() => {
    const vp = viewportRef.current;
    if (!vp) return;
    setPannable(vp.scrollWidth > vp.clientWidth + 2 || vp.scrollHeight > vp.clientHeight + 2);
    const anchor = wheelAnchorRef.current;
    if (!anchor) return;
    wheelAnchorRef.current = null;
    const paper = vp.querySelector<HTMLElement>(".paper");
    if (!paper) return;
    const pr = paper.getBoundingClientRect();
    if (pr.width <= 0 || pr.height <= 0) return;
    const targetX = pr.left + pr.width * anchor.fx;
    const targetY = pr.top + pr.height * anchor.fy;
    vp.scrollLeft = Math.max(0, vp.scrollLeft + (targetX - anchor.clientX));
    vp.scrollTop = Math.max(0, vp.scrollTop + (targetY - anchor.clientY));
  }, [paperWidth]);

  useEffect(() => {
    const vp = viewportRef.current;
    if (!vp) return;
    const onWheel = (event: WheelEvent) => {
      if (!event.ctrlKey && !event.metaKey) return;
      event.preventDefault();
      const paper = vp.querySelector<HTMLElement>(".paper");
      if (paper) {
        const pr = paper.getBoundingClientRect();
        if (pr.width > 0 && pr.height > 0) {
          wheelAnchorRef.current = {
            fx: (event.clientX - pr.left) / pr.width,
            fy: (event.clientY - pr.top) / pr.height,
            clientX: event.clientX,
            clientY: event.clientY,
          };
        }
      }
      const factor = event.deltaY < 0 ? 1.12 : 1 / 1.12;
      const next = clampZoomScale(currentScaleRef.current * factor);
      setCustomScale(next);
      setZoomMode("custom");
    };
    vp.addEventListener("wheel", onWheel, { passive: false });
    return () => vp.removeEventListener("wheel", onWheel);
  }, [sheet?.page, sheet?.width, sheet?.height, options?.expanded, options?.fullscreen]);

  const onPointerDown = useCallback((event: React.PointerEvent<HTMLDivElement>) => {
    if (event.button !== 0) return;
    const vp = viewportRef.current;
    if (!vp) return;
    if (vp.scrollWidth <= vp.clientWidth + 2 && vp.scrollHeight <= vp.clientHeight + 2) return;
    const startX = event.clientX;
    const startY = event.clientY;
    const startLeft = vp.scrollLeft;
    const startTop = vp.scrollTop;
    let moved = false;

    const onMove = (moveEvent: PointerEvent) => {
      const dx = moveEvent.clientX - startX;
      const dy = moveEvent.clientY - startY;
      if (!moved && Math.hypot(dx, dy) > 4) {
        moved = true;
        suppressClickRef.current = true;
        setDragging(true);
      }
      if (!moved) return;
      vp.scrollLeft = startLeft - dx;
      vp.scrollTop = startTop - dy;
    };

    const stop = () => {
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", stop);
      window.removeEventListener("pointercancel", stop);
      setDragging(false);
      if (moved) {
        window.setTimeout(() => { suppressClickRef.current = false; }, 0);
      }
    };

    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", stop);
    window.addEventListener("pointercancel", stop);
  }, []);

  const onClickCapture = useCallback((event: React.MouseEvent<HTMLDivElement>) => {
    if (!suppressClickRef.current) return;
    suppressClickRef.current = false;
    event.preventDefault();
    event.stopPropagation();
  }, []);

  const selectPreset = useCallback((preset: ZoomPreset) => {
    setZoomMode(preset);
    if (preset === "fit-width") setCustomScale(1);
    else if (preset === "125") setCustomScale(1.25);
    else if (preset === "150") setCustomScale(1.5);
    else if (preset === "200") setCustomScale(2);
  }, []);

  return {
    viewportRef,
    zoomMode,
    effectiveScale,
    zoomPercent: Math.round(effectiveScale * 100),
    paperWidth,
    dpi,
    dragging,
    pannable,
    selectPreset,
    viewportProps: {
      ref: viewportRef,
      onPointerDown,
      onClickCapture,
    },
  };
}

export function ZoomControls({ zoomMode, zoomPercent, dpi, onSelect }: {
  zoomMode: ZoomMode; zoomPercent: number; dpi: 240 | 300; onSelect: (preset: ZoomPreset) => void;
}) {
  return <div className="zoom-bar" role="group" aria-label="稿面缩放">
    <div className="segments zoom-segments">
      {ZOOM_PRESETS.map(([preset, label]) => <Button key={preset}
        aria-pressed={zoomMode === preset}
        onClick={() => onSelect(preset)}>{label}</Button>)}
    </div>
    {zoomMode === "custom" && <span className="zoom-readout" aria-label="当前缩放比例">{zoomPercent}%</span>}
    <span className={"dpi-pill" + (dpi === 300 ? " hd" : "")} title="当前渲染清晰度">{dpi} DPI</span>
  </div>;
}

export function SheetProofViewport({ sheet, path, bbox, viewport, large = false }: {
  sheet: Sheet;
  path: string;
  bbox?: number[];
  viewport: ReturnType<typeof useSheetViewport>;
  large?: boolean;
}) {
  return <>
    <div className="proof-toolbar">
      <ZoomControls
        zoomMode={viewport.zoomMode}
        zoomPercent={viewport.zoomPercent}
        dpi={viewport.dpi}
        onSelect={viewport.selectPreset}
      />
      {viewport.pannable && <span className="desk-hint">拖移平移 · Ctrl+滚轮缩放</span>}
    </div>
    <div
      {...viewport.viewportProps}
      className={"proof proof-viewport" + (large ? " large" : "") + (viewport.pannable ? " pannable" : "") + (viewport.dragging ? " dragging" : "")}>
      <div className="proof-sheet" style={viewport.paperWidth ? { width: viewport.paperWidth } : undefined}>
        <Page sheet={sheet} path={path} bbox={bbox} dpi={viewport.dpi} />
      </div>
    </div>
  </>;
}

type Link = {
  start: number;
  top: number;
  end: number;
  bottom: number;
  warning: boolean;
  clippedTop: boolean;
  clippedBottom: boolean;
  clippedRight: boolean;
};

export function Traces({ active, tracing, zoomSignature, expanded }: {
  active: Located; tracing: number | null; zoomSignature?: string | number; expanded?: boolean;
}) {
  const [paths, setPaths] = useState<Link[]>([]);
  const svg = useRef<SVGSVGElement>(null);
  const reduced = useReducedMotion();
  useLayoutEffect(() => {
    const root = svg.current?.parentElement;
    if (!root) return;
    const paper = root.querySelector<HTMLElement>(".paper");
    if (!paper || !active.pct_rect) return;
    const viewport = root.querySelector<HTMLElement>(".desk-viewport") ?? paper;
    const reading = root.querySelector<HTMLElement>(".reading");
    const targets = root.querySelectorAll<HTMLElement>("[data-trace]");
    let raf = 0;

    const read = () => {
      if (!svg.current) return;
      const origin = svg.current.getBoundingClientRect();
      const sheet = paper.getBoundingClientRect();
      const vpRect = viewport.getBoundingClientRect();
      if (sheet.width <= 0 || sheet.height <= 0) return;
      const anchor = clampTraceAnchor(sheet, vpRect, active.pct_rect!, 12);
      const start = anchor.x - origin.left;
      const top = anchor.y - origin.top;
      setPaths(Array.from(targets, target => {
        const box = target.getBoundingClientRect();
        return {
          start,
          top,
          end: box.left - origin.left,
          bottom: box.top - origin.top + box.height / 2,
          warning: target.dataset.trace === "warn",
          clippedTop: anchor.clippedTop,
          clippedBottom: anchor.clippedBottom,
          clippedRight: anchor.clippedRight,
        };
      }));
    };

    const scheduleRead = () => {
      if (raf) return;
      raf = window.requestAnimationFrame(() => {
        raf = 0;
        read();
      });
    };

    const observer = new ResizeObserver(scheduleRead);
    observer.observe(root);
    observer.observe(paper);
    if (viewport !== paper) observer.observe(viewport);
    targets.forEach(target => observer.observe(target));
    viewport.addEventListener("scroll", scheduleRead, { passive: true });
    reading?.addEventListener("scroll", scheduleRead, { passive: true });
    window.addEventListener("resize", scheduleRead, { passive: true });
    read();
    return () => {
      if (raf) window.cancelAnimationFrame(raf);
      observer.disconnect();
      viewport.removeEventListener("scroll", scheduleRead);
      reading?.removeEventListener("scroll", scheduleRead);
      window.removeEventListener("resize", scheduleRead);
    };
  }, [active, zoomSignature, expanded]);

  return <svg ref={svg} className="traces" aria-hidden="true">
    {paths.map(({ start, top, end, bottom, warning, clippedTop, clippedBottom, clippedRight }, index) => {
      const gap = end - start;
      const curve = `M ${start} ${top} C ${start + gap * 0.55} ${top} ${end - gap * 0.56} ${bottom} ${end} ${bottom}`;
      const color = warning ? "#e77c2a" : "#315fff";
      const clippedY = clippedTop || clippedBottom;
      return <motion.g key={active.field_id + ":" + index} animate={{ opacity: tracing == null || tracing === index ? 1 : 0.2 }}>
        {clippedY
          ? <path d={curve} stroke={color} fill="none" strokeDasharray="5 4"
              strokeWidth={tracing === index ? 3 : 1.6} opacity={warning ? 0.74 : 0.66} />
          : <motion.path d={curve} stroke={color} fill="none"
              initial={{ pathLength: 0, strokeWidth: 1.6 }}
              animate={{ pathLength: 1, strokeWidth: tracing === index ? 3 : 1.6 }}
              transition={{ ...spring, stiffness: 195, damping: 25, pathLength: { duration: 0.66, delay: index * 0.08 } }}
              opacity={warning ? 0.74 : 0.66} />}
        {!reduced && <circle r="3" fill={color}>
          <animateMotion dur="2.8s" begin={-index * 0.66 + "s"} path={curve} repeatCount="indefinite" />
        </circle>}
        {(clippedY || clippedRight) && index === 0 && <g>
          <circle cx={start} cy={top} r="5.5" fill="white" stroke={color} strokeWidth="2" />
          {clippedTop && <path d={`M ${start - 3} ${top + 1.5} L ${start} ${top - 2} L ${start + 3} ${top + 1.5}`}
            fill="none" stroke={color} strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round" />}
          {clippedBottom && <path d={`M ${start - 3} ${top - 1.5} L ${start} ${top + 2} L ${start + 3} ${top - 1.5}`}
            fill="none" stroke={color} strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round" />}
        </g>}
        <motion.circle animate={{ cx: end, cy: bottom }} initial={false} r="4" fill="white" strokeWidth="2" stroke={color} />
      </motion.g>;
    })}
  </svg>;
}
