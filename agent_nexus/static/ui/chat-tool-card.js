import { el, icon } from "./ui.js";

/**
 * What an opened card shows: the arguments, what came back, and the call as the Agent sent it.
 * `input`: formatToolInput(); `out`: formatToolOutput() or null; `none`: the line where there is no output;
 * `raw` / `server`: the full tool name; `images`: nodes.
 */
export function chatToolBody({ input, out = null, none = "没有输出", raw = "", server = "", images = [] }) {
  return el("div", { class: "chat-tool-body" },
    input.blocks.length || input.fields.length ? el("div", { class: "chat-tool-args" },
      input.fields.length ? el("dl", { class: "chat-tool-fields" }, input.fields.flatMap(([key, value]) => [el("dt", {}, key), el("dd", {}, value)])) : null,
      input.blocks.map((b) => el("div", { class: "chat-tool-block" }, b.label ? el("div", { class: "chat-tool-block-label" }, b.label) : null,
        el("pre", { class: "chat-tool-input" }, b.text)))) : null,
    out ? el("div", { class: "chat-tool-result" },
      // red: only the chip that says it failed (a non-zero 退出码, 出错), never the shell name or the time
      out.meta.length ? el("div", { class: "chat-tool-meta" }, out.meta.map((m, i) => el("span", { class: `chat-tool-chip ${i === out.badChip ? "bad" : ""}` }, m))) : null,
      out.text ? el("pre", { class: `chat-tool-output ${out.json ? "json" : ""}` }, out.text) : el("div", { class: "faint xs" }, none))
      : images.length ? null : el("div", { class: "faint xs" }, none),
    images.length ? el("div", { class: "chat-tool-images" }, images) : null,
    // nothing is lost: the full tool name and the arguments exactly as the Agent sent them
    raw ? el("details", { class: "chat-tool-raw" }, el("summary", {}, "原始调用"),
      el("div", { class: "chat-tool-raw-name mono" }, raw, server ? el("span", { class: "faint" }, `（${server}）`) : null),
      input.text ? el("pre", {}, input.text) : null) : null);
}

export function chatToolCard({ status = "ok", label, nameTip, titleNode, body, extra = null, images = false, open = false }) {
  const mark = ["running", "pending", "in_progress"].includes(status)
    ? el("span", { class: "spinner chat-tool-spin", "aria-label": "运行中" })
    : ["error", "failed"].includes(status) ? icon("circle-x", { size: 15, cls: "chat-tool-bad", label: "失败" })
      : status === "reported" ? icon("message-square", { size: 15, cls: "chat-tool-note", label: "汇报" })
        : status === "unknown" ? icon("circle-help", { size: 15, label: "状态未确认" })
        : icon("circle-check", { size: 15, cls: "chat-tool-ok", label: "完成" });
  const card = el("details", { class: `chat-tool ${body ? "" : "no-body"} ${images ? "has-images" : ""}`, dataset: { status } },
    el("summary", {}, mark,
      el("span", { class: "chat-tool-name", title: nameTip, "aria-label": nameTip ? `${label}（${nameTip}）` : label }, label),
      titleNode,
      status === "error" || status === "failed" ? el("span", { class: "chat-tool-flag" }, "失败") : null,
      body ? icon("chevron-right", { size: 14, cls: "chat-caret" }) : null, extra));
  if (!body) return card;
  let built = false;
  const build = () => {
    if (!card.open || built) return;
    built = true;
    card.append(body());
  };
  card.addEventListener("toggle", build);
  if (open) { card.open = true; build(); }
  return card;
}
