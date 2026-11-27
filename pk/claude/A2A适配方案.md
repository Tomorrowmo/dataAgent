# DataAgent A2A 适配方案（草案，待确认）

> A2A（Agent2Agent）：Google 发起、现归 Linux 基金会的开放协议，让不同厂商的智能体互相发现、互相派活。
> 核心就三样：**Agent Card**（一张公开的"名片"，说明我是谁、会什么、怎么认证）、**Task**（一次委托任务，有状态）、**Message/Artifact**（来回的消息和交付物）。
> 传输用 HTTP + JSON-RPC 2.0，流式用 SSE。

## 一、结论

**在现有后端旁边加一个独立的 A2A 适配层（`backend/app/a2a/`），把 A2A 请求翻译成现有的"对话一轮"，复用现有智能体内核，不改现有接口和前端。**

现有代码已经具备 A2A 最难的部分：

| A2A 需要的 | 现有代码里对应的 | 依据 |
|---|---|---|
| 任务在后台跑、客户端断开不影响 | `chat_turns.Turn` + 独立 asyncio 任务 | `services/chat_turns.py:1-15`、`api/chat.py:383-388` |
| 流式推送过程 | `Turn.follow()` 已是 SSE，事件有 `progress / tool_call / tool_result / thought / answer_delta / final` | `services/chat_agent.py:1492-1929` |
| 取消任务 | `POST /stop` → `task.cancel()`，部分结果会保存 | `api/chat.py:490-497` |
| 断线重连 | `GET /live` 回放已有事件再继续跟 | `api/chat.py:479-487` |
| 结果持久化 | 回合结束必写 `Message`（含全部事件） | `api/chat.py:452-476` |
| 去掉服务器路径 | `scrub()` | `api/chat.py:426` |

所以适配层只做"翻译"，不需要重写智能体。

## 二、对象映射

| A2A | DataAgent | 说明 |
|---|---|---|
| `contextId`（一串相关任务） | `Conversation` | 同一 contextId 的多次请求进同一个会话，有上下文 |
| `Task`（一次委托） | 一轮对话（一个 `Turn` + 最终的 assistant `Message`） | 新增映射表记录 task_id ↔ conv_id ↔ message_id |
| `Message.parts` 里的 `TextPart` | 用户问题 `message` | |
| `FilePart`（csv/xlsx/dat/vtk…） | 走现有上传解析，生成 `Dataset` → 作为 `dataset_ids` | 复用 `services/datasets` |
| `FilePart`（图片） | `image_ref` | 复用 `upload-image` 的存储逻辑 |
| `DataPart` / `metadata` | 可选参数：`dataset_ids`、`skill_ids`、`template_id` | 给高级调用方用 |
| `Artifact` | 最终回答：Markdown 文本 + 图表（JSON 规格）+ 结果表下载链接 | |
| 任务状态 | `working`（回合进行中）→ `completed` / `failed`（`payload.error`）/ `canceled`（`cancelled`） | |

### 流式事件翻译（`message/stream`）

| 现有事件 | 发给对方的 A2A 事件 |
|---|---|
| `progress`、`tool_call`、`tool_result` | `TaskStatusUpdateEvent(state=working)`，附一句人话进度（"正在运行：升力线斜率拟合"） |
| `thought` / `thought_delta` | 默认**不发**（思考过程对外部智能体是噪音），可配置打开 |
| `answer_delta` | `TaskArtifactUpdateEvent(append=true)` 增量文本 |
| `final` | 完整 Artifact + `TaskStatusUpdateEvent(state=completed/failed/canceled, final=true)` |

## 三、要实现的接口

| 接口 | 作用 | 怎么实现 |
|---|---|---|
| `GET /.well-known/agent-card.json` | 名片 | 静态生成：名称、描述、技能列表、`capabilities.streaming=true`、认证方式 |
| `POST /a2a`  `message/send` | 同步发任务 | 启动回合，等到 final 返回 Task（或配置为立即返回 `working`，让对方轮询） |
| `POST /a2a`  `message/stream` | 流式发任务 | 启动回合，用上表翻译 `Turn.follow()` |
| `tasks/get` | 查任务 | 回合在内存里读内存；已结束读映射表 + `Message` 行 |
| `tasks/cancel` | 取消 | 等同 `/stop` |
| `tasks/resubscribe` | 断线续流 | 等同 `/live` |
| 推送通知（webhook） | 任务完成回调对方 | **第二期**，名片里先声明 `pushNotifications=false` |

Agent Card 里的技能（skills）初版：
1. 通用表格数据分析（上传数据 + 自然语言提问）
2. 风洞试验分析（攻角扫描、CL/CD/Cm、升力线斜率、失速攻角）
3. 数据质量检查（对应内置技能 `data-quality-check`）
4. 分析报告生成（对应内置技能 `analysis-report`）

每个技能写 2-3 个 `examples`，首个示例必须能跑通（同首页规则）。

## 四、实现方式

- **用官方 Python SDK `a2a-sdk`**：它已经做好 JSON-RPC 解析、SSE、任务状态机，我们只写一个 `AgentExecutor`（收到请求 → 启动回合 → 把事件推进 event_queue）。版本锁死在 `requirements.txt`。
  - 退路：如果 SDK 和现有 fastapi 0.115 / pydantic 2.10 冲突，手写 JSON-RPC 路由（约 300 行），协议面不大。
