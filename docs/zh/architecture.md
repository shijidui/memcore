# 系统架构与开发指南

[English](../architecture.md) · [返回 README](../../README_zh.md)

---

## 系统总览

```mermaid
flowchart LR
    U["用户 / CLI / Web 工作台"] -->|remember · edit · forget| MD["Markdown 事实源<br/>PROFILE.md · working.md · observations/"]
    MD -->|崩溃安全提交 + WAL=0B| IDX[".index/index.sqlite<br/>FTS5 + 可选本地 BGE 向量"]
    IDX --> RET["双模式检索引擎<br/>显式检索 · Hook 自动召回"]
    RET --> UI["本地 Web 工作台<br/>127.0.0.1 + 严格 CSP"]
    RET --> MCP["MCP 服务 (stdio)<br/>Antigravity · Claude · Codex"]
    RET --> HOOK["轻量客户端 Hook<br/>< 25ms 冷启动"]
```

---

## 记忆库目录结构（Markdown 唯一事实源）

所有真正有价值的信息都以人类可读的纯文本保存在你的记忆库目录（默认 `~/MemCore`）中：

```text
~/MemCore/
├── PROFILE.md                 # 经本人确认的个人画像（§1–§7）、修改规则（§8）、待核对提案（§9）
├── working.md                 # 近期主线、待定决策与阶段承诺
├── observations/
│   └── YYYY-MM-DD.md          # 按日记录的记忆条目，含不可变 mem_id、类型、实体标签与出处
├── state/
│   └── memcore.toml           # 显式授权配置（四项可选能力默认全关）
└── .index/                    # 派生索引与运行账本（绝非事实源）
    ├── index.sqlite           # 可无损重建的 FTS5 + 可选向量索引（同步后 WAL 截断至 0B）
    └── runtime.sqlite         # 采集游标、运行日志、召回统计、去重窗口
```

### 双 SQLite 隔离

- **`.index/index.sqlite`** 纯粹是从 Markdown 派生的只读检索缓存，每次同步后自动把 WAL 截断至 `0B`。就算把它整个删掉，运行 `memcore rebuild` 也能从 Markdown 100% 无损重建。
- **`.index/runtime.sqlite`** 专门承接运行期状态（采集游标、夜间任务账本、召回指标、去重窗口），避免频繁的运行态写入干扰或锁住主检索索引。

---

## 双模式检索解耦（`explicit` 与 `hook`）

很多 AI 记忆工具的常见问题，是用同一套召回门槛同时服务“后台自动注入”和“用户主动搜索”。MemCore 将两者彻底拆开：

- **显式搜索（`explicit`）**：服务于 `memcore search`、MCP `memory_search` 和 Web 工作台搜索。通过多阶段多样性重排最大化跨日期、跨项目与多维证据召回；当查询里的精确版本号或标识符未在命中记录中出现时，主动附带「未确认参考提示（`Related reference — match unconfirmed`）」，绝不装作精确命中。
- **Hook 自动召回（`hook`）**：服务于 `memcore hook` 与 `memcore search --mode hook`。冷启动 `< 25ms` 且严禁导入重型 ML 包；通用技术提问直接短路跳过，绝不往普通编程对话里乱塞背景；最终注入前还会回查原始 Markdown 行核验来源与有效状态。

---

## 本地 Web 工作台安全边界

运行 `memcore ui` 启动的是面向单机本地审阅的轻量标准库 HTTP 服务：

- **仅绑定本机回环**：固定监听 `127.0.0.1:0`（随机本地端口），永不暴露到局域网。
- **一次性启动令牌**：启动链接中的 `#token=...` 片段仅可兑换一次内存会话头，页面加载后立即通过 `history.replaceState` 从地址栏清除。
- **严格浏览器防护**：逐请求校验 `Host`、`Origin` 与 `Sec-Fetch-Site`，启用严格 CSP（零外链字体、零外链脚本、零 `innerHTML`/`eval`），空闲超时自动关闭服务（默认 15 分钟）。
- **白名单脱敏诊断**：健康检查接口只输出白名单状态字段，绝不向浏览器暴露仓库远端 URL、本机私有路径、密钥或堆栈。
- **零 Node.js 运行时依赖**：预构建的三文件静态资源包（`index.html`、`styles.css`、`app.js`）直接随 Python wheel 分发。

---

## 本地开发与构建

### Python 单元测试

运行全量单元测试（需 Python 3.11+）：

```sh
python3 -B -m unittest discover -s tests/unit
```

### 前端工作台（`ui/`）

仅在修改 `ui/src/` 时需要 Node.js（22+）。构建后会在 `src/memcore/ui/static/` 下确定性生成三文件静态包：

```sh
cd ui
npm ci
npm run typecheck
npm run build
```

### 跨平台 CI 验证

GitHub Actions（`.github/workflows/ci.yml`）在每次推送与 PR 上执行完整矩阵校验：

- **三大平台**：macOS、Linux（`ubuntu-latest`）、Windows（`windows-latest`）
- **Python 矩阵**：3.11、3.12、3.13、3.14
- **树外 Wheel 验收**：单次构建 wheel，校验 SHA-256 与内置前端静态包，在源码目录外分别跑核心零依赖冒烟测试与完整 `[daemon]` 单测。
- **前端安全与一致性门禁**：扫描禁用 DOM/eval 注入点，并核对提交的静态产物与干净构建字节一致。
