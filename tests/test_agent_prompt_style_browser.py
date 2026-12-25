"""Actual prompt editor using headless Edge, with private synthetic HTTP replies."""
import os
import sys
from pathlib import Path

import pytest

STATIC = (Path(__file__).resolve().parents[1] / "agent_nexus/static").resolve()
ORIGIN = "https://anx-prompt-fixture.invalid"


def doc(text, gateway=False, writable=True):
    result = {
        "fragments": [{"id":"a","title":"同名规则","text":text,"enabled":True},
                      {"id":"b","title":"停用规则","text":"<img src=/forbidden>","enabled":False}],
        "presets": [{"id":"default","name":"默认","order":["a","b"],"enabled":{}}],
        "writable": writable,
    }
    if gateway:
        result.update(revision=7,digest="fixture-digest",authority="fixture-authority")
    return result


@pytest.mark.parametrize("width", [1240, 390])
def test_one_mode_owned_prompt_editor(width):
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as p:
        executable = os.environ.get("ANX_PW_CHROMIUM")
        kwargs = {"executable_path": executable} if executable else ({"channel": "msedge"} if sys.platform == "win32" else {})
        with p.chromium.launch(**kwargs, chromium_sandbox=True) as browser:
            ctx = browser.new_context(viewport={"width":width,"height":800},service_workers="block")
            state = {"scope":"local","binding":"local:peer","writable":True,"unavailable":False}
            books = {"local":doc("本机私有值"),"gateway":doc("网关共享值",True)}
            writes, traffic = [], []

            def route(req):
                path=req.request.url.removeprefix(ORIGIN)
                if path=="/" or path.startswith("/?"):
                    return req.fulfill(content_type="text/html; charset=utf-8",body="""<!doctype html><meta charset=utf-8>
                     <meta name=viewport content="width=device-width,initial-scale=1">
                     <link rel=stylesheet href=/ui/tokens.css><link rel=stylesheet href=/ui/ui.css>
                     <main class=page></main><script type=module>
                     import {agentPage,localAgentApi} from "/ui/agent-wire.js";
                     const api=localAgentApi();
                     api.devices=async()=>[{id:null,online:true,self:true,name:"本机"}];
                     const query=new URLSearchParams(location.search.slice(1));
                     query.set("tab","prompts");
                     agentPage({page:document.querySelector("main"),onLeave(){}},{query},{local:true,api});
                     </script>""")
                if path=="/favicon.ico":
                    return req.fulfill(status=204)
                prefix="/api/agents/prompt-library-active/"
                if path.startswith(prefix):
                    mode=state["scope"]
                    action=path[len(prefix):]
                    binding=req.request.headers.get("x-anx-prompt-binding")
                    traffic.append((mode,action,binding))
                    if action=="scope":
                        return req.fulfill(json={k:state[k] for k in ("scope","binding")})
                    if binding!=state["binding"]:
                        return req.fulfill(status=409,json={"error":"网络模式已改变","code":"prompt_scope"})
                    if state["unavailable"]:
                        return req.fulfill(status=409,json={"error":"无法访问网关","code":"prompt_library_unavailable"})
                    if action=="read":
                        return req.fulfill(json={**books[mode],"writable":state["writable"]})
                    if action=="preview":
                        return req.fulfill(json={"segments":[{"id":"a","title":"同名规则","text":books[mode]["fragments"][0]["text"]}]})
                    if action=="save":
                        params=req.request.post_data_json
                        result=params["doc"] if mode=="gateway" else params
                        writes.append((mode,params))
                        books[mode].update(result)
                        return req.fulfill(json=books[mode])
                item=(STATIC/path.lstrip("/")).resolve()
                if req.request.method=="GET" and STATIC in item.parents and item.suffix in (".js",".css") and item.is_file():
                    return req.fulfill(path=item)
                return req.abort()

            ctx.route("**/*",route)
            page=ctx.new_page()
            def layout():
                return page.evaluate("""() => {
                  const g=document.querySelector('.pe-grid'), l=g.children[0].getBoundingClientRect(),
                    r=g.children[1].getBoundingClientRect();
                  return {grid:getComputedStyle(g).display, two:r.x>l.x, stacked:r.y>l.y,
                    overflow:document.documentElement.scrollWidth>innerWidth};
                }""")

            def edit(text):
                page.get_by_role("button",name="编辑",exact=True).first.click()
                page.get_by_role("textbox",name="片段内容").fill(text)
                page.get_by_role("button",name="保存",exact=True).click()

            # Old query-string scope must not displace the actual peer/private mode.
            page.goto(ORIGIN+"/?scope=gateway")
            page.get_by_text("同名规则",exact=True).first.wait_for()
            assert page.get_by_role("combobox",name="提示词库范围").count()==0
            assert "scope" not in page.url.split("#")[-1]
            original=layout()
            assert original=={"grid":"grid","two":width>1000,"stacked":width<=1000,"overflow":False}
            edit("只修改本机")
            page.wait_for_timeout(700)
            assert [w[0] for w in writes]==["local"]
            assert books["gateway"]["fragments"][0]["text"]=="网关共享值"
            page.get_by_role("tab",name="已停用",exact=False).click()
            page.get_by_text("停用规则",exact=True).first.wait_for()

            state.update(scope="gateway",binding="gateway:A")
            page.goto(ORIGIN+"/?scope=local")
            page.get_by_text("同名规则",exact=True).first.wait_for()
            assert layout()==original
            assert books["local"]["fragments"][0]["text"]=="只修改本机"
            edit("只发布网关")
            page.get_by_role("button",name="发布",exact=False).click()
            page.get_by_text("已发布",exact=False).first.wait_for()
            assert [w[0] for w in writes]==["local","gateway"]
            assert {k:writes[-1][1][k] for k in ("authority","revision","digest")}=={
                "authority":"fixture-authority","revision":7,"digest":"fixture-digest"}
            assert books["gateway"]["fragments"][0]["text"]=="只发布网关"

            # Mode changes after an edit preserves its visible draft; no write to the new library.
            edit("留在界面中的草稿")
            state.update(scope="local",binding="local:none")
            page.get_by_role("button",name="发布",exact=False).click()
            page.get_by_text("不会改用其他提示词库",exact=False).wait_for()
            assert [w[0] for w in writes]==["local","gateway"]
            page.get_by_role("button",name="编辑",exact=True).first.click()
            assert page.get_by_role("textbox",name="片段内容").input_value()=="留在界面中的草稿"

            # Prior gateway context cannot silently fall back into local on errors.
            state.update(scope="gateway",binding="gateway:B",unavailable=True)
            page.goto(ORIGIN+"/")
            page.get_by_text("无法访问网关",exact=False).wait_for()
            assert page.get_by_role("button",name="编辑",exact=True).count()==0
            assert [w[0] for w in writes]==["local","gateway"]
            state.update(unavailable=False,writable=False)
            page.get_by_role("button",name="重新读取当前提示词库").click()
            page.get_by_role("heading",name="模板原文").wait_for()
            assert page.get_by_role("button",name="发布",exact=False).count()==0
            assert page.locator(".pe-preview-body img").count()==0
            assert not any(id is None for _,op,id in traffic if op!="scope")
