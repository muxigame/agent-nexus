"""Project HTML (docs/projects.md §10.1): the allow-list sanitizer, sections, plain text and single-line text."""
from __future__ import annotations

import base64

import pytest

from agent_nexus.projects import sanitize
from agent_nexus.projects.sanitize import (
    edit_html,
    edit_md,
    html_sections,
    html_to_text,
    md_sections,
    one_line,
    sanitize_html,
    wrap_document,
)

PNG = "data:image/png;base64," + base64.b64encode(b"\x89PNG fake").decode()
SVG_IMG = "data:image/svg+xml;base64," + base64.b64encode(b"<svg xmlns='http://www.w3.org/2000/svg'/>").decode()


def clean(source: str) -> str:
    return sanitize_html(source)[0]


@pytest.mark.parametrize("source", [
    "<script>alert(1)</script>",
    "<SCRIPT SRC=//evil.test/x.js></SCRIPT>",
    "<iframe src='https://evil.test'></iframe>",
    "<form action='https://evil.test'><input name=a><button>go</button></form>",
    "<svg><script>alert(1)</script><animate attributeName=href to=javascript:alert(1) /></svg>",
    "<math><mtext><img src=x onerror=alert(1)></mtext></math>",
    "<template><img src=x onerror=alert(1)></template>",
    "<object data='x.swf'></object><embed src='x.swf'>",
    "<link rel=stylesheet href='https://evil.test/a.css'><meta http-equiv=refresh content='0;url=https://evil.test'>",
    "<base href='https://evil.test/'>",
])
def test_dangerous_elements_go_with_their_content(source):
    out, warnings = sanitize_html("<p>keep</p>" + source)
    assert out == "<p>keep</p>"
    assert warnings and all("已删除" in item for item in warnings)


def test_event_attributes_are_removed_and_reported():
    out, warnings = sanitize_html('<p onclick="alert(1)" ONMOUSEOVER=x class="note">hi</p><img src="%s" onerror="x">' % PNG)
    assert "onclick" not in out.lower() and "onmouseover" not in out.lower() and "onerror" not in out
    assert 'class="note"' in out and f'src="{PNG}"' in out
    assert any("onclick" in item and "onmouseover" in item for item in warnings)


@pytest.mark.parametrize("href", [
    "javascript:alert(1)", "JaVaScRiPt:alert(1)", "&#106;avascript:alert(1)", "&#x6A;avascript:alert(1)",
    "java\tscript:alert(1)", " javascript:alert(1)", "vbscript:x", "data:text/html;base64,PHNjcmlwdD4=",
    "//evil.test/x", "relative/page.html", "file:///etc/hosts",
])
def test_unsafe_links_lose_their_href(href):
    out, warnings = sanitize_html(f'<a href="{href}">x</a>')
    assert out == "<a>x</a>"
    assert any("链接" in item for item in warnings)


@pytest.mark.parametrize("href", ["https://example.com/a?b=1&c=2", "http://example.com", "mailto:a@example.com", "#s-auth"])
def test_safe_links_open_in_a_new_tab_without_referrer(href):
    out = clean(f'<a href="{href}" target="_self" rel="opener">x</a>')
    assert 'rel="noopener noreferrer"' in out and 'target="_blank"' in out
    assert "_self" not in out and '"opener"' not in out
    assert ("href=" + '"' + href.replace("&", "&amp;") + '"') in out


def test_images_must_be_inline_data():
    assert clean(f'<img src="{PNG}" alt="图">') == f'<img src="{PNG}" alt="图">'
    assert clean(f'<img src="{SVG_IMG}">') == f'<img src="{SVG_IMG}">'
    for src in ("https://evil.test/p.png", "data:text/html;base64,AAAA", "data:image/svg+xml,<svg onload=alert(1)>",
                "//evil.test/p.png", "javascript:alert(1)"):
        out, warnings = sanitize_html(f'<img src="{src}" alt="x">')
        assert out == "" and any("图片" in item for item in warnings), src