- **新增文件（独立，不动原有逻辑）**：
  ```
  backend/app/a2a/
    card.py        名片生成
    executor.py    A2A 请求 → 对话回合，事件翻译
    store.py       task ↔ 会话/消息 映射（新表 a2a_tasks）
    auth.py        API Key 认证
    router.py      挂载
  backend/tests/api/test_a2a.py
  tools/a2a_client_demo.py   用 SDK 客户端跑一遍首页示例问题
  ```
- **对现有代码的唯一改动**：`main.py` 加一行挂载路由（受开关 `A2A_ENABLED` 控制，默认关闭）；`db/models.py` 加一张新表。
- **复用方式**：直接调用 `api/chat.py` 里的 `_run_turn_task` 和 `chat_turns`。`send_message` 里"解析数据集 / 存用户消息 / 拼历史"那 ~40 行在适配层里照抄一份，不去拆原函数（守住"不动原有代码"）。代价是两处逻辑要同步维护，见自审 P1-3。
- **认证**：对方智能体没法走网页登录，所以新增 **API Key**：`.env` 里配 `A2A_API_KEYS=key1:用户名,...`，每个 key 绑定一个后台用户，数据、会话、LLM 配置都按这个用户隔离。名片里声明 `securitySchemes: bearer`。
- **部署**：`deploy/nginx.conf` 加 `/.well-known/agent-card.json` 和 `/a2a` 转发，SSE 关缓冲（`proxy_buffering off`）。

## 五、分期

| 期 | 内容 | 验收 |
|---|---|---|
| 一期 | 名片、`message/send`、`message/stream`、`tasks/get`、`tasks/cancel`、文本 + 文件输入、文本 + 图表输出、API Key | SDK 客户端脚本上传风洞样例数据，问首页第一个示例问题，拿到正确结果；流式能看到进度；中途取消能拿到部分结果；断网重连能续上 |
| 二期 | `tasks/resubscribe`、`input-required`（没给数据时反问）、流程模板作为技能、推送通知、带认证的扩展名片（按用户列出其自定义技能） | 用 A2A Inspector 全部用例通过 |
| 三期（可选） | DataAgent 作为 **A2A 客户端**调用别的智能体（如 CAD 服务） | 另立方案 |

## 六、批判性自审（按优先级）

### P0：不解决会直接出错

1. **任务结束 30 秒后内存里就没了**（`chat_turns._LINGER_S = 30`），对方晚来 `tasks/get` 会查不到。→ 必须落库映射表，结束后从 `Message` 行还原 Task。
2. **思考模式截断导致正文为空**（项目已踩过的坑）。→ final 文本为空时状态报 `failed` 并给原因，不能报 `completed` + 空结果，否则对方智能体会当作成功。
3. **同一会话一次只能跑一轮**（`send_message` 遇到运行中返回 409）。对方并发往同一 contextId 发任务会失败。→ 明确返回 A2A 错误"该上下文有任务在运行"；或者每个 task 默认新建会话、只有显式带 contextId 才续接。**建议后者。**
4. **服务重启，正在跑的任务丢失**（单进程内存注册表）。→ 启动时把映射表里仍为 `working` 的任务标成 `failed`，否则对方会永远轮询。

### P1：影响可用性

1. **图表对方看不懂**：现有图表是前端专用 JSON 规格。→ 一期 Artifact 里同时给：文字结论（必有）+ 图表 JSON（DataPart）+ 结果表 CSV 下载链接；二期再考虑服务端渲染 PNG。
2. **文件来源多样**：对方可能给 base64（`bytes`）也可能给 URL（`uri`）。→ 两种都支持；URL 下载要限大小（沿用 20MB 图片上限思路）和超时，防止被当跳板访问内网（SSRF）。
3. **两份"发消息准备"逻辑会漂移**（照抄的 ~40 行）。→ 加一条测试同时走两条路径对比数据集解析结果；或者以后征得同意再把这段抽成公共函数。
4. **链式输入问题**（已踩过）：A2A 续接同一 contextId 时，后续算法会接在上一步的结果上。→ 测试用例里专门覆盖"续接追问"，确认 `pipeline_state` 行为和网页端一致。
5. **耗时任务的进度**：同步 `message/send` 可能跑几分钟，对方 HTTP 超时。→ 配置 `blocking=false` 时立即返回 `working`；名片示例里建议对方用 `message/stream`。

### P2：完善项

1. **协议版本**：A2A 规范还在演进（名片路径从 `agent.json` 改成了 `agent-card.json` 就是例子）。落地前要核对当时最新版本和客户平台支持的版本，锁 SDK 版本。
2. **LLM 用量**：API Key 绑定的用户用它自己的 LLM 配置；要防止外部智能体刷量 → 每个 key 加简单限流。
3. **日志和审计**：A2A 任务在网页"我的会话"里会显示（因为就是 Conversation）。是好事（可追溯），但要加来源标记（`meta.source="a2a"`），界面上可以后续加个小标签。
4. **thought 是否对外**：默认关；有调试需求再开。

## 七、需要你确认的

1. **谁来调用？** 是客户的工业智能体平台（它是否支持 A2A、哪个版本），还是我们自己的其他智能体？这决定认证方式和优先实现哪些接口。
2. 认证用 **API Key 绑定后台用户**，可以吗？
3. 每个 A2A 任务**默认新建会话**、显式带 contextId 才续接（P0-3 的建议），可以吗？
4. `main.py` 加一行挂载 + `models.py` 加一张新表，这两处对原有代码的最小改动能接受吗？
