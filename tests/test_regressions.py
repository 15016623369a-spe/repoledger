"""回归测试。

P0：续跑后的消息协议、工具参数编码、非法 JSON 参数、审批默认拒绝。
P1：日志尾部损坏的物理截断、模型报错可续跑与 Retry-After、子 agent 续跑、
    bash 环境变量白名单、grep 不跟随符号链接出界、危险命令清单。
P2：协议校验器本身、压缩摘要的位置、edit_file 重放幂等、read_file 超大与二进制文件。

用到模型的测试都走 StrictProvider：它按 OpenAI Chat Completions 的规则检查每次
请求的消息序列。test_core.py 里的 ScriptedProvider 不检查消息，所以这几类问题
之前一直没有被测试发现。
"""
from __future__ import annotations

import contextlib
import email.message
import io
import json
import os
import re
import tempfile
import unittest
import urllib.error
from argparse import Namespace
from pathlib import Path
from unittest import mock

from agent import cli
from agent.context import Budget, COLLAPSE_MARK, assemble
from agent.events import EventLogCorrupted, EventType
from agent.fsutil import sha256_text
from agent.llm import (LLMError, LLMResponse, OpenAICompatProvider, ProtocolCheckingProvider,
                       ProtocolError, ScriptedProvider, SimulatedCrash, protocol_errors,
                       tool_call)
from agent.loop import DEFAULT_SYSTEM, Harness, HarnessConfig
from agent.mcp import _make_handler
from agent.sandbox import (ApprovalGate, ApprovalRequest, SandboxViolation, check_command,
                           shell_env)
from agent.session import Session
from agent.tools import ToolCall, ToolContext, default_registry


class StrictProvider(ScriptedProvider):
    """按脚本回复，同时把每次请求的协议问题收集到 violations（不抛异常，方便断言）。"""

    name = "strict-scripted"

    def __init__(self, script, **kw):
        super().__init__(script, **kw)
        self.violations: list[str] = []

    def complete(self, messages, tools, *, temperature=0.0):
        self.violations.extend(protocol_errors(messages))
        return super().complete(messages, tools, temperature=temperature)


def finish(answer: str = "ok", id_: str = "cf") -> LLMResponse:
    return LLMResponse(tool_calls=[tool_call(id_, "finish", answer=answer)])


def harness(tmp: Path, provider, *, approval: ApprovalGate | None = None,
            allow_bash: bool = False, provider_factory=None) -> Harness:
    (tmp / "ws").mkdir(parents=True, exist_ok=True)
    cfg = HarnessConfig(workspace=tmp / "ws", runs_root=tmp / "runs", allow_bash=allow_bash)
    return Harness(provider=provider, config=cfg, approval=approval,
                   provider_factory=provider_factory)


def write_interrupted_log(tmp: Path, run_id: str, calls: list[dict],
                          done_ids: set[str]) -> None:
    """手写一份中断日志：模型发出了 calls，只有 done_ids 里的调用落了结果。"""
    (tmp / "ws").mkdir(parents=True, exist_ok=True)
    s = Session(tmp / "runs" / run_id)
    cfg = HarnessConfig(workspace=tmp / "ws", runs_root=tmp / "runs")
    s.append(EventType.RUN_START, {"task": "t", "system": DEFAULT_SYSTEM,
                                   "config": cfg.to_dict("strict-scripted", 0)})
    s.append(EventType.USER_INPUT, {"text": "t"}, turn=0)
    s.append(EventType.MODEL_RESPONSE, LLMResponse(tool_calls=calls).as_event_data(), turn=1)
    for c in calls:
        if c["id"] in done_ids:
            s.append(EventType.TOOL_CALL, {"call_id": c["id"], "name": c["function"]["name"],
                                           "args": json.loads(c["function"]["arguments"])}, turn=1)
            s.append(EventType.TOOL_RESULT, {"call_id": c["id"], "ok": True,
                                             "content": "done"}, turn=1)
    s.close()


