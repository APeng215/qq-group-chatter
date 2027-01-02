# QQ Group Chatter

NoneBot2 + OneBot v11 的 QQ 群聊/私聊机器人，使用 DeepSeek 生成回复，使用 Mem0 + 本地 Qdrant 保存长期记忆，并可通过 DeepSeek Search / Fetch 做联网搜索。

## 功能

- 支持 QQ 群聊和私聊。
- 群聊支持 `@机器人`、引用机器人消息或在文字任意位置提及“神奈”触发回复，私聊直接响应。
- 使用短期记忆保留最近对话上下文。
- 支持图片理解与短期上下文看图，默认开启，神奈可按需翻图和重看，默认首轮带最近 2 张，主动读取不限张数。
- 使用 Mem0 保存长期记忆，包括用户偏好、约束、身份信息和会话规则。
- 使用独立的原始对话语义归档召回更早的历史对话片段。
- 聊天 Agent 可在需要实时资料时自动触发联网搜索。
- 支持[搜图、浏览动态网页、截图和发送图片](docs/web-pictures.md)，网页浏览需要安装 Playwright Chromium。
- 提供运行控制台：`/console`，包含记忆库和本地 LLM 调用控制台。
- 运行日志默认写入 `logs/`，日志目录不会提交到 Git。

## 环境要求

- Python 3.11 或更高版本。
- 一个 OneBot v11 兼容的 QQ 连接端，例如 NapCat、Lagrange、go-cqhttp 等。
- `DEEPSEEK_API_KEY`。聊天模型和 Mem0 内部 LLM 都需要它。
- `DEEPSEEK_THINKING` 可选，默认 `true`；如需关闭 DeepSeek thinking，设为 `false`。也兼容 `enabled` / `disabled`，但示例统一使用 `true` / `false`。
- 如果启用联网搜索，还需要 `DEEPSEEK_API_KEY`。

## 安装

在项目根目录执行：

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[test]"
```

如果只运行机器人、不跑测试，也可以安装主依赖：

```powershell
python -m pip install -e .
```

首次初始化 Mem0 时，`fastembed` 可能会下载 embedding 模型。

## 配置

复制配置示例：

```powershell
Copy-Item .env.example .env
```

然后编辑 `.env`，至少填写：

```env
DEEPSEEK_API_KEY=你的 DeepSeek Key
DEEPSEEK_THINKING=true
```

如果保留默认的联网搜索开启状态，还需要：

```env
DEEPSEEK_API_KEY=你的 DeepSeek Key
```

如果暂时不用联网搜索，可以关闭：

```env
WEB_SEARCH_ENABLED=false
```

常用配置：

```env
# Mem0 本地 embedding 模型
MEM0_TELEMETRY=false
MEM0_FASTEMBED_MODEL=BAAI/bge-small-zh-v1.5
LONG_TERM_MEMORY_TOP_K=10
LONG_TERM_MEMORY_CANDIDATE_K=30
LONG_TERM_MEMORY_SEMANTIC_WEIGHT=0.85
LONG_TERM_MEMORY_RECENCY_WEIGHT=0.15
LONG_TERM_MEMORY_TIME_DECAY_DAYS=180

# 旧聊天引擎和记忆检索默认读取最近 100 条
SHORT_TERM_MEMORY_MAX_MESSAGES=1000
SHORT_TERM_MEMORY_PROMPT_MESSAGES=100
SHORT_TERM_MEMORY_PATH=.mem0/short-term-memory.jsonl

# 图片理解；修改后重启生效，false 会同时关闭聊天和 planner 的图片输入
IMAGE_UNDERSTANDING_ENABLED=true
IMAGE_UNDERSTANDING_MAX_IMAGES_PER_REQUEST=2
IMAGE_UNDERSTANDING_MAX_IMAGES_PER_MESSAGE=0
IMAGE_UNDERSTANDING_MAX_BYTES_PER_IMAGE=8388608
IMAGE_UNDERSTANDING_TIMEOUT_SECONDS=8
IMAGE_UNDERSTANDING_DOWNLOAD_CONCURRENCY=3

# 更久以前的原始对话语义召回；和长期记忆分开存储
CONVERSATION_ARCHIVE_ENABLED=true
CONVERSATION_ARCHIVE_MAX_MESSAGES_PER_CONVERSATION=100000
CONVERSATION_ARCHIVE_TOP_K=5
CONVERSATION_ARCHIVE_CANDIDATE_K=20
CONVERSATION_ARCHIVE_SEMANTIC_WEIGHT=0.85
CONVERSATION_ARCHIVE_RECENCY_WEIGHT=0.15
CONVERSATION_ARCHIVE_TIME_DECAY_DAYS=90

