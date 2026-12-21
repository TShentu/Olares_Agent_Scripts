---
name: tori-promote
description: 飞书应用晋级、推到预览或正式环境、继续上一批、修改待确认名单及 /app promote 用法。
---

晋级只调用一次 prepare_promote。参数已知，工具按需加载时直接用 tool_call，无需查表。
to 为 preview 或 prod，apps 为本句明确应用名数组。继续或修改用 inherit=true，增删用 apps/exclude 数组。仅预检用 dry_run=true。方向不明就追问。
“继续到 prod”传 {"to":"prod","inherit":true}。插件发送清单，只简答结果。禁止代为确认、用命令或 gh 提交。
咨询仅解释用法，群里先 @Tori。/app promote APP 默认 test 到 preview，--from preview 到 prod，--batch 批量，--dry-run 预检。
