"""Verify the v2 review workflow in Chromium against an isolated HTTPS service."""

import argparse
from contextlib import contextmanager
import json
from pathlib import Path
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep

from starlette.applications import Starlette
from starlette.routing import Mount
import uvicorn

from decision_service.app import create_app
from decision_service.settings import Settings

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_service import request
from test_v2_audit import FINDING, PROPOSAL, URL, advance, original, ready_to_submit, submit_payload
from test_v2_ledger import PROJECT_ID, auth, example, post


LOGIN = "isolated-review-fixture-ticket-only-20261201"
PREFIX = "/decision-service"


def caller(scope, project, grants):
    return {"caller_scope": scope, "project_ids": [project], "bank_ids": [],
            "v2_grants": {project: grants}}


def prepare(db_path, *, mode, paginate):
    app = create_app(Settings(
        db_path=db_path,
        v2_auditors={PROJECT_ID: "dot"},
        callers={
            "producer": caller("producer", PROJECT_ID, ["register", "read"]),
            "reviewer": caller("reviewer", PROJECT_ID, ["read", "review"]),
            "dot": caller("dot", PROJECT_ID, ["audit"]),
            "foreign": caller("foreign", "private-project", ["register"]),
        },
        v2_web_logins={LOGIN: caller("browser-reviewer", PROJECT_ID, ["read", "review"])},
    ))
    audit = ready_to_submit(app, original(app))
    for round_number in (1, 2, 3):
        submission = submit_payload(round_number)
        audit = advance(app, audit, "submit", submission)
        finding = {**FINDING, "submission_id": submission["submission_id"],
                   "verdict": "fail", "remaining": ["one gap"]}
        if round_number == 3:
            finding["proposal"] = {**PROPOSAL, "mode": mode}
        audit = advance(app, audit, "review", finding)
    if paginate:
        for index in range(32):
            kind = "exercise" if index == 31 else "natural"
            payload = example(
                origin=None, registration_id=f"browser-{index:02d}", sample_kind=kind,
                subject_ref={"task_id": f"WEB-{index:02d}", "unit_id": "cover", "unit_id_source": "adapter"},
            )
            post(app, payload, headers=auth("producer"))
        foreign = example(origin=None, registration_id="foreign-only", subject_ref={
            "task_id": "FOREIGN", "unit_id": "restricted", "unit_id_source": "adapter",
        })
        response = request(app, "POST", "/v2/projects/private-project/registrations",
                           auth("foreign"), json=foreign)
        assert response.status_code == 200, response.text
    return app, audit["audit_id"]


@contextmanager
def https_server(app, cert, key):
    mounted = Starlette(routes=[Mount(PREFIX, app=app)])
    config = uvicorn.Config(mounted, lifespan="off", log_level="error", access_log=False,
                            ssl_certfile=cert, ssl_keyfile=key)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(config)
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = monotonic() + 5
            while not server.started and thread.is_alive() and monotonic() < deadline:
                sleep(0.01)
            assert server.started, "Loopback HTTPS service did not start"
            yield f"https://127.0.0.1:{port}{PREFIX}"
        finally:
            server.should_exit = True
            thread.join(5)
            assert not thread.is_alive(), "Loopback HTTPS service did not stop"


