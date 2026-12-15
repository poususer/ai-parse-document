import { useEffect, useState } from "react";
import { AnimatePresence, LayoutGroup, MotionConfig, motion, useMotionValue, useReducedMotion, useSpring } from "motion/react";
import { Activity, Archive, ArrowRight, Database, Fingerprint, Layers, Stamp, LockKeyhole, ScanText, ShieldCheck, Waypoints } from "lucide-react";
import { checkIdentity, login, logout, restore, type User } from "./api";
import { Button, Dialog, Loading, TextBox, rise, spring, useData, useRequest } from "./ui";
import { Clip, Folder } from "./Paper";
import { Workbench } from "./Workbench";
import { Templates } from "./Templates";
import { Quality } from "./Quality";
import { Access } from "./Access";
import { Intake } from "./Intake";
import { Tasks } from "./Tasks";
import { Datasets } from "./Datasets";
import "./studio.css";
import "./records.css";

const views = [
  ["workbench", "智能填表", ScanText],
  ["intake", "收件档案", Archive],
  ["tasks", "任务中心", Activity],
  ["templates", "模板管理", Layers],
  ["quality", "评测门禁", Waypoints],
  ["datasets", "评测数据集", Database],
  ["access", "权限审计", Stamp],
] as const;
type View = typeof views[number][0];
const roles = { OPERATOR: "业务员", REVIEWER: "复核员", ADMIN: "管理员" };

function Brand() {
  return <div className="brand">
    <svg viewBox="0 0 44 44" aria-hidden="true">
      <path fill="#557bff" d="M2 17 23 5 42 16 21 29 21 40 2 29Z"/>
      <path fill="white" d="M3 10 20 1 40 12 22 22ZM3 16 22 27 41 16V23L22 34 3 23Z"/>
      <path fill="#9bb9ff" d="m22 34 19-11v7L22 41Z"/>
    </svg>溯页
  </div>;
}

function Entrance({ enter }: { enter: (user: User) => void }) {
  const [name, setName] = useState("");
  const [secret, setSecret] = useState("");
  const { pending, message, run } = useRequest();
  const reduced = useReducedMotion();
  const turn = useMotionValue(0);
  const angle = useSpring(turn, { stiffness: 104, damping: 17 });
  return <motion.section className="entrance" {...rise}
    onPointerMove={reduced ? undefined : e => turn.set((e.clientX / innerWidth - 0.5) * 13)} onPointerLeave={() => turn.set(0)}>
    <motion.div className="folio" style={{ rotateY: angle, transformPerspective: 1100 }}
      initial={{ rotate: -18, y: 130 }} animate={{ rotate: -3, y: 0 }} exit={{ rotate: 0, y: -90 }}>
      <Folder />
      {[0,1,2].map(i => <motion.i className="insert" key={i}
        initial={{ rotate: 0 }} animate={{ rotate: (i+1) * (pending ? 0 : 3), y: pending ? 0 : -i*9 }}
        transition={{ ...spring, delay: i * 0.07 }} />)}
      <motion.form className="letter" animate={{ rotate: pending ? 0 : 3, y: pending ? 8 : 0 }}
        onSubmit={event => {
          event.preventDefault();
          void run(async () => enter(await login(name.trim(), secret)));
        }}>
        <Clip />
        <div className="row spread"><Brand /><Fingerprint className="print" /></div>
        <div><h1>开卷</h1><p>使用内网账号登录单证工作台</p></div>
        <TextBox label="账号" autoComplete="username" required value={name} change={setName} />
        <TextBox label="密码" type="password" autoComplete="current-password" required value={secret} change={setSecret} />
        {message && <small role="alert">{message}</small>}
        <Button className="primary" type="submit" disabled={pending || !name.trim() || !secret}>
          {pending ? "核验身份中" : "登录"}<ArrowRight />
        </Button>
      </motion.form>
    </motion.div>
  </motion.section>;
}

