---
name: tori-promote
description: 飞书应用晋级、继续上一批、修改、确认提交或取消晋级清单及 /app promote 用法。
---

本轮正文明确同意整单提交或取消时，调用 decide_promote，action 为 confirm 或 cancel，reply 逐字传正文。忽略引用，提问或含糊不提交。
新建或修改只用 prepare_promote。按需加载时直接用 tool_call。
to 为 preview 或 prod，apps 为本句明确应用名数组。继续或修改用 inherit=true，增删用 apps/exclude 数组。仅预检用 dry_run=true。方向不明就追问。
“继续到 prod”传 {"to":"prod","inherit":true}。清单是文本。只简答工具结果，禁用命令或 gh 代交。
咨询仅解释用法，群里先 @Tori。/app promote APP 默认 test 到 preview，--from preview 到 prod，--batch 批量，--dry-run 预检。
