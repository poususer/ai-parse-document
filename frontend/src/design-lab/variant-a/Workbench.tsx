import { useState } from "react";
import { AnimatePresence, motion } from "motion/react";
import {
  ArrowRight, Check, ChevronDown, CircleAlert, CircleCheck, Eye, FileCheck2, FileText, GitFork,
  Landmark, ListFilter, MailCheck, Maximize2, Pencil, ScanLine, ShieldAlert, Sparkles, Stamp,
} from "lucide-react";
import type { DocumentCategory, VariantProps, WorkbenchFieldItem } from "../shared/types";
import { Button, displayValue, fieldName, percent, rise, Stepper } from "./ui";
import { Clip, Folder, Page, Traces } from "./Paper";
import { ReviewPanel, type Panel } from "./ReviewPanel";

type Field = WorkbenchFieldItem;
const documentNames: Record<DocumentCategory, string> = {
  IRS_CP575_EIN: "税号通知书", ARTICLES_OF_ORG: "公司章程", SOS_FILING_APPROVAL: "州务卿登记回执",
  PERSONAL_ID_PASSPORT: "护照机读区", ADDRESS_VERIFICATION: "邮政地址核验", CLIENT_TEXT_NOTE_PII: "客户文字备注",
  CLIENT_TEXT_CONTACT: "联系信息备注", PERSONAL_ID_DL_BACK: "驾照背面", VISUAL_EVIDENCE_STREETVIEW: "街景佐证",
  VISUAL_EVIDENCE_SELFIE: "人像佐证",
};
const reasons: Record<string, string> = {
  a001: "资料未说明本次申请的服务类型，请向客户确认。",
  a004: "本次申请保额需按进口货值核定，不能沿用历史保额。",
  a006: "客户尚未提供期望生效日期。",
  b001: "税号通知书、公司章程与注册记录中的名称一致。",
  b003: "公司章程登记为有限责任公司。",
  b006: "州务卿登记回执与公司章程的成立日期一致。",
  b007: "从注册成立日至本次业务日，按完整年度计算。",
  b010: "税号与美国国税局通知书中的九位号码一致。",
  b011: "在九位联邦税号后补两位海关标准后缀 00。",
  b017: "提取公司实际街道地址，已排除个人住址和相邻门牌。",
  b019: "税号通知书与邮政核验一致，章程中的城市拼写有误。",
  b023: "公司在美国加利福尼亚州注册，属于本国进口商。",
  c003: "联系资料已脱敏，仅保留业务邮箱。",
  c006: "护照机读区与公司章程中的签字人姓名一致。",
  c010: "股东资料中月日顺序有歧义，按护照机读区确认出生日期。稿面保留股东住址。",
};

function explain(field: Field) {
  if (field.alert_level === "RED") return field.field_id === "a004"
    ? "原件中找不到这笔申请保额，存在误填风险。"
    : "护照已于 2023 年 1 月 17 日过期，请核验有效证件。";
  if (field.confirmation_status === "HUMAN_CONFIRMED") return "档案已按人工复核结果更新，原成品保持不变。";
  if (field.is_default_applicable) return field.output_value ? "已在派生稿中写入模板默认值。" : "未发现相反依据，可确认后在新稿中补齐。";
  return reasons[field.field_id] ?? "请结合原件核实此项。";
}

function rank(field: Field) {
  if (field.red_alert_signoff?.required) return 0;
  if (field.conflicts.length) return 1;
  if (field.required && !field.output_value) return 2;
  if (!field.output_value || field.is_default_applicable) return 3;
  return 4;
}