# DeepSeek thinking 开关，默认开启；推荐 true / false，也兼容 enabled / disabled
DEEPSEEK_THINKING=true

# 搜索结果数量
WEB_SEARCH_MAX_RESULTS=5

# 日志级别
QQ_GROUP_CHATTER_LOG_LEVEL=INFO
QQ_GROUP_CHATTER_FRAMEWORK_LOG_LEVEL=INFO

# 文件日志
QQ_GROUP_CHATTER_FILE_LOG_ENABLED=true
QQ_GROUP_CHATTER_LOG_DIR=logs

# 本地 LLM 调用 trace，供 /console 里的 LLM 控制台查看
QQ_GROUP_CHATTER_LLM_TRACE_ENABLED=true
QQ_GROUP_CHATTER_LLM_TRACE_PATH=logs/llm-traces.jsonl
QQ_GROUP_CHATTER_LLM_TRACE_MAX_RECORDS=500
```

`.env`、`.mem0/`、`logs/` 都是本地运行数据，不要提交。

## 启动

启动机器人：

```powershell
python bot.py
```

`bot.py` 会：

1. 初始化 NoneBot。
2. 注册 OneBot v11 adapter。
3. 加载聊天插件 `qq_group_chatter.plugins.chat`。
4. 创建默认应用 `create_default_application()`。
5. 随 NoneBot 启停长期记忆后台 worker 和原始对话语义归档 worker。
6. 注册运行控制台。

OneBot v11 连接端需要连接到 NoneBot 的监听地址。具体连接方式取决于你使用的 QQ 连接端，请按对应项目的 OneBot v11 反向 WebSocket / HTTP 配置填写。

## 使用

### 普通聊天

群里可以说“神奈，at 我一下”或“神奈，帮我艾特小明，问他今晚来不来”。神奈可以在回复任意位置用 `[at:QQ号]` 提及当前群成员，发送时转换为 OneBot 的真实 @ 消息段。不支持 @全体。卫戍集结仍走独立的队友名单。

消息解析保留被 @ 成员的 QQ 号、@全体成员标记及引用关系；语音、视频、文件、表情、卡片和合并转发会标记“内容未读取”，不会假装已识别正文。引用优先使用事件已有信息，其次按消息 ID 查询本地短期记忆，不受 prompt 最近100条窗口限制；未保存的引用原文会明确标记缺失。生产入口替换 OneBot 默认引用预处理，避免适配器隐式调用 `get_msg`。

回复按空行分段发送，段间等待1秒。每段发送成功后分别记录内容和消息 ID，方便准确引用；中途发送失败仍保留已发送段落，只有完整回复发送成功才投递一次长期记忆任务。卫戍召集工具实际发送的 @ 消息同样记录到短期记忆和原始归档，但不会单独触发长期记忆提取。

私聊机器人时，直接发送消息即可。

群聊中可以 `@机器人`、引用机器人发出的消息，或在文字任意位置提及“神奈”，例如：

```text
@机器人 今天帮我总结一下这个方案
神奈，今天帮我总结一下这个方案
```

长期记忆和原话归档在 Mem0 向量召回的基础上，使用 SQLite FTS5 BM25 补充关键词候选。中文按相邻两字切分，英文和编号保留完整词及分段。启动时从各自的本地 Qdrant 重建内存索引，写入、修改和删除同步更新。无需下载稀疏模型或更改已有记忆文件。归档仅在完整会话过滤条件下复用 Qdrant 本地余弦向量矩阵，布局不兼容时走原查询。所有补充候选按原过滤条件复核。升级 Qdrant 或 Mem0 前请运行 `python -m pytest -q tests/test_hybrid_search.py tests/test_mem0_client.py`。在已缓存本地 BGE 模型的环境运行 `python -m scripts.benchmark_recall` 可用临时库对比合成样本的首条命中、前五命中和耗时，0 表示原向量检索，1 表示混合检索。

普通聊天链路会读取短期记忆、长期记忆和相关历史对话片段，再生成回复。有效用户消息和发送成功后的 assistant 回复会进入原始对话语义归档；长期记忆写入走后台 worker，不会阻塞下一轮消息处理。

### 自动接龙复读

默认同群连续有 3 位不同群友发出相同消息时，神奈自动跟一次，不用喊她。同一个人刷屏只算一人，接龙中途换内容、出现引用或 @、唤醒神奈都会打断计数。各群和机器人独立，重启后重新计数。

支持文字、Emoji、QQ 表情和已成功缓存的图片、表情包，按消息段及图片实际内容匹配。复读不调用聊天模型，不触发长期记忆提取，发送成功后记录为神奈的消息。用 `GROUP_REPEAT_ENABLED=false` 关闭，或用 `GROUP_REPEAT_THRESHOLD` 调整触发人数，修改配置后重启。

### 群表情包

群里发带有 QQ 表情标记（图片段 `sub_type=1`）的图片时，后台结合附近对话识别情绪、图中文字和群内用法。普通图片不会自动收藏。可以发图或直接引用原图说“神奈，收下这张，以后抽卡歪了就用来假哭”。多张图时请说明位置。模型会筛掉照片、截图、隐私或不适宜的内容，判断可能有误。只处理新收到的消息，不批量回看旧图。

神奈在已有的群聊回复机会里偶尔接梗，不会因为学习表情就主动发消息。可分页选图、追加或发送全部。图片与语义向量按机器人和群独立保存在 `.mem0/stickers.sqlite3`，不进 Mem0。默认不限制每群收藏量。收藏、更新理解和选图会额外调用视觉模型。同图同上下文复用已学结果，换语境可重新理解。待学引用持久化在同库。

关闭自动学习可设 `STICKERS_AUTO_LEARN=false`，仍可主动教图。设 `STICKERS_ENABLED=false` 或关闭图片理解会停用整个功能。改配置后重启。

### 定时任务

群聊和私聊都可以直接约时间。比如“神奈，明天早上九点提醒我开会”“十分钟后叫我关火”“每周一早上八点总结一下最近的群公告”“三天后晚上七点讲个笑话”。按北京时间执行，支持一次、每天、每周。可以说“我有哪些提醒？”或“取消明早开会的提醒”。同群所有成员都可以查看、创建、修改和取消本群任务，包括其他群友之前创建的任务。例如“把明早的开会提醒改到十点”。只改时间时，原提醒对象保持不变。不同群、不同机器人和各人的私聊互相独立。

所有定时任务（含旧提醒）均在到期后调用正常聊天模型，会消耗 token，实际送达需等待推理。创建时模型结合讨论写出独立执行提示词，明确对象、条件和时间基准。到时续接原会话，使用实时记忆和正常聊天工具。旧固定提醒作为指定文案交给模型。调度事件不伪造用户发言，不触发长期记忆写入或 RSI 确认。群聊提醒对象在安排时解析为 QQ 号，修改任务后按最后修改者身份执行，原提及对象默认保持不变。

聊天每次请求会附上当前会话的定时任务快照，包括编号、时间、周期、提醒对象和最近 5 条发送结果。快照不含任务正文。需要区分事项时通过 scheduled_task 的 list 查阅待办及最近执行记录的详情。只有本轮到期的委托作为执行指令传给模型，续聊记录中用任务编号标记这次触发。通过 history 按会话或任务分页查阅持久化的执行结果。缺少记录无法证明过去没有发送。天气早报订阅独立管理。操作请求不作为已生效的长期记忆，历史承诺不能代替工具确认。

调度器首次启动从 `.mem0/scheduled-tasks.json`（可用 `SCHEDULED_TASKS_PATH` 指定）一次性导入，原文件保留，之后只读写同路径追加 `.sqlite3` 的数据库。按北京时间唤醒，定时搜索静默，条件由模型判断。到期开始推理，发送时间受模型、同一会话排队和网络耗时影响。排队的取消可阻止后续发送，不能撤回已经执行的操作。

领取、重试和执行结果持久化。重启或掉线后最多补最近一小时内的一次。生成中断且未进入工具或发送时，按 5 秒起、最长 5 分钟退避重试，不跨下个周期。已进入工具或发送后状态不确定时不盲重试。sent 仅表示发送接口返回成功，不能证明任务目标达成。回退旧版前应先停服务，把 SQLite 中待办导出到原 JSON 并核对，不要直接启用过时的 JSON。

### 每日天气

每个机器人、每个群独立，默认关闭。群成员可以说“神奈，登记天气城市浙江杭州”，可分别登记多个城市。仅登记不改变开关。可一次说“神奈，登记浙江杭州并开启天气播报”，也可在神奈询问是否开启时引用回复“开启”。默认每天北京时间 09:00 合并发一条。可以说“改到每周一到周五早上八点半”，定时任务和天气订阅都支持北京时间五段 cron，由模型按自然语言生成。说“神奈，查看天气订阅”“神奈，移除天气城市杭州”或“神奈，关闭天气播报”管理。删除最后一个城市自动关闭。已开启的群即使后来沉寂仍会收到早报，需主动关闭。

地点和订阅保存在 `.mem0/weather.json`（可用 `WEATHER_SUBSCRIPTIONS_PATH` 指定）。由 NoneBot 后台任务调用 Open-Meteo 地点搜索和天气预报，分别发送城市名和城市坐标。九点这一分钟之外不补发，天气全部不可用时静默跳过，发送超时不重发。

### 图片理解

OneBot 推送的图片消息会携带图片信息。机器人只使用事件中的 HTTP(S) URL 下载图片，不调用 `get_image` 或 `get_msg` 补取资源。URL 缺失或下载失败时会明确标记未读取，需要时请重新发送。

图片缓存在 `.mem0/images/`，短期消息保存本地引用；重启后仍能在保留的短期上下文中继续追问。未触发回复条件的群图片也会按现有记录规则缓存，但不会触发模型回复。超出短期记忆且无进行中请求引用的缓存会定期清理。

聊天首轮默认附最近两张可用图片，当前消息和直接引用优先，同条消息保留原顺序。需要补看或重看时调用 `view_images`。还可以用 `list_images` 按发送人、时间和消息 ID 找回同一会话短期记忆中的图片。群聊、私聊均支持。无关的历史图片不应影响对话。

`IMAGE_UNDERSTANDING_MAX_IMAGES_PER_REQUEST` 控制初始附图和后台记忆快照。主动看图不设张数上限，由模型选择一次读完或分批。每条消息的缓存张数默认不限（`IMAGE_UNDERSTANDING_MAX_IMAGES_PER_MESSAGE=0`）。例如发四页试卷后可让神奈“把这份试卷做完”，也可以追问“重新核对第三页”。每批画面只随下一次聊天推理发送，翻页时可用文字笔记衔接。相同资源在同批去重，可以再次调取。缺失或未缓存的图片无法从 QQ 补取。

长期记忆只保存文字事实，不保存图片或图片引用。本轮图片可以结合本轮文字提供事实；历史图片和 assistant 回复只用于理解指代，不能独立产生新事实。原始对话语义归档只保留文字和图片占位。

`IMAGE_UNDERSTANDING_ENABLED=false` 会停止下载新图片，并停止向所有模型发送当前或历史图片；文字聊天继续运行，已有缓存保留。修改 `.env` 后重启生效。

### Agent 工具、搜索与唤醒

卫戍协议支持固定队友名单：在群里说“神奈，把小明加入卫戍名单”“查看卫戍名单”“把小明移出卫戍名单”。按名字添加前会查询成员，重名需确认。名单默认留空，按群保存在 `.mem0/team-rosters.json`（可用 `TEAM_ROSTER_PATH` 修改），与长期记忆分开，重启保留。不设名单人数上限。

说“神奈，召集卫戍队友”，会一次发送包含名单成员真实 QQ @ 的召集消息，跳过已离群成员。每次明确请求都可立即召集，失败不自动重发。使用已有机器人连接，无需改动 NapCat。群成员可通过明确请求维护本群名单，私聊不可操作。

生产装配默认提供六类只读群工具：`group_info`（群概况）、`group_search_members`（按 QQ号、昵称或群名片搜索）、`group_member_info`（成员身份、专属头衔和 QQ 资料）、`group_notices`（公告）、`group_honors`（龙王等荣誉）、`group_essences`（精华消息）。复用当前机器人 OneBot 连接，无需另配凭据；仅查询本轮所在群，私聊不可用。

可以问“神奈，小明的个性签名是什么”“我的 QQ 注册多久了”“谁正在被禁言”“谁的 QQ 等级最高”。成员搜索支持按可见 QQ 等级降序和筛选当前禁言状态。查看个人资料时，先用当前群确认成员，再按需调用 `get_stranger_info` 补充签名、注册时间、QID、会员、账号状态及可用的生日和地区字段。资料不可用时仍保留群内信息，不返回手机号、邮箱、详细地址或好友备注。

例如可以问“神奈，群里谁叫小明”“他的专属头衔是什么”“群公告说了什么”。列表默认每页 10 条、最多 20 条，通过 `offset` 翻页；公告与精华长正文可用 next_text_offset 接着读，公告覆盖范围以接入端实际返回为准。实际字段以 NapCat 版本及权限为准，未返回的资料不作推断。公告和精华只读取文字，不回查历史消息或图片；工具结果不作为长期记忆事实来源。

神奈会自主决定直接回答或调用工具，读取结果后可以继续搜索、抓取网页或使用 Python/MCP 工具。普通闲聊直接回复。群聊每轮首次联网搜索前，可先发一句模型在决定搜索时生成的等待语。没有合适的等待语就直接搜索，不补调模型。私聊、单独抓取网页和其他工具不发过程消息。
搜索使用 DeepSeek 官方 Search/Fetch API，复用 `DEEPSEEK_API_KEY`，不再需要 Tavily 密钥。
`WEB_SEARCH_ENABLED=false` 同时禁用搜索和抓取工具。搜索正文默认每条 8000 字符，Fetch 默认 20000 字符。

群聊默认在文字任意位置包含“神奈”时触发。所有群成员都可以说“神奈，添加触发词小奈和奈奈”“神奈，查看触发词”“神奈，删除触发词小奈”“神奈，把触发词换成奈奈”或“奈奈，恢复默认触发词”。按字面匹配，区分大小写。每个机器人、每个群独立，修改立即生效并持久化到 `.mem0/group-keywords.json`。删完后仍可 @ 机器人恢复。
群聊文字包含“卫戍集结”也会独立触发，无需叫神奈或 @，例如“卫戍集结！！”。直接发出口令会按当前群名单召集队友，否定或讨论口令不代表要求实际召集。
设置 `CHAT_KEYWORD_TRIGGER_ENABLED=false` 关闭所有普通关键词唤醒；“卫戍集结”、@、引用机器人消息和私聊仍有效。环境变量修改后重启。

工具配置：首次部署复制 `tools.example.json` 为本地 `tools.json`，或通过 `AGENT_TOOLS_CONFIG` 指定路径。
Python 的 `module:factory` 返回 `AgentTool` 或列表；每个工具提供名称、说明、JSON 参数 schema 和异步 execute 函数。
例如工厂返回 `AgentTool("echo", "返回输入", {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}, echo)`，其中 `async def echo(text)` 返回可 JSON 序列化结果。
管理员安装所需依赖并在配置中启用插件；神奈不会自行安装代码。MCP 支持 stdio 和 Streamable HTTP，服务工具以 `服务名__工具名` 注册。
HTTP Authorization 与 stdio env 的配置值必须为 `${ENV_VAR}` 引用，例如 `MCP_AUTHORIZATION` 的环境变量值可以是完整 Bearer 认证值。
MCP URL 不允许嵌入凭据或查询参数。MCP 服务不可用时隔离该服务，普通聊天继续工作。

默认执行预算可通过以下变量配置：

```dotenv
AGENT_MAX_MODEL_CALLS=0
AGENT_MAX_TOOL_CALLS=0
AGENT_TOOL_TIMEOUT_SECONDS=20
AGENT_ROUND_TIMEOUT_SECONDS=120
```

模型请求和工具执行默认不限制次数（`0`）；需要时可设为正整数恢复次数限制。单工具和整轮超时仍生效。本轮可缓存工具的重复参数复用结果；名单维护工具不缓存结果。启用次数限制时，最后一次模型调用停止使用工具并整理已有信息。
`/console` 按轮次显示模型步骤，工具页展示调用参数、结果、耗时和缓存标记。
过程提示和工具消息不写入短期聊天记忆，也不作为长期记忆事实。


### 运行控制台

机器人启动后，可以访问：

```text
http://127.0.0.1:8080/console
```

这个页面包含两个视图：

- LLM 控制台（默认）：按轮次查看模型调用及重试，默认筛选 `chat_agent`；区分 API 状态与业务状态，查看空白响应、上下文、完整 API response 和累计用量。请求中的图片以资源引用展示，不是原始 HTTP 请求字节。
- Token 用量：按北京时间、模型和功能查看请求次数、输入、输出、总量、缓存命中、推理、失败及用量缺失。每次 LLM 请求只计一次，决策按所选工具归类，汇总归最近一批工具，共用请求组合显示。图片包含在该次输入中，无法精确拆出单张图片费用。天气早报生成单独计入用量。本地向量化、QQ 接口和搜索服务本身不计入模型 Token。数据来自启用的 trace，首次回填仍保留的调用，之后独立保存在 `logs/llm-traces.tokens.sqlite3`（跟随 trace 路径），不含消息正文。清空 trace 不清空用量统计。汇总接口为 `/api/token-usage`。
- 记忆库：进入页面后才加载 Mem0 长期记忆，只读查看正文、metadata、变更历史和后台队列数量。
- 图片输入：查看开关、单次图片上限、每次实际发送的图片、来源及失败/省略状态；支持缩略图和原图预览。图片 Base64 不写入 trace，复制和导出仅包含附件元数据及资源引用，缓存清理后显示“图片已不可用”。

旧入口 `http://127.0.0.1:8080/memory` 仍保留为兼容别名。

