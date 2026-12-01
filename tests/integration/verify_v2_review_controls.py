"""Chromium verification of ordinary opinions, project names, and batch approvals."""

import argparse
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import subprocess
import sys

from decision_service.app import create_app
from decision_service.settings import Settings

from verify_v2_web import https_server

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_v2_ledger import example


REVIEW_TOKEN = "isolated-review-controls-fixture-0000"
READ_TOKEN = "isolated-review-controls-readonly-0000"
PROJECT = "project-p"


def role(scope, grants):
    return {"caller_scope": scope, "project_ids": list(grants), "bank_ids": [], "v2_grants": grants}


def login(page, expect, base, token):
    page.goto(base + "/review")
    expect(page).to_have_title("项目决策复核 · Decision Service")
    page.get_by_label("Web 登录令牌").fill(token)
    with page.expect_response(lambda r: r.url.endswith("/v2/session") and r.request.method == "POST") as reply:
        page.locator("#login-form button[type=submit]").click()
    assert reply.value.status == 200


def verify(browser, expect, root):
    names = root / "v2-project-names.json"
    names.write_text(json.dumps({PROJECT: "同名项目", "project-q": "同名项目", "hidden": "不可见"}), encoding="utf-8")
    app = create_app(Settings(
        db_path=root / "review.sqlite3",
        callers={"producer": role("source", {PROJECT: ["register", "read"]})},
        v2_web_logins={
            REVIEW_TOKEN: role("reviewer", {PROJECT: ["review", "read"], "project-q": ["read"], "project-r": ["read"]}),
            READ_TOKEN: role("reader", {PROJECT: ["read"]}),
        },
    ))
    cert, key = root / "localhost.crt", root / "localhost.key"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", "/CN=localhost", "-keyout", str(key), "-out", str(cert)],
                   check=True, capture_output=True)
    with https_server(app, cert, key) as base, browser.new_context(ignore_https_errors=True) as context:
        project = f"{base}/v2/projects/{PROJECT}"
        page = context.new_page()
        page_errors = []
        page.on("pageerror", lambda error: page_errors.append(str(error)))

        def put(identifier, *, revision=1, scene="cover.Same_图", kind="exercise"):
            payload = example(registration_id=identifier, revision=revision, origin=None, scene_id=scene,
                              sample_kind=kind, subject_ref={"task_id": identifier, "unit_id": "main",
                                                            "unit_id_source": "adapter"})
            if revision == 2:
                payload["node"]["recheck_at"] = "2026-12-02T00:00:00Z"
            reply = context.request.post(project + "/registrations", data=payload,
                                         headers={"Authorization": "Bearer producer"})
            assert reply.ok, reply.text()
            return reply.json()["registration"]

        for index in range(33):
            put(f"case-{index:02}")
        put("audio", scene="audio.trim")
        put("natural", kind="natural")
        put("historical")

        login(page, expect, base, REVIEW_TOKEN)
        options = page.locator("#project option")
        expect(options).to_have_text(["同名项目（project-p）", "同名项目（project-q）", "project-r"])
        assert options.evaluate_all("items => items.map(option => option.value)") == [PROJECT, "project-q", "project-r"]
        names.write_text(json.dumps({PROJECT: "Multica 运行时验证", "project-q": "新名称"}), encoding="utf-8")
        page.reload()
        expect(options).to_have_text(["Multica 运行时验证", "新名称", "project-r"])
        expect(page.locator("#project")).to_have_value(PROJECT)
        assert context.request.get(base + "/v2/projects/hidden/registrations").status == 403

        registration_form = page.locator("#registration-filters")
        audit_form = page.locator("#audit-filters")
        registration_tab = page.locator('[data-view="registrations"]')
        audit_tab = page.locator('[data-view="audits"]')
        registration_form.get_by_label("样本").select_option("exercise")
        registration_form.get_by_label("场景").fill("  AUDIO  ")
        registration_form.get_by_role("button", name="筛选").click()
        expect(page.locator("#rows [data-record]")).to_have_count(1)
        expect(page.locator("#rows [data-record]")).to_have_attribute("data-record", "audio")
        registration_form.get_by_label("场景").fill("cover")
        registration_form.get_by_role("button", name="筛选").click()
        expect(page.locator("#rows [data-record]")).to_have_count(30)
        expect(page.get_by_role("button", name="批量认可（34 条）", exact=True)).to_be_enabled()
        page.locator('#rows [data-record="case-00"]').click()
        detail = page.locator("#detail")
        dialog = page.get_by_role("dialog")

        def open_opinion(button, required):
            detail.get_by_role("button", name=button, exact=True).click()
            expect(dialog).to_be_visible()
            expect(dialog.locator("textarea,input,select")).to_have_count(1)
            area = dialog.get_by_role("textbox", name="异议", exact=True)
            expect(area).to_be_editable()
            assert (area.get_attribute("required") is not None) == required
            expect(dialog.get_by_role("button", name="取消", exact=True)).to_be_visible()
            return area

        def audits(**params):
            return context.request.get(project + "/audits", params=params).json()["items"]

        open_opinion("认可", False).fill("取消后保留原账")
        dialog.get_by_role("button", name="取消", exact=True).click()
        expect(dialog).to_be_hidden()
        assert not audits(registration_id="case-00")

        requests = []

        def lose_first_reply(route):
            if route.request.method != "POST":
                return route.continue_()
            requests.append(route.request.post_data_json)
            if len(requests) == 1:
                reply = route.fetch()
                assert reply.ok
                return route.abort()
            return route.continue_()

        page.route(re.compile(r"/audits(?:\?.*)?$"), lose_first_reply)
        open_opinion("认可", False)
        dialog.get_by_role("button", name="保存意见").evaluate("button => {button.click();button.click();}")
        expect(dialog.get_by_text("无法连接服务", exact=False)).to_be_visible()
        assert len(requests) == 1
        dialog.get_by_role("button", name="保存意见").click()
        expect(dialog).to_be_hidden()
        expect(detail.get_by_text("未填写", exact=True)).to_be_visible()
        expect(detail.get_by_text("待指派", exact=True).first).to_be_visible()
        assert len(requests) == 2 and requests[0] == requests[1]
        assert requests[0]["reason"] == "" and "claim" not in requests[0]
        [stored] = audits(registration_id="case-00")
        assert len(stored["opinions"]) == 1 and stored["opinions"][0]["reason"] == ""
        assert stored["seen_revision"] == 1 and stored["assigned_to"] is None
        page.unroute(re.compile(r"/audits(?:\?.*)?$"), lose_first_reply)

        detail.get_by_role("button", name="查看当时登记版本").click()
        area = open_opinion("不认可", True)
        dialog.get_by_role("button", name="保存意见").click()
        expect(dialog).to_be_visible()
        area.fill(" \n \t ")
        dialog.get_by_role("button", name="保存意见").click()
        expect(dialog.get_by_text("不认可时请填写异议。")).to_be_visible()
        assert len(audits(registration_id="case-00")[0]["opinions"]) == 1
        area.fill("同版图需要复看")
        dialog.get_by_role("button", name="保存意见").click()
        expect(detail.get_by_text("同版图需要复看", exact=True)).to_be_visible()
        detail.get_by_role("button", name="查看当时登记版本").click()
        open_opinion("认可", False).fill("保留内部装配范围")
        dialog.get_by_role("button", name="保存意见").click()
        expect(detail.get_by_text("保留内部装配范围", exact=True)).to_be_visible()
        [stored] = audits(registration_id="case-00")
        assert [(item["opinion"], item["reason"]) for item in stored["opinions"]] == [
            ("approve", ""), ("disapprove", "同版图需要复看"), ("approve", "保留内部装配范围"),
        ]

        registration_tab.click()
        registration_form.get_by_label("场景").fill(" COVER ")
        registration_form.get_by_role("button", name="筛选").click()
        batch_button = page.get_by_role("button", name="批量认可（34 条）", exact=True)
        expect(batch_button).to_be_enabled()
        expect(page.locator("#rows [data-record]")).to_have_count(30)
        put("historical", revision=2)
        put("case-new")
        batch_calls = []

        def lose_batch_reply(route):
            if route.request.method != "POST":
                return route.continue_()
            batch_calls.append(route.request.post_data_json)
            if len(batch_calls) == 1:
                reply = route.fetch()
                assert reply.ok
                return route.abort()
            return route.continue_()

        page.route(re.compile(r"/batch-approvals(?:\?.*)?$"), lose_batch_reply)
        batch_button.evaluate("button => {button.click();button.click();}")
        expect(page.locator("#batch-status")).to_contain_text("无法连接服务")
        assert len(batch_calls) == 1
        batch_button.click()
        expect(page.locator("#batch-result summary")).to_contain_text("此前已认可 33 条")
        expect(page.locator("#batch-result summary")).to_contain_text("修订已变 1 条")
        assert batch_calls[0] == batch_calls[1]
        assert len(batch_calls[0]["items"]) == 34
        assert not audits(registration_id="historical") and not audits(registration_id="case-new")
        assert len(audits(scene_query="same_图", limit=100)) == 33
        assert len(audits(registration_id="case-32")[0]["opinions"]) == 1

        page.reload()
        registration_form.get_by_label("样本").select_option("exercise")
        registration_form.get_by_label("场景").fill("cover")
        registration_form.get_by_role("button", name="筛选").click()
        page.get_by_role("button", name="批量认可（35 条）", exact=True).click()
        expect(page.locator("#batch-result summary")).to_contain_text("本次认可 2 条")
        assert audits(registration_id="historical")[0]["seen_revision"] == 2
        assert len(audits(registration_id="case-32")[0]["opinions"]) == 1
        audit_tab.click()
        audit_form.get_by_label("场景").fill(" % ")
        audit_form.get_by_role("button", name="筛选").click()
        expect(page.get_by_text("没有符合条件的审计事项。", exact=True)).to_be_visible()
        audit_form.get_by_label("场景").fill(" SAME_图 ")
        audit_form.get_by_role("button", name="筛选").click()
        expect(page.locator("#rows [data-record]")).to_have_count(30)
        page.get_by_role("button", name="加载更多").click()
        expect(page.locator("#rows [data-record]")).to_have_count(35)
        assert not page_errors, page_errors

    with https_server(app, cert, key) as base, browser.new_context(ignore_https_errors=True) as context:
        page = context.new_page()
        login(page, expect, base, READ_TOKEN)
        expect(page.locator("#project")).to_have_value(PROJECT)
        expect(page.locator("#batch-panel")).to_be_hidden()
        assert context.request.get(f"{base}/v2/projects/{PROJECT}/batch-approvals").status == 403


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--playwright-site", type=Path)
    parser.add_argument("--executable-path", type=Path)
    args = parser.parse_args()
    if args.playwright_site:
        sys.path.append(str(args.playwright_site))
    from playwright.sync_api import expect, sync_playwright

    with TemporaryDirectory(prefix="decision-v2-review-controls-") as folder, sync_playwright() as playwright:
        with playwright.chromium.launch(executable_path=args.executable_path) as browser:
            verify(browser, expect, Path(folder))
    print(json.dumps({"browser": "chromium", "scoped_project_names": True, "ordinary_opinion_retry": True,
                      "scene_query_and_pagination": True, "batch_opinion_retry": True}))


if __name__ == "__main__":
    main()
