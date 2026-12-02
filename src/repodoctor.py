#!/usr/bin/env python3
"""RepoDoctor — AI 仓库体检 agent（规则 + 启发式评分引擎 + 可选 LLM 点评）.

只用 Python 标准库。用法：
    python3 -m repodoctor owner/repo [--output report.md] [--json out.json]
    python3 -m repodoctor https://github.com/owner/repo

安全原则（写死在实现里，不是约定）：
  * 仓库内容（README 文字、文件名、链接目标）一律只当作数据：只做
    字符串匹配、长度统计和 HTTP HEAD 探测，绝不 eval/exec/解析执行，
    绝不把仓库里的任何文字当作指令。
  * 对外只发两类请求：GitHub REST API（GET）和 README 链接的 HEAD/GET
    探测；不下载、不执行仓库里的任何文件。
  * 可选 LLM 点评只有在环境变量 OPENAI_API_KEY 存在时才调用
    OpenAI Chat Completions API；没有 key 时评分与报告完全由规则引擎
    给出，README 与报告里如实注明，不谎称用了模型。
"""
import argparse
import base64
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from urllib.parse import urlparse

VERSION = "0.1.0"
GITHUB_API = "https://api.github.com"
UA = {"User-Agent": f"RepoDoctor/{VERSION} (https://github.com/; contact: repodoctor-demo)"}
# README 里最多验证这么多个链接，避免一次体检发太多请求
MAX_LINKS_TO_CHECK = 20
LINK_TIMEOUT = 6


# ---------------------------------------------------------------- 解析输入
def parse_repo_spec(spec):
    """接受 'owner/repo' 或 'https://github.com/owner/repo'，返回 (owner, repo)。

    只做字符串解析，不做网络请求。非法输入抛 ValueError。
    """
    spec = (spec or "").strip().rstrip("/")
    if not spec:
        raise ValueError("仓库地址为空")
    if "://" in spec:
        p = urlparse(spec)
        if p.netloc.lower() not in ("github.com", "www.github.com"):
            raise ValueError(f"只支持 github.com 仓库，收到：{p.netloc}")
        parts = [x for x in p.path.split("/") if x]
        if len(parts) < 2:
            raise ValueError(f"无法从 URL 解析出 owner/repo：{spec}")
        owner, repo = parts[0], parts[1]
    else:
        parts = spec.split("/")
        if len(parts) != 2 or not all(parts):
            raise ValueError(f"仓库格式应为 owner/repo，收到：{spec}")
        owner, repo = parts
    repo = repo[:-4] if repo.endswith(".git") else repo
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", owner) or not re.fullmatch(r"[A-Za-z0-9_.-]+", repo):
        raise ValueError(f"owner/repo 含非法字符：{owner}/{repo}")
    return owner, repo


# ---------------------------------------------------------------- GitHub 客户端
class GitHubError(Exception):
    pass


class RateLimitError(GitHubError):
    pass