控制台使用 React + TypeScript + Vite + Ant Design。仓库及 Python 包自带 `qq_group_chatter/static/console/` 构建产物，运行机器人不需要 Node 服务或 CDN。修改前端后，使用 Node.js 22.12+ 在项目根目录执行统一检查与构建：

```powershell
python scripts/build_console.py
```

该命令执行 `npm ci`、类型检查、Vitest 测试和生产构建；提交前端源码时应同步提交锁文件及静态产物。构建产物缺失时控制台返回明确的503提示，不影响机器人其他功能。

前端开发与浏览器验收（API 默认代理到 `127.0.0.1:8080`；浏览器测试全部使用 fake API）：

```powershell
cd frontend
npm run dev
# 首次浏览器验收先安装 Chromium
npx playwright install chromium
npm run test:e2e
```

默认不轮询，手动刷新保留当前轮次、调用及详情标签。筛选导出只包含匹配调用，详情可复制整轮调用。旧 trace 缺少轮次标识时独立展示；调用耗时合计不代表端到端等待时间，模型生成成功也不代表 QQ 已发送。

LLM 控制台使用 SQLite WAL。配置路径沿用原 JSONL 名称，实际追踪库默认为 `logs/llm-traces.sqlite3`。首次后台初始化逐行导入原文件，旧文件保留至手动清空。新记录由后台线程按顺序增量写入，正常停服会等待写入完成，异常断电可能丢失尚未写入的事件。普通日志的 `trace_written` 记录排队、落库及 API 耗时。追踪库最多保留最近 500 次调用。它会保存原始聊天上下文，可能包含 QQ 号、昵称、当前消息、短期历史、长期记忆片段和联网搜索网页正文片段；这是本地调试数据，不要提交、公开或发给无关人员。普通日志仍会尽量避免输出原始 QQ 号、API key 和敏感消息内容。