function Workspace({ user }: { user: User }) {
  const [account, setAccount] = useState(false);
  const admin = user.roles.includes("ADMIN");
  const business = user.roles.includes("OPERATOR") || user.roles.includes("REVIEWER");
  const reviewer = user.roles.includes("REVIEWER");
  const permissions: Record<View, boolean> = {
    workbench: business, intake: business, tasks: true, templates: true,
    quality: admin, datasets: admin, access: admin || reviewer,
  };
  const allowed = views.filter(([id]) => permissions[id]);
  const route = () => allowed.find(([id]) => location.pathname === "/" + id)?.[0] ?? (business ? "workbench" : "templates");
  const [view, setView] = useState(route);
  const [taskId, setTaskId] = useState("");
  const [evaluation, setEvaluation] = useState<{ id: string; model: boolean }>();
  const [batch, setBatch] = useState("");
  const [intakeTab, setIntakeTab] = useState("公司档案");
  function navigate(next: View) {
    if (view === next || !permissions[next]) return;
    history.pushState(null, "", "/" + next);
    setView(next);
  }
  function openFill(id: string) {
    setTaskId(id);
    navigate("workbench");
  }
  function openRun(id: string, model: boolean) {
    setEvaluation({ id, model });
    navigate("quality");
  }
  function openIntake(tab: string) {
    setIntakeTab(tab);
    navigate("intake");
  }
  const { pending, message, run } = useRequest();
  useEffect(() => {
    const update = () => setView(route());
    history.replaceState(null, "", "/" + view);
    window.addEventListener("popstate", update);
    return () => window.removeEventListener("popstate", update);
  }, [view]);
  const labels = user.roles.map(r => roles[r]);
  return <>
    <aside className="rail">
      <Brand />
      <nav aria-label="功能导航">
        <LayoutGroup id="folio">
          {allowed.map(([id, label, Icon]) => <Button key={id} aria-current={view === id ? "page" : undefined}
            onClick={() => { navigate(id); }}>
            {view === id && <motion.i layoutId="marker" transition={spring} />}
            <Icon /><span>{id === "access" && !admin ? "副本复核" : label}</span>
          </Button>)}
        </LayoutGroup>
      </nav>
      <Button className="access" onClick={() => setAccount(true)} title="切换身份">
        <ShieldCheck />{labels[0] ?? "身份"}
      </Button>
    </aside>
    <AnimatePresence mode="wait">
      <motion.section key={view} className="scene" {...rise}>
        {view === "workbench" && business && <Workbench user={user} taskId={taskId} choose={setTaskId} intake={() => openIntake(user.roles.includes("OPERATOR") ? "公司档案" : "处理归属")} />}
        {view === "intake" && business && <Intake {...{ user, batch, setBatch, open: openFill, initial: intakeTab }} />}
        {view === "tasks" && <Tasks {...{ user, openFill, openRun }} templates={() => navigate("templates")}
          intake={() => openIntake("资料入库")} />}
        {view === "datasets" && admin && <Datasets open={openRun} />}
        {view === "access" && (admin || reviewer) && <Access admin={admin} reviewer={reviewer} />}
        {view === "templates" && <Templates admin={admin} />}
        {view === "quality" && admin && <Quality initial={evaluation} datasets={() => navigate("datasets")} />}
      </motion.section>
    </AnimatePresence>
    <AnimatePresence>
      {account && <Dialog title="当前身份" close={() => setAccount(false)}>
        <motion.div className="identity" initial={{ rotate: -4, y: 20 }} animate={{ rotate: 0, y: 0 }}>
          <Folder />
          <motion.div className="credential" initial={{ x: 40 }} animate={{ x: 0 }}
            transition={{ ...spring, delay: .1 }}>
            <Fingerprint />
            <div><h3>{labels.join(" · ")}</h3>
              <small>{business ? "已授权 " + user.company_ids.length + " 家公司" : "模板与评测管理"}</small>
            </div>
            <motion.i initial={{ scale: 1.6, opacity: 0 }} animate={{ scale: 1, opacity: 1 }}
              transition={{ ...spring, delay: .23 }}><ShieldCheck /></motion.i>
          </motion.div>
        </motion.div>
        {(admin || reviewer) && <Button className="light" onClick={() => { setAccount(false); navigate("access"); }}>
          <Stamp />{admin ? "权限与审计" : "副本复核"}</Button>}
        <small>切换身份会退出该账号的所有设备，随后可用其他账号登录。</small>
        {message && <p role="alert">{message}</p>}
        <Button className="dark" disabled={pending} onClick={() => void run(logout)}><LockKeyhole />退出并切换身份</Button>
      </Dialog>}
    </AnimatePresence>
  </>;
}

export default function App() {
  const [user, setUser] = useState<User | null>();
  const boot = useData("session", async () => {
    const restored = await restore();
    setUser(restored);
    return true;
  });
  useEffect(() => {
    const reset = () => { setUser(null); history.replaceState(null, "", "/"); };
    window.addEventListener("signed-out", reset);
    window.addEventListener("focus", checkIdentity);
    return () => {
      window.removeEventListener("signed-out", reset);
      window.removeEventListener("focus", checkIdentity);
    };
  }, []);
  return <MotionConfig reducedMotion="user" transition={spring}>
    <main className={"studio" + (user ? "" : " signed-out")}>
      <AnimatePresence mode="wait">
        {user === undefined ? <Loading key="boot" {...boot} /> :
          user ? <Workspace key={user.user_id} user={user} /> : <Entrance key="login" enter={setUser} />}
      </AnimatePresence>
    </main>
  </MotionConfig>;
}