class TestResumeProtocol(unittest.TestCase):
    CALLS = [tool_call("a", "list_dir", path="."), tool_call("b", "list_dir", path=".")]

    def _resume(self, done_ids: set[str]):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            write_interrupted_log(tmp, "r", self.CALLS, done_ids)
            provider = StrictProvider([finish()])
            res = harness(tmp, provider).resume("r")
            return res, provider

    def test_crash_between_two_tool_calls(self):
        """崩在两个工具调用之间：续跑提示不能插进 tool_calls 和 tool 结果中间。"""
        res, provider = self._resume({"a"})
        self.assertTrue(res.ok, res.reason)
        self.assertEqual(provider.violations, [])

    def test_crash_before_any_tool_result(self):
        res, provider = self._resume(set())
        self.assertTrue(res.ok, res.reason)
        self.assertEqual(provider.violations, [])

    def test_resume_notices_are_kept_after_tool_results(self):
        """提示只是延后投影，不会丢。"""
        res, _ = self._resume({"a"})
        roles = [m["role"] for m in res.messages]
        first_tool = roles.index("tool")
        self.assertEqual(roles[first_tool:first_tool + 2], ["tool", "tool"])
        notices = [i for i, m in enumerate(res.messages)
                   if m["role"] == "user" and "从日志恢复执行" in (m.get("content") or "")]
        self.assertEqual(len(notices), 1)
        self.assertGreater(notices[0], first_tool + 1)


class TestToolArguments(unittest.TestCase):
    def test_arguments_are_replayed_verbatim(self):
        """回放给模型的 arguments 应该是模型原样产出的 JSON，而不是再编码一次的字符串。"""
        call = tool_call("c1", "list_dir", path=".")
        with tempfile.TemporaryDirectory() as d:
            provider = StrictProvider([LLMResponse(tool_calls=[call]), finish()])
            res = harness(Path(d), provider).run("看目录")
        replayed = [m for m in res.messages if m["role"] == "assistant"][0]
        arguments = replayed["tool_calls"][0]["function"]["arguments"]
        self.assertEqual(arguments, call["function"]["arguments"])
        self.assertEqual(json.loads(arguments), {"path": "."})
        self.assertEqual(provider.violations, [])


