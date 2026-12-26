# agent_mcp_trace

多角色编排流程引擎：用 `.wf` 脚本描述“架构 → 实现 → 验收”这类流程，每一步交给一张角色卡（可配不同模型），过程记录可回放、可逐步人工介入、可在网页里查看。

## 目录
| 路径 | 内容 |
|---|---|
| `verbs/workflow/` | 流程引擎 |
| `verbs/text/` | 文本动词包 |
| `tools/workflow_ctl.py` | 受控编排：开始、提交、执行、暂停、继续、回退 |
| `tools/trace_server.py`、`trace_view.html`、`meeting_web/` | 查看器和会议页 |
| `tools/wf_mcp_server.py` | 流程管理 MCP 服务 |
| `tools/`、`dsl/` | DSL 解释器、模型后端等依赖 |
| `workflow_demo/` | 流程 `.wf`、入口 `.zs`、角色卡 `agents/`、输出格式 `formats/`；`work/` 下是几个测试和示例要用的素材 |
| `scripts/cmd/`、`tools/cmd_table.json` | 固定指令 |
| `tests/` | 离线测试 |

## 安装
需要 Python 3（开发时用 3.14）和 git，并配好 git 的 `user.name` / `user.email`。

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

## 离线跑一个流程
```bash
.venv/bin/python demo_offline.py
```
用 `ScriptClient`（按预设依次返回，不调模型）跑完 `workflow_demo/run.zs`，记录写到 `workflow_demo/runs/`。

## 查看器
```bash
.venv/bin/python -m tools.trace_server workflow_demo --port 8765
```
打开 http://127.0.0.1:8765 。绑定本机且没加 `--readonly` 时页面可以提交、执行、继续、中止。
页面里的 `/complib/`（组件管理系统）后端不在本仓库里。

## 真实模型：自己要配的东西
角色卡 `workflow_demo/agents/<名字>/agent.json` 里的 `model` 决定用哪个后端，按需安装并登录，或改成自己有的模型：

| 模型前缀 | 需要 |
|---|---|
| `cli:claude/…` | Claude Code CLI（`claude`） |
| `cli:codex/…` | Codex CLI（`codex`） |
| `cli:agy/…` 等其他 `cli:` | 对应的 CLI，见 `tools/llm_router.py` |
| 智谱模型 | 环境变量 `ZHIPU_API_KEY` |
| `platform:…` | `anthropic` 包和密钥文件，见 `tools/platform_runner.py` |

仓库不带任何密钥。

## 环境变量
| 变量 | 作用（默认） |
|---|---|
| `AGENT_MCP_ROOT` | 仓库根（按文件位置推出） |
| `AGENT_MCP_WORKROOT` | 指令可读写范围的上层目录（= 仓库根） |
| `AGENT_MCP_PW_PYTHON` | 装了 playwright 的解释器（`.venv`） |
| `AGENT_MCP_CONFIG_DIR` | 配置和密钥目录（`~/.config/agent_mcp`） |

## 测试
每个测试是独立脚本：
```bash
.venv/bin/python tests/tools/test_wf_part.py
for f in tests/tools/test_*.py; do .venv/bin/python $f || echo FAIL $f; done
```
说明：
- 部分测试需要 `ZHIPU_API_KEY` 有值（离线，填任意占位即可）。
- `test_wf_exp_ctx.py` 很慢（约 8 分钟）。
- 没装 node + jsdom 时，查看器测试只跑 Python 部分，页面部分跳过。
- 移除了 `test_wf_blueprint.py`：它的夹具依赖源仓库的组件库测试套件和代码生成器。
- `test_wf_project_meeting.py` 里 ARCHITECT_GPT 的模型版本断言在源仓库就失败，这里改了断言，使它与角色卡一致。