具体端口以 NoneBot 运行配置为准。

也可以访问 JSON API：

```text
http://127.0.0.1:8080/api/memory
http://127.0.0.1:8080/api/llm-traces
```

## 记忆说明

短期记忆：

- 存在内存里，并默认持久化到 `.mem0/short-term-memory.jsonl`。
- 默认每个会话在磁盘和内存里保留最近 1000 条。
- prompt 默认读取最近 100 条。
- 重启后会从本地文件恢复最近的短期历史。
- 可通过 `SHORT_TERM_MEMORY_MAX_MESSAGES` 和 `SHORT_TERM_MEMORY_PATH` 调整保留上限和路径，通过 `SHORT_TERM_MEMORY_PROMPT_MESSAGES` 调整每轮读取条数；重启生效。

原始对话语义归档：

- 用于召回更早的原始 user / assistant 对话片段，不是长期记忆事实库。
- 默认启用：`CONVERSATION_ARCHIVE_ENABLED=true`。
- 使用独立 Mem0 命名空间，默认本地向量库在 `.mem0/qdrant-archive`，历史库在 `.mem0/archive-history.db`。
- 归档 ID 使用 `qq_archive:{conversation_id}`，并用 `conversation_id` 和 `archive_type="conversation_message"` 过滤当前会话。
- 默认每个会话最多保留 100,000 条，可通过 `CONVERSATION_ARCHIVE_MAX_MESSAGES_PER_CONVERSATION` 调整。保留量不改变自动召回条数。已有显式配置优先，扩大容量无法恢复已淘汰的记录。首次访问从本地归档构建时间索引，后续按写入增量维护，仅按需取回命中附近的原文。索引随进程重建，不改变持久化格式。
- 默认召回 5 条结果，可通过 `CONVERSATION_ARCHIVE_TOP_K`、`CONVERSATION_ARCHIVE_CANDIDATE_K` 和权重配置调整。
- 它只作为聊天上下文和长期记忆 planner 的指代参考；planner 不能仅凭旧归档创建、更新或删除长期记忆。