def test_css_loses_imports_fonts_urls_expressions_and_fixed_position():
    css = ("@import url(https://evil.test/a.css); @font-face { font-family: x; src: url(https://evil.test/f.woff) }"
           f" .a {{ background: url(https://evil.test/b.png); color: red }} .b {{ background-image: url('{PNG}') }}"
           " .c { width: expression(alert(1)); behavior: url(x.htc) } .d { position : FIXED; top: 0 }"
           " .e { background: u\\72l(https://evil.test/c.png) }")
    out, warnings = sanitize_html(f"<style>{css}</style><p>x</p>")
    lowered = out.lower()
    assert "@import" not in lowered and "@font-face" not in lowered and "evil.test" not in lowered
    assert "expression(" not in lowered and "behavior" not in lowered and "position:fixed" not in lowered.replace(" ", "")
    assert PNG in out and "color: red" in out and "position:static" in out
    assert any("样式" in item for item in warnings)
    inline = clean('<p style="color:red; background:url(https://evil.test/x.png); position:fixed">x</p>')
    assert "evil.test" not in inline and "color:red" in inline and "fixed" not in inline


def test_only_one_top_level_style_and_it_cannot_close_itself():
    out, warnings = sanitize_html("<style>.a{color:red}</style><div><style>.b{}</style></div><style>.c{}</style>")
    assert out.count("<style>") == 1 and ".b" not in out and ".c" not in out
    assert any("<style>" in item for item in warnings)
    out = clean("<style>.a::after{content:'</style><script>alert(1)</script>'}</style>")
    assert "<script" not in out and out.count("</style>") == 1


def test_tables_and_details_survive():
    source = ('<table><caption>接口</caption><thead><tr><th colspan="2">名</th></tr></thead>'
              '<tbody><tr><td rowspan="1" align="left">a</td><td>b</td></tr></tbody></table>'
              '<details open><summary>更多</summary><p>x</p></details>')
    out, warnings = sanitize_html(source)
    assert out == source.replace("<details open>", '<details open="">') and warnings == []


def test_unknown_tags_are_unwrapped_and_markup_is_balanced():
    out, warnings = sanitize_html("<article><blink>hi</blink> <p>a<b>b</p>c</article><font color=red>d")
    assert out == "hi <p>a<b>b</b></p>cd"
    assert any("<article>" in item for item in warnings) and any("<blink>" in item for item in warnings)
    # stray end tags and comments never reach the output
    assert clean("</div></section><p>x<!-- <script>alert(1)</script> --></p>") == "<p>x</p>"


def test_text_is_escaped_on_output():
    assert clean("<p>&lt;script&gt;alert(1)&lt;/script&gt; &amp; 1 < 2</p>") == \
        "<p>&lt;script&gt;alert(1)&lt;/script&gt; &amp; 1 &lt; 2</p>"
    assert clean('<p title="a&quot; onmouseover=&quot;x">t</p>') == '<p title="a&quot; onmouseover=&quot;x">t</p>'


def test_duplicate_ids_get_suffixes():
    out, warnings = sanitize_html('<p id="a">1</p><p id="a">2</p><p id="A">3</p><p id="a-2">4</p>')
    assert out == '<p id="a">1</p><p id="a-2">2</p><p id="A-3">3</p><p id="a-2-2">4</p>'
    assert any("重复的 id" in item for item in warnings)


def test_sanitizing_is_idempotent():
    source = ('<h2>A</h2><p onclick=x>a<a href="https://e.test">l</a></p><style>.x{color:red}</style>'
              f'<img src="{PNG}"><p id="a"></p><p id="a"></p>')
    once = clean(source)
    assert clean(once) == once


def test_sections_are_normalized_on_creation_and_stay_stable():
    created, _ = edit_html("", "replace", None, "<p>intro</p><h2>Auth 登录</h2><p>a</p><h2>错误码</h2><p>b</p>"
                                                "<h2>Auth 登录</h2><p>c</p>")
    sections = html_sections(created)
    assert [item.id for item in sections][:1] == ["s-auth"] and len(sections) == 3
    assert sections[1].id.startswith("s-") and sections[2].id == "s-auth-2"
    assert created.startswith("<p>intro</p><section id=\"s-auth\"><h2>Auth 登录</h2>")
    # editing one section keeps every id, even when its title changes
    edited, _ = edit_html(created, "replace_section", "s-auth", "<h2>OAuth</h2><p>new</p>")
    after = html_sections(edited)
    assert [item.id for item in after] == [item.id for item in sections]
    assert after[0].title == "OAuth" and after[0].hash != sections[0].hash
    assert after[1].hash == sections[1].hash and after[2].hash == sections[2].hash
    # a whole <section> as content keeps the target id
    edited, _ = edit_html(edited, "replace_section", "s-auth", '<section id="other"><h2>X</h2></section>')
    assert html_sections(edited)[0].id == "s-auth"


