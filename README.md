# Antigravity Thought Translator（外置思维概述实时翻译看板）

纯外置、只读、零侵入的 Google Antigravity 思维概述（Thought Summary）实时翻译工具。  
通过旁路增量监听本机 `transcript.jsonl` 日志，在不修改任何系统提示词（`GEMINI.md` / Rules）的前提下，保持主模型 100% 原生英文推理能力，并将思考概述实时翻译为自然简洁的技术简体中文。

---

## 核心特性

- **严格只读零侵入**：仅以只读共享方式打开 `~/.gemini/antigravity/brain/<conversation-id>/.system_generated/logs/transcript.jsonl`（Windows 下使用 `FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE`，不阻塞 Antigravity 写入）。
- **增量解析与去重**：记录字节偏移量与尾部半行缓冲，按 `(conversation_id, step_index)` 去重并检测 `sha256(thinking)` 流式更新。
- **智能翻译队列**：支持 OpenAI 兼容接口（DeepSeek、Gemini OpenAI、SiliconFlow、OpenAI、本地 Ollama），保护代码块/路径/工具名不译，中文占比 > 40% 自动跳过，失败时展示英文原文并支持一键重试。
- **本地持久化缓存**：使用 SQLite（`.cache/translations.db`）按 `sha256(thinking.trim() + "::" + target_lang)` 缓存译文，重启秒开不重复计费。
- **实时双语 Web 面板**：SSE 实时推送、按用户提问分组时间线、纯中文 / 中英对照切换、单步展开原文、关联工具调用参数查看、深色/浅色主题及一键导出 Markdown。

---

## 快速开始

### 1. 环境要求
- Python 3.11+

### 2. 配置翻译 API
复制 `.env.example` 为 `.env` 并填写你的轻量翻译模型配置（也可启动后直接在网页右上角「设置」中配置）：

```bash
cp .env.example .env
```

示例配置（以 DeepSeek 或 Gemini Flash 为例）：

```env
TRANSLATE_API_BASE=https://api.deepseek.com/v1
TRANSLATE_API_KEY=sk-your-key
TRANSLATE_MODEL=deepseek-chat
CONCURRENCY=3
```

### 3. 一键启动

- **macOS / Linux**：
  ```bash
  chmod +x start.sh
  ./start.sh
  ```
- **Windows**：
  双击运行 `start.bat`（或在终端执行 `.\start.bat`）。

启动后会自动在浏览器打开 `http://127.0.0.1:8765`。

### 手动安装运行（可选）

```bash
pip install -r requirements.txt
python3 -m backend.main --open
```

---

## 接入 Antigravity 对话内实时翻译（`PostInvocation` Hook）

如果你希望不用切出 Antigravity、直接在聊天流中内联看到中文「思维译文」，可以将本项目作为 Antigravity 的 **`PostInvocation` 生命周期钩子**接入（无需额外依赖，仅需 Python 3.11+）：

- **不污染主模型上下文**：默认使用 `errorMessage.userMessage`（或等待客户端修复后切换回原生 `metadata.user_markdown`）仅向 UI 渲染中文译文，主模型上下文中不会收到翻译内容。
- **注入方式开关（`HOOK_INJECT_MODE`）**：可在 `.env` 或网页右上角「设置」中切换：
  - `error_message`（**默认替代方案**）：使用 `errorMessage.userMessage` 展示译文，**不计入主模型上下文**，可绕过当前 Antigravity 客户端 Bug。
  - `metadata`（原生方案，**当前客户端存在 Bug**）：使用 `systemMessage.metadata.user_markdown`。当前版本的 Antigravity 在 `ScrubInternalFields`（`proto_utils.go:34`）处理 `map<string, string>` 时会触发 `type mismatch: cannot convert string to message` panic 并丢弃输出；待官方修复后可通过此开关一键切回。
- **共享缓存与去重**：复用 `.cache/translations.db` 与每会话状态记录，同一思考步骤不会重复翻译；已是中文或未配置密钥时自动 fail-open 跳过，不阻塞对话。

### 安装 / 卸载 Hook

先确保已在 `.env` 或网页设置中配置好翻译 API，然后执行：

```bash
# 1. 全局启用（写入 ~/.gemini/config/hooks.json，所有项目生效）
python3 -m backend.hook --install-global

# 或仅在指定项目启用（写入 <项目>/.agents/hooks.json）
python3 -m backend.hook --install-workspace /path/to/your-project

# 查看当前配置与安装状态
python3 -m backend.hook --status

# 如需卸载
python3 -m backend.hook --uninstall-global
```

> 说明：Windows 下也可使用 `python -m backend.hook --install-global`；若项目目录下存在 `.venv`，安装命令会自动优先绑定 `.venv` 中的 Python 解释器。

---

## 目录结构

```text
antigravity-thought-translator/
├── README.md                  # 安装、配置、启动与 Hook 接入说明
├── .env.example               # 翻译 API 配置模板
├── .gitignore
├── requirements.txt
├── start.sh                   # macOS / Linux 一键启动脚本
├── start.bat                  # Windows 一键启动脚本
├── backend/
│   ├── main.py                # FastAPI 服务入口 + 静态托管 + SSE 实时推送
│   ├── hook.py                # Antigravity PostInvocation Hook 入口与安装器
│   ├── config.py              # 环境变量与本地配置持久化（含密钥脱敏）
│   ├── watcher.py             # 只读共享增量 JSONL 解析与会话发现
│   ├── translator.py          # OpenAI 兼容异步翻译队列 + 中文跳过 + 规则 Prompt
│   └── cache.py               # SQLite 持久化翻译缓存
├── frontend/
│   ├── index.html             # 单页实时看板
│   ├── style.css              # 深色/浅色响应式代码风格样式
│   └── app.js                 # SSE 订阅、会话切换、双语对照、Markdown 导出
└── tests/
    ├── test_translator_app.py # Web 后端单元测试与端到端集成测试
    └── test_hook.py           # Antigravity PostInvocation Hook 单元测试与集成测试
```

---

## 安全与隐私说明

- 所有密钥仅保存在本地 `.env` 或 `.cache/config.json`（均已在 `.gitignore` 中忽略）。
- 前端配置界面返回脱敏后的 API Key（如 `sk-a...1234`），不会回传明文密钥。
- 工具不连接任何未配置的第三方遥测服务，仅在你配置的 `TRANSLATE_API_BASE` 发起翻译请求。
