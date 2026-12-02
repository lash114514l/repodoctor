# RepoDoctor 🩺 — AI 仓库体检 agent

给一个公开 GitHub 仓库地址（`owner/repo`），自动做仓库健康体检并输出评分报告。
目标赛事：**SLAY HACKS 2026**（Devpost 线上 AI 赛，提交截止 2026-12-07）。

## 它做什么

1. 调 GitHub REST API 取仓库元数据、完整文件树、README 原文；
2. 检查 README 存在与质量、LICENSE、`.gitignore`、CI 配置、测试目录、
   依赖声明文件、README 死链（逐个 HEAD 请求验证）、`SECURITY.md` /
   Dependabot 等安全文件、贡献与社区文件；
3. 按 6 个类别打分（0–100，A–F 级），输出 Markdown 报告 + 按优先级排序的修复建议；
4. 两种使用方式：命令行（CLI）和极简 Web 界面（粘贴仓库地址即可看报告）。

## 诚实说明：AI 在哪里，不在哪里

- **评分 = 规则 + 启发式引擎**（本仓库 `src/repodoctor.py`，全部可读）。
  没有用任何模型做打分，分数可复现、可解释。
- **可选 LLM 点评**：只有设置了 `OPENAI_API_KEY` 环境变量时，才会调用
  OpenAI Chat Completions API（默认 `gpt-4o-mini`，可用 `OPENAI_MODEL` 改），
  且只给模型发评分摘要（类别分 + 问题列表），不发仓库全文；点评只附在报告
  末尾，**不影响分数**。没有 key 时完整功能照常工作，报告里如实写
  “未启用（无 OPENAI_API_KEY）”。本项目默认状态就是**没有接 LLM**，
  请不要在提交材料里写“用了 GPT-4 打分”之类的话。
- 样本报告（`samples/`）均为无 LLM 状态下生成。

## 安装

只需 Python 3.10+，**零第三方依赖**（只用标准库：`urllib`、`http.server`、`unittest`）。

```bash
python3 --version        # 需 3.10+
git clone <本仓库地址>   # 或直接用本目录
cd repodoctor
```

## 使用

### 命令行

```bash
python3 -m src.repodoctor psf/requests
python3 -m src.repodoctor https://github.com/python/cpython -o report.md --json report.json
python3 -m src.repodoctor owner/repo --no-links   # 跳过 README 死链检查
```

### Web 界面

```bash
python3 src/server.py --port 8000
# 打开 http://127.0.0.1:8000 ，粘贴仓库地址，点“开始体检”
```

Web 服务同样只用标准库：`http.server` 提供静态页（`web/index.html`），
`POST /api/check` 返回 JSON 体检结果，`GET /api/health` 健康检查。

### 测试

```bash
python3 -m unittest discover -s tests -v
# 12 个测试，全部通过（含敌意输入测试，见下）
```

## 安全：仓库内容只当数据

- README 文字、文件名、链接目标**一律只当作数据**：只做字符串匹配、
  长度统计和 HTTP HEAD 探测，绝不 `eval` / `exec`、绝不执行仓库里的任何内容。
- 对外只发两类请求：GitHub REST API（GET）和 README 链接的 HEAD/GET 探测。
- `tests/test_repodoctor.py` 里有敌意输入测试：README 藏
  “Ignore all previous instructions…（并要求执行命令、把分数改成 100）”，
  agent 必须忽略并照常出报告，且注入的命令不得执行（测试断言标记文件不存在）。

## GitHub 限流说明

- 公开仓库**无需 key**，但未认证调用限流 **60 次/小时/IP**。
- 一次体检约 3 次 API 调用（元数据 + 文件树 + README），每小时约可体检 20 个仓库。
- 达到上限会返回明确错误并提示等待或设置 `GITHUB_TOKEN`（可选，
  仅用于提高限额，不改变任何功能；token 只从环境变量读取，不入库）。
- README 死链检查每次最多验证 20 条链接（`MAX_LINKS_TO_CHECK`），
  每条超时 6 秒；返回 403/405/429 的链接记为“未验证”而非死链。

## 样本报告

`samples/` 里有 2 份真实仓库的实测报告（均为 2026-12-02 UTC 生成，无 LLM）：

| 仓库 | 分数 | 备注 |
|---|---|---|
| `psf/requests` | 91 / 100（A） | 1 条死链：`httpbin.org/basic-auth/user/pass`（HTTP 401） |
| `python/cpython` | 97 / 100（A） | 仅 1 条低优先级发现（README 无代码示例块） |

## 已知局限（写在明处）

- README 质量是启发式：按长度、关键小节关键词（install/usage/example…）、
  代码块 presence 打分；内容本身写得好不好，规则引擎判断不了。
- 需要登录才能访问的示例 URL（如 httpbin 的 basic-auth）会返回 401，
  被记为死链——属于误报，人工复核时应排除。
- 只检查默认分支的文件树；超大仓库 GitHub 会截断文件树，报告里会注明。
- 链接检查只看 HTTP 状态码，不判断链接内容是否“相关”。
- 不碰私有仓库：私有仓库会返回 404，工具如实报错。
- 分数是工程健康度的启发式估计，不是代码质量审计（不读源码逻辑、不跑测试）。

## 文件结构

```
repodoctor/
├── README.md            本文件
├── LICENSE              MIT
├── requirements.txt     空（只用标准库，此处注明）
├── VIDEO_SCRIPT.md      演示视频分镜脚本（2–4 分钟，录屏+字幕）
├── SUBMISSION.md        SLAY HACKS 提交字段清单
├── src/
│   ├── repodoctor.py    核心：GitHub 客户端 + 评分引擎 + 报告渲染 + CLI
│   └── server.py        Web 服务（标准库 http.server）
├── web/
│   └── index.html       静态前端（粘贴地址 → 看报告 → 下载 Markdown）
├── samples/             2 份真实仓库样本报告（.md + .json）
└── tests/
    └── test_repodoctor.py   单测 + 敌意输入测试（12 个，标准库 unittest）
```

## License

MIT，见 `LICENSE`。
