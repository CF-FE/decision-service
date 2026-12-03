"""Chromium verification of ordinary opinions, project names, and batch approvals."""

import argparse
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import hmac
import json
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory
import subprocess
import sys
from unittest.mock import patch

from decision_service import v2_decision_outcomes, v2_ledger
from decision_service.app import create_app
from decision_service.settings import Settings
from decision_service.storage import canonical
from decision_service.v2_result_reports import ReportAttestation

from verify_v2_web import https_server

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_v2_ledger import PROJECT_ID, example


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


def load_next_page(page, expect, collection, count):
    url = re.compile(rf"/{collection}\?(?:[^#]*&)?cursor=")
    with page.expect_response(lambda reply: reply.request.method == "GET" and url.search(reply.url)) as response:
        page.get_by_role("button", name="加载更多").click()
    assert response.value.ok, response.value.text()
    expect(page.locator("#rows")).to_have_attribute("aria-busy", "false")
    expect(page.locator("#rows [data-record]")).to_have_count(count)


def verify(browser, expect, root, screenshots=None):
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
        registered_at = datetime.now(timezone.utc).isoformat()

        def put(identifier, *, revision=1, scene="cover.Same_图", kind="exercise", long=False):
            payload = example(registration_id=identifier, revision=revision, origin=None, scene_id=scene,
                              registered_at=registered_at,
                              sample_kind=kind, subject_ref={"task_id": identifier, "unit_id": "main",
                                                            "unit_id_source": "adapter"})
            if long:
                payload["node"]["evidence_refs"] = [
                    f"原始证据 {n} " + "装配复核内容" * 25 for n in range(24)
                ]
            if revision == 2:
                payload["node"]["recheck_at"] = "2099-12-02T00:00:00Z"
            reply = context.request.post(project + "/registrations", data=payload,
                                         headers={"Authorization": "Bearer producer"})
            assert reply.ok, reply.text()
            return reply.json()["registration"]

        for index in range(33):
            put(f"case-{index:02}", long=index == 15)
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
        expect(page.locator("#select-batch-all")).to_be_enabled()
        expect(page.locator("#approve-batch")).to_be_hidden()
        page.locator('#rows [data-record="case-00"]').click()
        detail = page.locator("#detail")
        dialog = page.get_by_role("dialog")
        missing = detail.locator(".registration-outcome details").filter(has_text="缺少证据")
        expect(missing.locator("summary")).to_contain_text("1 项")
        missing.locator("summary").click()
        expect(missing.get_by_text("同版 160px 样图", exact=True)).to_be_visible()
        missing.locator("summary").click()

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
        expect(page.locator('#rows [data-record="case-00"] [data-review-status]')).to_have_text("已认可")
        expect(detail.locator("#my-registration-review")).to_contain_text("已认可")
        assert len(requests) == 2 and requests[0] == requests[1]
        assert requests[0]["reason"] == "" and "claim" not in requests[0]
        [stored] = audits(registration_id="case-00")
        assert len(stored["opinions"]) == 1 and stored["opinions"][0]["reason"] == ""
        assert stored["seen_revision"] == 1 and stored["assigned_to"] is None
        page.unroute(re.compile(r"/audits(?:\?.*)?$"), lose_first_reply)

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
        expect(page.locator('#rows [data-record="case-00"] [data-review-status]')).to_have_text("不认可")
        open_opinion("认可", False).fill("保留内部装配范围")
        dialog.get_by_role("button", name="保存意见").click()
        expect(detail.get_by_text("保留内部装配范围", exact=True)).to_be_visible()
        expect(page.locator('#rows [data-record="case-00"] [data-review-status]')).to_have_text("已认可")
        [stored] = audits(registration_id="case-00")
        assert [(item["opinion"], item["reason"]) for item in stored["opinions"]] == [
            ("approve", ""), ("disapprove", "同版图需要复看"), ("approve", "保留内部装配范围"),
        ]

        registration_tab.click()
        registration_form.get_by_label("场景").fill(" COVER ")
        registration_form.get_by_role("button", name="筛选").click()
        all_rows = page.locator("#select-batch-all")
        batch_button = page.locator("#approve-batch")
        def checkbox(key):
            return page.get_by_role("checkbox", name=re.compile(rf"^勾选登记 {re.escape(key)} ·"))
        expect(all_rows).to_be_enabled()
        expect(batch_button).to_be_hidden()
        expect(page.locator("#rows [data-record]")).to_have_count(30)
        checkbox("case-01").focus()
        page.keyboard.press("Space")
        expect(checkbox("case-01")).to_be_checked()
        expect(checkbox("case-01")).to_be_focused()
        expect(batch_button).to_have_text("批量认可（1 条）")
        assert all_rows.evaluate("checkbox => checkbox.indeterminate")
        page.locator('#rows [data-record="case-00"]').click()
        expect(checkbox("case-00")).not_to_be_checked()
        load_next_page(page, expect, "registrations", 34)
        checkbox("case-32").check()
        checkbox("historical").check()
        expect(batch_button).to_have_text("批量认可（3 条）")
        if screenshots:
            page.screenshot(path=screenshots / "batch-selection.png")
        page.locator('#rows [data-record="historical"]').click()
        expect(detail.locator("#my-registration-review")).to_have_attribute("data-revision", "1")
        put("historical", revision=2)
        put("case-new")
        batch_calls = []

        def lose_batch_reply(route):
            if route.request.method != "POST":
                return route.continue_()
            batch_calls.append(route.request.post_data_json)
            if len(batch_calls) == 1:
                assert batch_button.is_disabled() and "正在认可" in batch_button.inner_text()
                reply = route.fetch()
                assert reply.ok
                return route.abort()
            return route.continue_()

        intercept = re.compile(r"/batch-approvals(?:\?.*)?$")
        page.route(intercept, lose_batch_reply)
        batch_button.evaluate("button => {button.click();button.click();}")
        expect(page.locator("#batch-status")).to_contain_text("未能确认保存结果")
        assert len(batch_calls) == 1
        batch_button.click()
        expect(page.locator("#batch-result summary")).to_contain_text("此前已认可 2 条")
        expect(page.locator("#batch-result summary")).to_contain_text("修订已变 1 条")
        expect(detail.locator("#my-registration-review")).to_have_attribute("data-revision", "2")
        expect(batch_button).to_be_hidden()
        expect(checkbox("case-01")).not_to_be_checked()
        assert batch_calls[0] == batch_calls[1]
        assert len(batch_calls[0]["items"]) == 34
        assert {row["registration_id"] for row in batch_calls[0]["selected"]} == {"case-01", "case-32", "historical"}
        page.unroute(intercept)
        with sqlite3.connect(root / "review.sqlite3") as db:
            assert db.execute("SELECT registration_id FROM v2_audits ORDER BY registration_id").fetchall() == [
                ("case-00",), ("case-01",), ("case-32",),
            ]
        assert not audits(registration_id="historical") and not audits(registration_id="case-new")
        assert len(audits(registration_id="case-32")[0]["opinions"]) == 1

        page.reload()
        registration_form.get_by_label("样本").select_option("exercise")
        registration_form.get_by_label("场景").fill("cover")
        registration_form.get_by_role("button", name="筛选").click()
        expect(all_rows).to_be_enabled()
        expect(page.locator("#rows [data-record]")).to_have_count(30)
        all_rows.check()
        expect(batch_button).to_have_text("批量认可（35 条）")
        checkbox("case-02").uncheck()
        expect(batch_button).to_have_text("批量认可（34 条）")
        assert all_rows.evaluate("checkbox => checkbox.indeterminate")
        load_next_page(page, expect, "registrations", 35)
        expect(checkbox("historical")).to_be_checked()
        all_rows.focus()
        page.keyboard.press("Space")
        page.keyboard.press("Space")
        expect(batch_button).to_be_hidden()
        expect(checkbox("historical")).not_to_be_checked()
        all_rows.check()
        batch_button.click()
        expect(page.locator("#batch-result summary")).to_contain_text("本次认可 32 条")
        assert audits(registration_id="historical")[0]["seen_revision"] == 2
        assert len(audits(registration_id="case-32")[0]["opinions"]) == 1

        status = registration_form.get_by_label("复核状态")
        status.select_option("approve")
        registration_form.get_by_role("button", name="筛选").click()
        expect(page.locator("#batch-total")).to_have_text("（35 条）")
        page.locator('#rows [data-record="case-00"]').click()
        open_opinion("不认可", True).fill("筛选内的异议")
        dialog.get_by_role("button", name="保存意见").click()
        expect(page.locator('#rows [data-record="case-00"]')).to_have_count(0)
        expect(page.locator("#batch-total")).to_have_text("（34 条）")
        expect(detail.locator("#my-registration-review")).to_contain_text("筛选内的异议")
        status.select_option("disapprove")
        registration_form.get_by_role("button", name="筛选").click()
        expect(page.locator("#rows [data-record]")).to_have_count(1)
        expect(page.locator('#rows [data-record="case-00"] [data-review-status]')).to_have_text("不认可")
        expect(page.locator("#batch-total")).to_have_text("（1 条）")
        page.locator('#rows [data-record="case-00"]').click()
        expect(detail.locator("#my-registration-review")).to_contain_text("筛选内的异议")
        all_rows.check()
        batch_button.click()
        expect(page.locator("#batch-result summary")).to_contain_text("本次认可 1 条")
        expect(page.locator("#rows [data-record]")).to_have_count(0)
        expect(page.locator("#batch-total")).to_have_text("（0 条）")
        expect(detail.locator("#my-registration-review")).to_contain_text("已认可")
        expect(detail.locator("#my-registration-review")).to_contain_text("未填写")
        status.select_option("")
        registration_form.get_by_role("button", name="筛选").click()
        expect(page.locator("#batch-total")).to_have_text("（35 条）")

        expect(batch_button).to_be_hidden()
        expect(all_rows).not_to_be_checked()
        for index in range(6):
            checkbox(f"case-{index:02}").check()
        batch_button.click()
        expect(page.locator("#batch-result summary")).to_contain_text("本次认可 0 条 · 此前已认可 6 条")
        expect(page.locator("#batch-status")).to_contain_text("本次没有新增认可")
        expect(batch_button).to_be_hidden()
        if screenshots:
            page.screenshot(path=screenshots / "batch-already-approved.png")
        registration_form.get_by_label("场景").fill("audio")
        expect(batch_button).to_be_hidden()
        expect(all_rows).to_be_disabled()
        registration_form.get_by_role("button", name="筛选").click()
        expect(checkbox("audio")).to_be_enabled()
        checkbox("audio").check()
        expect(batch_button).to_have_text("批量认可（1 条）")
        page.locator("#project").select_option("project-q")
        expect(page.locator("#batch-panel")).to_be_hidden()
        page.locator("#project").select_option(PROJECT)
        expect(checkbox("audio")).not_to_be_checked()
        expect(batch_button).to_be_hidden()
        audit_tab.click()
        audit_form.get_by_label("场景").fill(" % ")
        audit_form.get_by_role("button", name="筛选").click()
        expect(page.get_by_text("没有符合条件的审计事项。", exact=True)).to_be_visible()
        audit_form.get_by_label("场景").fill(" SAME_图 ")
        audit_form.get_by_role("button", name="筛选").click()
        expect(page.locator("#rows [data-record]")).to_have_count(30)
        load_next_page(page, expect, "audits", 35)
        registration_tab.click()
        registration_form.get_by_label("场景").fill("cover")
        registration_form.get_by_role("button", name="筛选").click()
        expect(page.locator("#rows [data-record]")).to_have_count(30)
        expect(all_rows).to_be_enabled()
        expect(page.locator("#metrics-window")).to_contain_text("已同步自然单元")
        page.evaluate("""() => {
          const rows = document.getElementById("rows");
          const item = rows.querySelector('[data-record="case-13"]');
          rows.scrollTop += item.getBoundingClientRect().top - rows.getBoundingClientRect().top;
          window.scrollTo({top: document.querySelector(".workbench").offsetTop - 32, behavior: "instant"});
        }""")
        long_row = page.locator('[data-record="case-15"]')
        short_row = page.locator('[data-record="case-14"]')
        detail = page.locator("#detail")

        def positions():
            return page.evaluate("""() => [
                window.scrollY, document.getElementById("rows").scrollTop,
                document.querySelector('[data-record="case-15"]').getBoundingClientRect().top,
                document.querySelector(".dossier").getBoundingClientRect().height,
            ]""")

        expect(long_row).to_be_in_viewport(ratio=1)
        expect(short_row).to_be_in_viewport(ratio=1)
        before = positions()
        assert page.locator(".dossier").evaluate("panel => getComputedStyle(panel).position") == "sticky"
        long_row.click()
        expect(detail.locator(".detail-title")).to_contain_text("case-15")
        assert positions() == before
        assert detail.evaluate("""box => {
            box.focus({preventScroll: true});
            box.scrollTop = box.scrollHeight;
            return box.scrollTop > 0 && Math.abs(box.scrollTop + box.clientHeight - box.scrollHeight) <= 1;
        }""")
        assert positions() == before
        if screenshots:
            page.screenshot(path=screenshots / "detail-desktop.png")
        for row, record_id in ((short_row, "case-14"), (long_row, "case-15"), (short_row, "case-14")):
            row.click()
            expect(detail.locator(".detail-title")).to_contain_text(record_id)
            assert detail.evaluate("box => box.scrollTop") == 0 and positions() == before

        delayed = []
        stale_url = re.compile(r"/registrations/case-15$")
        page.route(stale_url, lambda route: delayed.append(route))
        long_row.evaluate("row => {row.click();row.click();}")
        expect(detail).to_have_attribute("aria-busy", "true")
        short_row.click()
        expect(detail.locator(".detail-title")).to_contain_text("case-14")
        assert len(delayed) == 1
        with page.expect_response(stale_url):
            delayed[0].fulfill(response=delayed[0].fetch())
        page.wait_for_timeout(100)
        expect(detail.locator(".detail-title")).to_contain_text("case-14")
        assert positions() == before
        page.unroute(stale_url)

        related_ids = []
        for scope_id, scope in (("cover", "封面"), ("inside", "内页")):
            reply = context.request.post(project + "/audits", headers={"Origin": base}, data={
                "operation_id": f"fixture-{scope_id}", "registration_id": "case-14", "seen_revision": 1,
                "source": "human", "opinion": "approve", "reason": "初次复核",
                "claim": {"step": "print", "statement": "同名审计", "scope": scope, "evidence_refs": ["fixture"]},
            })
            assert reply.ok, reply.text()
            related_ids.append(reply.json()["audit_id"])
        sibling, target = related_ids
        trigger = detail.get_by_role("button", name="查看关联审计", exact=True)
        trigger.click()
        related = page.get_by_role("dialog", name="关联审计")
        related.get_by_role("button", name=re.compile(target[-6:])).click()
        expect(related.get_by_role("combobox", name="切换关联审计")).to_have_value(target)
        related.get_by_role("button", name="不认可", exact=True).click()
        expect(page.locator("dialog[open]")).to_have_count(1)
        related.get_by_role("textbox", name="异议", exact=True).fill("只对内页事项补充异议")
        related.get_by_role("button", name="保存意见", exact=True).click()
        expect(related.locator("#related-audit-save-status")).to_contain_text("已保存")
        by_id = {entry["audit_id"]: entry for entry in audits(registration_id="case-14")}
        assert len(by_id[sibling]["opinions"]) == 1
        assert [opinion["reason"] for opinion in by_id[target]["opinions"]] == ["初次复核", "只对内页事项补充异议"]
        page.keyboard.press("Escape")
        expect(trigger).to_be_focused()
        expect(short_row).to_have_attribute("aria-current", "true")
        expect(registration_form.get_by_label("场景")).to_have_value("cover")
        assert positions() == before
        trigger.click()
        related.get_by_role("button", name="查看当时登记版本").click()
        expect(related).to_be_hidden()
        expect(detail.get_by_role("heading", name="所见版本的目标结果")).to_be_visible()
        expect(detail.locator(".detail-title")).to_contain_text("case-14")
        expect(short_row).to_have_attribute("aria-current", "true")

        page.set_viewport_size({"width": 390, "height": 844})
        long_row.click()
        expect(detail.locator(".detail-title")).to_contain_text("case-15")
        expect(page.locator("#dossier-title")).to_be_focused()
        assert detail.evaluate("box => getComputedStyle(box).overflowY") == "visible"
        assert detail.evaluate("box => box.scrollTop") == 0
        if screenshots:
            page.screenshot(path=screenshots / "detail-mobile.png")
        page.get_by_role("button", name="返回列表").click()
        expect(long_row).to_be_focused()
        expect(long_row).to_be_in_viewport()
        assert not page_errors, page_errors

    with https_server(app, cert, key) as base, browser.new_context(ignore_https_errors=True) as context:
        page = context.new_page()
        login(page, expect, base, READ_TOKEN)
        expect(page.locator("#project")).to_have_value(PROJECT)
        expect(page.locator("#batch-panel")).to_be_hidden()
        assert context.request.get(f"{base}/v2/projects/{PROJECT}/batch-approvals").status == 403


