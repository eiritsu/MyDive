# MyDive

跨平台桌面视觉与语音智能操控客户端（macOS & Windows），基于 Electron + Python 独立内置运行时构建，面向中文与国内网络环境深度适配。

> **非商业使用声明（Noncommercial Use Only）**
> 本项目及二次开发内容采用 **PolyForm Noncommercial License 1.0.0** 协议发布，**仅限个人学习、研究与非商业用途，严禁任何形式的商业化使用、二次售卖、商业分发或商业 SaaS 托管**。详见 [LICENSE](./LICENSE)。

---

## 核心特性

- **跨平台开箱即用**：提供 macOS（Apple Silicon `arm64` `.dmg`）与 Windows（`x64` `.exe`）原生安装包，内置独立 Python 3.12 运行时与离线语音引擎，无需手动配置环境。
- **多模型与国内环境适配**：
  - 支持 **4 协议自定义渠道商**（OpenAI Chat / OpenAI Responses / Google Gemini / Anthropic），自动拉取上游模型、自由全选/筛选保存，支持模型思考强度配置；
  - 支持多账户 OAuth / 订阅接入；
  - 支持 **OpenAI Realtime / Gemini Live** 低延迟实时流式操控；
  - 默认国内镜像加速（`hf-mirror.com`、国内大模型端点与系统代理透传）。
- **高精度桌面操控链路**：
  - 3 种运行模式：**引导（Guide）** / **后台（Background）** / **接管（Drive）**；
  - 融合原生应用模糊唤起（macOS `.app` / Windows 开始菜单 `.lnk`）、系统快捷键、macOS AX / Windows UIA 控件树、中文/Emoji 原子剪贴板输入；
  - 支持高危操作确认拦截、可配单任务步数上限、**多轮会话上下文与一键中断接续**。
- **离线语音识别（STT）与离线神经播报（TTS）**：
  - 内置 `sherpa-onnx` + `onnx-asr` 运行时，提供 **7 款可下载/可删除离线 STT 模型**（`SenseVoice Small`、`Paraformer 中文`、`Whisper Base/Small/Turbo`、`Parakeet v3`、`Canary 180M Flash`）；
  - 提供 **3 款可下载/可删除离线神经 TTS 模型**（`MeloTTS 中英女声`、`VITS 凡尘 187 音色`、`VITS 柔美中文女声`），并支持系统原生语音与自定义 TTS 接口；
  - 列表式模型管理，支持分类筛选与关键词实时搜索。
- **双模式 MCP Server & CLI**：
  - 支持 **工具模式（`tools`）** 与 **任务代理模式（`agent`）**（`mydive_execute` / `mydive_observe` / `mydive_act` / `mydive_stop` / `mydive_reset_session`），可作为桌面手脚直接接入外部 Agent 宿主（DSH、Cursor、Claude 等）。

---

## 下载安装（v0.1.0）

前往 [Releases](https://github.com/eiritsu/MyDive/releases) 页面直接下载：
- **macOS (Apple Silicon arm64)**：`MyDive-0.1.0-arm64.dmg`
- **Windows (x64)**：`MyDive-0.1.0-win-x64-Setup.exe`

---

## 本地开发与构建

```bash
# Python 运行环境（推荐 Python 3.12）
uv venv .venv --python 3.12
uv pip install --python .venv/bin/python -e ".[local-stt,voice]"

# Electron 前端依赖
cd app && npm install

# 开发模式启动
npm start

# 构建当前平台原生安装包（内置独立 Python 运行时）
npm run dist:mac   # macOS arm64
npm run dist:win   # Windows x64
```

---

## 许可协议与致谢

- 本项目（MyDive）采用 **[PolyForm Noncommercial License 1.0.0](./LICENSE)**，**禁止商业化使用**。
- 部分基础代码衍生自开源项目 Freefall（MIT License），其原始版权与许可声明完整保留于 [LICENSE](./LICENSE) 中。
