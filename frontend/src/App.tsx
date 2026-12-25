import { useEffect, useRef, useState } from "react";
import { AnimatePresence, LayoutGroup, MotionConfig, motion, useMotionValue, useReducedMotion, useSpring } from "motion/react";
import { Activity, Archive, ArrowRight, Database, Fingerprint, Layers, Stamp, LockKeyhole, ScanText, ShieldCheck, Waypoints } from "lucide-react";
import { checkIdentity, login, logout, restore, type User } from "./api";
import { invalidSelection, objectQuery } from "./domain";
import { Button, Dialog, Unavailable, Loading, TextBox, rise, spring, useData, useRequest } from "./ui";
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
  const { pending, message, setMessage, run } = useRequest();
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
      <motion.form className="letter" noValidate animate={{ rotate: pending ? 0 : 3, y: pending ? 8 : 0 }}
        onSubmit={event => {
          event.preventDefault();
          if (pending) return;
          // Password managers can populate the controls without firing input events.
          const form = event.currentTarget;
          const data = new FormData(form);
          const subject = String(data.get("subject") ?? "").trim();
          const password = String(data.get("password") ?? "");
          if (!subject || !password) {
            setMessage(subject ? "请输入密码" : "请输入账号");
            const missing = form.elements.namedItem(subject ? "password" : "subject");
            if (missing instanceof HTMLInputElement) missing.focus();
            return;
          }
          void run(async () => enter(await login(subject, password)));
        }}>
        <Clip />
        <div className="row spread"><Brand /><Fingerprint className="print" /></div>
        <div><h1>开卷</h1><p>使用内网账号登录单证工作台</p></div>
        <TextBox label="账号" name="subject" autoComplete="username" required />
        <TextBox label="密码" name="password" type="password" autoComplete="current-password" required />
        {message && <small role="alert">{message}</small>}
        <Button className="primary" type="submit" disabled={pending}>
          {pending ? "核验身份中" : "登录"}<ArrowRight />
        </Button>
      </motion.form>
    </motion.div>
  </motion.section>;
}

function Workspace({ user }: { user: User }) {
  const [account, setAccount] = useState(false);
  const admin = user.capabilities.can_manage_roles;
  const business = user.roles.includes("OPERATOR") || user.roles.includes("REVIEWER");
  const reviewer = user.capabilities.can_review_redacted_copy;
  const permissions: Record<View, boolean> = {
    workbench: business, intake: business, tasks: true, templates: true,
    quality: user.capabilities.can_manage_eval, datasets: user.capabilities.can_manage_eval, access: admin || reviewer,
  };
  const allowed = views.filter(([id]) => permissions[id]);
  const home = business ? "workbench" : "templates";
  const readRoute = () => ({
    view: views.find(([id]) => location.pathname === "/" + id)?.[0] ?? home,
    params: new URLSearchParams(location.search),
  });
  const [{ view, params }, setRoute] = useState(readRoute);
  const recent = useRef<Partial<Record<View, string>>>({});
  const invalid = invalidSelection(params);
  function update() {
    setRoute(readRoute());
  }
  function navigate(next: View, values: Record<string, string | undefined> = {}) {
    const query = objectQuery(values);
    if (view === next && !invalid && permissions[view] && !query) return;
    if (!invalid && permissions[view]) recent.current[view] = location.search;
    history.pushState(null, "", "/" + next + (query ? "?" + query : ""));
    update();
  }
  function openFill(id: string) {
    navigate("workbench", { task_id: id });
  }
  function openRun(id: string, model: boolean) {
    navigate("quality", { run_id: id, mode: model ? "model" : "parser" });
  }
  const { pending, message, run } = useRequest();
  useEffect(() => {
    if (location.pathname !== "/" + view) history.replaceState(null, "", "/" + view + location.search);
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
            onClick={() => {
              if (id === view && !invalid) return;
              const last = new URLSearchParams(recent.current[id]);
              navigate(id, Object.fromEntries(last));
            }}>
            {view === id && <motion.i layoutId="marker" transition={spring} />}
            <Icon /><span>{id === "access" && !admin ? "副本复核" : label}</span>
          </Button>)}
        </LayoutGroup>
      </nav>
      <Button className="access" onClick={() => setAccount(true)} title="切换身份" aria-label={"切换身份 · " + (labels[0] ?? "身份")}>
        <ShieldCheck />{labels[0] ?? "身份"}
      </Button>
    </aside>
    <AnimatePresence mode="wait">
      <motion.section key={view + params.toString()} className="scene" {...rise}>
        {invalid || !permissions[view] ? <Unavailable label="页面或对象" reset={() => navigate(home)} /> : <>
          {view === "workbench" && <Workbench user={user} initial={params.get("task_id") ?? ""}
            intake={(company, template) => navigate("intake", { tab: company !== undefined ? "upload" : "profiles",
              company_id: company, auto: company === "" ? "1" : undefined, template_id: template })} />}
          {view === "intake" && <Intake user={user} open={openFill} initial={params} />}
          {view === "tasks" && <Tasks {...{ user, openFill, openRun }} initial={params}
            templates={id => navigate("templates", { template_id: id })}
            intake={id => navigate("intake", { tab: "upload", batch_id: id })} />}
          {view === "datasets" && <Datasets open={openRun} initial={params.get("dataset_id") ?? ""} user={user} />}
          {view === "access" && <Access admin={admin} reviewer={reviewer} user={user} />}
          {view === "templates" && <Templates admin={admin} initial={params.get("template_id") ?? ""} />}
          {view === "quality" && <Quality initial={params} datasets={id => navigate("datasets", { dataset_id: id })} />}
        </>}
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
              <small>{business ? user.has_org_scope ? "全组织业务范围" : "已授权 " + user.company_ids.length + " 家公司 · " + user.batch_ids.length + " 个批次" : "模板与评测管理"}</small>
            </div>
            <motion.i initial={{ scale: 1.6, opacity: 0 }} animate={{ scale: 1, opacity: 1 }}
              transition={{ ...spring, delay: .23 }}><ShieldCheck /></motion.i>
          </motion.div>
        </motion.div>
        {(admin || reviewer) && <Button className="light" onClick={() => { setAccount(false); navigate("access"); }}>
          <Stamp />{admin ? "权限与审计" : "副本复核"}</Button>}
        <small>切换身份会退出该账号的所有设备，随后可用其他账号登录。</small>
        {message && <p role="alert">{message}</p>}
        <Button className="dark" disabled={pending} onClick={() => void run(async () => {
          await logout();
          history.replaceState(null, "", "/");
        })}><LockKeyhole />退出并切换身份</Button>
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
    const reset = () => setUser(null);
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