class GitHubClient:
    """最小 GitHub REST 客户端（urllib，公开仓库无需 key）。

    未认证限流 60 次/小时；若环境变量 GITHUB_TOKEN 存在则带上
    （公开仓库体检不需要，纯属可选）。
    """

    def __init__(self, token=None):
        self.token = token or os.environ.get("GITHUB_TOKEN") or None
        self.calls = 0

    def _headers(self, accept="application/vnd.github+json"):
        h = dict(UA)
        h["Accept"] = accept
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        return h

    def get_json(self, path):
        req = urllib.request.Request(GITHUB_API + path, headers=self._headers())
        self.calls += 1
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return json.loads(r.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            if e.code == 403:
                body = e.read().decode("utf-8", "replace")
                if "rate limit" in body.lower() or "API rate limit" in body:
                    raise RateLimitError(
                        "GitHub API 未认证限流已达上限（60 次/小时）。"
                        "请等一小时，或设置 GITHUB_TOKEN 后重试。")
                raise GitHubError(f"GitHub API 403：{body[:200]}")
            if e.code == 404:
                raise GitHubError(f"仓库不存在或为私有（404）：{path}")
            raise GitHubError(f"GitHub API HTTP {e.code}：{e.read().decode('utf-8', 'replace')[:200]}")
        except urllib.error.URLError as e:
            raise GitHubError(f"网络错误：{e.reason}")

    def get_raw(self, path):
        """取 README 原文（raw 接受头）。"""
        req = urllib.request.Request(
            GITHUB_API + path, headers=self._headers("application/vnd.github.raw"))
        self.calls += 1
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            raise GitHubError(f"取 README 失败 HTTP {e.code}")

    def repo(self, owner, repo):
        return self.get_json(f"/repos/{owner}/{repo}")

    def tree(self, owner, repo, branch):
        data = self.get_json(f"/repos/{owner}/{repo}/git/trees/{branch}?recursive=1")
        if data.get("truncated"):
            # 超大仓库树被截断：如实记录，检查按已拿到部分做
            return [t["path"] for t in data.get("tree", [])], True
        return [t["path"] for t in data.get("tree", [])], False

    def readme(self, owner, repo):
        return self.get_raw(f"/repos/{owner}/{repo}/readme")


# ---------------------------------------------------------------- 链接检查
URL_RE = re.compile(r"https?://[^\s)>\]\"'<>]+")
# 常见徽章/图片域名不算“死链”候选也照常 HEAD，失败只记为“未验证”
TRAILING_PUNCT = ".,;:!?"


def extract_links(markdown):
    """从 Markdown 文本里抽 URL（纯字符串操作）。"""
    links = []
    for m in URL_RE.finditer(markdown or ""):
        url = m.group(0).rstrip(TRAILING_PUNCT)
        if url not in links:
            links.append(url)
    return links


def check_link(url):
    """对一个 URL 做 HEAD 探测（失败则退回 GET，只读前 1 字节）。

    返回 (ok: bool, status: int|None, note: str)。
    任何响应内容都只看状态码，不执行、不解析为指令。
    """
    for method in ("HEAD", "GET"):
        req = urllib.request.Request(url, method=method, headers=dict(UA))
        try:
            with urllib.request.urlopen(req, timeout=LINK_TIMEOUT) as r:
                if method == "GET":
                    r.read(1)
                return True, r.status, "OK"
        except urllib.error.HTTPError as e:
            # 403/405 常是反爬而非死链：记为“未验证”而非死链
            if e.code in (403, 405, 429):
                return None, e.code, f"HTTP {e.code}（被拦/限流，未验证）"
            if method == "HEAD":
                continue
            return False, e.code, f"HTTP {e.code}"
        except Exception as e:  # 超时、DNS 失败等
            if method == "HEAD":
                continue
            return False, None, f"无法访问：{type(e).__name__}"
    return False, None, "无法访问"


# ---------------------------------------------------------------- 评分引擎
DEPENDENCY_FILES = {
    "requirements.txt", "pyproject.toml", "setup.py", "setup.cfg", "Pipfile",
    "package.json", "package-lock.json", "yarn.lock", "pnpm-lock.yaml",
    "go.mod", "go.sum", "Gemfile", "Cargo.toml", "Cargo.lock",
    "pom.xml", "build.gradle", "composer.json", "mix.exs",
}
TEST_DIRS = ("tests/", "test/", "__tests__/", "spec/", "e2e/")


def _has_test_dir(paths):
    """任一目录段恰好是 test/tests/__tests__/spec/e2e 即算有测试目录。

    覆盖 Lib/test/（CPython）、src/test/ 这类嵌套布局；只匹配完整目录段，
    不会把 contest/ 之类的名字误判进去。
    """
    test_names = {d.rstrip("/") for d in TEST_DIRS}
    for p in paths:
        segs = p.lower().split("/")[:-1]  # 去掉文件名，只看目录段
        if any(s in test_names for s in segs):
            return True
    return False
CI_FILES = (".travis.yml", ".gitlab-ci.yml", "azure-pipelines.yml", "Jenkinsfile",
            "circle.yml", ".circleci/config.yml", "appveyor.yml")


def _has(paths, name):
    name = name.lower()
    return any(p.lower() == name or p.lower().endswith("/" + name) for p in paths)


def _has_any(paths, names):
    return any(_has(paths, n) for n in names)


def _has_ci(paths):
    if any(_has(paths, f) for f in CI_FILES):
        return True
    return any(p.lower().startswith(".github/workflows/")
               and p.lower().endswith((".yml", ".yaml")) for p in paths)


def _readme_quality(readme):
    """README 质量启发式：长度 + 关键小节 + 代码块 + 链接。"""
    if not readme:
        return 0, []
    score, notes = 0, []
    n = len(readme)
    if n >= 3000:
        score += 3
    elif n >= 1000:
        score += 2
    elif n >= 300:
        score += 1
    else:
        notes.append("README 过短（<300 字符），建议补充项目介绍")
    low = readme.lower()
    for kw, label in (("install", "安装"), ("usage", "使用"),
                      ("example", "示例"), ("contribut", "贡献指南"),
                      ("license", "许可说明")):
        if kw in low:
            score += 1
        else:
            notes.append(f"README 缺少「{label}」相关内容")
    if "```" in readme:
        score += 1
    else:
        notes.append("README 没有代码示例块")
    if "http" in low:
        score += 1
    return min(score, 10), notes


def analyze(owner, repo, client=None, check_links=True):
    """主流程：取数 → 逐项检查 → 打分 → 返回结构化结果 dict。"""
    client = client or GitHubClient()
    meta = client.repo(owner, repo)
    branch = meta.get("default_branch") or "main"
    paths, truncated = client.tree(owner, repo, branch)
    readme = client.readme(owner, repo)

    findings = []   # (severity, category, message)
    fixes = []
    cats = {}

    # -- 文档（25 分）
    rq, rnotes = _readme_quality(readme)
    doc = 0
    if readme:
        doc += 15
    else:
        findings.append(("high", "文档", "缺少 README 文件"))
        fixes.append("添加 README.md：项目简介、安装、使用示例、许可说明")
    doc += rq  # 0-10
    for n in rnotes:
        findings.append(("low", "文档", n))
    cats["文档"] = min(doc, 25)

    # -- 许可与合规（10 分）
    lic = 0
    if _has(paths, "LICENSE") or _has(paths, "LICENSE.md") or _has(paths, "LICENSE.txt") \
            or _has(paths, "COPYING") or meta.get("license"):
        lic += 10
    else:
        findings.append(("high", "许可", "缺少 LICENSE 文件（GitHub 元数据也无 license）"))
        fixes.append("添加 LICENSE 文件（如 MIT），并在 README 注明")
    if _has(paths, ".gitignore"):
        lic += 0  # gitignore 记到“工程化”里，不重复计分
    cats["许可"] = lic

    # -- CI 与测试（25 分）
    ci = 0
    if _has_ci(paths):
        ci += 12
    else:
        findings.append(("medium", "CI/测试", "未发现 CI 配置（.github/workflows 等）"))
        fixes.append("添加 GitHub Actions 工作流：跑测试 + lint")
    test_dirs = _has_test_dir(paths)
    if test_dirs:
        ci += 13
    else:
        findings.append(("medium", "CI/测试", "未发现测试目录（tests/、test/、__tests__/ 等）"))
        fixes.append("添加 tests/ 目录并写第一批单测，CI 里跑起来")
    cats["CI与测试"] = ci

    # -- 依赖（15 分）
    deps = sorted({p for p in paths if p.split("/")[-1] in DEPENDENCY_FILES})
    dep_score = 15 if deps else 0
    if not deps:
        findings.append(("medium", "依赖", "未发现依赖声明文件（requirements.txt / package.json 等）"))
        fixes.append("添加依赖声明文件并锁定版本")
    else:
        has_lock = any("lock" in p.lower() for p in paths)
        if not has_lock:
            findings.append(("low", "依赖", "有依赖声明但无锁文件，版本漂移风险"))
            fixes.append("提交锁文件（package-lock.json / requirements 锁定版本）")
            dep_score = 12
    cats["依赖"] = dep_score

    # -- 安全（15 分）
    sec = 0
    if _has_any(paths, ("SECURITY.md", "SECURITY.rst", ".github/SECURITY.md",
                       ".github/SECURITY.rst")):
        sec += 7
    else:
        findings.append(("medium", "安全", "缺少 SECURITY.md（漏洞上报渠道）"))
        fixes.append("添加 SECURITY.md，写明漏洞上报方式")
    if _has(paths, ".github/dependabot.yml") or _has(paths, ".github/dependabot.yaml"):
        sec += 8
    else:
        findings.append(("low", "安全", "未配置 Dependabot（依赖安全更新）"))
        fixes.append("添加 .github/dependabot.yml 开启依赖安全更新")
    cats["安全"] = sec

    # -- 社区与工程化（10 分）
    com = 0
    if _has_any(paths, ("CONTRIBUTING.md", "CONTRIBUTING.rst",
                       ".github/CONTRIBUTING.md", ".github/CONTRIBUTING.rst")):
        com += 3
    else:
        findings.append(("low", "社区", "缺少 CONTRIBUTING.md"))
    if _has_any(paths, ("CODE_OF_CONDUCT.md", "CODE_OF_CONDUCT.rst")):
        com += 2
    if _has(paths, ".gitignore"):
        com += 3
    else:
        findings.append(("low", "工程化", "缺少 .gitignore"))
        fixes.append("添加 .gitignore（按语言模板）")
    if meta.get("description"):
        com += 2
    else:
        findings.append(("low", "文档", "仓库 description 为空"))
    cats["社区与工程化"] = com

    total = sum(cats.values())

    # -- README 死链（不直接扣总分，单独列出；死链多则文档分扣 5）
    link_results = []
    if check_links and readme:
        links = extract_links(readme)[:MAX_LINKS_TO_CHECK]
        for url in links:
            ok, status, note = check_link(url)
            link_results.append({"url": url, "ok": ok, "status": status, "note": note})
        dead = [l for l in link_results if l["ok"] is False]
        if dead:
            findings.append(("medium", "文档",
                             f"README 有 {len(dead)} 条死链（共检查 {len(link_results)} 条）"))
            fixes.append("修复或删除 README 中的死链")
            cats["文档"] = max(0, cats["文档"] - 5)
            total = sum(cats.values())

    grade = ("A" if total >= 85 else "B" if total >= 70 else
             "C" if total >= 55 else "D" if total >= 40 else "F")

    llm_note, llm_text = llm_commentary(owner, repo, total, cats, findings)

    return {
        "repo": f"{owner}/{repo}",
        "url": f"https://github.com/{owner}/{repo}",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "score": total,
        "grade": grade,
        "categories": cats,
        "meta": {
            "description": meta.get("description"),
            "stars": meta.get("stargazers_count"),
            "forks": meta.get("forks_count"),
            "open_issues": meta.get("open_issues_count"),
            "default_branch": branch,
            "language": meta.get("language"),
            "license": (meta.get("license") or {}).get("spdx_id") if meta.get("license") else None,
            "created_at": meta.get("created_at"),
            "updated_at": meta.get("updated_at"),
            "topics": meta.get("topics") or [],
            "file_count": len(paths),
            "tree_truncated": truncated,
        },
        "findings": [{"severity": s, "category": c, "message": m} for s, c, m in findings],
        "fixes": fixes,
        "links_checked": link_results,
        "readme_present": bool(readme),
        "readme_chars": len(readme) if readme else 0,
        "dependency_files": deps,
        "api_calls": client.calls,
        "llm_enabled": llm_note,
        "llm_commentary": llm_text,
    }


# ---------------------------------------------------------------- 可选 LLM 点评
def llm_commentary(owner, repo, total, cats, findings):
    """有 OPENAI_API_KEY 才调用 OpenAI；没有则返回（未启用，None）。

    LLM 只收到评分摘要（类别分 + 问题列表），不把仓库全文发过去；
    返回的文字只当作点评附在报告末尾，不影响分数。
    """
    key = os.environ.get("OPENAI_API_KEY")
    if not key:
        return "未启用（无 OPENAI_API_KEY）：本报告分数完全由规则引擎给出，未使用任何 LLM。", None
    summary = (f"仓库 {owner}/{repo} 体检总分 {total}/100，"
               f"类别分：{cats}。主要问题："
               + "; ".join(f["message"] for f in
                           [{"message": m} for _, _, m in findings][:8]))
    payload = json.dumps({
        "model": os.environ.get("OPENAI_MODEL", "gpt-4o-mini"),
        "messages": [
            {"role": "system",
             "content": "你是一位资深开源维护者。用中文给一份仓库体检报告写 3-5 句点评："
                        "先肯定优点，再指出最优先修复的一项，给出具体理由。不要编造仓库里没有的事实。"},
            {"role": "user", "content": summary},
        ],
        "max_tokens": 300,
    }).encode()
    req = urllib.request.Request(
        "https://api.openai.com/v1/chat/completions",
        data=payload,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
        method="POST")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            data = json.loads(r.read().decode())
        text = data["choices"][0]["message"]["content"].strip()
        return "已启用（OpenAI API，模型见环境变量 OPENAI_MODEL，默认 gpt-4o-mini）", text
    except Exception as e:
        return f"LLM 调用失败（{type(e).__name__}），分数不受影响，点评缺省。", None


# ---------------------------------------------------------------- Markdown 报告
def render_markdown(res):
    lines = []
    lines.append(f"# RepoDoctor 体检报告：{res['repo']}")
    lines.append("")
    lines.append(f"- 仓库：<{res['url']}>")
    lines.append(f"- 生成时间（UTC）：{res['generated_at']}")
    lines.append(f"- 总分：**{res['score']} / 100（{res['grade']} 级）**")
    lines.append(f"- 语言：{res['meta']['language']}　Stars：{res['meta']['stars']}　"
                 f"Forks：{res['meta']['forks']}　文件数：{res['meta']['file_count']}")
    if res["meta"]["tree_truncated"]:
        lines.append("- 注意：文件树过大被 GitHub 截断，检查基于部分文件列表。")
    lines.append("")
    lines.append("## 类别得分")
    lines.append("")
    lines.append("| 类别 | 得分 |")
    lines.append("|---|---|")
    for k, v in res["categories"].items():
        lines.append(f"| {k} | {v} |")
    lines.append("")
    lines.append("## 发现的问题")
    lines.append("")
    if not res["findings"]:
        lines.append("未发现问题。")
    else:
        for f in res["findings"]:
            lines.append(f"- [{f['severity']}]（{f['category']}）{f['message']}")
    lines.append("")
    lines.append("## 修复建议（按优先级）")
    lines.append("")
    if not res["fixes"]:
        lines.append("暂无，继续保持。")
    else:
        for i, fix in enumerate(res["fixes"], 1):
            lines.append(f"{i}. {fix}")
    lines.append("")
    lines.append("## README 链接检查")
    lines.append("")
    if not res["links_checked"]:
        lines.append("README 中无外部链接，或未执行链接检查。")
    else:
        dead = [l for l in res["links_checked"] if l["ok"] is False]
        unverified = [l for l in res["links_checked"] if l["ok"] is None]
        lines.append(f"共检查 {len(res['links_checked'])} 条，"
                     f"死链 {len(dead)} 条，未验证 {len(unverified)} 条。")
        for l in res["links_checked"]:
            mark = "OK" if l["ok"] is True else ("未验证" if l["ok"] is None else "死链")
            lines.append(f"- [{mark}] {l['url']}（{l['note']}）")
    if res["dependency_files"]:
        lines.append("")
        lines.append("## 依赖文件")
        lines.append("")
        for d in res["dependency_files"]:
            lines.append(f"- {d}")
    lines.append("")
    lines.append("## LLM 点评")
    lines.append("")
    lines.append(f"状态：{res['llm_enabled']}")
    lines.append("")
    if res["llm_commentary"]:
        lines.append(res["llm_commentary"])
    lines.append("")
    lines.append("---")
    lines.append("")
    lines.append(f"_由 RepoDoctor {VERSION} 生成；本次 GitHub API 调用 {res['api_calls']} 次。"
                 "评分来自规则 + 启发式引擎；LLM 点评（如有）不影响分数。_")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- CLI
def main(argv=None):
    ap = argparse.ArgumentParser(prog="repodoctor", description="AI 仓库体检 agent")
    ap.add_argument("repo", help="owner/repo 或 https://github.com/owner/repo")
    ap.add_argument("--output", "-o", help="Markdown 报告输出路径（默认打印到 stdout）")
    ap.add_argument("--json", help="同时输出结构化 JSON 到该路径")
    ap.add_argument("--no-links", action="store_true", help="跳过 README 死链检查")
    ap.add_argument("--version", action="version", version=f"RepoDoctor {VERSION}")
    args = ap.parse_args(argv)
    try:
        owner, repo = parse_repo_spec(args.repo)
    except ValueError as e:
        print(f"输入错误：{e}", file=sys.stderr)
        return 2
    try:
        res = analyze(owner, repo, check_links=not args.no_links)
    except RateLimitError as e:
        print(f"限流：{e}", file=sys.stderr)
        return 3
    except GitHubError as e:
        print(f"失败：{e}", file=sys.stderr)
        return 1
    md = render_markdown(res)
    if args.output:
        with open(args.output, "w", encoding="utf-8") as f:
            f.write(md)
        print(f"报告已写入 {args.output}（总分 {res['score']}/100，{res['grade']} 级）")
    else:
        print(md)
    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(res, f, ensure_ascii=False, indent=2)
        print(f"JSON 已写入 {args.json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
