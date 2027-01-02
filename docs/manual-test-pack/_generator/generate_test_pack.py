"""Generate a realistic manual E2E test pack for ai-parse-document.

Outputs (outside repository):
- 01_template/Enterprise_KYB_Bond_Application_Blank.pdf
- 02_company_docs/01_IRS_CP575A_EIN_Confirmation.pdf
- 02_company_docs/02_Oregon_Articles_of_Organization.pdf
- 02_company_docs/03_Oregon_Certificate_of_Good_Standing.pdf
- 02_company_docs/04_USPS_Commercial_Address_Verification.pdf
- 02_company_docs/05_Corporate_Contact_and_Signer_Confirmation.pdf
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass
from pathlib import Path

import pymupdf

BASE_DIR = Path(
    os.environ.get("APD_MANUAL_TEST_PACK_DIR", Path(__file__).resolve().parents[1])
)
TEMPLATE_DIR = BASE_DIR / "01_template"
DOCS_DIR = BASE_DIR / "02_company_docs"

CJK_FONT_PATH = Path(r"C:\Windows\Fonts\msyh.ttc")

# Letter page dimensions (points)
PAGE_W = 612.0
PAGE_H = 792.0

# Palette
NAVY = (0.06, 0.15, 0.27)
SLATE = (0.24, 0.30, 0.38)
MUTED = (0.45, 0.50, 0.57)
LIGHT_BG = (0.96, 0.97, 0.985)
CARD_BORDER = (0.82, 0.85, 0.90)
GOLD = (0.78, 0.59, 0.22)
FOREST = (0.11, 0.26, 0.20)
USPS_BLUE = (0.0, 0.29, 0.53)
USPS_RED = (0.85, 0.16, 0.11)
WHITE = (1.0, 1.0, 1.0)
BLACK = (0.08, 0.09, 0.11)
FIELD_FILL = (0.985, 0.99, 1.0)
FIELD_BORDER = (0.58, 0.65, 0.74)
REQ_RED = (0.75, 0.16, 0.16)


@dataclass(frozen=True)
class FieldSpec:
    page: int
    field_id: str
    tu: str
    label_en: str
    label_zh: str
    rect: tuple[float, float, float, float]  # (x0, y0, x1, y1) top-down PyMuPDF coords
    required: bool = False
    multiline: bool = False
    max_len: int = 0


def _ensure_dirs() -> None:
    TEMPLATE_DIR.mkdir(parents=True, exist_ok=True)
    DOCS_DIR.mkdir(parents=True, exist_ok=True)


def _reg_cjk_font(page: pymupdf.Page) -> str:
    return "china-s"


def _draw_footer(page: pymupdf.Page, text: str, page_label: str) -> None:
    page.draw_line((42, PAGE_H - 42), (PAGE_W - 42, PAGE_H - 42), color=CARD_BORDER, width=0.75)
    page.insert_text((42, PAGE_H - 28), text, fontname="helv", fontsize=7.5, color=MUTED)
    w = pymupdf.Font("helv").text_length(page_label, fontsize=7.5)
    page.insert_text((PAGE_W - 42 - w, PAGE_H - 28), page_label, fontname="helv", fontsize=7.5, color=MUTED)


def _draw_section_header(page: pymupdf.Page, y: float, num: str, title_en: str, title_zh: str, zh_font: str) -> None:
    bar = pymupdf.Rect(42, y, PAGE_W - 42, y + 19)
    page.draw_rect(bar, color=NAVY, fill=NAVY, width=0)
    page.draw_rect(pymupdf.Rect(42, y, 46, y + 19), color=GOLD, fill=GOLD, width=0)
    page.insert_text((53, y + 13), f"{num} / {title_en}", fontname="hebo", fontsize=8.5, color=WHITE)
    zh_w = pymupdf.Font(fontname="china-s").text_length(title_zh, fontsize=8.5)
    # Use approximate right-alignment with msyh/zh font
    page.insert_text((PAGE_W - 50 - max(zh_w, len(title_zh) * 9.0), y + 13), title_zh, fontname=zh_font, fontsize=8.5, color=(0.88, 0.92, 0.97))


def _add_template_field(page: pymupdf.Page, spec: FieldSpec, zh_font: str) -> None:
    x0, y0, x1, y1 = spec.rect
    # Label sits 11pt above the widget box
    lbl_y = y0 - 4
    en_text = spec.label_en
    page.insert_text((x0 + 1, lbl_y), en_text, fontname="hebo", fontsize=7.5, color=NAVY)
    en_w = pymupdf.Font("hebo").text_length(en_text, fontsize=7.5)
    next_x = x0 + 1 + en_w + 3
    if spec.required:
        page.insert_text((next_x, lbl_y + 0.5), "*", fontname="hebo", fontsize=9.0, color=REQ_RED)
        next_x += 8
    if spec.label_zh and (next_x + 4) < x1 - 24:
        page.insert_text((next_x + 3, lbl_y), spec.label_zh, fontname=zh_font, fontsize=7.2, color=MUTED)

    widget = pymupdf.Widget()
    widget.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
    widget.field_name = spec.field_id
    widget.field_label = spec.tu
    widget.rect = pymupdf.Rect(x0, y0, x1, y1)
    widget.border_color = FIELD_BORDER
    widget.border_width = 0.8
    widget.fill_color = FIELD_FILL
    widget.text_font = "Helv"
    widget.text_fontsize = 9.0
    widget.text_color = BLACK
    flags = 0
    if spec.required:
        flags |= 2
    if spec.multiline:
        flags |= 4096
    widget.field_flags = flags
    if spec.max_len > 0:
        widget.text_maxlen = spec.max_len
    page.add_widget(widget)


def build_blank_template() -> Path:
    doc = pymupdf.open()
    try:
        fields: list[FieldSpec] = [
            # Section 01: Application Request (y=130)
            FieldSpec(
                page=1,
                field_id="app_service_requested",
                tu="Service requested / 申请服务类型 (New / Replace / Renewal)",
                label_en="Service Requested (New / Replace / Renewal)",
                label_zh="申请服务类型",
                rect=(42, 166, 298, 186),
                required=True,
            ),
            FieldSpec(
                page=1,
                field_id="app_bond_limit",
                tu="Requested bond limit (USD) / 申请保额 ($)",
                label_en="Requested Bond Limit (USD)",
                label_zh="申请保额",
                rect=(314, 166, 570, 186),
                required=True,
            ),
            FieldSpec(
                page=1,
                field_id="app_effective_date",
                tu="Effective date requested (YYYY-MM-DD) / 期望生效日期",
                label_en="Effective Date Requested (YYYY-MM-DD)",
                label_zh="期望生效日期",
                rect=(42, 206, 298, 226),
            ),
            FieldSpec(
                page=1,
                field_id="app_authorized_officer",
                tu="Name & title of authorized officer / 法定授权人姓名职务",
                label_en="Authorized Officer Name & Title",
                label_zh="法定授权人姓名职务",
                rect=(314, 206, 570, 226),
            ),
            # Section 02: Legal Entity & Tax Identity (y=242)
            FieldSpec(
                page=1,
                field_id="co_legal_name",
                tu="Exact legal entity name / 完整法律公司名称",
                label_en="Exact Legal Entity Name",
                label_zh="完整法律公司名称",
                rect=(42, 278, 570, 298),
                required=True,
            ),
            FieldSpec(
                page=1,
                field_id="co_trade_name",
                tu="DBA / Trade name / 商号或别名",
                label_en="DBA / Trade Name",
                label_zh="商号或别名",
                rect=(42, 318, 360, 338),
            ),
            FieldSpec(
                page=1,
                field_id="co_entity_type",
                tu="Entity type / 公司类型 (LLC / INC / CORP)",
                label_en="Entity Type",
                label_zh="公司类型",
                rect=(374, 318, 570, 338),
            ),
            FieldSpec(
                page=1,
                field_id="co_ein",
                tu="EIN / FEIN / 公司联邦税号 (NN-NNNNNNN)",
                label_en="Federal EIN / FEIN",
                label_zh="公司联邦税号",
                rect=(42, 358, 298, 378),
                required=True,
            ),
            FieldSpec(
                page=1,
                field_id="co_reg_number",
                tu="State registration / File number / 州登记编号",
                label_en="State Registration / File No.",
                label_zh="州登记编号",
                rect=(314, 358, 570, 378),
            ),
            FieldSpec(
                page=1,
                field_id="co_formation_date",
                tu="Formation date (YYYY-MM-DD) / 注册成立日期",
                label_en="Formation Date",
                label_zh="注册成立日期",
                rect=(42, 398, 298, 418),
                required=True,
            ),
            FieldSpec(
                page=1,
                field_id="co_formation_jurisdiction",
                tu="State / Country of formation / 注册州及国家",
                label_en="State / Country of Formation",
                label_zh="注册州及国家",
                rect=(314, 398, 570, 418),
            ),
            FieldSpec(
                page=1,
                field_id="co_business_activity",
                tu="Business activity or industry / 主要经营业务",
                label_en="Primary Business Activity or Industry",
                label_zh="主要经营业务（必填）",
                rect=(42, 438, 570, 468),
                required=True,
                multiline=True,
            ),
            FieldSpec(
                page=1,
                field_id="imp_cbp_number",
                tu="CBP importer number / 海关进口商编码",
                label_en="CBP Importer Number",
                label_zh="海关进口商编码",
                rect=(42, 488, 298, 508),
            ),
            FieldSpec(
                page=1,
                field_id="imp_nonresident",
                tu="Nonresident importer? (Y/N) / 是否为非美国居民进口商",
                label_en="Nonresident Importer? (Y/N)",
                label_zh="是否为非美国居民进口商",
                rect=(314, 488, 570, 508),
            ),
            # Section 03: Physical Address & Registered Agent (y=524)
            FieldSpec(
                page=1,
                field_id="addr_physical_street",
                tu="Principal physical street address / 实际街道地址",
                label_en="Principal Physical Street Address",
                label_zh="实际街道地址",
                rect=(42, 560, 400, 580),
                required=True,
            ),
            FieldSpec(
                page=1,
                field_id="addr_physical_unit",
                tu="Suite / Unit / Floor / 门牌单元",
                label_en="Suite / Unit / Floor",
                label_zh="门牌单元",
                rect=(414, 560, 570, 580),
            ),
            FieldSpec(
                page=1,
                field_id="addr_physical_cszc",
                tu="City, State, ZIP, Country / 城市、州、邮编、国家",
                label_en="City, State, ZIP, Country",
                label_zh="城市、州、邮编、国家",
                rect=(42, 600, 570, 620),
                required=True,
            ),
            FieldSpec(
                page=1,
                field_id="addr_mailing_full",
                tu="Mailing address / 邮寄地址",
                label_en="Official Mailing Address",
                label_zh="邮寄地址",
                rect=(42, 640, 570, 660),
            ),
            FieldSpec(
                page=1,
                field_id="addr_registered_agent",
                tu="U.S. service of process / Registered agent / 美国送达代理",
                label_en="U.S. Registered Agent / Service of Process",
                label_zh="美国送达代理",
                rect=(42, 680, 570, 700),
            ),

            # --- Page 2 ---
            # Section 04: Primary Contact & Authorized Signer (y=82)
            FieldSpec(
                page=2,
                field_id="contact_primary_name",
                tu="Primary contact full legal name / 主要联系人全名",
                label_en="Primary Contact Full Legal Name",
                label_zh="主要联系人全名",
                rect=(42, 118, 298, 138),
            ),
            FieldSpec(
                page=2,
                field_id="auth_signer_name",
                tu="Authorized signer name / 授权签字人英文全名",
                label_en="Authorized Signer Full Legal Name",
                label_zh="授权签字人英文全名",
                rect=(314, 118, 570, 138),
                required=True,
            ),
            FieldSpec(
                page=2,
                field_id="contact_email",
                tu="Primary contact email / 主要联系邮箱",
                label_en="Primary Contact Email Address",
                label_zh="主要联系邮箱",
                rect=(42, 158, 298, 178),
            ),
            FieldSpec(
                page=2,
                field_id="contact_phone",
                tu="Primary contact direct phone / 主要联系电话",
                label_en="Primary Contact Direct Phone",
                label_zh="主要联系电话",
                rect=(314, 158, 570, 178),
            ),
            # Section 05: Supporting Document Checklist (y=198)
            FieldSpec(
                page=2,
                field_id="chk_articles",
                tu="Articles / Formation certificate available (Y/N) / 注册证明已备齐",
                label_en="Formation Proof (Y/N)",
                label_zh="注册证明已备齐",
                rect=(42, 234, 210, 254),
            ),
            FieldSpec(
                page=2,
                field_id="chk_ein_proof",
                tu="IRS CP575 / 147C / EIN proof available (Y/N) / EIN证明已备齐",
                label_en="IRS EIN Proof (Y/N)",
                label_zh="EIN证明已备齐",
                rect=(222, 234, 390, 254),
            ),
            FieldSpec(
                page=2,
                field_id="chk_address_proof",
                tu="Physical address support / lease / utility proof available (Y/N) / 地址证明已备齐",
                label_en="Address Proof (Y/N)",
                label_zh="地址证明已备齐",
                rect=(402, 234, 570, 254),
            ),
            # Section 06: Underwriting & Compliance Declarations (y=276)
            FieldSpec(
                page=2,
                field_id="comp_bankruptcy",
                tu="Current or previous business/owner bankruptcy? (Y/N) / 破产记录声明",
                label_en="Any Current or Previous Business / Owner Bankruptcy? (Y/N)",
                label_zh="破产记录声明",
                rect=(42, 312, 570, 332),
            ),
            FieldSpec(
                page=2,
                field_id="comp_lawsuits",
                tu="Pending lawsuits, judgments or liens? (Y/N) / 未决诉讼或留置权声明",
                label_en="Any Pending Lawsuits, Judgments or Tax Liens? (Y/N)",
                label_zh="未决诉讼或留置权声明",
                rect=(42, 352, 570, 372),
            ),
        ]

        p1 = doc.new_page(width=PAGE_W, height=PAGE_H)
        zh1 = _reg_cjk_font(p1)

        # --- Page 1 Header Banner ---
        p1.draw_rect(pymupdf.Rect(0, 0, PAGE_W, 84), color=NAVY, fill=NAVY, width=0)
        p1.draw_rect(pymupdf.Rect(0, 84, PAGE_W, 88), color=GOLD, fill=GOLD, width=0)
        p1.insert_text((42, 34), "ENTERPRISE KYB & CUSTOMS BOND APPLICATION", fontname="hebo", fontsize=14.5, color=WHITE)
        p1.insert_text((42, 52), "Cross-Border Corporate Onboarding & Surety Intake Form (Bilingual EN / CN)", fontname="helv", fontsize=8.8, color=(0.82, 0.87, 0.94))
        p1.insert_text((42, 68), "企业准入建档与海关担保申请表（空白标准模板）", fontname=zh1, fontsize=8.5, color=(0.93, 0.84, 0.62))

        badge = pymupdf.Rect(468, 22, 570, 62)
        p1.draw_rect(badge, color=GOLD, fill=(0.10, 0.22, 0.37), width=1.0)
        p1.insert_text((479, 38), "FORM KYB-2026", fontname="hebo", fontsize=8.5, color=GOLD)
        p1.insert_text((479, 52), "REV 1.0  |  BLANK", fontname="helv", fontsize=7.2, color=WHITE)

        notice = pymupdf.Rect(42, 94, PAGE_W - 42, 124)
        p1.draw_rect(notice, color=CARD_BORDER, fill=LIGHT_BG, width=0.7)
        rc = p1.insert_textbox(
            pymupdf.Rect(50, 97, PAGE_W - 50, 123),
            "INSTRUCTIONS: Complete all required fields marked with (*). Use YYYY-MM-DD for dates and NN-NNNNNNN for U.S. EIN. "
            "Attach supporting corporate formation, IRS EIN confirmation, and standardized address verification records.",
            fontname="helv",
            fontsize=7.0,
            color=SLATE,
        )
        assert rc >= 0, f"Notice textbox overflowed: {rc}"

        _draw_section_header(p1, 130, "01", "APPLICATION REQUEST", "本次申请信息", zh1)
        _draw_section_header(p1, 242, "02", "LEGAL ENTITY & TAX IDENTITY", "公司法律主体与税号", zh1)
        _draw_section_header(p1, 524, "03", "OPERATING ADDRESS & REGISTERED AGENT", "经营地址与送达代理", zh1)
        _draw_footer(p1, "ENTERPRISE KYB & BOND ONBOARDING  |  CONFIDENTIAL", "Page 1 of 2")
        for spec in fields:
            if spec.page == 1:
                _add_template_field(p1, spec, zh1)

        # --- Page 2 Header ---
        p2 = doc.new_page(width=PAGE_W, height=PAGE_H)
        zh2 = _reg_cjk_font(p2)
        p2.draw_rect(pymupdf.Rect(0, 0, PAGE_W, 58), color=NAVY, fill=NAVY, width=0)
        p2.draw_rect(pymupdf.Rect(0, 58, PAGE_W, 61), color=GOLD, fill=GOLD, width=0)
        p2.insert_text((42, 34), "ENTERPRISE KYB & CUSTOMS BOND APPLICATION", fontname="hebo", fontsize=11.5, color=WHITE)
        p2.insert_text((42, 48), "Continued — Contacts, Document Checklist & Compliance Attestation", fontname="helv", fontsize=8.0, color=(0.82, 0.87, 0.94))
        p2.insert_text((488, 36), "FORM KYB-2026", fontname="hebo", fontsize=8.5, color=GOLD)

        _draw_section_header(p2, 82, "04", "PRIMARY CONTACT & AUTHORIZED SIGNER", "联系人与授权签字人", zh2)
        _draw_section_header(p2, 198, "05", "SUPPORTING DOCUMENT CHECKLIST", "备齐资料核对清单", zh2)
        _draw_section_header(p2, 276, "06", "UNDERWRITING & COMPLIANCE DECLARATIONS", "合规声明（支持套用默认）", zh2)
        _draw_section_header(p2, 404, "07", "APPLICANT CERTIFICATION & EXECUTION", "申请人真实性声明与签章", zh2)

        cert_box = pymupdf.Rect(42, 434, PAGE_W - 42, 590)
        p2.draw_rect(cert_box, color=CARD_BORDER, fill=LIGHT_BG, width=0.8)
        p2.insert_textbox(
            pymupdf.Rect(54, 444, PAGE_W - 54, 515),
            "CERTIFICATION: The undersigned officer certifies that all statements, taxpayer identification numbers, corporate registration details, "
            "and supporting attachments submitted in connection with this application are true, accurate, and complete as of the filing date. "
            "Any material change in legal entity status, physical business location, or beneficial ownership shall be reported promptly.",
            fontname="helv",
            fontsize=8.2,
            color=SLATE,
        )
        p2.draw_line((54, 558), (330, 558), color=SLATE, width=0.8)
        p2.insert_text((54, 571), "Authorized Officer Signature (Manual Wet / E-Sign Upon Issue)", fontname="helv", fontsize=7.5, color=MUTED)
        p2.draw_line((360, 558), (558, 558), color=SLATE, width=0.8)
        p2.insert_text((360, 571), "Execution Date (YYYY-MM-DD)", fontname="helv", fontsize=7.5, color=MUTED)

        _draw_footer(p2, "ENTERPRISE KYB & BOND ONBOARDING  |  CONFIDENTIAL", "Page 2 of 2")

        for spec in fields:
            if spec.page == 2:
                _add_template_field(p2, spec, zh2)

        doc.subset_fonts()
        out_path = TEMPLATE_DIR / "Enterprise_KYB_Bond_Application_Blank.pdf"
        doc.save(out_path, deflate=True, garbage=4)
        return out_path
    finally:
        doc.close()


def _draw_signature(page: pymupdf.Page, x: float, y: float, color: tuple[float, float, float] = (0.10, 0.22, 0.45)) -> None:
    """Draw a smooth vector cursive signature."""
    pts = [
        (x, y),
        (x + 8, y - 14),
        (x + 15, y - 2),
        (x + 24, y - 11),
        (x + 31, y + 1),
        (x + 42, y - 8),
        (x + 56, y - 3),
        (x + 68, y - 13),
        (x + 76, y - 1),
        (x + 95, y - 5),
        (x + 112, y - 3),
    ]
    for i in range(len(pts) - 1):
        page.draw_line(pts[i], pts[i + 1], color=color, width=1.15)


def _draw_official_seal(page: pymupdf.Page, cx: float, cy: float, radius: float, title_top: str, title_bot: str, color: tuple[float, float, float]) -> None:
    """Draw a clean vector circular corporate/state seal."""
    page.draw_circle((cx, cy), radius, color=color, width=1.6)
    page.draw_circle((cx, cy), radius - 4.5, color=color, width=0.7)
    page.draw_circle((cx, cy), radius - 14, color=color, width=0.7)
    # Inner star / emblem lines
    for i in range(8):
        ang = i * math.pi / 4.0
        x1 = cx + (radius - 13) * math.cos(ang)
        y1 = cy + (radius - 13) * math.sin(ang)
        x2 = cx + (radius - 5) * math.cos(ang)
        y2 = cy + (radius - 5) * math.sin(ang)
        page.draw_line((x1, y1), (x2, y2), color=color, width=0.5)
    w1 = pymupdf.Font("hebo").text_length(title_top, fontsize=5.8)
    page.insert_text((cx - w1 / 2, cy - 2), title_top, fontname="hebo", fontsize=5.8, color=color)
    w2 = pymupdf.Font("helv").text_length(title_bot, fontsize=5.2)
    page.insert_text((cx - w2 / 2, cy + 6), title_bot, fontname="helv", fontsize=5.2, color=color)


def build_doc_01_irs_cp575() -> Path:
    doc = pymupdf.open()
    try:
        p = doc.new_page(width=PAGE_W, height=PAGE_H)
        # Classic IRS header
        p.insert_text((48, 54), "DEPARTMENT OF THE TREASURY", fontname="hebo", fontsize=10.5, color=BLACK)
        p.insert_text((48, 68), "INTERNAL REVENUE SERVICE", fontname="hebo", fontsize=10.5, color=BLACK)
        p.insert_text((48, 81), "PHILADELPHIA, PA 19255", fontname="helv", fontsize=9.0, color=SLATE)
        p.draw_line((48, 92), (564, 92), color=BLACK, width=1.4)

        # Notice details box (right)
        p.draw_rect(pymupdf.Rect(344, 106, 564, 186), color=CARD_BORDER, fill=LIGHT_BG, width=0.8)
        p.insert_text((354, 122), "Date of this notice: 08-19-2020", fontname="helv", fontsize=8.5, color=BLACK)
        p.insert_text((354, 137), "Employer Identification Number: 85-4193620", fontname="hebo", fontsize=8.5, color=BLACK)
        p.insert_text((354, 152), "Form: SS-4", fontname="helv", fontsize=8.5, color=BLACK)
        p.insert_text((354, 166), "Number of this notice: CP 575 A", fontname="hebo", fontsize=8.5, color=BLACK)
        p.insert_text((354, 180), "For assistance call: 1-800-829-4933", fontname="helv", fontsize=8.0, color=SLATE)

        # Recipient window block (left) - note ALL CAPS legal name (deliberate case diff vs Articles)
        p.insert_text((58, 132), "PACIFIC CREST OUTDOOR GEAR LLC", fontname="cour", fontsize=10.0, color=BLACK)
        p.insert_text((58, 146), "% MARCUS HAYES", fontname="cour", fontsize=10.0, color=BLACK)
        p.insert_text((58, 160), "2450 NW NICOLAI ST", fontname="cour", fontsize=10.0, color=BLACK)
        p.insert_text((58, 174), "PORTLAND, OR 97210", fontname="cour", fontsize=10.0, color=BLACK)

        p.insert_text((48, 228), "WE ASSIGNED YOU AN EMPLOYER IDENTIFICATION NUMBER", fontname="hebo", fontsize=11.0, color=BLACK)
        p.draw_line((48, 236), (564, 236), color=CARD_BORDER, width=0.8)

        p.insert_textbox(
            pymupdf.Rect(48, 248, 564, 345),
            "Thank you for applying for an Employer Identification Number (EIN). We assigned you EIN 85-4193620. "
            "This EIN will identify you, your business accounts, tax returns, and documents, even if you have no employees. "
            "Please keep this notice in your permanent records.\n\n"
            "When filing tax documents, payments, and related correspondence, it is very important that you use your EIN and "
            "complete name and address exactly as shown above. Any variation may cause a delay in processing, result in "
            "incorrect information in your account, or even cause you to be assigned more than one EIN.",
            fontname="helv",
            fontsize=9.2,
            color=BLACK,
        )

        p.draw_rect(pymupdf.Rect(48, 360, 564, 468), color=CARD_BORDER, fill=LIGHT_BG, width=0.8)
        p.insert_text((60, 380), "IMPORTANT FILING INFORMATION", fontname="hebo", fontsize=9.2, color=NAVY)
        p.insert_textbox(
            pymupdf.Rect(60, 390, 552, 460),
            "Based on the information received from you or your representative, you must file the following form(s) by the date(s) shown:\n"
            "  - Form 1065 (U.S. Return of Partnership Income) / Form 1120 if electing corporate classification: 03/15/2021\n"
            "  - Electronic Federal Tax Payment System (EFTPS) enrollment notice issued separately.\n"
            "If you need to update your business mailing address or responsible party, file Form 8822-B.",
            fontname="helv",
            fontsize=8.6,
            color=SLATE,
        )

        p.insert_textbox(
            pymupdf.Rect(48, 488, 564, 560),
            "IMPORTANT REMINDERS:\n"
            "* Keep a copy of this notice in your permanent records. This notice is issued only one time and the IRS will not be able to generate a duplicate copy for you.\n"
            "* You may give a copy of this notice to banks, customs sureties, or state licensing agencies requiring EIN verification.",
            fontname="helv",
            fontsize=8.6,
            color=SLATE,
        )

        # Tear-off stub
        p.draw_line((48, 650), (564, 650), color=MUTED, width=0.8, dashes="[4 3]")
        p.insert_text((48, 672), "INTERNAL REVENUE SERVICE  |  NOTICE CP 575 A  |  OFFICIAL TAXPAYER RECORD", fontname="hebo", fontsize=8.0, color=MUTED)
        p.insert_text((48, 688), "Reference: 85-4193620   |   Notice Code: CP 575 A   |   Retain for KYB & Customs Compliance", fontname="helv", fontsize=8.0, color=MUTED)

        out_path = DOCS_DIR / "01_IRS_CP575A_EIN_Confirmation.pdf"
        doc.save(out_path, deflate=True, garbage=4)
        return out_path
    finally:
        doc.close()


def build_doc_02_articles() -> Path:
    doc = pymupdf.open()
    try:
        p = doc.new_page(width=PAGE_W, height=PAGE_H)
        # Official Oregon Corporation Division Header
        p.draw_rect(pymupdf.Rect(36, 34, PAGE_W - 36, 102), color=FOREST, fill=FOREST, width=0)
        p.draw_rect(pymupdf.Rect(36, 102, PAGE_W - 36, 106), color=GOLD, fill=GOLD, width=0)
        _draw_official_seal(p, 74, 68, 24, "OREGON", "CORP DIV", GOLD)
        p.insert_text((112, 60), "STATE OF OREGON — CORPORATION DIVISION", fontname="hebo", fontsize=12.5, color=WHITE)
        p.insert_text((112, 77), "ARTICLES OF ORGANIZATION (LIMITED LIABILITY COMPANY)", fontname="hebo", fontsize=10.0, color=(0.86, 0.94, 0.89))
        p.insert_text((112, 91), "Oregon Revised Statutes Chapter 63  |  Public Business Registry Filing", fontname="helv", fontsize=7.8, color=(0.76, 0.86, 0.80))

        # FILED Stamp box
        p.draw_rect(pymupdf.Rect(422, 118, 574, 174), color=FOREST, fill=(0.94, 0.98, 0.95), width=1.4)
        p.insert_text((434, 136), "FILED & APPROVED", fontname="hebo", fontsize=9.5, color=FOREST)
        p.insert_text((434, 151), "File Number: OR-92847105", fontname="helv", fontsize=8.3, color=BLACK)
        p.insert_text((434, 165), "Formation Date: 2020-08-14", fontname="helv", fontsize=8.3, color=BLACK)

        p.insert_text((40, 138), "OFFICIAL FILING RECORD", fontname="hebo", fontsize=11.0, color=FOREST)
        p.insert_text((40, 154), "Certificate of Organization — Domestic Limited Liability Company", fontname="helv", fontsize=8.8, color=SLATE)

        def draw_section(y: float, title: str, rows: list[str]) -> float:
            p.draw_rect(pymupdf.Rect(40, y, PAGE_W - 40, y + 20), color=LIGHT_BG, fill=(0.92, 0.95, 0.93), width=0.6)
            p.insert_text((48, y + 13.5), title, fontname="hebo", fontsize=9.2, color=FOREST)
            cur_y = y + 34
            for line in rows:
                p.insert_text((48, cur_y), line, fontname="helv", fontsize=9.2, color=BLACK)
                p.draw_line((48, cur_y + 5), (PAGE_W - 48, cur_y + 5), color=(0.90, 0.92, 0.94), width=0.5)
                cur_y += 20
            return cur_y + 6

        y = 190.0
        y = draw_section(
            y,
            "ARTICLE I — ENTITY IDENTIFICATION",
            [
                "Entity Name: Pacific Crest Outdoor Gear LLC",
                "Entity Type: Limited Liability Company",
                "State of Formation: Oregon",
                "Operating Country: US",
                "DBA / Trade Name: Pacific Crest Outfitters",
            ],
        )
        y = draw_section(
            y,
            "ARTICLE II — PRINCIPAL OFFICE & MAILING ADDRESS",
            [
                "Principal Address: 2450 NW Nicolai St, Suite 200, Portland, OR 97210",
                "Mailing Address PO Box 10482, Portland, OR 97296",
            ],
        )
        y = draw_section(
            y,
            "ARTICLE III — REGISTERED AGENT FOR SERVICE OF PROCESS",
            [
                "Agent Name Oregon Corporate Services LLC",
                "Registered Agent Address: 780 Commercial St SE, Suite 100, Salem, OR 97301",
            ],
        )
        y = draw_section(
            y,
            "ARTICLE IV — BUSINESS PURPOSE & AUTHORIZED SIGNER",
            [
                "Business Purpose: Import and wholesale distribution of technical outdoor apparel, footwear, and camping gear.",
                "Authorized Signer: Marcus Hayes",
                "Primary Contact: Marcus Hayes",
                "Email: marcus.hayes@pacificcrest.example",
                "Phone: +1-503-555-0194",
            ],
        )

        # Organizer Execution Block
        p.draw_rect(pymupdf.Rect(40, y + 4, PAGE_W - 40, y + 72), color=CARD_BORDER, fill=LIGHT_BG, width=0.7)
        p.insert_text((52, y + 20), "EXECUTION BY ORGANIZER / MANAGING MEMBER", fontname="hebo", fontsize=8.3, color=SLATE)
        _draw_signature(p, 58, y + 48, color=FOREST)
        p.draw_line((52, y + 54), (270, y + 54), color=SLATE, width=0.7)
        p.insert_text((52, y + 65), "Marcus Hayes, Organizer & Managing Member", fontname="helv", fontsize=8.0, color=MUTED)
        p.insert_text((360, y + 48), "Signed Date: 2020-08-14", fontname="helv", fontsize=8.5, color=BLACK)

        _draw_footer(p, "STATE OF OREGON CORPORATION DIVISION  |  ARTICLES OF ORGANIZATION (LLC)", "Document 02 — Page 1")

        out_path = DOCS_DIR / "02_Oregon_Articles_of_Organization.pdf"
        doc.save(out_path, deflate=True, garbage=4)
        return out_path
    finally:
        doc.close()


def build_doc_03_good_standing() -> Path:
    doc = pymupdf.open()
    try:
        p = doc.new_page(width=PAGE_W, height=PAGE_H)
        # Double certificate border
        p.draw_rect(pymupdf.Rect(24, 24, PAGE_W - 24, PAGE_H - 24), color=NAVY, width=2.2)
        p.draw_rect(pymupdf.Rect(30, 30, PAGE_W - 30, PAGE_H - 30), color=GOLD, width=1.0)

        _draw_official_seal(p, PAGE_W / 2, 84, 34, "STATE OF", "OREGON", GOLD)

        title = "SECRETARY OF STATE - CERTIFICATE OF GOOD STANDING"
        tw = pymupdf.Font("hebo").text_length(title, fontsize=13.0)
        p.insert_text(((PAGE_W - tw) / 2, 144), title, fontname="hebo", fontsize=13.0, color=NAVY)

        sub = "Notice of Filing Confirmation  |  Official Business Registry Extract"
        sw = pymupdf.Font("helv").text_length(sub, fontsize=9.2)
        p.insert_text(((PAGE_W - sw) / 2, 162), sub, fontname="helv", fontsize=9.2, color=GOLD)

        p.draw_line((54, 176), (PAGE_W - 54, 176), color=CARD_BORDER, width=1.0)

        p.insert_textbox(
            pymupdf.Rect(54, 190, PAGE_W - 54, 255),
            "I, Secretary of State of the State of Oregon, Custodian of the Great Seal and Official Records of the Corporation Division, "
            "do hereby certify that the entity named below is duly organized under the laws of the State of Oregon, has filed all required "
            "annual reports and paid all statutory fees due as of the verification date, and remains active and in good standing.",
            fontname="tiro",
            fontsize=10.2,
            color=BLACK,
        )

        p.draw_rect(pymupdf.Rect(54, 266, PAGE_W - 54, 540), color=CARD_BORDER, fill=LIGHT_BG, width=0.9)
        p.insert_text((68, 288), "CERTIFIED ENTITY REGISTRY DETAILS", fontname="hebo", fontsize=9.5, color=NAVY)
        p.draw_line((68, 295), (PAGE_W - 68, 295), color=GOLD, width=1.0)

        details = [
            "Entity Name: Pacific Crest Outdoor Gear LLC",
            "Entity Type: Limited Liability Company",
            "State of Formation: Oregon",
            "File Number: OR-92847105",
            "Formation Date: 2020-08-14",
            "DBA / Trade Name: Pacific Crest Outfitters",
            "Operating Country: US",
            "Authorized Signer: Marcus Hayes",
            "Primary Contact: Marcus Hayes",
            "Email: marcus.hayes@pacificcrest.example",
            "Phone: +1-503-555-0194",
            "Filing Status: Active / Good Standing",
        ]
        cy = 316
        for item in details:
            p.insert_text((68, cy), item, fontname="helv", fontsize=9.3, color=BLACK)
            cy += 18.5

        # Seal & Certifier Signature
        _draw_official_seal(p, 128, 632, 36, "GREAT SEAL", "OREGON SOS", NAVY)
        _draw_signature(p, 355, 628, color=NAVY)
        p.draw_line((344, 638), (546, 638), color=BLACK, width=0.8)
        p.insert_text((344, 652), "Office of the Secretary of State — Corporation Division", fontname="hebo", fontsize=8.3, color=BLACK)
        p.insert_text((344, 666), "Certificate Verification ID: OR-CGS-2026-88412", fontname="helv", fontsize=8.0, color=MUTED)

        p.insert_text((54, 738), "PUBLIC RECORD VERIFICATION  |  AUTHENTICATED DIGITAL EXTRACT", fontname="helv", fontsize=7.5, color=MUTED)

        out_path = DOCS_DIR / "03_Oregon_Certificate_of_Good_Standing.pdf"
        doc.save(out_path, deflate=True, garbage=4)
        return out_path
    finally:
        doc.close()


def build_doc_04_usps_address() -> Path:
    doc = pymupdf.open()
    try:
        p = doc.new_page(width=PAGE_W, height=PAGE_H)
        # USPS Header
        p.draw_rect(pymupdf.Rect(36, 36, PAGE_W - 36, 94), color=USPS_BLUE, fill=USPS_BLUE, width=0)
        p.draw_rect(pymupdf.Rect(36, 94, PAGE_W - 36, 99), color=USPS_RED, fill=USPS_RED, width=0)
        p.insert_text((52, 62), "UNITED STATES POSTAL SERVICE - ADDRESS VERIFICATION", fontname="hebo", fontsize=12.5, color=WHITE)
        p.insert_text((52, 80), "ZIP Code Lookup  |  Standardized Address & Delivery Point Confirmation", fontname="helv", fontsize=8.8, color=(0.86, 0.92, 0.98))

        p.draw_rect(pymupdf.Rect(36, 118, PAGE_W - 36, 315), color=CARD_BORDER, fill=LIGHT_BG, width=0.9)
        p.insert_text((52, 142), "STANDARDIZED COMMERCIAL DELIVERY RECORD", fontname="hebo", fontsize=10.0, color=USPS_BLUE)
        p.draw_line((52, 150), (PAGE_W - 52, 150), color=USPS_BLUE, width=1.0)

        rows = [
            "Entity Name: Pacific Crest Outdoor Gear LLC",
            "Standardized Address: 2450 NW Nicolai St, Suite 210, Portland, OR 97210-1842",
            "ZIP+4 Code: 97210-1842",
            "Carrier Route: C014",
            "Record Type: Commercial Multi-Suite Building",
            "Delivery Point Validation: Confirmed (Active Deliverable Suite)",
        ]
        cy = 176
        for r in rows:
            p.insert_text((52, cy), r, fontname="helv", fontsize=9.6, color=BLACK)
            cy += 22

        # Postal barcode decorative vector block
        p.draw_rect(pymupdf.Rect(36, 336, PAGE_W - 36, 442), color=CARD_BORDER, fill=WHITE, width=0.8)
        p.insert_text((52, 356), "INTELLIGENT MAIL BARCODE (IMb) & DPV FOOTNOTES", fontname="hebo", fontsize=8.6, color=SLATE)
        bx = 52.0
        pattern = [1, 3, 2, 0, 2, 1, 3, 1, 2, 3, 0, 1, 2, 2, 3, 1, 0, 2, 3, 1, 1, 2, 3, 0, 2, 1, 3, 2, 1, 0, 3, 2, 1, 2, 3, 1]
        for code in pattern:
            top_y = 374 if code in (1, 3) else 380
            bot_y = 398 if code in (2, 3) else 390
            p.draw_line((bx, top_y), (bx, bot_y), color=BLACK, width=1.8)
            bx += 5.0
        p.insert_text((52, 420), "DPV Confirmation: Y (Primary & Secondary Suite 210 Confirmed)   |   CMRA: N   |   Vacant: N", fontname="helv", fontsize=8.2, color=MUTED)

        _draw_footer(p, "USPS ADDRESS VERIFICATION & ZIP+4 STANDARDIZATION SYSTEM", "Document 04 — Page 1")

        out_path = DOCS_DIR / "04_USPS_Commercial_Address_Verification.pdf"
        doc.save(out_path, deflate=True, garbage=4)
        return out_path
    finally:
        doc.close()


def build_doc_05_contact_confirmation() -> Path:
    doc = pymupdf.open()
    try:
        p = doc.new_page(width=PAGE_W, height=PAGE_H)
        # Company letterhead with mountain crest emblem
        p.draw_rect(pymupdf.Rect(42, 38, PAGE_W - 42, 100), color=LIGHT_BG, fill=LIGHT_BG, width=0.8)
        # Minimalist mountain vector logo
        p.draw_polyline([(58, 84), (72, 54), (84, 72), (96, 50), (112, 84)], color=FOREST, width=2.2)
        p.draw_line((54, 84), (116, 84), color=GOLD, width=1.5)

        p.insert_text((132, 64), "PACIFIC CREST OUTDOOR GEAR LLC", fontname="hebo", fontsize=13.0, color=NAVY)
        p.insert_text((132, 80), "Technical Apparel & Expedition Equipment  |  Corporate Operations", fontname="helv", fontsize=8.6, color=SLATE)
        p.draw_line((42, 108), (PAGE_W - 42, 108), color=FOREST, width=1.6)

        p.insert_text((42, 142), "CORPORATE CONTACT & AUTHORIZED SIGNER CONFIRMATION", fontname="hebo", fontsize=11.5, color=NAVY)
        p.insert_text((42, 160), "Internal KYB Compliance & Onboarding Reference Memorandum", fontname="helv", fontsize=8.8, color=MUTED)

        p.draw_rect(pymupdf.Rect(42, 180, PAGE_W - 42, 340), color=CARD_BORDER, fill=WHITE, width=0.9)
        lines = [
            "Company Reference: Pacific Crest Outdoor Gear LLC",
            "Primary Contact Email: marcus.hayes@pacificcrest.example",
            "Phone: +1-503-555-0194",
            "Authorized Representative: Marcus Hayes (Managing Member)",
            "Corporate Website: www.pacificcrest.example",
            "Operations Hub: Portland Distribution Facility, Oregon",
        ]
        cy = 208
        for line in lines:
            p.insert_text((58, cy), line, fontname="helv", fontsize=9.6, color=BLACK)
            cy += 22

        p.insert_textbox(
            pymupdf.Rect(42, 362, PAGE_W - 42, 435),
            "To Whom It May Concern:\n"
            "This memorandum confirms the official primary contact email and direct business telephone line designated by "
            "Pacific Crest Outdoor Gear LLC for customs brokerage, surety underwriting, and compliance correspondence.",
            fontname="helv",
            fontsize=9.2,
            color=SLATE,
        )

        _draw_signature(p, 48, 486, color=NAVY)
        p.draw_line((42, 494), (260, 494), color=BLACK, width=0.8)
        p.insert_text((42, 508), "Marcus Hayes, Managing Member", fontname="hebo", fontsize=8.6, color=BLACK)
        p.insert_text((42, 522), "Effective Date: 2026-12-01", fontname="helv", fontsize=8.2, color=MUTED)

        _draw_footer(p, "PACIFIC CREST OUTDOOR GEAR LLC  |  CORPORATE CONTACT CONFIRMATION", "Document 05 — Page 1")

        out_path = DOCS_DIR / "05_Corporate_Contact_and_Signer_Confirmation.pdf"
        doc.save(out_path, deflate=True, garbage=4)
        return out_path
    finally:
        doc.close()


def main() -> None:
    _ensure_dirs()
    generated = [
        build_blank_template(),
        build_doc_01_irs_cp575(),
        build_doc_02_articles(),
        build_doc_03_good_standing(),
        build_doc_04_usps_address(),
        build_doc_05_contact_confirmation(),
    ]
    for path in generated:
        print(f"Generated: {path} ({path.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
