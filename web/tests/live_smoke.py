import json
import os
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from playwright.sync_api import Page, expect, sync_playwright
from pypdf import PdfReader
from reportlab.pdfgen.canvas import Canvas


def specimen(name: str) -> bytes:
    buffer = BytesIO()
    canvas = Canvas(buffer)
    canvas.drawString(48, 750, f"Legal Name: {name}")
    canvas.drawString(48, 732, "Formation Date: 2020-05-15")
    canvas.drawString(48, 714, "Address: 100 SYNTHETIC PLAZA, EXAMPLEVILLE, CA 90001")
    canvas.drawString(48, 696, "Registration State: CA")
    canvas.drawString(48, 678, f"EIN: 00-{uuid4().int % 10000000:07d}")
    canvas.save()
    return buffer.getvalue()


def layout(page: Page) -> None:
    for width, height in [(1366, 768), (1440, 900)]:
        page.set_viewport_size({"width": width, "height": height})
        assert page.evaluate(
            "() => document.documentElement.scrollWidth <= document.documentElement.clientWidth"
        )
        assert not page.locator("select,input[type=checkbox],input[type=radio]").count()
        assert page.evaluate(
            "() => [...document.images].every(image => !image.src || image.naturalWidth > 0)"
        )


def review_conflict(admin: Page, user: str, company: str) -> None:
    admin.click('nav a[href="#access"]')
    admin.fill("#userId", user)
    admin.fill("#companyId", company)
    admin.click('[data-act="pick:role:REVIEWER"]')
    admin.click('[data-act="grant"]')
    admin.click('[data-act="confirmGrant"]')
    expect(admin.locator("#popup h2")).to_have_text("授权已记录")
    grant = admin.locator("#popup .line strong").inner_text()
    admin.click('[data-act="retry"]')
    browser = admin.context.browser
    assert browser is not None
    context = browser.new_context()
    context.set_default_timeout(15000)
    try:
        first = context.new_page()
        first.goto(os.environ["PORTSIDE_TEST_URL"])
        first.fill("#subject", os.environ["APD_DEV_OPERATOR_EMAIL"])
        first.fill("#password", os.environ["APD_DEV_DEFAULT_PASSWORD"])
        first.click("#signin button")
        first.click('nav a[href="#reviews"]')
        first.click(f'a[href="#company/{company}"]')
        first.wait_for_selector(".ledger")
        stale = context.new_page()
        stale.goto(first.url)
        for tab in [first, stale]:
            tab.locator("button.record").filter(has_text="company.legal_name").click()
            tab.locator('[data-act^="correct:"]').click()
            assert tab.input_value("#doc") and tab.input_value("#snippet")
            tab.fill("#reason", "SYNTHETIC_NAME_VERIFIED")
            layout(tab)
        first.locator('[data-act^="correctSave:"]').click()
        expect(first.locator(".ledger")).to_contain_text("HUMAN_CONFIRMED")
        with stale.expect_response(lambda response: response.url.endswith("/corrections")) as saved:
            stale.locator('[data-act^="correctSave:"]').click()
        assert saved.value.status == 412
        expect(stale.locator("#popup .warning")).to_contain_text("版本已更新")
        expect(stale.locator("#reason")).to_have_value("SYNTHETIC_NAME_VERIFIED")
        stale.click('[data-act="latestProfile"]')
        expect(stale.locator(".ledger")).to_contain_text("HUMAN_CONFIRMED")
    finally:
        context.close()
        admin.fill("#target", user)
        admin.fill("#grantId", grant)
        admin.fill("#reason", "SYNTHETIC_TEST_COMPLETE")
        admin.click('[data-act="revoke"]')
        admin.click('[data-act="confirmRevoke"]')
        expect(admin.locator("#toast")).to_contain_text("已撤销授权")