长期记忆：

- 使用 Mem0 真实存储。
- 本地向量库默认在 `.mem0/qdrant`。
- 用户记忆 ID：`qq_user:{conversation_id}:{user_id}`。
- 会话记忆 ID：`qq_conversation:{conversation_id}`。
- 只处理用户消息，不处理 assistant 回复。
- 写入 Mem0 时使用 `infer=False`，由项目自己的 planner 决定 add/update/skip。
- user 记忆可以属于当前发言者，也可以属于同一会话内可唯一确定的其他目标用户；planner 会通过 `target_user_id` 指定目标用户。
- 如果提到的是他人个人事实且能唯一确定 QQ，会写入该目标用户的 user 记忆；如果无法唯一确定目标用户但有长期价值，可作为 conversation 背景记忆。
- 召回时先从 Mem0 获取候选，再按语义分和长期记忆最近使用/更新时间做时间衰减重排。
- 回复发送成功后的长期记忆 planner 仍只调用一次；会携带本轮用户消息、短期上下文、长期记忆快照、原始对话语义归档快照和 assistant 回复。同一次结果里可用 `usage_updates` 标记本轮明显用到的记忆，后台异步刷新 `last_recalled_at` 和 `recall_count`。
- Mem0 查询必须带 `user_id`、`agent_id`、`run_id` 之一；同会话全局相关记忆查询使用 `{"user_id": "*", "conversation_id": context.conversation_id}`，再由项目代码过滤和去重。
- 不提取手机号、密码、token、API key、地址等敏感内容。

