"""工具流水线：validate → guards(单调) → dispatch → prune → finalize。

失败分层：
  · 参数校验失败 → 普通错误结果，回灌给模型自己修，**不关轮次**；
  · 守卫拒绝     → 单调生效（第一个 deny 就是终局），并**关掉当前轮次**；
  · 执行异常     → 普通错误结果，回灌，模型可重试或换路。
"""
from __future__ import annotations

import json
import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol

from .context import estimate_tokens
from .fsutil import atomic_write_text, read_text_exact, sha256_text
from .approval import ApprovalPaused
from .sandbox import (MAX_READ_BYTES, ApprovalRequest, CommandVerdict, SandboxViolation,
                       reject_hardlink,
                      check_command, is_binary, resolve_within, safe_read_text,
                      shell_env)

# 单个工具结果回灌前的默认上限（字符）。超过就走 artifact + 指针。
DEFAULT_PREVIEW_CHARS = 6000
HEAD_CHARS = 4000
TAIL_CHARS = 1500


# ---------------------------------------------------------------- 数据结构
class ToolError(Exception):
    """可回灌给模型的普通错误。"""


class FatalToolError(Exception):
    """需要关轮次的策略层失败。"""


@dataclass
class ToolCall:
    id: str
    name: str
    args: dict[str, Any]

    @classmethod
    def parse(cls, raw: dict[str, Any]) -> "ToolCall":
        fn = raw.get("function") or {}
        args = fn.get("arguments")
        if isinstance(args, str):
            try:
                args = json.loads(args) if args.strip() else {}
            except json.JSONDecodeError as exc:
                raise ToolError(f"参数不是合法 JSON: {exc}") from None
        return cls(id=str(raw.get("id") or ""), name=str(fn.get("name") or ""),
                   args=args or {})


@dataclass
class Outcome:
    ok: bool
    content: str
    artifact: str | None = None
    truncated: bool = False
    terminal: bool = False
    denied_by: str | None = None      # 非 None 表示被守卫拒绝
    close_turn: bool = False


GuardFn = Callable[[ToolCall, "ToolContext"], "GuardDecision | None"]


@dataclass(frozen=True)
class GuardDecision:
    deny: bool
    guard: str
    reason: str = ""


@dataclass
class ToolContext:
    workspace: Path
    session: Any = None
    approval: Any = None
    depth: int = 0
    # spawn(ctx, task)：传入的是当前调用自己的上下文，子 agent 用其中的 call_key 定 id
    spawn: Callable[["ToolContext", str], "Outcome"] | None = None
    budget: Any = None
    # 当前调用的稳定标识「响应 seq-调用 id」。主循环给每个调用复制一份上下文再设置，
    # 并行执行时各调用互不覆盖。
    call_key: str | None = None

    def root(self) -> Path:
        return Path(self.workspace).resolve()


