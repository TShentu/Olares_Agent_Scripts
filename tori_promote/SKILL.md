---
name: tori-promote
description: 仅在询问 Tori 的 /app promote 命令用法时加载。
---

飞书群先 @Tori。单条 `/app promote APP`，批量 `/app promote --batch APP1 APP2`，应用名可分行或逗号分隔。默认 test → preview。显式 `--from preview` 才选择 prod，未配置则停止。可用 `--title "说明"` 覆盖标题后缀。默认提交，`--dry-run` 只预检。

群聊「收到」表示已入队，结果看话题。网关已直接处理命令。禁止从模型调用脚本或 gh 代发。只解释已有状态和链接，不自动排障、修改 Chart 或合并。
