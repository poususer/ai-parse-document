import { useState } from "react";
import { AnimatePresence, motion } from "motion/react";
import { ArrowDown, Check, ChevronRight, FileCheck2, GitBranch, LockKeyhole, Network, SlidersHorizontal } from "lucide-react";
import type { TemplateMappingField, VariantProps } from "../shared/types";
import { Button, Dialog, displayValue, fieldName, percent, rise, useRequest } from "./ui";

const transforms: Record<string, string> = {
  bool_yn: "是非值转换", option_map: "选项匹配", identity: "原值直填", ein_format: "税号格式化", format_join: "地址拼接",
};

function sourceLabels(field: TemplateMappingField) {
  if (field.ad_hoc) return ["本次申请专属补抽"];
  if (field.transform_id === "format_join") return ["城市", "州", "邮编", "国家"];
  if (field.transform_id === "option_map") return ["新办", "替换", "增额", "续期", "其他"];
  if (field.default_rule) return [field.field_id === "e001" ? "一般进口商" : "无历史担保", "没有相反证据"];
  return [field.field_id === "j002" ? "税号证明材料" : "公司档案 · " + fieldName(field)];
}

export function Templates(props: VariantProps & { approved: string[]; approve: (id: string) => void }) {
  const { templatesState, currentUser, actions, approved, approve, dataSource } = props;
  const { fields, selected_template: selected, templates, groups } = templatesState;
  const [version, setVersion] = useState(selected.template_id);
  const [focus, setFocus] = useState("f001");
  const [filter, setFilter] = useState("默认项");
  const [publish, setPublish] = useState(false);
  const { pending, run, message } = useRequest();
  const current = templates.find(item => item.template_id === version) ?? selected;
  const isDraft = current.status === "DRAFT";
  const isSelected = selected.template_id === current.template_id;
  const editable = isDraft && isSelected && current.mode === "ACROFORM" && currentUser.roles.includes("ADMIN") && dataSource === "mock";
  const confirmed = (field: TemplateMappingField) => field.mapping_status === "APPROVED" || approved.includes(field.template_field_id);
  const waiting = fields.filter(item => !confirmed(item));
  const filtered = (tab: string) => tab === "默认项" ? fields.filter(item => item.default_rule)
    : tab === "待审校" ? waiting : fields;
  const field = fields.find(item => item.field_id === focus) ?? fields[0]!;
  const rule = field.default_rule;
  const tabs = ["默认项", "待审校", "全部样例"];
  const status = (state: string) => state === "DRAFT" ? "草稿" : state === "PUBLISHED" ? "已发布" : "已归档";
  const isReady = editable && waiting.length === 0 && !pending;
  return <>
    <header className="top">
      <div><h1>海关担保申请书</h1><small>模板管理　/　{selected.page_count} 页 · {selected.field_count} 域</small></div>
      <Button className="dark" disabled={!isReady} onClick={() => setPublish(true)}>
        {isDraft ? <FileCheck2 /> : <LockKeyhole />}{isDraft ? "发布草稿" : "只读版本"}
      </Button>
    </header>
    <div className="stage secondary">
      <section className="desk">
        <div className="blueprint">
          <div className="row spread">
            <span className="row"><Network />{isSelected ? "映射路径" : "版本档案"}</span>
            <span>第 {current.version_no} 版</span>
          </div>
          <motion.div className="diagram" key={version + focus} {...rise}>
            {isSelected ? <>
              <div className="origins">{sourceLabels(field).map(text => <span key={text}>{text}</span>)}</div>
              <div className="stem" />
              <div className="transform"><SlidersHorizontal />{transforms[field.transform_id] ?? "按规则转换"}</div>
              <div className="stem"><ArrowDown /></div>
              <div className="output">
                <small>第 {field.page} 页　·　{field.required ? "必填" : "选填"}　·　最多 {field.max_length} 字符</small>
                <h2>{fieldName(field)}</h2>
                {rule && <div className="row spread">
                  <span>默认填入「{displayValue(rule.value)}」</span>
                  <Button role="switch" aria-label="启用默认项" aria-checked={rule.enabled} className="switch"
                    disabled={!editable || pending}
                    onClick={() => void run(() => actions.onToggleTemplateDefaultRule(field.template_field_id, !rule.enabled))}>
                    <motion.i animate={{ x: rule.enabled ? 20 : 0 }} />
                  </Button>
                </div>}
                {field.ad_hoc && <small>仅本次提取，不写入公司档案</small>}
              </div>
            </> : <>
              <LockKeyhole /><h2>第 {current.version_no} 版 · {status(current.status)}</h2>
              <p>{current.page_count} 页，{current.field_count} 个表单域<br />历史版本已锁定，请在最新草稿中调整映射。</p>
            </>}
          </motion.div>
          <div className="row spread"><span>{isSelected ? "映射置信度 " + percent(field.confidence) : "历史快照"}</span>
            <span>{current.created_at?.slice(0, 10)}</span></div>
        </div>
      </section>
      <section className="reading">
        <div className="row subtitle"><GitBranch />版本演进</div>
        <div className="versions">
          {[...templates].sort((first, second) => first.version_no - second.version_no).map(item =>
            <Button className="version" key={item.template_id} aria-pressed={item === current}
              onClick={() => setVersion(item.template_id)}>
              <b>第 {item.version_no} 版</b><small>{status(item.status)}</small>
            </Button>)}
        </div>
        {isSelected ? <>
          <h2>映射审校</h2>
          <p>{groups.length} 组共 {current.field_count} 域，展示 {fields.length} 个代表项，{waiting.length} 项待审。</p>
          <div className="segments">
            {tabs.map(tab => <Button key={tab} aria-pressed={tab === filter} onClick={() => {
              setFilter(tab);
              const first = filtered(tab)[0];
              if (first) setFocus(first.field_id);
            }}>{tab}</Button>)}
          </div>
          <motion.div className="maplist" key={filter} {...rise}>
            {filtered(filter).map(item => <Button className="line" key={item.field_id} aria-pressed={field === item}
              onClick={() => setFocus(item.field_id)}>
              <div>{fieldName(item)}<small>{transforms[item.transform_id]} · {item.default_rule
                ? item.default_rule.enabled ? "默认开启" : "默认关闭" : "无默认项"}</small></div>
              {confirmed(item) ? <Check /> : <span className="warn">待审</span>}<ChevronRight />
            </Button>)}
            {!filtered(filter).length && <p>样例映射均已审校。</p>}
          </motion.div>
          {isDraft && <Button className="primary" disabled={!editable || pending || confirmed(field) || !filtered(filter).length}
            onClick={() => {
              approve(field.template_field_id);
              const next = waiting.find(item => item !== field);
              if (next) { setFilter("待审校"); setFocus(next.field_id); }
            }}><Check />{confirmed(field) ? "此映射已确认" : "确认此映射"}</Button>}
        </> : <motion.div {...rise}><h2>历史版本</h2>
          <p>创建于 {current.created_at?.slice(0, 10)}。当前样例只提供第 {selected.version_no} 版的映射明细。</p>
          <Button className="primary" onClick={() => setVersion(selected.template_id)}>查看第 {selected.version_no} 版</Button>
        </motion.div>}
        {message && <p role="alert">{message}</p>}
      </section>
    </div>
    <AnimatePresence>{publish && <Dialog title="发布模板草稿" close={() => setPublish(false)}>
      <p>本次只演示 {fields.length} 项映射的审批发布。发布后本版将锁定，不影响已有成品。</p>
      <Button className="primary" disabled={!isReady} onClick={() => void run(async () => {
        await actions.onPublishTemplate(current.template_id, current.etag);
        setPublish(false);
      })}>确认发布第 {current.version_no} 版</Button>
    </Dialog>}</AnimatePresence>
  </>;
}
