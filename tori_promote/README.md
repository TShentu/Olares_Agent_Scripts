# Tori · 应用晋级

在飞书群里先 @Tori。只有绑定用户可以发起操作。默认创建 Draft PR，交给人工审核。单条和批量共用同一套提交脚本。

```text
/app promote example --from test
/app promote example --title "Fix startup" --description "Fix startup on ARM devices."
/app promote --batch example other --dry-run
/app promote --from test --batch
example
other
```

| 参数 | 行为 |
| --- | --- |
| `--batch` | 接收空格、逗号、中文逗号或换行分隔的应用名。按首次出现顺序去重。每个应用一个任务、一个 PR。 |
| `--from test` | 默认值。目标是 preview。 |
| `--from preview` | 目标是 prod。没有配置 prod 时会在入队前停止。 |
| `--title "说明"` | 自定义标题说明，保留操作、应用名和版本。新增和普通更新默认取升级说明前 20 个词。下架和恢复默认写 Suspend 或 Resume 加应用名。 |
| `--description "说明"` | 自定义 PR 正文的 Description。批量时共用这段说明。省略时逐个读取完整的 `spec.upgradeDescription`，显式传 `""` 可留空。 |
| `--dry-run` | 只读预检，仍有队列和结果回执。不能与显式提交参数 `--apply` 同用。 |

PR 正文只包含 App Title、Description 和固定的 Statement。App Title 取来源应用 `OlaresManifest.yaml` 中的 `metadata.title`。字段缺失或读取失败时对应位置留空，不影响提交。Statement 使用提交人提供的兼容性声明，脚本不执行安装测试。

下架和恢复上架都用同一条 `promote` 指令。脚本根据应用根目录中的 `.suspend` 自动确定标题，按来源原样复制目录。自然语言确认清单会显示操作，确认后按最新快照重新判断。

| 来源 | 目标 | PR 标题示例 |
| --- | --- | --- |
| 正常 | 不存在 | `[NEW][example][1.2.0] Promote example 1.2.0` |
| 正常 | 正常 | `[UPDATE][example][1.2.0] Promote example 1.2.0` |
| 有 `.suspend` | 已存在 | `[SUSPEND][example][1.2.0] Suspend example` |
| 正常 | 有 `.suspend` | `[UPDATE][example][1.2.0] Resume example` |

恢复上架使用仓库支持的 `[UPDATE]`，自定义说明也保留 Resume 提示。所有更新都要求来源版本更高。目标不存在时不下架，来源含 `.remove` 时不提交。未实现文件导入、强制绕过版本、发布、回流或自动合并。Haro 的 `--actor` 和 `--request-id` 来自网关元数据，用户不能在命令中指定。

## 自然语言和确认

群内每次都要 @Tori。可以说“把 affine 推到 preview”，或在原任务的话题里说“继续 promote 到 prod”。主模型按需加载短 Skill，调用 `prepare_promote` 只读预检。脚本从原话题或明确引用的同用户任务继承完整应用名单。旧回执没有可靠关联时需补充应用名。

清单以纯文本发送。原发起人在送达后 10 分钟内，在同一话题自然表达同意整单提交或取消，如“确认提交”“就照这份名单开 PR 吧”。主模型判断本轮正文的意思并通过 `decide_promote` 提交或取消。提问、附条件和含糊回复应先澄清。修改名单会使旧清单失效。确认覆盖全部应用，执行时按最新版本重新判断，预计跳过项也可能提交。仅预检无法确认。直接 /app 的操作方式不变。

`pre_gateway_dispatch` 在收到消息时绑定已送达的有效清单，仅在有待确认清单时补充简短提示。入站记录保留 15 分钟，decision 字段存本轮正文指纹。决策工具只接收动作和本轮原文，身份、话题、名单和方向均由服务端绑定。脚本核对正文指纹、用户、会话、引用和时间，消费清单和创建任务共用一次事务。正文指纹防止误用引用，语义判断由主模型负责。

## 纠偏与定期整理

用户可以在飞书纠正 Tori 对晋级短语的理解，例如“你误解了，我说『过一眼』是指只预检”。主模型用 `learn_promote` 记录短语和对应意图。要删除时说“忘记晋级用语『过一眼』”。只有绑定用户本轮明确给出的短语可以记录。支持只预检、沿用名单、目标环境、追加、剔除和追问。示例不提供提交或取消权限，纠偏消息不能消费待确认清单。

脚本仅在本机队列保存短语、意图和时间，按最新含义去重。安装版由仓库中的 `SKILL.md` 和至多六条本地示例组成。新纠偏立即生效于下一次读取。每周一北京时间 04:00，`tori-skill-review` 以无模型脚本清理旧条目，按意图合并示例并按版本库模板重建安装版。内容不变就不写文件。手工调整核心章节请修改仓库模板，安装目录会重新生成。示例及运行状态不随 Git 发布。

隔离测试用 `python -B tests/hermes_natural.py --model --fixture --expect learn --reply "你理解错了，我说晾一下是指只预检，请记住这个晋级用语。"`，不操作真实队列或 GitHub。

## 快速路径

