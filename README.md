# Codex 与 Gemini 额度重置推送

在 AstrBot 群聊或私聊中查询、订阅 Codex 和 Google Antigravity 中 Gemini 模型的公共额度重置。无需登录 OpenAI 或 Google。插件无法查询个人余额、账户到账情况或 Gemini API 配额。

## 安装

从 [v0.4.0 预览版](https://github.com/ma114514/astrbot_plugin_codex_reset/releases/tag/v0.4.0) 下载 `astrbot_plugin_codex_reset-v0.4.0.zip`，在 AstrBot 插件页上传并重载。适用于 AstrBot `>=4.28.2,<5`。接收主动推送需要支持主动消息的适配器，例如 OneBot v11。

默认开启 AI 公告翻译，可能产生模型费用。可在插件配置中关闭 `ai_translation`。

## 命令

在目标群或私聊内操作。各会话的订阅互相独立，订阅管理需要 AstrBot 管理员权限。

| 命令 | 权限 | 操作 |
| --- | --- | --- |
| `/额度重置 [产品]` | 所有人 | 查看有效预告、最近确认和数据来源 |
| `/额度订阅 [产品] [模式]` | AstrBot 管理员 | 添加订阅或修改指定产品的通知模式 |
| `/额度退订 [产品]` | AstrBot 管理员 | 取消指定产品的订阅和待发送通知 |
| `/额度状态` | AstrBot 管理员 | 查看各产品的订阅时间、模式、轮询间隔、翻译状态与投递及来源异常 |

产品可填 `Codex`、`Gemini` 或 `全部`，英文忽略大小写。省略产品时操作两种产品。模式可填 `仅确认` 或 `预告和确认`。省略模式时，新订阅默认接收预告和确认，已订阅产品保持原设置。

例如，在一个群中接收 Codex 预告和确认，只收 Gemini 确认，依次发送下面两条命令。

```text
/额度订阅 Codex 预告和确认
/额度订阅 Gemini 仅确认
```

- `/额度订阅 仅确认` 为两种产品开启仅确认模式。
- `/额度退订 Gemini` 保留现有 Codex 订阅。**不带参数的 `/额度退订` 取消当前会话的全部订阅。**
- `/额度重置 Gemini` 手动查询 Gemini，包括有效预告。查询不会修改订阅。

## 通知规则

- 订阅时展示当前状态。新订阅从此刻开始，重复订阅不重置时间。重新开启预告从开启时开始，保留原来的确认订阅时间。
- 同一事件的预告与确认分开去重。首次发现时已确认，只发确认。预告会区分预计时刻、截止时间和正在发放。时间均为北京时间。预计时间已过仍需等待来源确认。
- 来源明确撤回、取消事件，或修订后将原本涵盖的 Gemini 移出范围时，插件停止发送原通知。已成功推送过该事件、且仍订阅对应产品的会话会收到更正，包括后来改为仅确认的会话。**更正是另发一条说明，无法删除平台已经接收的消息。**
- 来源暂时不可用、记录缺失或预告自然过期都不会触发更正。撤回 Codex 预告不会否定已经确认的重置。
- 会话间并发投递，每个会话内按顺序发送。单次主动发送等待最多 15 秒。某产品失败时暂停该会话本轮该产品的后续推送，其他产品继续处理。下一轮优先处理正常会话，失败会话轮流重试。退订会停止排队中的对应通知，并尝试取消发送中的请求。
- 平台调用成功后才记录回执。无法核实已读情况。平台已经接收消息但返回超时，或在保存回执前进程中断，都可能造成重发。

## 数据来源与补发

[Codex Reset](https://codex-reset.com/developers/) 的时间线只采纳 `group=reset` 且 `confirmed=true` 的有效确认。优先使用确认或监测时间，只有公告时间时单独标注。预告取当前有效的 `watch`，忽略储备重置、概率变化和普通帖子。

[NextReset](https://nextreset.org/developers/#dataset-antigravity) 的 [Antigravity 事件](https://nextreset.org/api/v1/antigravity/events.json) 只采纳明确涉及 Gemini 的公共重置。已宣布、已预定、发放中都归为预告。Gemini 确认只采纳该站的确认记录。按事件编号和修订号跟踪适用范围及原帖，阻止旧版预告在撤回后重新出现。

[GeminiReset](https://geminireset.com/developers/) 的 [公告记录](https://geminireset.com/api/v1/resets.json) 用于补充预告。按该站的[分类说明](https://geminireset.com/methodology/)，发放中的事件也可能标为 reset。插件把 promise 和 reset 均作预告处理，忽略限额调整，补充预告最多保留 24 小时。两站通过原帖、关联帖和兑现关系合并。缺少明确关联时，可能无法识别同一次重置。

来源异常时仍可订阅。手动查询会标记过期缓存和获取时间。重载或故障恢复后，主动推送只使用重新取得的有效数据，并按订阅起点补发最近 24 小时内仍有效的通知。例如 09:50 预告、10:00 订阅、10:20 确认，10:30 恢复时只会补发确认。补发取决于上游保留的记录，Codex 预告接口只提供最新一条。

## 配置与数据

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `ai_translation` | 开启 | 翻译公开公告的补充信息 |
| `translation_provider_id` | 空 | 留空使用 AstrBot 默认文本模型 |
| `poll_interval_seconds` | 120 | 轮询间隔，60–86400 秒。无订阅时暂停 |
| `delivery_concurrency` | 4 | 同时主动推送的会话数，1–16 |
| `request_timeout_seconds` | 20 | 单次 HTTP 请求超时，1–120 秒 |
| `proxy` | 空 | 留空直连，也可填写容器能访问的 HTTP(S) 代理，例如 `http://mihomo:7890` |

修改配置后重载插件。后台只检查有订阅的产品。查询与轮询共享缓存，NextReset 至少间隔 300 秒请求一次，其他接口至少间隔 60 秒。HTTP 429 遵守 Retry-After，其他错误逐步延长重试间隔，最长 900 秒。

翻译只传递公开原文、产品、阶段和已知适用范围，不发送聊天记录或会话信息。状态与时间由插件读取接口字段。未配置模型、8 秒超时或译文无效时省略译文。模型故障后暂停新请求 5 分钟。各会话共用最多 128 条译文缓存，重载后清空。

`data/plugin_data/astrbot_plugin_codex_reset/state.sqlite3` 保存会话标识、产品订阅、发送回执、来源快照及关联信息。代码使用 MIT 许可证。上游数据遵循各来源的使用要求。

## 验证与打包

在源码目录执行。宿主测试需要 AstrBot 4.30.4 源码及其 Python 3.12 依赖环境，`ASTRBOT_SRC` 指向宿主源码目录。详见 [验证范围](VERIFICATION.md)。

```bash
python -m pip install -r requirements.txt ruff
python -m pip check
python -m unittest discover -s tests -v
ruff check .
ruff format --check .
python -m compileall -q .
python scripts/package.py
python -m zipfile -t ../astrbot_plugin_codex_reset-v0.4.0.zip
(cd .. && sha256sum -c astrbot_plugin_codex_reset-v0.4.0.zip.sha256)
PYTHONPATH="$ASTRBOT_SRC" python tests/integration_astrbot.py ../astrbot_plugin_codex_reset-v0.4.0.zip
python scripts/live_smoke.py
```

最后一项只读访问四个公开接口，可用环境变量 `CODEX_RESET_PROXY` 设置代理。重复运行请至少间隔 5 分钟。