def test_append_and_delete_sections():
    doc, _ = edit_html("", "replace", None, "<h2>A</h2><p>a</p>")
    doc, _ = edit_html(doc, "append_section", "s-new", "<h2>新</h2><p>n</p>")
    assert [item.id for item in html_sections(doc)] == ["s-a", "s-new"]
    with pytest.raises(sanitize.SectionError):
        edit_html(doc, "append_section", "s-new", "<p>dup</p>")
    doc, _ = edit_html(doc, "append_section", None, "<h2>Third</h2>")
    assert [item.id for item in html_sections(doc)] == ["s-a", "s-new", "s-third"]
    doc, _ = edit_html(doc, "delete_section", "s-new", "")
    assert [item.id for item in html_sections(doc)] == ["s-a", "s-third"]
    with pytest.raises(sanitize.SectionError) as missing:
        edit_html(doc, "replace_section", "s-nope", "<p>x</p>")
    assert missing.value.code == "no_section"


def test_explicit_sections_are_kept_and_id_less_ones_get_ids():
    doc, _ = edit_html("", "replace", None, '<section id="s-x"><h3>X</h3></section><section><h2>无 id</h2></section>')
    ids = [item.id for item in html_sections(doc)]
    assert ids[0] == "s-x" and ids[1].startswith("s-") and ids[1] != "s-x"


def test_markdown_sections():
    source = "# 标题\n\nintro\n\n## 目标\n\n- a\n\n```\n## not a heading\n```\n\n## 决定\n\nx\n### sub\n"
    sections = md_sections(source)
    assert [item.title for item in sections] == ["目标", "决定"]
    assert "## not a heading" in sections[0].text and "### sub" in sections[1].text
    replaced = edit_md(source, "replace_section", sections[1].id, "y\n")
    assert replaced.endswith("## 决定\ny\n") and replaced.startswith("# 标题\n\nintro\n\n## 目标")
    appended = edit_md(replaced, "append_section", None, "## 约定\n\nz")
    assert [item.title for item in md_sections(appended)] == ["目标", "决定", "约定"]
    deleted = edit_md(appended, "delete_section", sections[0].id, "")
    assert [item.title for item in md_sections(deleted)] == ["决定", "约定"]


def test_html_to_text():
    text = html_to_text("<style>.a{}</style><h2>接口</h2><p>登录 <b>接口</b></p><ul><li>a</li><li>b</li></ul>"
                        f'<table><tr><td>x</td><td>y</td></tr></table><img src="{PNG}" alt="架构图">')
    assert text.splitlines() == ["接口", "登录 接口", "a", "b", "x y", "[架构图]"]


def test_one_line_removes_controls_and_bidi():
    text = "a\nb\r\tc\u202ed\u2066e\u200ff\x00g" + "长" * 50
    out = one_line(text, 20)
    assert "\n" not in out and "\u202e" not in out and "\u2066" not in out and "\u200f" not in out and "\x00" not in out
    assert out.startswith("a b c") and out.endswith("…") and len(out) == 20


def test_wrap_document_picks_the_theme():
    light = wrap_document("<p>x</p>", title="文档", theme="light")
    dark = wrap_document("<p>x</p>", title="文档", theme="dark")
    assert '<meta charset="utf-8">' in light and "<p>x</p>" in light and "#0d1117" not in light
    assert "#0d1117" in dark and 'data-theme="dark"' in dark
    assert "<script" not in light.lower()
    md = wrap_document("# <b>md</b>", fmt="md")
    assert "&lt;b&gt;md&lt;/b&gt;" in md
    assert 'data-theme="light"' in wrap_document("x", theme="evil\"><script>")