## 验证

运行测试：

```powershell
python -m pytest -q
```

验证真实 Mem0 能初始化：

```powershell
python -c "from qq_group_chatter.app import create_default_mem0_client; c=create_default_mem0_client(); print(type(c).__name__); c.close()"
```

这条命令需要本地 `.env` 中有 `DEEPSEEK_API_KEY`，并且可能下载 fastembed 模型。

## 日志

在项目根目录运行 `scripts/inspect_case.py` 查询 `logs/cases.jsonl` 和轮换文件。按北京时间筛选，含起始时间、不含结束时间。默认返回最后 100 条事件，`--limit 0` 显示全部。自定义日志目录可传 `--dir`。

```powershell
python scripts/inspect_case.py --since "2026-12-15 00:45" --until "2026-12-15 00:55"
python scripts/inspect_case.py --round <round_id>
python scripts/inspect_case.py --task <task_id>
python scripts/inspect_case.py --trace <trace_id>
python scripts/inspect_case.py --errors
```

按 `--conversation` 可指定会话哈希。任务、模型追踪和错误查询会带出筛选范围内的关联轮次。`run_id` 区分进程，`round_id` 串联消息、模型、工具、回复和后台记忆，`task_id` 跨轮次关联任务变更和投递。排查漏报时先看 `task_changed` 是否写入，再查 `task_reserved` 和 `task_delivery`。预留后可能尚未发送，`sent` 仅表示 OneBot 调用成功，`send_unconfirmed` 表示发送结果未知。