def verify_outcome_filter(browser, expect, root, screenshots=None):
    scene = "cover.internal_review"
    audio_scene = "audio.targeted-rework"
    legacy_project = "legacy-project"
    current = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=2)
    archived = current - timedelta(days=8)
    received_at = archived
    auth = {"Authorization": "Bearer producer"}
    attestation_secret = "isolated-result-report-fixture-secret"
    app = create_app(Settings(
        db_path=root / "outcome-filter.sqlite3",
        callers={"producer": role("source", {PROJECT_ID: ["register", "read"], legacy_project: ["register", "read"]})},
        v2_web_logins={REVIEW_TOKEN: role("reviewer", {PROJECT_ID: ["review", "read"], legacy_project: ["read"]})},
        decision_outcome_pilots=tuple(
            {"project_id": PROJECT_ID, "scene_id": scene_id, "caller_scope": "source",
             "active_after": (archived - timedelta(days=1)).isoformat()} for scene_id in (scene, audio_scene)),
        decision_outcome_report_attesters=({"project_id": PROJECT_ID, "caller_scope": "source",
                                             "secret": attestation_secret},),
    ))
    def clock():
        return v2_ledger.timestamp(received_at.isoformat())

    with (patch.object(v2_ledger, "now", clock), patch.object(v2_decision_outcomes, "now", clock),
          https_server(app, root / "localhost.crt", root / "localhost.key") as base,
          browser.new_context(ignore_https_errors=True) as context):
        collection = f"{base}/v2/projects/{PROJECT_ID}/registrations"

        def seed(identifier, *, freeze=True, project=PROJECT_ID, scene_id=scene, **overrides):
            project_collection = f"{base}/v2/projects/{project}/registrations"
            payload = example(registration_id=identifier, origin=None, scene_id=scene_id, sample_kind="natural",
                              registered_at=(received_at - timedelta(seconds=1)).isoformat(),
                              subject_ref={"task_id": identifier, "unit_id": "main", "unit_id_source": "adapter"},
                              **overrides)
            reply = context.request.post(project_collection, data=payload, headers=auth)
            assert reply.ok, reply.text()
            if freeze:
                reply = context.request.post(f"{project_collection}/{identifier}/outcome/target",
                                             data={"registration_revision": 1}, headers=auth)
                assert reply.ok, reply.text()
            return payload

        seed("archived-pending")
        seed("archived-no-target", freeze=False)
        seed("archived-unknown", freeze=False, result={"event_id": "cover.1.result", "revision": 1,
             "observed_at": archived.isoformat(), "goal_id": "internal-assembly", "artifact_version": "cover-r1",
             "outcome": "unknown", "evidence_refs": ["original-result"]})
        received_at = current
        seed("changes-after-selection", freeze=False, project=legacy_project, result={
            "event_id": "cover.1.result", "revision": 1, "observed_at": current.isoformat(),
            "goal_id": "internal-assembly", "artifact_version": "cover-r1", "outcome": "unknown",
            "evidence_refs": ["fixture://original-legacy-cover"],
        })
        changed = seed("changes-after-selection", scene_id=audio_scene, artifact_version="p023-split-v3.1",
                       missing_evidence=[],
                       candidates=[{"candidate_id": "adopt", "description": "内部采用", "eligible": True, "reason": None}],
                       decision={"path": "rule", "selected_candidate_id": "adopt", "decision_id": None, "request_id": None})
        for index in range(31):
            seed(f"pending-{index}")
        seed("current-no-target", freeze=False)
        application_event = next(item["event_id"] for item in changed["expected_events"] if item["kind"] == "application")
        artifact = changed["artifact_version"]
        applied_at = (current + timedelta(seconds=1)).isoformat()
        executed_at = (current + timedelta(seconds=2)).isoformat()
        verified_at = (current + timedelta(seconds=3)).isoformat()
        received_at = current + timedelta(seconds=4)
        changed.update(revision=2, application={"event_id": application_event, "revision": 1,
                       "observed_at": applied_at, "artifact_version": artifact, "selection": "recommended",
                       "effective_candidate_id": changed["decision"]["selected_candidate_id"], "evidence_refs": ["adoption"]},
                       evidence_ready_at=applied_at,
                       first_effective_action={"occurred_at": executed_at, "evidence_refs": ["execution"]})
        reply = context.request.post(collection, data=changed, headers=auth)
        assert reply.ok, reply.text()

        page = context.new_page()
        page_errors = []
        page.on("pageerror", lambda error: page_errors.append(str(error)))
        login(page, expect, base, REVIEW_TOKEN)
        form = page.get_by_role("form", name="登记筛选")
        date_actions = form.locator('input[type="date"], button[type="submit"]')
        assert date_actions.evaluate_all("""controls => {
            const bottoms = controls.map(el => el.getBoundingClientRect().bottom);
            return bottoms.length === 3 && Math.max(...bottoms) - Math.min(...bottoms) < 2;
        }""")
        status = form.get_by_label("目标结果")
        submit = form.get_by_role("button", name="筛选")
        rows = page.locator("#rows [data-record]")
        all_rows = page.locator("#select-batch-all")
        approve = page.locator("#approve-batch")
        def row(identifier):
            return rows.and_(page.locator(f'[data-record="{identifier}"]'))

        expect(status).to_have_value("")
        expect(page.locator("#batch-total")).to_have_text("（33 条）")
        all_rows.check()
        status.select_option("pending")
        expect(all_rows).to_be_disabled()
        expect(approve).to_be_hidden()
        submit.click()
        expect(page.locator("#batch-total")).to_have_text("（32 条）")
        expect(rows).to_have_count(30)
        expect(row("current-no-target")).to_have_count(0)
        load_next_page(page, expect, "registrations", 32)
        all_rows.check()
        expect(approve).to_have_text("批量认可（32 条）")
        all_rows.uncheck()
        page.get_by_role("checkbox", name=re.compile(r"^勾选登记 changes-after-selection ·")).check()
        expect(row("changes-after-selection")).to_contain_text("已上报 0 条")
        row("changes-after-selection").click()
        reports = page.get_by_role("region", name="结果上报记录")
        expect(reports.get_by_role("status")).to_have_text("暂无结果上报记录，等待核验结果入账。")
        expect(reports.get_by_role("table")).to_have_count(0)

        outcome_path = f"{collection}/{changed['registration_id']}/outcome"
        verification_ref = "https://multica.example.invalid/p023#comment-review"
        verifier = {"kind": "agent", "id": "10000000-0000-4000-8000-000000000008"}
        native_reporter = {"kind": "agent", "id": "10000000-0000-4000-8000-000000000009"}
        dot_actor = {"kind": "member", "id": "10000000-0000-4000-8000-000000000010"}
        report_ref = "https://multica.example.invalid/p023#comment-report"

        def attest(result, **native):
            proof = ReportAttestation.model_validate({**native, "signature": "0" * 64}).model_dump(exclude={"signature"})
            result_body = v2_decision_outcomes.ObserveOutcome.model_validate(result).model_dump(exclude={"report_attestation"})
            signed = canonical(["decision-service.outcome-report.v1", PROJECT_ID, changed["registration_id"], "source",
                                result_body, proof]).encode("utf-8")
            signature = hmac.new(attestation_secret.encode("utf-8"), signed, sha256).hexdigest()
            return {**result, "report_attestation": {**proof, "signature": signature}}

        observation = {
            "revision": 1, "application_registration_revision": 2, "application_event_id": application_event,
            "application_revision": 1, "execution": {"event_id": "run:changed", "occurred_at": executed_at,
                                                      "evidence_ref": "execution"},
            "verification": {"event_id": "verification:changed", "occurred_at": verified_at, "evidence_ref": verification_ref},
            "verification_registration_id": changed["registration_id"], "verification_registration_revision": 2,
            "outcome": "not_met", "reason": "独立复核未达标", "evidence_refs": [verification_ref],
        }
        reply = context.request.post(outcome_path + "/observations", headers=auth,
                                     data=attest(observation, verifier=verifier))
        assert reply.ok, reply.text()
        corrected_verification_ref = "https://multica.example.invalid/p023#comment-corrected-review"
        correction = {**observation, "revision": 2, "supersedes_revision": 1,
                      "verification": {"event_id": "verification:correction", "evidence_ref": corrected_verification_ref,
                                       "occurred_at": (current + timedelta(seconds=6)).isoformat()},
                      "evidence_refs": [corrected_verification_ref]}
        signed_report = attest(
            correction, verifier=verifier, native_reporter=native_reporter, represented=verifier,
            report_reference=report_ref, delegation_reference="https://multica.example.invalid/p023#comment-delegation",
            dot_followup={"actor": dot_actor, "reference": "https://multica.example.invalid/p023#comment-followup"},
        )
        received_at = current + timedelta(seconds=7)
        reply = context.request.post(outcome_path + "/observations", headers=auth, data=signed_report)
        assert reply.ok, reply.text()

        with page.expect_request(lambda request: request.method == "POST" and request.url.endswith("/batch-approvals")) as approval:
            approve.click()
        assert approval.value.post_data_json["outcome_status"] == "pending"
        expect(page.locator("#batch-result summary")).to_contain_text("目标结果已变 1 条")
        expect(row("changes-after-selection")).to_have_count(0)
        status.select_option("not_met")
        submit.click()
        expect(rows).to_have_count(1)
        expect(row("changes-after-selection")).to_be_visible()
        expect(row("changes-after-selection")).to_contain_text("已上报 2 条")
        expect(page.locator("#batch-total")).to_have_text("（1 条）")
        direct_path = re.compile(rf"/projects/{PROJECT_ID}/registrations/changes-after-selection/result-reports\?")
        page.route(direct_path, lambda route: route.continue_(url=re.sub(r"limit=\d+", "limit=1", route.request.url)))
        row("changes-after-selection").click()
        detail = page.locator("#detail")
        target = detail.locator(".registration-outcome")
        expect(target.get_by_text("未达成", exact=True)).to_be_visible()
        expect(target.get_by_text("独立核验", exact=False)).to_be_visible()
        expect(target.get_by_text("内部采用", exact=True)).to_be_visible()
        expect(target.get_by_text("缺少证据", exact=False)).to_have_count(0)
        table = reports.get_by_role("table", name="结果上报记录")
        expect(table.get_by_role("columnheader")).to_have_text(["核验时间", "入账时间", "结论", "核验人", "上报人", "上报方式"])
        expect(table.get_by_text("当前有效", exact=True)).to_be_visible()
        assert reports.evaluate("""panel => {
            const detail = document.getElementById('detail');
            const outcome = detail.querySelector('.registration-outcome');
            const header = panel.querySelector('h4').getBoundingClientRect();
            return (outcome.compareDocumentPosition(panel) & Node.DOCUMENT_POSITION_FOLLOWING) !== 0
                && header.top >= detail.getBoundingClientRect().top
                && header.bottom <= detail.getBoundingClientRect().bottom
                && detail.scrollTop === 0;
        }""")
        if screenshots:
            page.locator(".dossier").scroll_into_view_if_needed()
            page.screenshot(path=screenshots / "registration-result-first-desktop.png")
        desktop_size = page.viewport_size
        page.set_viewport_size({"width": 390, "height": 844})
        row("changes-after-selection").click()
        expect(detail.get_by_role("button", name="认可", exact=True)).to_be_in_viewport()
        expect(reports.get_by_role("heading", name="结果上报记录")).to_be_in_viewport()
        if screenshots:
            page.screenshot(path=screenshots / "registration-result-review-mobile.png")
        page.set_viewport_size(desktop_size)
        expect(table.locator("time")).to_have_count(2)
        expect(table.locator("time").nth(0)).to_have_attribute(
            "datetime", v2_ledger.timestamp(correction["verification"]["occurred_at"]))
        expect(table.locator("time").nth(1)).to_have_attribute("datetime", clock())
        values = table.locator(".result-report-values")
        expect(values.get_by_title(verifier["id"], exact=True)).to_be_visible()
        expect(values.get_by_title(native_reporter["id"], exact=True)).to_be_visible()
        expect(values.get_by_text("入账身份 · source", exact=True)).to_be_visible()
        expect(values.get_by_role("cell", name="代报 已关联 Dot 催办", exact=True)).to_be_visible()
        expect(values.get_by_text("已关联 Dot 催办", exact=True)).to_be_visible()
        summary = table.locator("summary")
        summary.focus()
        page.keyboard.press("Enter")
        expect(table.get_by_text("p023-split-v3.1", exact=True)).to_be_visible()
        expect(table.get_by_text("替代修订", exact=True)).to_be_visible()
        expect(table.get_by_text(native_reporter["id"], exact=True)).to_be_visible()
        expect(table.get_by_role("link", name=report_ref)).to_have_attribute("href", report_ref)
        expect(table.get_by_text("代报授权", exact=True)).to_be_visible()
        if screenshots:
            reports.screenshot(path=screenshots / "result-report-history-desktop.png")
        reports.get_by_role("button", name="加载更多结果记录").click()
        expect(table.locator(".result-report-values")).to_have_count(2)
        expect(table.get_by_text("当前有效", exact=True)).to_have_count(1)
        expect(values.nth(1).get_by_title(verifier["id"], exact=True)).to_be_visible()
        expect(values.nth(1).get_by_title(native_reporter["id"], exact=True)).to_have_count(0)
        expect(values.nth(1).get_by_role("cell", name="未记录 入账身份 · source", exact=True)).to_be_visible()
        expect(reports.get_by_role("button", name="加载更多结果记录")).to_be_hidden()
        page.unroute(direct_path)
        detail.locator("summary", has_text=re.compile(r"^登记历史$")).click()
        detail.get_by_label("查看修订").fill("1")
        detail.get_by_role("button", name="读取版本").click()
        expect(target.get_by_text("暂无结果", exact=True)).to_be_visible()
        expect(target.get_by_role("heading", name="所见版本的目标结果")).to_be_visible()
        expect(target.get_by_text("独立核验", exact=False)).to_have_count(0)
        expect(reports.get_by_role("status")).to_have_text("暂无结果上报记录。")

        page.locator('[data-view="archive"]').click()
        expect(status).to_have_value("")
        status.select_option("no_result")
        with page.expect_request(re.compile(r"/archived-registrations\?.*outcome_status=no_result")):
            submit.click()
        expect(rows).to_have_count(1)
        expect(row("archived-no-target")).to_be_visible()
        expect(page.locator("#batch-panel")).to_be_hidden()
        form.get_by_label("项目").select_option(PROJECT_ID)
        expect(status).to_have_value("no_result")
        expect(page.locator("#batch-total")).to_have_text("（1 条）")
        status.select_option("pending")
        submit.click()
        expect(row("archived-pending")).to_be_visible()
        expect(row("archived-no-target")).to_have_count(0)
        status.select_option("unknown")
        submit.click()
        expect(rows).to_have_count(1)
        expect(row("archived-unknown")).to_contain_text("已上报 1 条")
        row("archived-unknown").click()
        expect(target.get_by_text("未核实", exact=True)).to_be_visible()
        expect(target.get_by_text("原登记回执", exact=False)).to_be_visible()
        page.locator('[data-view="audits"]').click()
        expect(status).to_be_hidden()
        page.locator('[data-view="registrations"]').click()
        expect(status).to_have_value("not_met")
        delayed = []
        page.route(direct_path, lambda route: delayed.append(route))
        with page.expect_request(direct_path):
            row("changes-after-selection").click()
        expect(reports.get_by_role("status")).to_have_text("正在读取结果上报记录…")

        legacy_path = re.compile(rf"/projects/{legacy_project}/registrations/changes-after-selection/result-reports\?")
        page.route(legacy_path, lambda route: route.abort(), times=1)
        page.locator("#project").select_option(legacy_project)
        status.select_option("unknown")
        submit.click()
        row("changes-after-selection").click()
        expect(target.get_by_text("未核实", exact=True)).to_be_visible()
        expect(reports.get_by_role("status")).to_contain_text("结果上报记录读取失败")
        reports.get_by_role("button", name="重试读取结果上报记录").click()
        expect(table.get_by_text("当前状态", exact=True)).to_be_visible()
        expect(table.get_by_text("原登记观察", exact=True)).to_be_visible()
        expect(table.get_by_text("入账身份 · source", exact=True)).to_be_visible()
        expect(table.get_by_text(verifier["id"], exact=True)).to_have_count(0)
        expect(table.locator("summary")).to_have_text("原件与修订 · 原登记回执 1")
        with page.expect_response(direct_path) as old_reply:
            delayed[0].fulfill(response=delayed[0].fetch())
        assert old_reply.value.ok
        old_reply.value.finished()
        expect(table.get_by_text("未核实", exact=True)).to_be_visible()
        expect(table.get_by_text("未达成", exact=True)).to_have_count(0)
        page.set_viewport_size({"width": 390, "height": 844})
        row("changes-after-selection").click()
        expect(reports.get_by_role("heading", name="结果上报记录")).to_be_in_viewport()
        if screenshots:
            page.screenshot(path=screenshots / "registration-result-first-mobile.png")
        table.locator("summary").click()
        expect(table.get_by_text("cover-r1", exact=True)).to_be_visible()
        assert table.locator(".result-report-values").evaluate("row => getComputedStyle(row).display") == "grid"
        assert page.evaluate("document.documentElement.scrollWidth === document.documentElement.clientWidth")
        if screenshots:
            reports.screenshot(path=screenshots / "result-report-history-mobile.png")
        assert not page_errors, page_errors


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--playwright-site", type=Path)
    parser.add_argument("--executable-path", type=Path)
    parser.add_argument("--screenshots", type=Path)
    args = parser.parse_args()
    if args.playwright_site:
        sys.path.append(str(args.playwright_site))
    from playwright.sync_api import expect, sync_playwright

    # Allow the browser to finish rendering after loopback requests under host load.
    expect.set_options(timeout=15_000)
    with TemporaryDirectory(prefix="decision-v2-review-controls-") as folder, sync_playwright() as playwright:
        with playwright.chromium.launch(executable_path=args.executable_path) as browser:
            verify(browser, expect, Path(folder), args.screenshots)
            verify_outcome_filter(browser, expect, Path(folder), args.screenshots)
    print(json.dumps({"browser": "chromium", "scoped_project_names": True, "ordinary_opinion_retry": True,
                      "scene_query_and_pagination": True, "batch_opinion_retry": True,
                      "selection_and_sticky_detail": True, "related_audit_claim_and_focus": True,
                      "target_outcome_filter": True, "result_report_history": True}))


if __name__ == "__main__":
    main()