class TestInvalidJsonArguments(unittest.TestCase):
    BAD = {"id": "c1", "type": "function",
           "function": {"name": "read_file", "arguments": '{"path": "a.txt"'}}

    def test_invalid_json_is_returned_to_model(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            provider = StrictProvider([LLMResponse(tool_calls=[self.BAD]), finish("改好了")])
            res = harness(tmp, provider).run("t")
            s = Session(res.run_dir)
            call = [e for e in s.events if e.type == EventType.TOOL_CALL][0]
            result = [e for e in s.events if e.type == EventType.TOOL_RESULT][0]
            s.close()
        self.assertTrue(res.ok, res.reason)
        self.assertEqual(res.answer, "改好了")
        self.assertTrue(call.data.get("parse_error"))
        self.assertFalse(result.data["ok"])
        self.assertIn("不是合法 JSON", result.data["content"])
        self.assertIn('{"path": "a.txt"', result.data["content"])
        # 历史里的非法参数用 "{}" 占位，请求本身仍然合法
        self.assertEqual(provider.violations, [])

    def test_resume_is_not_stuck_on_invalid_json(self):
        """修复前：续跑会再次撞上同一个非法调用并抛异常，这个 run 永远无法继续。"""
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            write_interrupted_log(tmp, "r", [self.BAD], set())
            provider = StrictProvider([finish("继续完成")])
            res = harness(tmp, provider).resume("r")
        self.assertTrue(res.ok, res.reason)
        self.assertEqual(res.answer, "继续完成")
        self.assertEqual(provider.violations, [])


class TestApprovalFailClosed(unittest.TestCase):
    def _run(self, approval: ApprovalGate | None):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            (tmp / "ws").mkdir()
            (tmp / "ws" / "e.txt").write_text("old", encoding="utf-8")
            provider = StrictProvider([
                LLMResponse(tool_calls=[tool_call("w", "write_file", path="w.txt", content="hi")]),
                LLMResponse(tool_calls=[tool_call("e", "edit_file", path="e.txt",
                                                  old_string="old", new_string="new")]),
                LLMResponse(tool_calls=[tool_call("b", "bash", command="echo ran > b.txt")]),
                finish(),
            ])
            res = harness(tmp, provider, approval=approval, allow_bash=True).run("t")
            ws = tmp / "ws"
            outcome = {
                "write": (ws / "w.txt").exists(),
                "edit": (ws / "e.txt").read_text(encoding="utf-8") == "new",
                "bash": (ws / "b.txt").exists(),
                "denials": res.stats.guard_denials,
                "ok": res.ok,
                "violations": provider.violations,
            }
        return outcome

    def test_default_gate_denies_write_edit_and_bash(self):
        """没配置审批回调（Harness 默认、CLI 非交互且没加 --yes）时，三类操作都必须被拒。"""
        out = self._run(None)
        self.assertEqual((out["write"], out["edit"], out["bash"]), (False, False, False))
        self.assertEqual(out["denials"], 3)
        self.assertTrue(out["ok"], "拒绝只关当前轮次，run 仍可正常结束")
        self.assertEqual(out["violations"], [])

    def test_allow_all_permits(self):
        out = self._run(ApprovalGate.allow_all())
        self.assertEqual((out["write"], out["edit"], out["bash"]), (True, True, True))
        self.assertEqual(out["denials"], 0)

    def test_callback_decides_per_request(self):
        out = self._run(ApprovalGate(lambda req: req.kind == "write"))
        self.assertEqual((out["write"], out["edit"], out["bash"]), (True, True, False))
        self.assertEqual(out["denials"], 1)

    def test_cli_yes_approves_and_non_interactive_denies(self):
        req = ApprovalRequest("bash", "echo hi", "执行 shell 命令")
        self.assertTrue(cli._approval(Namespace(yes=True)).ask(req))
        with mock.patch.object(cli.sys, "stdin") as stdin, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            stdin.isatty.return_value = False
            gate = cli._approval(Namespace(yes=False))
        self.assertFalse(gate.ask(req))
        self.assertIn("将被拒绝", err.getvalue())


# ====================================================================== P1
def two_event_log(run: Path) -> None:
    s = Session(run)
    s.append(EventType.RUN_START, {"task": "t", "system": "s", "config": {}})
    s.append(EventType.USER_INPUT, {"text": "t"}, turn=0)
    s.close()


class TestEventLogTailRecovery(unittest.TestCase):
    def test_tail_half_line_is_truncated_on_disk(self):
        """修复前：截断只发生在内存里，续跑后写入的事件下次加载时全部丢失。"""
        with tempfile.TemporaryDirectory() as d:
            run = Path(d) / "r"
            two_event_log(run)
            half = '{"v":1,"seq":2,"ts":"x","turn":1,"type":"run/no'
            with open(run / "events.jsonl", "a", encoding="utf-8") as fh:
                fh.write(half)                       # 崩溃留下的半行，没有换行
            s = Session(run)
            self.assertEqual(len(s.events), 3)       # 2 个旧事件 + 截断提示
            s.append(EventType.NOTICE, {"text": "A"})
            s.append(EventType.NOTICE, {"text": "B"})
            s.close()

            s = Session(run)
            texts = [e.data.get("text") for e in s.events]
            s.close()
            self.assertEqual(len(texts), 5, texts)
            self.assertEqual(texts[-2:], ["A", "B"])
            self.assertIn(half, (run / "events.jsonl.corrupt").read_text(encoding="utf-8"))

    def test_mid_file_corruption_is_refused(self):
        """中间坏行不是崩溃能造成的，不能自动截掉后面的有效事件。"""
        with tempfile.TemporaryDirectory() as d:
            run = Path(d) / "r"
            two_event_log(run)
            path = run / "events.jsonl"
            lines = path.read_text(encoding="utf-8").splitlines()
            path.write_text(lines[0] + "\n{broken\n" + lines[1] + "\n", encoding="utf-8")
            with self.assertRaises(EventLogCorrupted):
                Session(run)

    def test_complete_last_event_without_newline_is_kept(self):
        with tempfile.TemporaryDirectory() as d:
            run = Path(d) / "r"
            two_event_log(run)
            path = run / "events.jsonl"
            path.write_bytes(path.read_bytes().rstrip(b"\n"))   # 换行没来得及写
            s = Session(run)
            self.assertEqual(len(s.events), 2)
            s.append(EventType.NOTICE, {"text": "C"})
            s.close()
            s = Session(run)
            self.assertEqual([e.type for e in s.events][-1], EventType.NOTICE)
            self.assertEqual(len(s.events), 3)
            s.close()


class FailingProvider:
    name = "failing"

    def complete(self, messages, tools, *, temperature=0.0):
        raise LLMError("HTTP 503: upstream unavailable")


def http_error(code: int, retry_after: str | None = None) -> urllib.error.HTTPError:
    headers = email.message.Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return urllib.error.HTTPError("http://example.invalid", code, "err", headers,
                                  io.BytesIO(b"rate limited"))


class TestModelErrorsAreResumable(unittest.TestCase):
    def test_llm_error_pauses_run_and_resume_finishes(self):
        """修复前：重试用完就写 run/stop，断网半分钟这个 run 就永远续不了。"""
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            res = harness(tmp, FailingProvider()).run("t", run_id="r")
            self.assertEqual(res.reason, "llm_error")
            self.assertFalse(res.ok)
            s = Session(res.run_dir)
            self.assertFalse(s.log.of_type(EventType.RUN_STOP))
            self.assertTrue(s.log.of_type(EventType.ERROR)[-1].data["resumable"])
            s.close()

            provider = StrictProvider([finish("网络恢复后完成")])
            resumed = harness(tmp, provider).resume("r")
            self.assertTrue(resumed.ok, resumed.reason)
            self.assertEqual(resumed.answer, "网络恢复后完成")
            self.assertEqual(provider.violations, [])

    def _sleeps(self, errors):
        sleeps: list[float] = []
        provider = OpenAICompatProvider(base_url="http://example.invalid", api_key="x",
                                        max_retries=3)
        with mock.patch("agent.llm.urllib.request.urlopen", side_effect=errors), \
                mock.patch("agent.llm.time.sleep", side_effect=sleeps.append):
            with self.assertRaises(LLMError):
                provider.complete([{"role": "user", "content": "hi"}], [])
        return sleeps

    def test_retry_after_header_is_respected(self):
        sleeps = self._sleeps(lambda *a, **k: (_ for _ in ()).throw(http_error(429, "3")))
        self.assertEqual(sleeps, [3.0, 3.0], "按 Retry-After 等待，最后一次失败后不再等")

    def test_exponential_backoff_without_header(self):
        sleeps = self._sleeps(lambda *a, **k: (_ for _ in ()).throw(http_error(500)))
        self.assertEqual(sleeps, [1.0, 2.0])


class TestSubagentResume(unittest.TestCase):
    def test_parent_resume_continues_child_log(self):
        """修复前：子 agent id 随机生成，父 run 续跑时开新目录，子任务从头再跑。"""
        spawn = LLMResponse(tool_calls=[tool_call("s1", "spawn_subagent", task="列一下目录")])
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            first_child = ScriptedProvider([
                LLMResponse(tool_calls=[tool_call("k1", "list_dir", path=".")]),
                finish("子结论", "kf"),
            ], crash_at=2)                       # 子 agent 第二次调模型时进程被杀
            h = harness(tmp, StrictProvider([spawn]), provider_factory=lambda: first_child)
            with self.assertRaises(SimulatedCrash):
                h.run("父任务", run_id="p")

            parent = StrictProvider([finish("父完成")])
            resumed_child = StrictProvider([finish("子结论", "kf")])
            res = harness(tmp, parent, provider_factory=lambda: resumed_child).resume("p")

            self.assertTrue(res.ok, res.reason)
            self.assertEqual(res.answer, "父完成")
            children = list((res.run_dir / "subagents").iterdir())
            self.assertEqual(len(children), 1, "续跑应接上原来的子 agent，而不是新开一个")
            child = Session(children[0])
            child_calls = [e.data["name"] for e in child.events if e.type == EventType.TOOL_CALL]
            child.close()
            self.assertEqual(child_calls, ["list_dir", "finish"], "崩溃前做完的工具不应重做")
            s = Session(res.run_dir)
            spawns = s.log.of_type(EventType.SUBAGENT_SPAWN)
            result = [e for e in s.events if e.type == EventType.TOOL_RESULT][0]
            s.close()
            self.assertEqual([e.data["resumed"] for e in spawns], [False, True])
            self.assertIn("子结论", result.data["content"])
            self.assertEqual(parent.violations + resumed_child.violations, [])


class TestShellAndSearchBoundaries(unittest.TestCase):
    SECRETS = {"HARNESS_API_KEY": "sk-h", "DEEPSEEK_API_KEY": "sk-d", "GH_TOKEN": "gh-t"}

    def test_shell_env_is_allowlisted(self):
        with mock.patch.dict(os.environ, {**self.SECRETS, "PATH": "/usr/bin", "LC_ALL": "C",
                                          "VIRTUAL_ENV": "/venv",
                                          "HARNESS_SHELL_ENV_ALLOW": "VIRTUAL_ENV"}):
            env = shell_env(Path("/tmp"))
        for key in self.SECRETS:
            self.assertNotIn(key, env)
        self.assertEqual((env["PATH"], env["LC_ALL"], env["VIRTUAL_ENV"]), ("/usr/bin", "C", "/venv"))

    def test_bash_cannot_echo_api_key(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, self.SECRETS):
            ctx = ToolContext(workspace=Path(d), approval=ApprovalGate.allow_all())
            out = default_registry(allow_bash=True).execute(
                ToolCall("b", "bash", {"command": 'echo "key=[$HARNESS_API_KEY]"'}), ctx)
        self.assertIn("key=[]", out.content)
        self.assertNotIn("sk-h", out.content)

    def test_grep_skips_symlinks_outside_workspace(self):
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as outside:
            ws = Path(d)
            (Path(outside) / "secret.txt").write_text("TOP_SECRET=1", encoding="utf-8")
            (ws / "leak.txt").symlink_to(Path(outside) / "secret.txt")
            (ws / "real.txt").write_text("TOP_SECRET=inside", encoding="utf-8")
            (ws / "alias.txt").symlink_to(ws / "real.txt")      # 指向 workspace 内，照常搜索
            out = default_registry(allow_bash=False).execute(
                ToolCall("g", "grep", {"pattern": "TOP_SECRET"}), ToolContext(workspace=ws))
        self.assertNotIn("TOP_SECRET=1", out.content)
        self.assertNotIn("leak.txt", out.content)
        self.assertIn("real.txt:1", out.content)
        self.assertIn("alias.txt:1", out.content)

    def test_more_dangerous_commands_denied(self):
        for cmd in ['rm -rf /*', 'rm -rf "/"', 'rm -r -f /', 'rm -rf $HOME', 'rm -rf ${HOME}/*',
                    'cd / && rm -rf .', 'cd ~; rm -r *', 'cat ~/.ssh/id_rsa',
                    'cp $HOME/.aws/credentials x']:
            self.assertTrue(check_command(cmd).denied, cmd)
        for cmd in ['rm -rf build', 'rm -rf ./dist/*', 'rm -rf /tmp/x', 'ls ~/projects',
                    'cd ~/proj && rm -rf build', 'echo /', 'ls -la /']:
            self.assertTrue(check_command(cmd).allowed, cmd)


# ====================================================================== P2
class TestProtocolChecker(unittest.TestCase):
    CALL = {"id": "a", "type": "function", "function": {"name": "list_dir", "arguments": "{}"}}
    BAD = [{"role": "system", "content": "s"},
           {"role": "assistant", "content": None, "tool_calls": [CALL]},
           {"role": "user", "content": "插在中间的提示"},
           {"role": "tool", "tool_call_id": "a", "content": "r"}]

    def test_strict_wrapper_raises_on_bad_sequence(self):
        self.assertTrue(protocol_errors(self.BAD))
        with self.assertRaises(ProtocolError):
            ProtocolCheckingProvider(ScriptedProvider([finish()])).complete(self.BAD, [])

    def test_valid_sequence_passes_through(self):
        good = [self.BAD[0], self.BAD[1], self.BAD[3], self.BAD[2]]
        self.assertEqual(protocol_errors(good), [])
        resp = ProtocolCheckingProvider(ScriptedProvider([finish()])).complete(good, [])
        self.assertEqual(resp.tool_calls[0]["function"]["name"], "finish")

    def test_lenient_wrapper_only_records(self):
        p = ProtocolCheckingProvider(ScriptedProvider([finish()]), strict=False)
        p.complete(self.BAD, [])
        self.assertTrue(p.violations)


class TestSummaryPosition(unittest.TestCase):
    def test_summary_is_projected_right_after_system(self):
        """修复前：摘要按自己的 seq 投影，排在保留下来的最近几轮后面，时间线倒置。"""
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            (tmp / "ws").mkdir()
            (tmp / "ws" / "big.txt").write_text("内容" * 3000, encoding="utf-8")
            script = [LLMResponse(text=f"第{i}步",
                                  tool_calls=[tool_call(f"c{i}", "read_file", path="big.txt")])
                      for i in range(8)]
            provider = StrictProvider(script + [finish()])
            cfg = HarnessConfig(workspace=tmp / "ws", runs_root=tmp / "runs",
                                budget=Budget(max_input_tokens=4000))
            res = Harness(provider=provider, config=cfg).run("反复读大文件")
        self.assertGreater(res.stats.compactions, 0)
        summaries = [i for i, m in enumerate(res.messages)
                     if (m.get("content") or "").startswith("[compacted history]")]
        self.assertEqual(summaries, [1], "唯一生效的摘要应紧跟在 system 后面")
        steps = [int(re.search(r"第(\d+)步", m["content"]).group(1))
                 for m in res.messages if m["role"] == "assistant" and m.get("content")]
        self.assertEqual(steps, sorted(steps), "摘要之后的轮次应按时间顺序排列")
        self.assertEqual(provider.violations, [])


class TestEditFileSemantics(unittest.TestCase):
    """编辑的成功判据必须是可观察的。

    旧实现从内容反推"是不是已经做过"：只要 `new` 已在文件里、且把 `new` 抹掉之后
    `old` 不再出现，就报"已应用"。外部审查给出四类反例，其中两类会**静默成功而
    文件根本没改**——模型带着这条假证据继续往下走。

    现在的判据是：写入后回读逐字节比对；重放只认调用身份与后像指纹。两者都不猜。
    """

    def _edit(self, ws: Path, old: str, new: str, *, call_key: str | None = None,
              replace_all: bool | None = None, session: Session | None = None):
        ctx = ToolContext(workspace=ws, approval=ApprovalGate.allow_all(),
                          call_key=call_key, session=session)
        args = {"path": "f.txt", "old_string": old, "new_string": new}
        if replace_all is not None:
            args["replace_all"] = replace_all
        return default_registry(allow_bash=False).execute(
            ToolCall("e", "edit_file", args), ctx)

    def test_typo_in_old_string_is_an_error_not_a_silent_success(self):
        """文件里已经有 new 时，old 拼错不能报成功。"""
        with tempfile.TemporaryDirectory() as d:
            ws = Path(d)
            (ws / "f.txt").write_text("x = fixed\n", encoding="utf-8")
            outcome = self._edit(ws, "fixd", "fixed")
            content = (ws / "f.txt").read_text(encoding="utf-8")
        self.assertFalse(outcome.ok)
        self.assertIn("未找到", outcome.content)
        self.assertEqual(content, "x = fixed\n")

    def test_overlapping_old_and_new_actually_edits(self):
        """`aaaa` 用 `aaa`→`aa`：旧实现静默不动却报"已应用"。

        这里不断言报错——`str.count` 不重叠，所以它是一次合法替换。要断言的是
        **文件真的变了**，而不是又一次"报成功、没动文件"。
        """
        with tempfile.TemporaryDirectory() as d:
            ws = Path(d)
            (ws / "f.txt").write_text("aaaa\n", encoding="utf-8")
            outcome = self._edit(ws, "aaa", "aa")
            content = (ws / "f.txt").read_text(encoding="utf-8")
        self.assertTrue(outcome.ok, outcome.content)
        self.assertNotIn("未重复写入", outcome.content)
        self.assertEqual(content, "aaa\n")
        self.assertIn("回读校验通过", outcome.content)

    def test_empty_old_string_cannot_corrupt_the_file(self):
        """空 old + replace_all 会把文件插成 `XaXbXcX`。"""
        with tempfile.TemporaryDirectory() as d:
            ws = Path(d)
            (ws / "f.txt").write_text("abc\n", encoding="utf-8")
            outcome = self._edit(ws, "", "X", replace_all=True)
            content = (ws / "f.txt").read_text(encoding="utf-8")
        self.assertFalse(outcome.ok)
        self.assertEqual(content, "abc\n")

    def test_crlf_files_keep_their_line_endings(self):
        """旧实现读写都过 universal newlines，改一行会把整个文件变成 LF。"""
        with tempfile.TemporaryDirectory() as d:
            ws = Path(d)
            (ws / "f.txt").write_bytes(b"a\r\nb\r\n")
            outcome = self._edit(ws, "b", "B")
            raw = (ws / "f.txt").read_bytes()
        self.assertTrue(outcome.ok, outcome.content)
        self.assertEqual(raw, b"a\r\nB\r\n")

    def test_replay_with_the_same_call_identity_is_a_noop(self):
        with tempfile.TemporaryDirectory() as d:
            ws = Path(d)
            (ws / "f.txt").write_text("foo\n", encoding="utf-8")
            session = Session(Path(d) / "run")
            try:
                first = self._edit(ws, "foo", "foo bar", call_key="1-c1", session=session)
                second = self._edit(ws, "foo", "foo bar", call_key="1-c1", session=session)
            finally:
                session.close()
            content = (ws / "f.txt").read_text(encoding="utf-8")
        self.assertTrue(first.ok, first.content)
        self.assertTrue(second.ok, second.content)
        self.assertIn("目标状态", second.content)
        self.assertEqual(content, "foo bar\n")

    def test_landed_write_without_a_logged_result_is_not_reapplied(self):
        """崩在"写完文件、结果还没进日志"之间：按后像指纹识别，不重复写。"""
        with tempfile.TemporaryDirectory() as d:
            ws = Path(d)
            (ws / "f.txt").write_text("foo bar\n", encoding="utf-8")
            session = Session(Path(d) / "run")
            try:
                session.record_edit("1-c1", "f.txt", sha256_text("foo\n"),
                                    sha256_text("foo bar\n"))
                outcome = self._edit(ws, "foo", "foo bar", call_key="1-c1", session=session)
            finally:
                session.close()
            content = (ws / "f.txt").read_text(encoding="utf-8")
        self.assertTrue(outcome.ok, outcome.content)
        self.assertEqual(content, "foo bar\n")

    def test_replay_without_call_identity_reports_the_conflict(self):
        """没有调用身份时不猜"做过"，报 old 找不到。"""
        with tempfile.TemporaryDirectory() as d:
            ws = Path(d)
            (ws / "f.txt").write_text("a = 1\n", encoding="utf-8")
            self.assertTrue(self._edit(ws, "a = 1", "a = 2").ok)
            second = self._edit(ws, "a = 1", "a = 2")
            content = (ws / "f.txt").read_text(encoding="utf-8")
        self.assertFalse(second.ok)
        self.assertIn("未找到", second.content)
        self.assertEqual(content, "a = 2\n")

    def test_deletion_that_cannot_be_found_still_errors(self):
        with tempfile.TemporaryDirectory() as d:
            ws = Path(d)
            (ws / "f.txt").write_text("keep\nremove me\n", encoding="utf-8")
            self.assertTrue(self._edit(ws, "remove me\n", "").ok)
            second = self._edit(ws, "remove me\n", "")
            content = (ws / "f.txt").read_text(encoding="utf-8")
        self.assertFalse(second.ok)
        self.assertEqual(content, "keep\n")

    def test_replace_all_replaces_every_occurrence(self):
        with tempfile.TemporaryDirectory() as d:
            ws = Path(d)
            (ws / "f.txt").write_text("x x x\n", encoding="utf-8")
            outcome = self._edit(ws, "x", "y", replace_all=True)
            content = (ws / "f.txt").read_text(encoding="utf-8")
        self.assertTrue(outcome.ok, outcome.content)
        self.assertEqual(content, "y y y\n")


class TestCollapsedPointers(unittest.TestCase):
    """折叠后的占位文案必须是**能用的**指针。

    旧实现把折叠结果替换成一句固定文案"原始内容见日志 artifacts"：没有路径，
    而且小于预览上限的结果根本没有落盘。模型读到这句话既不知道去哪找，也没有
    能力去找——`read_artifact` 读的是本 run 的 artifacts/，它读不到 events.jsonl。
    于是"折叠为证据指针"只是一句话，而简历上写的是"折叠为证据指针"。
    """

    def test_collapsed_tool_result_points_at_a_readable_artifact(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            (tmp / "ws").mkdir()
            (tmp / "ws" / "evidence.txt").write_text("证据行\n" * 1_500, encoding="utf-8")
            script = [LLMResponse(text=f"第{i}步",
                                  tool_calls=[tool_call(f"c{i}", "read_file",
                                                        path="evidence.txt")])
                      for i in range(6)]
            provider = StrictProvider(script + [finish()])
            cfg = HarnessConfig(workspace=tmp / "ws", runs_root=tmp / "runs",
                                budget=Budget(max_input_tokens=3_000))
            res = Harness(provider=provider, config=cfg).run("反复读大文件")

            session = Session(res.run_dir)
            try:
                assembled = assemble(session, Budget(max_input_tokens=3_000))
                collapsed = [m for m in assembled.messages
                             if m.get("role") == "tool"
                             and "[collapsed:" in (m.get("content") or "")]
                self.assertTrue(collapsed, "预算应该逼出至少一次折叠")

                pointer = collapsed[0]["content"]
                match = re.search(r"artifacts/[\w.\-]+\.txt", pointer)
                self.assertIsNotNone(match, f"折叠后没有可用的指针：{pointer}")

                # 用模型能用的那条路径去读，内容必须真的在
                ctx = ToolContext(workspace=tmp / "ws", session=session,
                                  approval=ApprovalGate.allow_all())
                got = default_registry(allow_bash=False).execute(
                    ToolCall("r", "read_artifact", {"path": match.group(0), "limit": 3}), ctx)
            finally:
                session.close()
        self.assertTrue(got.ok, got.content)
        self.assertIn("证据行", got.content)

    def test_the_fallback_marker_does_not_pretend_to_have_a_pointer(self):
        """没有落盘副本时（合成结果）必须如实说取不回，不能给一句空话。"""
        self.assertIn("无法取回", COLLAPSE_MARK)
        self.assertNotIn("artifacts", COLLAPSE_MARK)


class TestReadFileLimits(unittest.TestCase):
    def test_oversized_file_result_is_still_pruned(self):
        """修复前：超过 2MB 的文件被标成 truncated，裁剪被跳过，几万字符原样进上下文。"""
        with tempfile.TemporaryDirectory() as d:
            ws = Path(d)
            (ws / "big.log").write_text(("x" * 99 + "\n") * 25_000, encoding="utf-8")  # 2.5MB
            out = default_registry(allow_bash=False).execute(
                ToolCall("r", "read_file", {"path": "big.log"}), ToolContext(workspace=ws))
        self.assertTrue(out.ok)
        self.assertTrue(out.truncated)
        self.assertLess(len(out.content), 8000)
        self.assertIn("只读取了前 2MB", out.content)

    def test_binary_file_is_reported_as_error(self):
        with tempfile.TemporaryDirectory() as d:
            ws = Path(d)
            (ws / "img.bin").write_bytes(b"\x89PNG\x00\x01" * 100)
            out = default_registry(allow_bash=False).execute(
                ToolCall("r", "read_file", {"path": "img.bin"}), ToolContext(workspace=ws))
        self.assertFalse(out.ok)
        self.assertFalse(out.truncated)
        self.assertIn("二进制", out.content)


if __name__ == "__main__":
    unittest.main()


class TestPathSandboxBoundaries(unittest.TestCase):
    """`resolve()` 能证明**名字**在工作区内，证明不了 **inode** 在工作区内。"""

    def test_hardlink_cannot_escape_the_workspace(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "secret.txt").write_text("api key = sk-live\n", encoding="utf-8")
            ws = root / "ws"
            ws.mkdir()
            os.link(root / "secret.txt", ws / "leak.txt")  # 名字在内，inode 在外

            ctx = ToolContext(workspace=ws, approval=ApprovalGate.allow_all())
            outcome = default_registry(allow_bash=False).execute(
                ToolCall("r", "read_file", {"path": "leak.txt"}), ctx)

        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.denied_by, "sandbox")
        self.assertIn("多硬链接", outcome.content)
        self.assertNotIn("sk-live", outcome.content, "内容不能先读出来再报错")

    def test_an_ordinary_file_is_still_readable(self):
        with tempfile.TemporaryDirectory() as d:
            ws = Path(d)
            (ws / "note.txt").write_text("hello\n", encoding="utf-8")
            ctx = ToolContext(workspace=ws, approval=ApprovalGate.allow_all())
            outcome = default_registry(allow_bash=False).execute(
                ToolCall("r", "read_file", {"path": "note.txt"}), ctx)
        self.assertTrue(outcome.ok, outcome.content)
        self.assertIn("hello", outcome.content)


class _StubMCPClient:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []

    def call_tool(self, name, args, timeout=None):
        self.calls.append((name, dict(args)))
        return {"content": [{"type": "text", "text": "ok"}]}


class TestMCPPathArguments(unittest.TestCase):
    """MCP 客户端不猜哪些参数是路径：配置声明了才校验，没声明就交给 server。"""

    def test_declared_path_arguments_cannot_escape_the_workspace(self):
        with tempfile.TemporaryDirectory() as d:
            ws = Path(d) / "ws"
            ws.mkdir()
            ctx = ToolContext(workspace=ws, approval=ApprovalGate.allow_all())
            client = _StubMCPClient()
            handler = _make_handler(client, "srv", "read", 5.0, ["path"])
            with self.assertRaises(SandboxViolation):
                handler(ctx, {"path": "../outside.txt"})
            self.assertEqual(client.calls, [], "越界调用不该到达 server")

    def test_an_in_workspace_path_is_forwarded(self):
        with tempfile.TemporaryDirectory() as d:
            ws = Path(d) / "ws"
            ws.mkdir()
            ctx = ToolContext(workspace=ws, approval=ApprovalGate.allow_all())
            client = _StubMCPClient()
            handler = _make_handler(client, "srv", "read", 5.0, ["path"])
            outcome = handler(ctx, {"path": "docs/a.md"})
            self.assertTrue(outcome.ok, outcome.content)
            self.assertEqual(len(client.calls), 1)

    def test_undeclared_arguments_are_left_to_the_server(self):
        """这是文档化的边界：客户端不知道哪些参数是路径，也不猜。"""
        with tempfile.TemporaryDirectory() as d:
            ws = Path(d) / "ws"
            ws.mkdir()
            ctx = ToolContext(workspace=ws, approval=ApprovalGate.allow_all())
            client = _StubMCPClient()
            handler = _make_handler(client, "srv", "read", 5.0, None)
            handler(ctx, {"path": "../outside.txt"})
            self.assertEqual(len(client.calls), 1)