export function Workbench(props: VariantProps & { reviewed: string[]; mark: (id: string) => void }) {
  const { workbench: book, currentUser, reviewed, mark } = props;
  const { task, fields, pages, batch, conflict412, profile } = book;
  const ordered = [...fields].sort((first, second) => rank(first) - rank(second));
  const [focus, setFocus] = useState(ordered[0]!.field_id);
  const [panel, setPanel] = useState<Panel | null>(null);
  const [source, setSource] = useState(0);
  const [tracing, setTracing] = useState<number | null>(null);

  const field = ordered.find(item => item.field_id === focus) ?? ordered[0]!;
  const index = ordered.indexOf(field);
  const page = pages.find(asset => asset.page === field.page)!;
  const conflict = field.conflicts[0];
  const linked = conflict && conflict.field_path !== field.field_path;
  const human = field.confirmation_status === "HUMAN_CONFIRMED";
  const alert = field.red_alert_signoff;
  const stale = conflict412.active && conflict412.conflicting_field_path === field.field_path;
  const defaults = fields.filter(item => item.is_default_applicable && item.default_candidate_value != null);
  const total = task.render_check;
  const count = total ? total.verified_count + total.blank_count + total.failed_count : fields.length;
  const writable = props.dataSource === "mock";
  const canSee = currentUser.roles.some(role => role === "OPERATOR" || role === "REVIEWER");
  const canReview = currentUser.roles.includes("REVIEWER");
  const done = reviewed.includes(focus) || human || alert?.status === "SIGNED_OFF";
  const value = !human && conflict ? conflict.selected_value : field.output_value;
  const heading = displayValue(value);
  const evidence = conflict?.candidates ?? field.evidence;
  const pending = fields.filter(item => item.red_alert_signoff?.status === "PENDING").length;
  const selected = human ? field.output_value : conflict?.selected_value;
  const select = (item: Field) => {
    setTracing(null);
    setFocus(item.field_id);
    setPanel(null);
  };
  const showEvidence = (position: number) => { setSource(position); setPanel("source"); };
  const goNext = () => {
    if (stale) return setPanel("edit");
    if (alert?.status === "PENDING") return setPanel("sign");
    if (!value && field.is_default_applicable) return setPanel("defaults");
    if (conflict && !canReview) return;
    if (value) mark(focus);
    select(ordered[(index + 1) % ordered.length]!);
  };
  if (!canSee) return <div className="restricted">请使用有公司访问权限的业务员或复核员身份查看。</div>;
  return <>
    <header className="top">
      <div><h1>{book.company.display_name}</h1>
        <small>海关担保申请书 · 第 {task.template_version_no} 版 · {task.defaults_applied ? "派生稿" : "部分完成"}</small>
      </div>
      <div className="row tools">
        <Button onClick={() => setPanel("defaults")}><Sparkles />{task.defaults_applied ? "派生记录" : "套用默认"}<b>{defaults.length}</b></Button>
        <Button className="light" disabled={!task.pdf_available} onClick={() => setPanel("preview")}><Eye />预览</Button>
        <Button className={pending ? "red" : "dark"} disabled={!task.pdf_available} onClick={() => setPanel("sign")}>
          <Stamp />签发{pending > 0 && <b>{pending}</b>}
        </Button>
      </div>
    </header>
    <div className="stage">
      <section className="desk" aria-label="申请书稿面">
        <motion.div className="stack" initial={{ opacity: 0 }} animate={{ opacity: 1 }}>
          <Folder />
          <Page page={page} fields={fields} active={field} select={item => item === field ? setPanel("catalog") : select(item)} />
          <Clip />
        </motion.div>
        <div className="dock">
          <Stepper unit="页" index={pages.indexOf(page)} count={pages.length}
            onChange={position => select(ordered.find(item => item.page === pages[position]?.page)!)} />
          <Button title="放大查看稿面" onClick={() => setPanel("zoom")}><Maximize2 /></Button>
          <Button className="catalog" onClick={() => setPanel("catalog")}><ListFilter />全部 {count} 域<ChevronDown /></Button>
        </div>
      </section>
      <section className="reading">
        <div className="row spread">
          <Button className="eyebrow" onClick={() => setPanel("catalog")}>
            <ScanLine />重点复核<ChevronDown />
          </Button>
          <Stepper index={index} count={ordered.length} unit="项" onChange={position => select(ordered[position]!)} />
        </div>
        <motion.div key={focus} className="focus" {...rise} aria-live="polite">
          <div className="row subtitle">
            <strong>{linked ? "股东出生日期" : fieldName(field)}</strong>
            <span className={"tag " + (alert ? "bad" : stale || (conflict && !done) ? "warn" : "")}>
              {alert ? <ShieldAlert /> : conflict && !done ? <GitFork /> : <FileCheck2 />}
              {stale ? "版本冲突" : done ? "已复核" : alert ? "红色预警" : conflict ? "异文裁决" :
                field.value_source_tier === "RULE_DERIVED" ? "规则推导" : field.is_default_applicable ? "模板默认" : value ? "原件提取" : "待补资料"}
            </span>
          </div>
          <h2 className={heading.length > 24 ? "long" : heading.length > 14 ? "medium" : ""}>{heading}</h2>
          <p>{stale ? `另一位复核员已更新至第 ${conflict412.server_version_no} 版。你的修改仍在，请合并后提交。` : explain(field)}</p>
        </motion.div>
        <div className="row spread caption">
          <Button onClick={() => setPanel("levels")}>证据溯源 <span>· {evidence.length} 份</span><CircleAlert /></Button>
          {field.confidence_score > 0 && !human && <span>置信度 <b>{percent(field.confidence_score)}</b></span>}
        </div>
        <div key={"sources-" + focus} className="evidence">
          {evidence.map((item, position) => {
            const doc = batch.documents.find(entry => entry.doc_id === item.doc_id);
            const level = doc?.authority_level;
            const candidate = "normalized_value" in item ? item.normalized_value : null;
            const mismatch = candidate && candidate !== selected;
            const Icon = doc?.category === "IRS_CP575_EIN" ? Landmark : level === 3 ? MailCheck : FileText;
            return <Button key={position} className="slip" data-trace={mismatch ? "warn" : "match"}
              onHoverStart={() => setTracing(position)} onHoverEnd={() => setTracing(null)}
              onFocus={() => setTracing(position)} onBlur={() => setTracing(null)}
              onClick={() => showEvidence(position)} initial={{ opacity: 0 }} animate={{ opacity: 1 }}
              transition={{ delay: position * 0.075, duration: 0.3 }}>
              <i className={"seal tone-" + level}><Icon /></i>
              <div><strong>{doc ? documentNames[doc.category] : "原件"}</strong>
                <small>{level ? ["一级", "二级", "三级", "四级"][level - 1] + "证据" : "辅助材料"} · 第 {item.page} 页</small>
              </div>
              <b>{mismatch && selected ? [...candidate].map((letter, offset) => letter === selected[offset]
                ? letter : <mark key={offset}>{letter}</mark>) : candidate ?? "查看原文"}</b>
              {mismatch ? <CircleAlert className="different" /> : <CircleCheck className="match" />}
            </Button>;
          })}
          {!evidence.length && <div className="slip note" data-trace={alert ? "warn" : "match"}>
            <i className="seal"><FileText /></i>
            <div><strong>{field.is_default_applicable ? "合规默认值 · " + displayValue(field.default_candidate_value)
              : field.inputs.length ? "档案推导" : "缺少原文依据"}</strong>
              <small>{field.is_default_applicable ? "仅补齐无相反证据的空项" : field.inputs.length ?
                "档案第 " + profile.version_no + " 版 · " + task.as_of_date : "请另行补充材料，再发起填表"}</small>
            </div>
          </div>}
        </div>
        <div className="row decision">
          <Button className={alert?.status === "PENDING" ? "red" : "primary"} onClick={goNext}
            disabled={(!writable || !canReview) && !!conflict && !done}>
            {stale ? "合并修改" : alert?.status === "PENDING" ? "核对红警" :
              !value && field.is_default_applicable ? "查看默认项" : done || !value ? "下一项" : conflict ? "采纳并继续" : "确认并继续"}
            <ArrowRight />
          </Button>
          {conflict && !linked && !done
            ? <Button className="light" disabled={!writable || !canReview} onClick={() => setPanel("edit")}><Pencil />人工修正</Button>
            : <Button className="light" onClick={() => setPanel("catalog")}><Check />复核清单</Button>}
        </div>
      </section>
      <Traces active={field} tracing={tracing} />
    </div>
    <AnimatePresence>
      {panel && <ReviewPanel key={panel} {...props} panel={panel} setPanel={setPanel}
        field={field} ordered={ordered} source={source} select={select} defaults={defaults} />}
    </AnimatePresence>
  </>;
}
