import type { Mapping, Template } from "./domain";
import { safeText } from "./ui";

export const transforms: Record<string,string> = {
  identity: "原值直填", ein_format: "税号格式化", date_iso: "标准日期", bool_yn: "是非简写",
  bool_yes_no: "是非全写", option_map: "选项匹配", format_join: "格式拼接", concat: "合并文本",
  split: "拆分文本", extract_part: "提取片段",
};

export const standardPaths: Record<string,string> = {
  "company.legal_name": "公司法定名称", "company.trade_name": "公司商号", "company.entity_type": "公司类型",
  "company.ein": "联邦税号", "company.registration_number": "注册号", "company.formation_date": "成立日期",
  "company.years_in_business": "经营年数", "company.registration_country": "注册国家",
  "company.registration_state": "注册州", "company.business_activity": "经营范围",
  "company.operating_country": "运营国家", "company.business_role": "业务角色",
  "company.parent_or_affiliates": "母公司与关联方", "company.ssn_or_cbp_id": "社保或海关编号",
  "address.physical.street": "经营地址", "address.physical.unit": "单元号", "address.physical.city": "城市",
  "address.physical.state": "州", "address.physical.zip": "邮编", "address.physical.country": "国家",
  "address.physical.full": "完整经营地址", "address.physical.type": "场地类型",
  "address.mailing.full": "邮寄地址", "address.registered.agent": "注册代理",
  "contact.primary_name": "联系人姓名", "contact.primary_title": "联系人职务", "contact.email": "联系邮箱",
  "contact.phone": "联系电话", "contact.company_phone": "公司电话", "contact.website": "公司网站",
  "importer.cbp_number": "海关进口商编码", "importer.prior_number": "原进口商编号",
  "importer.nonresident": "非居民进口商", "trade.broker_name": "报关行", "trade.broker_filer_code": "申报编码",
  "trade.primary_merchandise": "主要商品", "trade.top_countries": "主要贸易国", "trade.ports_of_entry": "入境口岸",
  "trade.shipment_modes": "运输方式", "people.authorized_signer.name": "授权签字人",
  "people.authorized_signer.title": "签字人职务", "people.authorized_signer.authority_basis": "授权依据",
  "application.requested_service": "申请服务", "application.bond_coverage": "担保范围",
  "application.activity_code": "业务代码", "application.aggregated_bond_amount": "累计担保金额",
  "application.cbp_insufficiency_notice": "海关保额不足通知", "application.existing_bond_number": "现有担保编号",
  "application.current_surety_company": "当前担保公司", "application.current_bond_amount": "当前担保金额",
  "application.current_bond_dates": "当前担保日期", "application.form_5106_filed": "已提交 5106 表",
  "application.form_5106_update_requested": "申请更新 5106 表", "application.form_5106_trade_name": "5106 表商号",
  "application.credit_requested": "申请授信", "application.credit_limit": "授信额度",
  "application.authorized_officer": "授权负责人", "application.completion_date": "填表日期",
  "application.typed_signature": "署名", "application.truthful_confirmation": "真实性确认",
  "application.service_requested": "申请服务类型", "application.requested_bond_limit": "申请保额",
  "application.effective_date": "期望生效日期", "application.reason": "申请理由",
  "checklist.address_proof_available": "地址证明", "checklist.articles_available": "公司章程",
  "checklist.ein_proof_available": "税号证明", "checklist.prior_bond_available": "历史担保记录",
  "compliance.deferred_excise_tax": "递延消费税", "compliance.usvi_rider_needed": "美属维尔京群岛附加条款",
  "compliance.prior_surety_declined": "既往拒保记录", "compliance.prior_bond_claims": "历史理赔记录",
  "compliance.cbp_sanction": "海关处罚", "compliance.cbp_fraud_investigation": "海关欺诈调查",
  "compliance.bankruptcy": "破产记录", "compliance.pending_lawsuits": "未决诉讼",
  "compliance.license_suspended": "执照暂停", "compliance.criminal_convictions": "刑事定罪",
  "compliance.outstanding_surety_obligations": "未清偿担保义务", "compliance.ad_cvd_subject": "反倾销或反补贴税",
};
export function pathName(path: string) {
  return standardPaths[path] ?? (path.startsWith("application.") ? "本次申请资料" : "档案信息");
}
export function fieldName(field: Mapping, index: number) {
  const title = safeText(field.tu).trim();
  const chinese = title.match(/[\u4e00-\u9fff][^/(（]*/)?.[0]?.trim();
  const single = field.field_paths.length === 1 && standardPaths[field.field_paths[0]!];
  const natural = title && !/^[\w.]+_[\w.]+$/.test(title) && title !== field.field_id;
  return chinese || single || (natural ? title : "表单项 " + (index+1));
}
export function templateName(t: Template) {
  const name = /^Customs-Bond(-|$)/i.test(t.template_key) ? "海关担保申请书" : safeText(t.template_key);
  return name + " · 第 " + t.version_no + " 版";
}
