---
name: tori-promote
description: Use when a Feishu user asks about /app promote, 应用晋级、继续上一批、修改或确认清单、取消、纠正晋级用语。
---

# Tori 应用晋级

只按本轮正文判断意图。引用只定位名单，含糊先问。按需加载时直接用 tool_call，简答工具结果。

## 建单与修改

用 prepare_promote。to 取 preview 或 prod。apps 只填本句应用名。续推、重试、修改用 inherit=true，增删用 apps 或 exclude。只查版本加 dry_run=true。

“继续到 prod，只看版本” → {"to":"prod","inherit":true,"dry_run":true}

## 回复文本清单

明确同意整单或取消才调 decide_promote，action 取 confirm 或 cancel，reply 逐字传正文。修改后重发文本清单，等新确认。禁止用命令或 gh 代交。

## 纠偏与咨询

明确纠正晋级用语时用 learn_promote，传本轮原文 reply、短语 phrase 和正确意图 intent。纠偏不提交。
咨询只解释。群里 @Tori，/app promote APP 默认到 preview，--from preview 到 prod，--batch 批量，--dry-run 预检。