# ---------------------------------------------------------------- 工具定义
Handler = Callable[["ToolContext", dict[str, Any]], Outcome]


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]
    handler: Handler
    # 可以和同一轮里其他 parallel_safe 的调用并发执行：没有副作用，且结果不依赖
    # 其他调用的执行顺序。「只读」不等于可并行：浏览器截取页面快照是只读的，
    # 但它依赖前一步打开了哪个页面，所以不能和打开页面的调用并发。
    parallel_safe: bool = False
    # 进程崩溃后续跑时能否原样重新执行。依赖外部会话状态的工具（浏览器页面）
    # 在进程重启后状态已经丢失，重放会得到错误的结果。
    replay_safe: bool = True

    def schema(self) -> dict[str, Any]:
        return {"type": "function",
                "function": {"name": self.name, "description": self.description,
                             "parameters": self.parameters}}


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}
        self._guards: list[GuardFn] = []

    def register(self, spec: ToolSpec) -> None:
        self._tools[spec.name] = spec

    def guard(self, fn: GuardFn) -> None:
        self._guards.append(fn)

    def specs(self) -> list[dict[str, Any]]:
        return [t.schema() for t in self._tools.values()]

    def names(self) -> list[str]:
        return list(self._tools.keys())

    def has(self, name: str) -> bool:
        return name in self._tools

    def get(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    # ---------- 流水线 ----------
    def execute(self, call: ToolCall, ctx: ToolContext, *,
                preview_chars: int = DEFAULT_PREVIEW_CHARS) -> Outcome:
        spec = self._tools.get(call.name)
        if spec is None:
            return Outcome(ok=False, content=(
                f"未知工具 {call.name!r}。可用工具: {', '.join(self.names())}"))

        # 1. 参数校验：失败是普通错误，不关轮次
        try:
            _validate_args(spec, call.args)
        except ToolError as exc:
            return Outcome(ok=False, content=f"参数校验失败: {exc}")

        # 2. 守卫：单调——第一个 deny 就是终局，后面的守卫无权翻案
        for guard in self._guards:
            try:
                decision = guard(call, ctx)
            except FatalToolError as exc:
                return Outcome(ok=False, content=f"策略层拒绝: {exc}",
                               close_turn=True, denied_by="policy")
            if decision and decision.deny:
                return Outcome(ok=False,
                               content=f"被守卫 {decision.guard} 拒绝: {decision.reason}",
                               denied_by=decision.guard, close_turn=True)

        # 3. 分派执行
        try:
            outcome = spec.handler(ctx, call.args)
        except SandboxViolation as exc:
            return Outcome(ok=False, content=f"沙箱越界: {exc}",
                           denied_by="sandbox", close_turn=True)
        except FatalToolError as exc:
            return Outcome(ok=False, content=f"策略层拒绝: {exc}",
                           close_turn=True, denied_by="policy")
        except ToolError as exc:
            return Outcome(ok=False, content=f"工具报错: {exc}")
        except ApprovalPaused:
            raise
        except subprocess.TimeoutExpired:
            return Outcome(ok=False, content="命令超时，已终止")
        except Exception as exc:  # 兜底：任何异常都回灌，不炸掉整个 run
            return Outcome(ok=False, content=f"工具异常 {type(exc).__name__}: {exc}")

        # 4. 裁剪（保留指针，不让"截断"看起来像"数据不完整"）
        return _prune_maybe(outcome, ctx, preview_chars)


def _validate_args(spec: ToolSpec, args: dict[str, Any]) -> None:
    if not isinstance(args, dict):
        raise ToolError("参数必须是对象")
    required = spec.parameters.get("required") or []
    for key in required:
        if key not in args:
            raise ToolError(f"缺少必填参数 {key!r}")
    props = spec.parameters.get("properties") or {}
    for key, value in args.items():
        if key not in props:
            raise ToolError(f"未知参数 {key!r}（允许: {', '.join(props)}）")
        expected = props[key].get("type")
        if expected == "string" and not isinstance(value, str):
            raise ToolError(f"{key} 应为 string，实际 {type(value).__name__}")
        if expected == "integer" and not isinstance(value, int):
            raise ToolError(f"{key} 应为 integer，实际 {type(value).__name__}")
        if expected == "object" and not isinstance(value, dict):
            raise ToolError(f"{key} 应为 object，实际 {type(value).__name__}")


def _prune_maybe(outcome: Outcome, ctx: ToolContext,
                 preview_chars: int) -> Outcome:
    """超过预览上限就截断，并把**完整原文落一份 artifact**。

    落盘不再只针对被截断的结果：上下文层会把旧工具结果折叠成指针，指针要指得到
    东西，就得保证每条结果都有落盘副本。没被截断的结果也存一份，代价是一个小文件，
    收益是"折叠后仍可取回"这句话在每一条上成立。
    """
    artifact = outcome.artifact
    if ctx.session is not None and artifact is None:
        # 用调用标识命名：同一批并行调用会同时落盘，用 next_seq 命名会互相覆盖
        artifact = ctx.session.write_artifact(ctx.call_key or ctx.session.log.next_seq,
                                              outcome.content)

    if outcome.truncated or len(outcome.content) <= preview_chars:
        return Outcome(ok=outcome.ok, content=outcome.content, artifact=artifact,
                       truncated=outcome.truncated, terminal=outcome.terminal)

    head = outcome.content[:HEAD_CHARS]
    tail = outcome.content[-TAIL_CHARS:]
    dropped = len(outcome.content) - HEAD_CHARS - TAIL_CHARS
    if artifact is None:
        note = f"\n\n[已截断 {dropped} 字符]"
    else:
        note = (f"\n\n[已截断 {dropped} 字符；完整结果: {artifact}，"
                "可用 read_artifact 分段读取，或传 pattern 按正则搜索]")
    return Outcome(ok=outcome.ok, content=f"{head}\n\n…（中间 {dropped} 字符省略）…\n\n{tail}{note}",
                   artifact=artifact, truncated=True, terminal=outcome.terminal)


# ---------------------------------------------------------------- 内置工具
def _ok(content: str, **kw: Any) -> Outcome:
    return Outcome(ok=True, content=content, **kw)


def tool_read_file(ctx: ToolContext, args: dict[str, Any]) -> Outcome:
    path = resolve_within(ctx.root(), args["path"])
    reject_hardlink(path)
    if not path.exists():
        raise ToolError(f"文件不存在: {args['path']}")
    if path.is_dir():
        raise ToolError(f"{args['path']} 是目录，用 list_dir")
    with open(path, "rb") as fh:
        head = fh.read(4096)
    if is_binary(head):
        raise ToolError(f"{args['path']} 是二进制文件（{path.stat().st_size} 字节），不能按文本读取")
    text, oversized = safe_read_text(path)
    offset = int(args.get("offset") or 0)
    limit = int(args.get("limit") or 400)
    lines = text.splitlines()
    chunk = lines[offset:offset + limit]
    body = "\n".join(f"{offset + i + 1:>5}\t{ln}" for i, ln in enumerate(chunk))
    header = f"{path.name} 共 {len(lines)} 行，显示 {offset + 1}–{offset + len(chunk)}\n"
    if oversized:
        header = (f"{path.name} 超过 {MAX_READ_BYTES // 1_000_000}MB，只读取了前 "
                  f"{MAX_READ_BYTES // 1_000_000}MB（{len(lines)} 行），"
                  f"显示 {offset + 1}–{offset + len(chunk)}\n")
    # 不设 truncated：这里的"超大"指文件，不是结果已经裁剪过。结果长了照常走
    # _prune_maybe 落 artifact，否则几万字符会原样灌进上下文。
    return _ok(header + body)


def tool_list_dir(ctx: ToolContext, args: dict[str, Any]) -> Outcome:
    path = resolve_within(ctx.root(), args.get("path") or ".")
    if not path.is_dir():
        raise ToolError(f"不是目录: {path}")
    rows = []
    for child in sorted(path.iterdir()):
        if child.name in (".git", "__pycache__", "node_modules"):
            continue
        if child.is_dir():
            rows.append(f"[dir]  {child.name}/")
        else:
            rows.append(f"[file] {child.name}  ({child.stat().st_size} B)")
    return _ok("\n".join(rows) or "(空目录)")


def _approved(ctx: ToolContext, req: ApprovalRequest) -> bool:
    """需审批的操作一律经过审批门。没有审批门或未获批都算拒绝（fail closed）。"""
    return ctx.approval is not None and ctx.approval.ask(req)


def tool_write_file(ctx: ToolContext, args: dict[str, Any]) -> Outcome:
    path = resolve_within(ctx.root(), args["path"])
    if path.exists():
        reject_hardlink(path)
    content = args.get("content") or ""
    if not _approved(ctx, ApprovalRequest("write", str(path), "写文件")):
        raise FatalToolError(f"写入未获批: {path}")
    existed = path.exists()
    atomic_write_text(path, content)
    return _ok(f"{'已覆盖' if existed else '已创建'} {path.relative_to(ctx.root())}"
               f"（{len(content)} 字符, {len(content.splitlines())} 行，原子替换）")


def tool_edit_file(ctx: ToolContext, args: dict[str, Any]) -> Outcome:
    """按前像/后像与调用指纹定义"编辑成功"。

    旧实现用一个内容推断当幂等判据：只要 new_string 已在文件里、且把 new 抹掉
    之后 old 不再出现，就报"已应用"。它在至少四种输入上会静默给出错结果——
    old 拼错而 new 恰好已存在（假成功）、old 与 new 重叠（如 aaaa / aaa→aa，
    静默不动）、空 old（整文件被插花）、CRLF 文件（整文件换行符被改成 LF）。

    现在的判据是可观察的：

    - **没有空 old**：空串替换一定是调用方的错，直接拒绝，不做任何写入。
    - **不猜"是否已经做过"**：重放只认调用身份（call_key）+ 文件指纹（sha256）。
      两者都对上，才是本次运行已经写过的同一份后像；文件被别人改过就退回正常流程。
    - **成功由回读定义**：写完重新读盘，与预期逐字节比较，不一致就报错。
    """
    path = resolve_within(ctx.root(), args["path"])
    if not path.exists():
        raise ToolError(f"文件不存在: {args['path']}")
    reject_hardlink(path)

    old = args.get("old_string")
    new = args.get("new_string") or ""
    if not isinstance(old, str) or old == "":
        raise ToolError("old_string 不能为空：空串会被插到每个字符之间，把文件写坏")
    replace_all = bool(args.get("replace_all"))

    text = read_text_exact(path)
    relative = str(path.relative_to(ctx.root()))

    # 续跑重放：只认调用身份与后像指纹，不从内容反推做过什么。
    before = sha256_text(text)
    if ctx.session is not None:
        done = ctx.session.applied_edit(ctx.call_key, relative, before)
        if done is not None:
            return _ok(f"{relative} 已处于这条编辑的目标状态（未重复写入）")

    count = text.count(old)
    if count == 0:
        raise ToolError("未找到要替换的原文（old_string 未命中；缩进与换行必须完全一致）")
    if count > 1 and not replace_all:
        raise ToolError(f"原文出现 {count} 次，请提供更长的唯一上下文，或设置 replace_all=true")
    if not _approved(ctx, ApprovalRequest("write", str(path), "编辑文件")):
        raise FatalToolError(f"编辑未获批: {path}")

    expected = text.replace(old, new) if replace_all else text.replace(old, new, 1)

    # 先记意图、再落盘。反过来做的话，"写完了但没来得及记录"这个窗口会让重放
    # 找不到 old_string 而报错；先记录则两种情况都由回读与指纹覆盖。
    if ctx.session is not None and ctx.call_key:
        ctx.session.record_edit(ctx.call_key, relative, before, sha256_text(expected))

    atomic_write_text(path, expected)

    if read_text_exact(path) != expected:
        raise ToolError(
            "写入后回读与预期不一致：文件在写入期间被外部改动。请重新 read_file 确认再改。")

    replaced = count if replace_all else 1
    return _ok(f"已编辑 {relative}（替换 {replaced} 处，回读校验通过）")


def tool_grep(ctx: ToolContext, args: dict[str, Any]) -> Outcome:
    pattern = args["pattern"]
    try:
        rx = re.compile(pattern)
    except re.error as exc:
        raise ToolError(f"正则非法: {exc}") from None
    root = ctx.root()
    base = resolve_within(root, args.get("path") or ".")
    include = args.get("include")
    hits: list[str] = []
    files = [base] if base.is_file() else [
        p for p in base.rglob("*")
        if p.is_file() and ".git" not in p.parts and "__pycache__" not in p.parts
    ]
    for p in files:
        if include and not p.match(include):
            continue
        try:
            target = resolve_within(root, str(p))
            text, _ = safe_read_text(target, max_bytes=400_000)
        except (SandboxViolation, OSError):
            continue
        if text.startswith("(二进制"):
            continue
        for i, line in enumerate(text.splitlines(), 1):
            if rx.search(line):
                try:
                    rel = p.relative_to(ctx.root())
                except ValueError:
                    rel = p
                hits.append(f"{rel}:{i}: {line.strip()[:200]}")
                if len(hits) >= 200:
                    return _ok("\n".join(hits) + "\n…（命中超过 200 条，已截断）")
    return _ok("\n".join(hits) if hits else "(无匹配)")


def tool_bash(ctx: ToolContext, args: dict[str, Any]) -> Outcome:
    command = args["command"]
    timeout = int(args.get("timeout_s") or 60)
    verdict: CommandVerdict = check_command(command)
    if verdict.denied:
        raise FatalToolError(f"命令被策略拒绝：{verdict.reason}")
    if not _approved(ctx, ApprovalRequest("bash", command, "执行 shell 命令")):
        raise FatalToolError("命令未获批")
    started = time.monotonic()
    proc = subprocess.run(
        command, shell=True, cwd=str(ctx.root()), capture_output=True,
        text=True, timeout=timeout, env=shell_env(ctx.root()),
    )
    elapsed = time.monotonic() - started
    parts = [f"$ {command}", f"exit={proc.returncode}  ({elapsed:.2f}s)"]
    if proc.stdout:
        parts.append(f"--- stdout ---\n{proc.stdout.rstrip()}")
    if proc.stderr:
        parts.append(f"--- stderr ---\n{proc.stderr.rstrip()}")
    body = "\n".join(parts)
    return _ok(body, truncated=False) if proc.returncode == 0 else Outcome(
        ok=False, content=body)


def tool_read_artifact(ctx: ToolContext, args: dict[str, Any]) -> Outcome:
    """读取被截断的大结果。只能读本 run 的 artifacts/，不能借此读工作区外的文件。"""
    if ctx.session is None:
        raise ToolError("当前没有运行目录，没有可读的 artifact")
    run_dir = Path(ctx.session.run_dir).resolve()
    path = resolve_within(run_dir, args["path"])
    if not path.is_relative_to(run_dir / "artifacts") or not path.is_file():
        raise ToolError(f"没有这个 artifact: {args['path']}（路径形如 artifacts/xxx.txt）")
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    pattern = args.get("pattern")
    if pattern:
        try:
            rx = re.compile(pattern)
        except re.error as exc:
            raise ToolError(f"正则非法: {exc}") from None
        hits = [f"{i:>6}\t{ln.strip()[:300]}" for i, ln in enumerate(lines, 1) if rx.search(ln)]
        shown = hits[:200]
        more = f"\n…（共 {len(hits)} 处，只显示前 200 处）" if len(hits) > 200 else ""
        return _ok(f"{args['path']} 共 {len(lines)} 行，匹配 {len(hits)} 处\n" + "\n".join(shown) + more
                   if hits else f"{args['path']} 共 {len(lines)} 行，没有匹配")
    offset = max(0, int(args.get("offset") or 0))
    limit = max(1, int(args.get("limit") or 200))
    chunk = lines[offset:offset + limit]
    body = "\n".join(f"{offset + i + 1:>6}\t{ln}" for i, ln in enumerate(chunk))
    return _ok(f"{args['path']} 共 {len(lines)} 行，显示 {offset + 1}–{offset + len(chunk)}\n{body}")


def tool_spawn_subagent(ctx: ToolContext, args: dict[str, Any]) -> Outcome:
    if ctx.spawn is None:
        raise ToolError("子 agent 不可用（当前上下文未提供 spawn 能力）")
    return ctx.spawn(ctx, args["task"])


def tool_finish(ctx: ToolContext, args: dict[str, Any]) -> Outcome:
    return _ok(args["answer"], terminal=True)


# ---------------------------------------------------------------- 默认工具集
def default_registry(*, allow_bash: bool = True) -> ToolRegistry:
    reg = ToolRegistry()

    reg.register(ToolSpec(
        "read_file", "读取 workspace 内文件，按行号返回。",
        {"type": "object", "properties": {
            "path": {"type": "string", "description": "相对 workspace 的路径"},
            "offset": {"type": "integer", "description": "起始行(0-based)"},
            "limit": {"type": "integer", "description": "最多读多少行"},
        }, "required": ["path"]}, tool_read_file, parallel_safe=True))

    reg.register(ToolSpec(
        "list_dir", "列出目录内容。",
        {"type": "object", "properties": {
            "path": {"type": "string"}}, "required": []}, tool_list_dir, parallel_safe=True))

    reg.register(ToolSpec(
        "write_file", "写入/覆盖文件（父目录自动创建）。",
        {"type": "object", "properties": {
            "path": {"type": "string"},
            "content": {"type": "string"},
        }, "required": ["path", "content"]}, tool_write_file))

    reg.register(ToolSpec(
        "edit_file", "精确替换文件中的一段原文。old_string 必须唯一匹配。",
        {"type": "object", "properties": {
            "path": {"type": "string"},
            "old_string": {"type": "string"},
            "new_string": {"type": "string"},
            "replace_all": {"type": "boolean"},
        }, "required": ["path", "old_string", "new_string"]}, tool_edit_file))

    reg.register(ToolSpec(
        "grep", "按正则搜索文件内容，返回 路径:行号: 内容。",
        {"type": "object", "properties": {
            "pattern": {"type": "string"},
            "path": {"type": "string"},
            "include": {"type": "string", "description": "glob 过滤，如 **/*.py"},
        }, "required": ["pattern"]}, tool_grep, parallel_safe=True))

    reg.register(ToolSpec(
        "read_artifact", "读取被截断的工具结果全文（路径见截断提示，如 artifacts/12-c1.txt）。"
        "传 pattern 按正则搜索并返回匹配行和行号；否则按 offset / limit 分段读取。",
        {"type": "object", "properties": {
            "path": {"type": "string"},
            "pattern": {"type": "string", "description": "正则，只返回匹配的行"},
            "offset": {"type": "integer", "description": "起始行(0-based)"},
            "limit": {"type": "integer", "description": "最多读多少行，默认 200"},
        }, "required": ["path"]}, tool_read_artifact, parallel_safe=True))

    if allow_bash:
        reg.register(ToolSpec(
            "bash", "在 workspace 内执行 shell 命令。返回退出码与输出。",
            {"type": "object", "properties": {
                "command": {"type": "string"},
                "timeout_s": {"type": "integer"},
            }, "required": ["command"]}, tool_bash, replay_safe=False))

    reg.register(ToolSpec(
        "spawn_subagent", "派一个子 agent 去完成独立子任务。子 agent 有独立上下文，只返回结构化结论。",
        {"type": "object", "properties": {
            "task": {"type": "string", "description": "自包含的任务描述，子 agent 看不到你的上下文"},
        }, "required": ["task"]}, tool_spawn_subagent))

    reg.register(ToolSpec(
        "finish", "任务完成时调用，提交最终答案。这是唯一正常终止方式。",
        {"type": "object", "properties": {
            "answer": {"type": "string"},
        }, "required": ["answer"]}, tool_finish))

    return reg