def review(browser, expect, root, mode, app, audit_id, artifacts):
    paginate = mode == "remediate"
    with https_server(app, root / "localhost.crt", root / "localhost.key") as base_url:
        with browser.new_context(ignore_https_errors=True, viewport={"width": 1300, "height": 900}) as context:
            page = context.new_page()
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.on("response", lambda response: errors.append(f"{response.status} {response.url}")
                    if response.status >= 500 else None)
            page.goto(f"{base_url}/review")
            expect(page).to_have_title("项目决策复核 · Decision Service")
            expect(page.get_by_role("heading", name="登录评审工作台")).to_be_visible()
            page.get_by_label("Web 登录令牌").fill(LOGIN)
            with page.expect_response(lambda response: response.url.endswith("/v2/session")
                                      and response.request.method == "POST") as login:
                page.locator("#login-form button[type=submit]").click()
            assert login.value.status == 200
            expect(page.locator("#project option")).to_have_count(1)
            expect(page.locator("#project")).to_have_value(PROJECT_ID)
            assert context.request.get(f"{base_url}/v2/projects/private-project/registrations").status == 403
            if paginate:
                rows = page.locator("#rows [data-record]")
                expect(rows).to_have_count(30)
                page.get_by_role("button", name="加载更多").click()
                expect(rows).to_have_count(32)
                assert "browser-31" not in rows.evaluate_all("(items) => items.map(row => row.dataset.record)")
                expect(page.get_by_role("button", name="加载更多")).to_be_hidden()

            page.get_by_role("button", name="审计与重点").click()
            page.locator(f'#rows [data-record="{audit_id}"]').click()
            expect(page.get_by_text("draft-3", exact=True)).to_be_attached()
            page.get_by_role("button", name="接手重点待办").click()
            page.get_by_role("button", name="确认接手").click()
            opinion = "认可终审处置" if paginate else "不认可终审处置"
            page.get_by_role("button", name=opinion, exact=True).click()
            page.get_by_label("理由或具体争议").fill("隔离样例，保留原卡证据")
            page.get_by_role("button", name="提交终审意见").click()
            audit_url = f"{base_url}{URL}/{audit_id}"
            if paginate:
                expect(page.get_by_text("同项最终处置")).to_be_visible()
                expected_revision = 1
            else:
                expect(page.get_by_text("等待 Dot 沿同一条异议查证并答复。")).to_be_visible()
                audit = context.request.get(audit_url).json()
                opinion_id = audit["priority"]["opinions"][0]["opinion_id"]
                for action, data in (
                    ("claim", {"opinion_id": opinion_id}),
                    ("final_reply", {**FINDING, "opinion_id": opinion_id, "outcome": "unresolved"}),
                ):
                    response = context.request.post(audit_url, headers=auth("dot"), data={
                        "operation_id": f"browser-terminal-{action}", "expected_revision": audit["revision"],
                        "action": action, "data": data,
                    })
                    assert response.status == 200, response.text()
                    audit = response.json()
                page.reload()
                page.get_by_role("button", name="审计与重点").click()
                page.locator(f'#rows [data-record="{audit_id}"]').click()
                page.get_by_role("button", name="确定最终处置").click()
                page.get_by_label("最终依据").fill("原线程核对后保留有据结论")
                page.get_by_role("button", name="保存最终处置").click()
                expect(page.get_by_text("同项最终处置")).to_be_visible()
                expected_revision = 2
            audit = context.request.get(audit_url).json()
            assert len(audit["submissions"]) == 3
            assert audit["priority"]["resolution"]["revision"] == expected_revision
            assert audit["priority"]["resolution"]["mode"] == mode
            assert audit["status"] == "priority"  # native disposition remains a separate action

            page.set_viewport_size({"width": 390, "height": 844})
            expect(page.get_by_role("heading", name="终审重点人工处置")).to_be_visible()
            layout = page.locator(".workbench").evaluate("""workbench => {
                const [list, detail] = workbench.children;
                const viewport = document.documentElement;
                return {width: viewport.clientWidth, scroll: viewport.scrollWidth,
                        stacked: detail.getBoundingClientRect().top >= list.getBoundingClientRect().bottom};
            }""")
            assert layout["stacked"] and layout["scroll"] <= layout["width"], layout
            if artifacts is not None:
                page.screenshot(path=artifacts / f"{mode}-mobile.png")
            page.get_by_role("button", name="退出登录").click()
            expect(page.get_by_role("heading", name="登录评审工作台")).to_be_visible()
            assert context.request.get(audit_url).status == 401
            assert not errors, errors
    return {"mode": mode, "terminal_opinion_revision": expected_revision, "mobile_width": layout["width"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--playwright-site", type=Path, help="Reuse an existing compatible Playwright site-packages")
    parser.add_argument("--channel", help="Chromium channel, such as chrome for a locally installed browser")
    parser.add_argument("--executable-path", type=Path, help="Reuse an installed Chromium executable")
    parser.add_argument("--artifacts", type=Path, help="Optional screenshot output outside the checkout")
    args = parser.parse_args()
    if args.playwright_site:
        sys.path.append(str(args.playwright_site))
    try:
        from playwright.sync_api import expect, sync_playwright
    except ImportError:
        parser.error("Playwright is required. See docs/v2/local-verification.md.")
    if args.artifacts:
        args.artifacts.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="decision-v2-web-") as temporary:
        root = Path(temporary)
        cert, key = root / "localhost.crt", root / "localhost.key"
        subprocess.run([
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
            "-subj", "/CN=localhost", "-keyout", str(key), "-out", str(cert),
        ], check=True, capture_output=True)
        scenarios = [(mode, *prepare(root / f"{mode}.sqlite3", mode=mode, paginate=mode == "remediate"))
                     for mode in ("remediate", "archive")]
        with sync_playwright() as playwright:
            with playwright.chromium.launch(channel=args.channel, executable_path=args.executable_path) as browser:
                results = [review(browser, expect, root, *scenario, args.artifacts) for scenario in scenarios]
    print(json.dumps({"browser": "chromium", "natural_pagination": True, "scenarios": results}))


if __name__ == "__main__":
    main()