事件日志沿用文件日志开关、级别和轮换配置，完整事件需项目及文件级别均允许 INFO。只记录标识哈希、状态、数量等诊断信息。查询脚本不打开原始 LLM trace。

默认文件日志写入：

```text
logs/qq-group-chatter.log
```

可通过 `.env` 调整：

```env
QQ_GROUP_CHATTER_FILE_LOG_ENABLED=true
QQ_GROUP_CHATTER_FILE_LOG_LEVEL=DEBUG
QQ_GROUP_CHATTER_LOG_DIR=logs
QQ_GROUP_CHATTER_FILE_LOG_ROTATION=10 MB
QQ_GROUP_CHATTER_FILE_LOG_RETENTION=5
```

日志会尽量避免输出原始 QQ 号、API key 和敏感消息内容。

LLM trace 默认写入 `logs/llm-traces.sqlite3`，与普通日志分开保存。

这个文件用于复现 LLM 调用问题，会保存原始 prompt 和 response；`logs/` 已经被 Git 忽略，不要手动提交或公开它。

## 常见问题

### 启动时报 `DEEPSEEK_API_KEY is required`

检查 `.env` 是否存在，且是否填写了：

```env
DEEPSEEK_API_KEY=...
```

### 不想启用搜索

在 `.env` 中设置：

```env
WEB_SEARCH_ENABLED=false
```

### 搜索提示没有配置

如果 `WEB_SEARCH_ENABLED=true`，需要填写：

```env
DEEPSEEK_API_KEY=...
```

### Mem0 / Qdrant 初始化失败

先确认依赖已安装：

```powershell
python -m pip install -e .
```

如果曾经改过 embedding 模型，旧的本地 Qdrant collection 可能和新模型维度不匹配。停止机器人后，再检查 `.mem0/qdrant` 是否需要迁移或清理。不要在机器人运行时删除 `.mem0/`。

## 开发入口

