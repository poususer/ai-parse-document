import { motion } from "motion/react";
import { ArrowRight, Eye, FileText, Pencil, ShieldAlert } from "lucide-react";
import type { User } from "./api";
import { applicationPaths, formatBusinessValue, isBlank, reviewWarning, type Located, type reviewSources } from "./domain";
import { Button, percent, rise } from "./ui";
import { profilePaths, type Panel } from "./ReviewPanel";
import { pathName } from "./mapping";
import type { Book } from "./Workbench";

type Context = { book: Book; setPanel: (panel: Panel) => void };

export function EmptyReview({ book, setPanel, showAll }: Context & { showAll: () => void }) {
  const { task, report, fields } = book;
  const risk = task.has_red_alerts || report.has_red_alerts;
  const uncovered = report.uncovered_documents.length;
  const checkReport = risk || uncovered || report.missing_required.length || task.status === "PARTIAL_SUCCESS" || !task.pdf_available;
  return <div className="focus" role="status">
    <h2>{risk ? "整份成品有红色预警" : uncovered ? `有 ${uncovered} 份资料未用于填表` :
      checkReport ? "请查看报告中的待处理问题" : "没有需要核对的字段"}</h2>
    <div className="row wrap decision">
      <Button className="primary" onClick={() => setPanel(checkReport ? "report" : "preview")}>
        {checkReport ? "查看质检报告" : "预览成品"}
      </Button>
      {fields.length > 0 && <Button className="light" onClick={showAll}>查看全部字段</Button>}
    </div>
  </div>;
}

type CardProps = Context & {
  field: Located; evidence: ReturnType<typeof reviewSources>; user: User;
  showSource: (index: number) => void; setTracing: (index: number | null) => void;
  upload?: () => void; next?: () => void; back?: () => void;
};

function instruction({ field, evidence, book }: CardProps) {
  if (field.render_status === "FAILED") return "写入未通过检查，请对照成品和质检报告。";
  if (book.queues.必填缺失.includes(field)) {
    return field.conflicts.length ? "这项必填。请先对照不同写法，再补上内容。" : "这项必填，请补齐后重新填表。";
  }
  const warning = reviewWarning(field, book.report);
  if (field.alert_level === "RED" && warning) return warning;
  if (evidence.caseOnly) return "不同之处在于大小写，请对照原件核实。";
  if (field.conflicts.length) return "资料里的写法不同，请核对该用哪一种。";
  if (warning) return warning;
  if (field.value_source_tier === "TEMPLATE_DEFAULT") return "这项用了模板默认值，请核对是否适用。";
  if (field.alert_level === "RED" || book.queues.其他提醒.includes(field)) {
    if (field.mapping && applicationPaths([field.mapping]).length) return "请核对本次申请中填写的内容，有误时修改并重填。";
    if (isBlank(field)) return "缺少可用内容，请核对资料后补齐。";
    return evidence.records.length ? "请核对表里的内容和原件是否相符。" : "请查看质检报告，核对这一项。";
  }
  if (isBlank(field)) return field.mapping?.required === false ? "选填，已留空。" : "这项留空。";
  if (field.value_source_tier === "RULE_DERIVED") return "根据档案资料计算得出。";
  return "";
}

