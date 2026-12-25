import { el, icon } from "./ui.js";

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
