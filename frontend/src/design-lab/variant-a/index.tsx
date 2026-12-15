import { useState } from "react";
import { AnimatePresence, LayoutGroup, MotionConfig, motion } from "motion/react";
import { Fingerprint, Layers, ScanText, ShieldCheck, Waypoints } from "lucide-react";
import type { VariantProps } from "../shared/types";
import { Button, Dialog, rise, spring } from "./ui";
import { Workbench } from "./Workbench";
import { Templates } from "./Templates";
import { Quality } from "./Quality";
import "./studio.css";

export const variantMeta = { id: "variant-a", name: "溯页", description: "从稿面出发，沿证据连线复核每一笔。" };

const views = [
  ["workbench", "智能填表", ScanText],
  ["templates", "模板管理", Layers],
  ["quality", "评测门禁", Waypoints],
] as const;

function Session(props: VariantProps) {
  const [reviewed, setReviewed] = useState<string[]>([]);
  const [approved, setApproved] = useState<string[]>([]);
  return <AnimatePresence mode="wait">
    <motion.section key={props.activeView} className="scene" {...rise}>
      {props.activeView === "workbench" && <Workbench {...props}
        reviewed={reviewed} mark={id => setReviewed(old => [...new Set([...old, id])])} />}
      {props.activeView === "templates" && <Templates {...props}
        approved={approved} approve={id => setApproved(old => [...new Set([...old, id])])} />}
      {props.activeView === "quality" && <Quality {...props} />}
    </motion.section>
  </AnimatePresence>;
}

export default function VariantA(props: VariantProps) {
  const [account, setAccount] = useState(false);
  const [snapshot, setSnapshot] = useState({ batch: props.workbench.batch, revision: 0 });
  if (snapshot.batch !== props.workbench.batch) {
    setSnapshot({ batch: props.workbench.batch, revision: snapshot.revision + 1 });
  }
  const { activeView, onViewChange, dataSource, liveFallbackNotice, currentUser, isLoading } = props;
  const source = dataSource === "mock" ? "演示数据" : liveFallbackNotice ? "离线样例" : "在线只读";
  const access = currentUser.roles.map(role => ({ ADMIN: "管理员", REVIEWER: "复核员", OPERATOR: "业务员" })[role]);
  return <MotionConfig reducedMotion="user" transition={spring}>
    <main className="variant-a-root" data-variant={props.variantId} data-fallback={!!liveFallbackNotice} aria-busy={isLoading}>
      <aside className="rail">
        <div className="brand">
          <svg viewBox="0 0 44 44" aria-hidden="true">
            <path fill="#557bff" d="M2 17 23 5 42 16 21 29 21 40 2 29Z"/>
            <path fill="white" d="M3 10 20 1 40 12 22 22ZM3 16 22 27 41 16V23L22 34 3 23Z"/>
            <path fill="#9bb9ff" d="m22 34 19-11v7L22 41Z"/>
          </svg>
          溯页
        </div>
        <nav aria-label="功能导航">
          <LayoutGroup id="folio">
            {views.map(([id, label, Icon]) => <Button key={id} aria-current={activeView === id ? "page" : undefined}
              onClick={() => onViewChange(id)}>
              {activeView === id && <motion.i layoutId="marker" transition={spring} />}
              <Icon /><span>{label}</span>
            </Button>)}
          </LayoutGroup>
        </nav>
        <Button className="access" onClick={() => setAccount(true)} title="查看身份与数据来源">
          <ShieldCheck />{source}
        </Button>
      </aside>
      <Session key={snapshot.revision} {...props} />
      <AnimatePresence>
        {account && <Dialog title="工作空间" close={() => setAccount(false)}>
          <h3 className="row"><Fingerprint />{access.join(" · ")}</h3>
          <p>{source} · {dataSource === "mock" ? "本次操作只在当前样例中生效，刷新后恢复。"
            : liveFallbackNotice ? "连接不可用，已回退至脱敏样例。在线写入已暂停。"
            : "模板与评测读取在线摘要，稿面和未提供的明细沿用演示数据。所有操作仅供查看。"}</p>
          <Button className="primary" disabled={isLoading} onClick={() => void props.onRefreshData().then(() => setAccount(false))}>重新读取数据</Button>
        </Dialog>}
      </AnimatePresence>
    </main>
  </MotionConfig>;
}