export function ReviewCard(props: CardProps) {
  const { field, evidence, book, user, showSource, setTracing, setPanel, next, back, upload } = props;
  const blank = isBlank(field);
  const failed = field.render_status === "FAILED";
  const heading = formatBusinessValue(field.output_value, "尚未填写");
  const message = instruction(props);
  const needsCheck = book.queues.需核对.includes(field);
  const canChange = blank || needsCheck;
  const canEdit = canChange && user.capabilities.can_correct_profile && book.task.company_id && profilePaths(field).length > 0;
  const canApply = canChange && user.capabilities.can_fill && field.mapping && applicationPaths([field.mapping]).length > 0;
  const canUpload = upload && (blank || field.alert_level === "RED" || (needsCheck && !evidence.records.length));
  const showReport = failed || (needsCheck && !evidence.records.length && !canEdit && !canApply && !canUpload);
  const alternate = evidence.groups.find(group => !group.matches)?.items[0];
  const compare = needsCheck && !failed && !blank && evidence.records.length > 0;
  const promptEdit = !compare && !showReport;
  const sourceLabel = blank ? "" : failed ? "准备写入的内容" : "表里填的是";
  const showScore = !blank && field.alert_level !== "RED" && field.value_source_tier !== "TEMPLATE_DEFAULT";
  const meta = [field.mapping && `表单第 ${field.page} 页`, showScore && `置信度 ${percent(field.confidence_score)}`];

  return <>
    <motion.div className="focus" {...rise} aria-live="polite">
      <div className="row subtitle">
        <strong>{field.name}</strong>
        {field.alert_level === "RED" && <span className="tag bad"><ShieldAlert />红色预警</span>}
      </div>
      {message && <p>{message}</p>}
      {sourceLabel && <small>{sourceLabel}</small>}
      {(!blank || needsCheck) && <h2 className={heading.length > 24 ? "long" : heading.length > 14 ? "medium" : ""}>
        {blank ? "尚未填写" : heading}
      </h2>}
    </motion.div>
    <div className="evidence">
      {evidence.groups.map((group, groupIndex) => {
        const different = !group.matches && field.conflicts.length > 0;
        const label = field.conflicts.length > 1 ? pathName(group.path) :
          different && evidence.groups[0]?.matches ? "另一种写法" : "原件记录";
        return <div className="source-group" key={groupIndex}>
          {!group.matches && group.value && <div className={different ? "warn" : ""}>
            <small>{label}</small><strong>{formatBusinessValue(group.value)}</strong>
          </div>}
          {group.items.map(item => {
            const index = evidence.records.indexOf(item);
            const doc = book.docLabels[item.doc_id];
            return <Button className="slip" key={index} data-trace={different ? "warn" : "match"}
              title={doc?.fullName} onClick={() => showSource(index)}
              onHoverStart={() => setTracing(index)} onHoverEnd={() => setTracing(null)}
              onFocus={() => setTracing(index)} onBlur={() => setTracing(null)}>
              <i className="seal"><FileText /></i>
              <div><strong>{doc?.label ?? "原件"} · 第 {item.page} 页</strong>
                {!group.value && item.evidence_snippet && <small>{formatBusinessValue(item.evidence_snippet)}</small>}
              </div>
              <Eye />
            </Button>;
          })}
        </div>;
      })}
    </div>
    <div className="row spread wrap review-meta">
      <small>{meta.filter(Boolean).join(" · ")}</small>
      {canUpload && (canEdit || canApply || compare || showReport) && <Button onClick={upload}>补传资料</Button>}
      {needsCheck && !canEdit && !canApply && !canUpload && <small>需要修改时请联系经办人</small>}
    </div>
    <div className="row decision">
      {showReport && <Button className="primary" onClick={() => setPanel("report")}>查看质检报告</Button>}
      {compare && <Button className="primary" onClick={() => showSource(alternate ? evidence.records.indexOf(alternate) : 0)}>
        <Eye />{field.conflicts.length && evidence.records.length > 1 ? "查看原件对比" : "查看原件"}
      </Button>}
      {canApply && <Button className={promptEdit ? "primary" : "light"} onClick={() => setPanel("application")}>
        {blank ? "填写本次申请" : "修改本次申请"}
      </Button>}
      {canEdit && <Button className={promptEdit && !canApply ? "primary" : "light"} onClick={() => setPanel("edit")}>
        <Pencil />{blank ? "补录档案" : "修改档案"}
      </Button>}
      {canUpload && !canEdit && !canApply && promptEdit && <Button className="primary" onClick={upload}>补传资料</Button>}
      {next ? <Button className={needsCheck || canEdit || canApply || canUpload ? "advance" : "primary"} onClick={next}>
        下一项<ArrowRight />
      </Button> : back ? <Button className="advance" onClick={back}>返回需核对</Button> :
        !showReport && <Button className="advance" onClick={() => setPanel("report")}>查看质检报告</Button>}
    </div>
  </>;
}
