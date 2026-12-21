---
name: tori-promote
description: 飞书应用晋级、推到预览或正式环境、继续上一批、修改待确认名单及 /app promote 用法。
---

用户要晋级时调用一次 prepare_promote。目标 preview 默认从 test，prod 只从 preview。只传本条明确提到的应用名。省略名称、继续或修改时用 inherit，新增用 apps，移除用 exclude。方向不明就追问。只预检用 dry_run。

“继续到 prod”沿用原名单。“去掉 router”沿用当前清单并排除 router。展示和确认由插件处理，只简短说明结果，不复述清单。不得代为确认或调用命令、脚本、gh 提交。

咨询只解释用法，群里先 @Tori。/app promote APP 或 /app promote --from preview --batch A B，可加 --dry-run。