1. Hermes 插件接收命令，核对身份。SQLite 事务按消息去重，落盘后立即唤醒工作进程。群聊入队成功后，独立进程给原消息保留一个「收到」表情（Get），单条和批量均每条指令一次。首次结果回复创建话题，后续状态回到同一话题。
2. 每条请求在独立进程中进入 Hermes 的子 Agent 上下文。PromoteAgent 直接调用脚本，不调用模型，不加载记忆、上下文文件或技能正文。批量共享来源提交、目标基线和 PR 列表，最多三个应用子进程同时处理同一批次。
3. 比较 Chart.yaml 的 version。拦截同版本、目标领先、缺失来源及已有同应用的开放 PR。优先识别标准标题，非标准标题回查变更路径。Gitbot 负责 Chart 质量。新提交以目标分支为父提交，只替换该应用的 Git tree。只允许创建新分支。
4. 每步都有限时。读取遇到短暂错误最多即时重试一次。持久化提交号后才推送，断线后用远端分支和 PR 头核对结果。可重试故障最多处理三轮，权限错误直接停止。每分钟的脚本心跳负责恢复、重发回执和新 PR 的一次性确认。飞书断网时先保留最新待发状态，恢复后补报。
5. 创建 PR 后立即回链接。创建满 30 秒后，由心跳对每个新 PR 读取一次状态。Open（含 Draft）且无明确冲突就静默结束。已关闭、有冲突或无法确认时，只报告该结果并结束，不重新提交。保留本地历史用于消息去重，不再查询审核、合并或后续关闭。新任务按目标仓库的实时 Open PR 列表查重。

表情需飞书应用具备 `im:message.reactions:write_only` 和 `im:message.reactions:read`。首次发送限时 6 秒，失败后由心跳最多补试两次，先核对是否已有本应用的「收到」。表情失败不重跑任务。旧记录、私聊、未通过身份或参数检查的请求不会触发此回执。Hermes 自带的临时 Typing 表情仍由网关管理。

## 安装与维护

以 Hermes 运行用户在其工作区的 `Olares_Agent_Scripts/tori_promote` 下操作。使用 Hermes 自带的虚拟环境。要求 gh 已登录，能读两端、写目标 fork 以及向目标仓库开 PR。Git HTTPS 凭据来自 gh。不要在聊天、脚本或仓库内传令牌。

私有 `repos.json` 只在部署环境维护。顶层 `login` 是预期的 gh 账号，`repos` 下按 test、preview、prod 分别填写 `repo`（owner/name）、`branch` 和目标环境的 `fork`（owner/name）。暂不启用的 prod 整段省略。状态库、缓存和配置由 .gitignore 排除。安装前确认飞书绑定用户及白名单。

```sh
export PYTHONPATH=/opt/hermes
/opt/hermes/.venv/bin/python install.py
/opt/hermes/.venv/bin/python -B -m unittest discover -s tests
/opt/hermes/.venv/bin/python tori.py status <任务号>
```

可在 Hermes 工作区运行 `python -B tests/hermes_natural.py`，使用临时队列、模拟飞书和只读 GitHub。加 `--model` 会使用已安装的插件和主模型。加 `--model --fixture --reply "确认一下版本" --expect wait` 可跳过 GitHub 并验证判断。更新前保留旧版插件和 Skill，回退时将未消费清单标为失效，恢复旧版后热加载。已入队的任务继续由原有心跳负责。

首次变更飞书白名单后需让 Hermes 网关重新加载环境。更新插件后使用网关的 reload-plugins 接口。心跳的 cron 名称为 tori-heartbeat，使用 --no-agent 和本地投递。恢复已推送但开 PR 失败的任务用 `tori.py resume <任务号>`，需先修复连接或权限。只对已生成提交的失败项生效。

## Hermes 机制选择

| 机制 | 一期取舍 |
| --- | --- |
| 插件 register_command | /app 在模型前分派，参数由脚本解析。飞书适配器会先剥离边缘的机器人提及，斜杠命令跳过普通文本合并。自然语言由 Skill 和预检工具处理。 |
| 飞书 thread_id | 对普通群消息用 reply_in_thread 发第一条回执，保存真实话题 ID。已有话题内的请求沿用话题，每条指令仍独立建子 Agent。Hermes 按话题生成独立会话键。 |
| delegated_child_context | 只传任务标识和路由元数据。对结构明确的 promote，使用 AIAgent 子类执行固定步骤。未来有需要分析的任务，再考虑后台 delegate_task。后台委派完成事件可能触发额外模型轮次。 |
| 无模型 Cron | 提交即时触发，定时器只做恢复和新 PR 的一次性确认。当前实例使用自然分钟表达式，避免相对间隔与调度轮询错开。 |
| Kanban | 多人分派、跨任务依赖和人工接手需求增加时再评估。当前队列已记录推送和 PR 检查点，暂不引入第二套状态。 |

安装版本的验证入口包括 `hermes_cli/plugins_context.py`、`gateway/run_inbound_hooks.py`、`plugins/platforms/feishu/adapter.py`、`agent/delegation_context.py` 和 `tools/async_delegation.py`。升级后应重跑命令归属、子 Agent 和话题测试。

参考 [Hermes 会话键](https://github.com/NousResearch/hermes-agent/blob/main/gateway/session.py)、[无模型调度](https://github.com/NousResearch/hermes-agent/blob/main/cron/scheduler.py)、[Kanban 调度](https://github.com/NousResearch/hermes-agent/blob/main/gateway/kanban_watchers.py) 与 [飞书话题接口](https://open.larksuite.com/document/uAjLw4CM/ukTMukTMukTM/reference/im-v1/message/thread-introduction)。