def run(page: Page) -> None:
    errors = []
    page.on("pageerror", lambda error: errors.append(type(error).__name__))
    page.on("console", lambda msg: errors.append(msg.type) if msg.type == "error" else None)
    page.on("response", lambda res: errors.append(res.status) if res.status >= 400 else None)
    page.set_default_timeout(15000)
    page.goto(os.environ["PORTSIDE_TEST_URL"])
    unique = uuid4().hex[:10].upper()
    company = f"SYNTHETIC {unique} LLC"
    template = f"Customs-Bond-{unique}"

    def click(action: str) -> None:
        page.locator(f'[data-act="{action}"]:visible').click()

    def login(role: str) -> None:
        page.fill("#subject", os.environ[f"APD_DEV_{role}_EMAIL"])
        page.fill("#password", os.environ["APD_DEV_DEFAULT_PASSWORD"])
        page.click("#signin button")
        expect(page.locator("#workspace nav")).to_be_visible()

    def logout() -> None:
        click("profile")
        click("logout")
        expect(page.locator("#signin")).to_be_visible()

    def visit(route: str) -> None:
        page.locator(f'nav a[href="#{route}"]').click()
        expect(page.locator(f'nav .chosen[href="#{route}"]')).to_be_visible()
        expect(page.locator(".wrap h1")).to_be_visible()
        layout(page)

    login("ADMIN")
    expect(page.locator('nav a[href="#companies"]')).to_have_count(0)
    click("importTemplate")
    docs = Path(__file__).resolve().parents[2] / "docs"
    blank = docs / "Customs_Bond_Client_Application_Fillable空白表格.pdf"
    if not blank.is_file() or blank.is_symlink():
        raise FileNotFoundError("The tracked blank Customs Bond template is required")
    page.set_input_files("#pdf", blank)
    page.fill("#templateKey", "Customs Bond")
    click("sendTemplate")
    expect(page.locator("#popup .warning")).to_contain_text("空格")
    page.fill("#templateKey", template)
    click("sendTemplate")
    page.locator('a[href^="#mapping/"].primary').click(timeout=60000)
    expect(page.locator(".record:not(.headings)")).to_have_count(166)
    template_id = page.url.split("/")[-1]
    layout(page)
    page.locator(".record:not(.headings)").filter(has_text="b001").first.click()
    expect(page.locator("#paths")).to_have_value("company.legal_name")
    page.locator('[data-act^="saveMapping:"]').click()
    expect(page.locator(".record:not(.headings)").filter(has_text="b001").first).to_contain_text(
        "APPROVED"
    )
    page.locator(".record:not(.headings)").filter(has_text="f009").first.click()
    expect(page.locator('[data-act="pick:default:off"]')).to_have_attribute("aria-pressed", "true")
    click("pick:default:on")
    page.locator('[data-act^="saveMapping:"]').click()
    expect(page.locator(".record:not(.headings)").filter(has_text="f009").first).to_contain_text(
        "APPROVED"
    )
    click("publish")
    page.fill("#ruleVersion", "rules@1")
    click("confirmPublish")
    expect(page.locator(".heading .badge")).to_have_text("已发布")
    for route in ["parser", "models", "release", "access", "datasets"]:
        visit(route)
    click("addDataset")
    page.fill("#datasetKey", "fixture-" + unique)
    click("pick:kind:GOLDEN")
    click("saveDataset")
    expect(page.locator(".heading h1")).to_have_text("fixture-" + unique)
    dataset_id = page.url.split("/")[-1]
    layout(page)
    logout()
    login("OPERATOR")
    layout(page)
    page.reload()
    expect(page.locator(".banner h1")).to_have_text("任务中心")
    click("profile")
    operator_id = page.locator("#popup .line strong").first.inner_text()
    click("close")
    assert not page.locator('nav a[href="#templates"]').count()
    for route in ["library", "batches", "companies"]:
        visit(route)
    click("addCompany")
    page.fill("#displayName", company)
    page.fill("#externalRef", unique)
    click("saveCompany")
    expect(page.locator(".heading h1")).to_have_text(company)
    company_route = page.url.split("#")[-1]
    page.locator('a[href^="#upload/"]').click()
    page.set_input_files(
        "#files",
        {"name": "registration.pdf", "mimeType": "application/pdf", "buffer": specimen(company)},
    )
    click("pick:privacy:NON_SENSITIVE")
    layout(page)
    click("upload")
    page.locator('a[href^="#document/"].record').wait_for(timeout=60000)
    batch_id = page.url.split("/")[-1]
    expect(page.locator(".brief")).to_contain_text(company)
    page.locator('a[href^="#document/"].record').click()
    page.wait_for_function("() => document.querySelector('#proof')?.naturalWidth > 0")
    expect(page.locator(".block")).to_contain_text(unique)
    layout(page)
    page.locator(".backlink").click()
    page.locator('a[href^="#new/batch/"]').click()
    click("pick:template:" + template_id)
    layout(page)
    click("createFill")
    page.locator('a[href^="#fill/"].primary').click(timeout=60000)
    page.wait_for_function("() => document.querySelector('#raster')?.naturalWidth > 0")
    original = page.url
    layout(page)
    expect(page.locator(".kicker")).to_contain_text("166")
    counts = [int(text) for text in page.locator(".tab b").all_text_contents()]
    assert counts[1] > 0 and sum(counts[1:]) == 166
    assert page.locator(".target").count() > 0
    page.locator(".row").first.click()
    expect(page.locator(".detail .code")).to_be_visible()
    click("overview")
    click("next")
    expect(page.locator("#raster")).to_have_attribute("alt", "带水印的成品预览 · 第 2 页")
    click("plus")
    expect(page.locator(".scale")).to_have_text("125%")
    click("issue")
    expect(page.locator('#popup .pick[aria-pressed="true"]')).to_have_count(0)
    click("sign")
    expect(page.locator("#popup .warning")).to_contain_text("用途")
    click("pick:purpose:internal")
    click("sign")
    expect(page.locator("#popup .warning")).to_contain_text("逐条")
    expect(page.locator(".ack")).to_have_count(counts[1])
    for button in page.locator(".ack").all():
        button.click()
    click("sign")
    with page.expect_download() as receipt:
        click("download")
    pdf = PdfReader(receipt.value.path())
    assert len(pdf.pages) == 11
    assert unique in pdf.get_fields()["b001"]["/V"]
    click("defaults")
    click("derive")
    page.locator('a[href^="#fill/"].primary').click(timeout=60000)
    expect(page.locator(".kicker")).to_contain_text("派生任务")
    expect(page.locator("#defaults")).to_be_disabled()
    assert page.url != original
    page.locator("#desk header .task").click()
    expect(page.locator('#popup a[href^="#fill/"]')).to_have_attribute(
        "href", "#" + original.split("#")[-1]
    )
    page.locator('#popup a[href^="#fill/"]').click()
    expect(page.locator("#defaults")).to_be_enabled()
    page.locator(".crumb").click()
    visit("companies")
    page.locator(f'a[href="#{company_route}"]').click()
    expect(page.locator(".ledger")).to_contain_text(unique)
    layout(page)
    logout()
    login("ADMIN")
    visit("datasets")
    page.locator(f'a[href="#dataset/{dataset_id}"]').click()
    click("addSample")
    page.fill("#ref", "sample-" + unique)
    page.fill("#batch", batch_id)
    page.fill("#template", template_id)
    page.set_input_files(
        "#gold",
        {
            "name": "gold.json",
            "mimeType": "application/json",
            "buffer": json.dumps({"fields": {"company.legal_name": company}}).encode(),
        },
    )
    click("saveSample")
    expect(page.locator(".ledger")).to_contain_text("sample-" + unique)
    click("freeze")
    click("confirmFreeze")
    expect(page.locator(".heading .badge")).to_have_text("已冻结")
    visit("parser")
    click("addRun:parser")
    click("pick:mode:BENCHMARK")
    click("pick:dataset:" + dataset_id)
    page.fill(
        "#config",
        json.dumps(
            {
                "prompt_version": "extract@1",
                "model_name": "local-deterministic",
                "model_revision": "v1",
                "template_id": template_id,
                "rule_version": "rules@1",
                "as_of_date": "2026-12-12",
            }
        ),
    )
    click("saveRun:parser")
    expect(page.locator(".ledger")).to_contain_text("local-cpu@1", timeout=60000)
    layout(page)
    visit("logs")
    expect(page.locator(".ledger")).to_contain_text("PREVIEW_PAGE_VIEW")
    expect(page.locator(".ledger")).to_contain_text("PDF_DOWNLOAD_EXPORT")
    page.evaluate("hash => location.hash = hash", original.split("#")[-1])
    expect(page.locator("nav .chosen")).to_have_text("模板管理")
    expect(page.locator("#desk")).to_be_hidden()
    assert page.locator("#raster").get_attribute("src") is None
    expect(page.locator(".heading h1")).to_have_text("模板管理")
    review_conflict(page, operator_id, company_route.split("/")[-1])
    logout()
    assert not errors, errors


if __name__ == "__main__":
    address = urlsplit(os.environ["PORTSIDE_TEST_URL"])
    if (
        address.hostname not in {"127.0.0.1", "localhost", "::1"}
        or os.getenv("PORTSIDE_ISOLATED") != "yes"
    ):
        raise SystemExit("Only run on a disposable local backend with PORTSIDE_ISOLATED=yes")
    with sync_playwright() as driver:
        browser = driver.chromium.launch(channel="msedge")
        run(browser.new_page())
        browser.close()
    print("Portside live smoke passed")