- 启动入口：`bot.py`
- NoneBot 插件：`qq_group_chatter/plugins/chat.py`
- 主编排：`qq_group_chatter/orchestrator.py`
- 聊天 Agent：`qq_group_chatter/agent/chat_agent.py`
- DeepSeek LLM：`qq_group_chatter/agent/deepseek_llm.py`
- LLM trace：`qq_group_chatter/llm_tracing.py`
- 短期记忆：`qq_group_chatter/services/short_term_memory.py`
- 长期记忆：`qq_group_chatter/services/long_term_memory.py`
- 长期记忆 planner：`qq_group_chatter/services/long_term_memory_planner.py`
- 原始对话语义归档：`qq_group_chatter/services/conversation_archive.py`
- 联网搜索：`qq_group_chatter/services/deepseek_search.py`
- Prompt 全集（运行时唯一来源）：`qq_group_chatter/prompts/prompts.md`，各区块正文保持原样，区块外的说明不会发给模型；修改后重启机器人。
- 运行控制台 `/console` 的“提示词”页签直接读取后端，无需选择本地目录：分别展示当前进程已加载的完整 system / user 模板与磁盘文件区块，支持复制、手动刷新和每 5 秒自动刷新。真实请求中的动态上下文仍在 LLM 控制台的“请求上下文”中查看。
- 本地 Context 查看器：双击根目录 `context-viewer.html`，用 Edge / Chrome 选择项目根目录，无需部署或启动服务。页面每 2 秒读取提示词和旧版 JSONL。使用新版 SQLite 时请将本机 `/api/llm-traces` 的响应保存为私有 JSON 快照并用“导入快照”打开，实时记录在 `/console` 查看，可查看展开后的 system 模板、user 模板，以及真实调用的逐条 messages、图片元数据和工具事件。自定义 trace 路径可通过“选择其他 trace 文件”指定；其他浏览器可导入文件快照（不会自动刷新）。真实调用来自已记录请求，不是下一轮尚未生成的上下文；trace 关闭或没有新请求时不会出现新内容。查看器只在本地读取，不上传内容；图片 Base64 和未被 trace 记录的请求字段不在此视图内。

## 神奈的连续会话与回退

群聊和私聊统一使用 DeepSeek Harness。每次需要回复时，官方 DeepSeek Harness SDK 在独立子进程中创建或恢复对应机器人和会话的记录，完成一轮后关闭。首次使用补入现存短期记录（默认最多 1000 条），之后补入新消息。群里未唤醒神奈的发言也会随下次提问补入。记录缺口超过短期保留量时，只能补入仍然保存的消息。更早的原话仍可通过语义归档召回。

Harness 管理工具循环、会话续接和原生自动压缩。模型调用继续经过项目的 DeepSeek 客户端，使用现有模型和思考设置，向 SDK 回传实际 token 用量。压缩阈值由 harness.py 配置，实际触发还取决于模型窗口和预留空间。SDK 的摘要请求与正常对话分开。压缩导致本轮原始问题离开窗口时，桥接层重新提供当前问题或到期委托，继续使用可用工具和本轮已发的接话。升级 SDK 时复测 tests/test_harness.py 的轮内压缩用例，核对摘要请求的标记和预算。固定人设、按轮检索的长期记忆和归档、按次刷新的定时状态及本轮图片在请求时组合。召回的整份资料和图片数据不会作为消息追加到会话。工具结果和模型回复可能包含引用的资料。

本机回环接口使用每轮临时认证，MCP 仅桥接当前神奈注册的工具。定时任务仍由原调度器运行。工具调用中断不会自动切到旧引擎重做。SDK 保存的是生成记录，QQ 实际送达情况应核对 `reply_sent` 和 `task_delivery`。检查 `harness_turn` 的 resumed、appended、compressed、calls、executions 和 `model_response` 的 prompt_tokens，失败时查询 `harness_failed`。SDK 每轮启动和恢复有额外耗时。

如需回退，恢复上一版代码并重启 NoneBot，保留现有记忆库和定时任务。独立会话数据放在 `MEM0_DIR/harness/`（默认 `.mem0/harness/`），含私密内容，按运行数据管理，不提交或公开。压缩只缩短模型输入，不清理磁盘上的历史文件。

### 切换本机 Milky 网关

默认 `QQ_TRANSPORT=onebot`，沿用 NapCat。切换前保留原配置，确认本机网关已登录同一个 QQ 账号并启用 Milky 正向 WebSocket 和 HTTP API。网关仅监听 127.0.0.1，端口默认 3010。将双方一致的密钥配置到本地环境变量或未提交的 `.env` 中的 `MILKY_ACCESS_TOKEN`，按需设置 `MILKY_PORT`。神奈通过 Authorization 请求头鉴权。网关的 QQ 登录及签名由网关独立管理。

停止旧网关后将 `QQ_TRANSPORT` 改为 `milky` 并重启神奈。检查 `milky_connected` 和后续自然到达的消息事件。每次仅注册一个适配器，断线自动重连，不自动切换网关。回退时停用 Milky 网关，恢复 `QQ_TRANSPORT=onebot` 和原网关，重启神奈并确认 `onebot_connected`。保留原记忆、会话与定时任务。跨网关的历史消息引用无法保证匹配，Milky 不提供群荣誉查询，部分资料字段可能缺失。

运行 `python -m pytest -q tests/test_milky.py` 使用模拟网关验证，无需真实 QQ 登录。
