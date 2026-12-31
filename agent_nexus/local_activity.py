"""Transient projection of guarded /mcp/self requests only."""
import json
import re
from collections import Counter
from time import monotonic
from uuid import uuid4

from .live_exec_audit_gateway import reply_status
from .live_mcp_activity import _FILES, _KNOWN, _SILENT
from .live_texts import INPUT, TITLE, answer, brief

MAX_BODY = 512 * 1024
MAX_EVENTS = 128


def rpc_id(message):
    i = message.get("id")
    return (type(i), i) if type(i) is int or (type(i) is str and len(i) <= 160) else None


def receipt_map(raw, content_type):
    """Only complete bounded JSON-RPC replies, not strings inside tool results."""
    if content_type == "application/json":
        docs = [raw]
    elif content_type == "text/event-stream":
        docs = [b"\n".join(line[5:].lstrip(b" ") for line in event.splitlines()
                            if line.startswith(b"data:"))
                for event in re.split(rb"\r?\n\r?\n", raw)]
    else:
        return {}
    outcomes = {}
    dup = set()
    for doc in docs:
        if not doc:
            continue
        try:
            obj = json.loads(doc)
        except (ValueError, RecursionError):
            continue
        for item in obj if isinstance(obj, list) else [obj]:
            if not isinstance(item, dict) or item.get("jsonrpc") != "2.0" or "method" in item:
                continue
            key = rpc_id(item)
            if key is None:
                continue
            if key in outcomes:
                dup.add(key)
                continue
            result = item.get("result")
            if isinstance(result, dict) and isinstance(result.get("content"), list) and type(result.get("isError")) is bool and "error" not in item:
                state, code = reply_status(result)
                tool_state = "tool_failed" if result["isError"] else "tool_succeeded"
                text = answer(result)
            else:
                state, code, tool_state, text = "unconfirmed", None, "unconfirmed", ""
            outcomes[key] = (state, code, tool_state, text)
    return {k:v for k,v in outcomes.items() if k not in dup}


class SelfActivity:
    def __init__(self, clock=monotonic):
        self.clock = clock
        self.rows = {}
        #: row id -> {"id", "input", "output"}, the call as it was
        self.calls = {}
        self.seq = 0

    def begin(self, messages):
        now = self.clock()
        keys = Counter(key for m in messages if (key := rpc_id(m)) is not None)
        pending = {}
        for m in messages[:32]:
            if m.get("jsonrpc") != "2.0" or m.get("method") != "tools/call":
                continue
            key = rpc_id(m)
            params = m.get("params")
            if key is None or keys[key] != 1 or not isinstance(params,dict):
                continue
            tool = params.get("name")
            if not isinstance(tool,str) or tool in _SILENT:
                continue
            args = params.get("arguments")
            args = args if isinstance(args, dict) else {}
            label = tool if tool in _KNOWN else "MCP tool"
            execution = tool == "exec_command"
            summary = str(args.get("cmd"))[:TITLE] if execution else label
            self.seq += 1
            ident = uuid4().hex
            self.calls[ident] = {"id": ident, "input": brief(args, INPUT), "output": ""}
            self.rows[ident] = (now, None, now+300, dict(id=ident, seq=self.seq, summary=summary, input=brief(args), detail=1,
                tool_name=label, kind="exec" if execution else "file" if tool in _FILES else "tool",
                state="gateway_sent"))
            pending[key] = (ident,execution)
            if len(self.rows) > MAX_EVENTS:
                self._drop(next(iter(self.rows)))
        return pending

    def finish(self, pending, outcomes):
        now = self.clock()
        for key,(ident,execution) in pending.items():
            if ident not in self.rows:
                continue
            started,_,until,item = self.rows[ident]
            if now >= until:
                continue
            state,code,tool_state,text = outcomes.get(key,("unconfirmed",None,"unconfirmed",""))
            self.calls[ident]["output"] = text
            item["detail"] = 1 + len(text)
            item["state"] = state if execution else tool_state
            if code is not None and execution:
                item["exit_code"] = code
            # No secure association from a later caller to this numeric process
            # id. Represent confirmed dispatch, not a process inferred still live.
            if item["state"] == "device_running":
                item["state"] = "unconfirmed"
            self.rows[ident] = (started,now,now+45,item)

    def _drop(self, ident):
        del self.rows[ident], self.calls[ident]

    def detail(self, ident):
        return self.calls.get(ident)

    def payload(self, device, label):
        now = self.clock()
        rows = []
        for ident,(started,done,until,item) in list(self.rows.items()):
            if until <= now:
                self._drop(ident)
                continue
            event = {**item,"target_device_id":device,"target_device_label":label,
                     "age_ms":max(0,int((now-started)*1000))}
            if done is not None:
                event["completed_age_ms"] = max(0,int((now-done)*1000))
                if event["state"] != "unconfirmed":
                    event["duration_ms"] = max(0,int((done-started)*1000))
            rows.append({"id":ident,"state":"active","source":"unlinked-mcp-call","device_id":device,
                         "task_label":"Local MCP call","device_ids":[device],"commands":[event],"history":[event]})
        return {"enabled":True,"availability":"ready","sessions":list(reversed(rows))}
