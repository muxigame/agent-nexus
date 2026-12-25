from agent_nexus.display_intent import visible_intent
from agent_nexus.agents.api.loop import ApiAdapter


def test_display_intent_is_natural_short_chinese_and_fails_closed_on_obvious_secrets():
    good = "\u68c0\u67e5\u5de5\u4f5c\u7535\u8111\u7684\u8fdc\u63a7\u5ef6\u8fdf\u539f\u56e0"
    assert visible_intent(good) == good
    for bad in (good+"\n"+good,good+"https://example.com",good+"sk-demo",good+"C:\\x",
                "<b>"+good+"</b>", "\u5bc6\u7801\u662f\u968f\u673a\u6587\u672c", good+"\u202e", good*120):
        assert visible_intent(bad) is None
    api=ApiAdapter.__new__(ApiAdapter)
    api._mcp_tools={"nx_exec_command":{"display_intent":True}, "unrelated":{"display_intent":False}}
    assert api._safe_display_args("run_command",{"intent":good,"command":"git status"})["intent"] == good
    assert api._safe_display_args("nx_exec_command",{"intent":"secret-0123","cmd":"git status"}) == {"cmd":"git status"}
    assert api._safe_display_args("unrelated", {"intent":"business argument"}) == {"intent":"business argument"}


def test_global_intent_requires_explicit_configuration():
    from types import SimpleNamespace
    from agent_nexus.live_mcp_activity import CURRENT, note_intent
    text="\u68c0\u67e5\u5f53\u524d\u5de5\u4f5c\u533a\u72b6\u6001"
    for enabled in (False,True):
        call=SimpleNamespace(activity=SimpleNamespace(allow_display_intent=enabled),intent=None)
        token=CURRENT.set(call)
        try:
            note_intent(text)
        finally:
            CURRENT.reset(token)
        assert call.intent == (text if enabled else None)
