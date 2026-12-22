"""Headless Agent prompt page using synthetic documents, never a live console."""
import os
import sys
from pathlib import Path

import pytest

STATIC = (Path(__file__).resolve().parents[1] / "agent_nexus/static").resolve()
ORIGIN = "https://anx-prompt-fixture.invalid"


@pytest.mark.parametrize("width", [1240, 390])
def test_agent_prompt_styles_and_permissions(width):
    playwright = pytest.importorskip("playwright.sync_api")
    rejected = []
    with playwright.sync_playwright() as p:
        executable = os.environ.get("ANX_PW_CHROMIUM")
        kwargs = {"executable_path": executable} if executable else ({"channel": "msedge"} if sys.platform == "win32" else {})
        browser = p.chromium.launch(**kwargs, chromium_sandbox=True)
        try:
            ctx = browser.new_context(viewport={"width": width, "height": 800}, service_workers="block")

            def route(req):
                path = req.request.url.removeprefix(ORIGIN)
                if req.request.method == "GET" and req.request.url.startswith(ORIGIN + "/"):
                    if path == "/":
                        return req.fulfill(content_type="text/html; charset=utf-8", body="""<!doctype html><meta charset=utf-8>
                        <link rel=stylesheet href=/ui/tokens.css><link rel=stylesheet href=/ui/ui.css>
                        <main class=page></main>""")
                    if path == "/favicon.ico":
                        return req.fulfill(status=204)
                    item = (STATIC / path.lstrip("/")).resolve()
                    if STATIC in item.parents and item.suffix in (".js", ".css") and item.is_file():
                        return req.fulfill(path=item)
                rejected.append(req.request.url)
                return req.abort()

            ctx.route("**/*", route)
            page = ctx.new_page()
            page.goto(ORIGIN + "/")
            page.evaluate("""async () => {
              const {agentPage} = await import("/ui/agent-wire.js");
              const doc = {
                fragments:[{id:"a",title:"合成规则",text:"示例原文",enabled:true},
                           {id:"b",title:"停用规则",text:"<img src=/never-allowed>",enabled:false}],
                presets:[{id:"default",name:"默认",order:["a","b"],enabled:{}}]
              };
              window.events=[];
              const api={
                devices:async()=>[{id:null,online:true,self:true,name:"本机"}],
                promptScopes:async()=>({gateway_connected:true,networks:[{id:"private-empty",name:"空的测试库"}]}),
                promptScope:()=>null,
                promptLibrary:async(scope,op)=>{
                  events.push([scope,op]);
                  if(op!=="read") throw Error("read-only IPC");
                  const found=scope==="private-empty"?{fragments:[],presets:[]}:structuredClone(doc);
                  return {...found,revision:1,digest:"fixture",writable:false};
                },
                call:async(op,args)=>{
                  if(op==="agent_prompts")return structuredClone(doc);
                  if(op==="agent_prompt_preview")return {text:"合成预览",segments:[{id:"a",title:"合成规则",text:"合成预览"}]};
                  if(op==="agent_prompt_save"){events.push(["local",op,args.fragments[0].text]);return args;}
                  throw Error(op);
                }
              };
              await agentPage({page:document.querySelector("main"),onLeave(){}},{
                query:new URLSearchParams("tab=prompts&scope=local")
              },{local:true,api});
            }""")
            page.get_by_text("合成规则", exact=True).first.wait_for()
            scope = page.get_by_role("combobox", name="提示词库范围")
            assert scope.input_value() == "local"
            page.get_by_role("button", name="编辑", exact=True).first.click()
            page.get_by_role("textbox", name="片段内容").fill("更改的合成提示词")
            page.get_by_role("button", name="保存", exact=True).click()
            page.wait_for_function("events.some(r=>r[1]==='agent_prompt_save'&&r[2]==='更改的合成提示词')")
            page.get_by_role("tab", name="已停用", exact=False).click()
            page.get_by_text("停用规则", exact=True).first.wait_for()
            scope.select_option("gateway")
            page.get_by_role("heading", name="模板原文").wait_for()
            assert page.get_by_role("button", name="编辑", exact=True).count() == 0
            assert page.get_by_role("button", name="新建片段").count() == 0
            page.get_by_role("tab", name="已停用", exact=False).click()
            assert page.locator(".pe-preview-body").get_by_text("<img src=/never-allowed>", exact=True).is_visible()
            assert page.locator(".pe-preview-body img").count() == 0
            box = page.evaluate("""() => {
              const g=document.querySelector('.pe-grid'), l=g.children[0].getBoundingClientRect(),
              r=g.children[1].getBoundingClientRect();
              return {style:getComputedStyle(g).display,lx:l.x,ly:l.y,lw:l.width,rx:r.x,ry:r.y,rw:r.width,
                overflow:document.documentElement.scrollWidth>innerWidth};
            }""")
            assert box["style"] == "grid" and not box["overflow"]
            if width > 1000:
                assert box["rx"] > box["lx"] and box["ry"] == box["ly"]
            else:
                assert box["rx"] == box["lx"] and box["ry"] > box["ly"]
            assert page.evaluate("events.filter(r=>r[0]==='gateway')") == [["gateway", "read"]]
            scope.select_option("private-empty")
            page.get_by_text("还没有片段", exact=True).wait_for()
            assert page.get_by_text("没有可查看的片段", exact=True).is_visible()
            assert page.evaluate("events.filter(r=>r[0]==='private-empty')") == [["private-empty", "read"]]
            print(f"prompt layout {width}px: {box}")
        finally:
            browser.close()
    assert not rejected
