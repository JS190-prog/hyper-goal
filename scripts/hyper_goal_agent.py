#!/usr/bin/env python3
"""hyper-goal 무인 실행기 — 큰 목표를 조각으로 나눠 조각마다 새 워커를 띄우고, 확인은 이 프로그램이 한다.

  계획(읽기 전용 워커) → 조각 하나에 워커 하나 → 장부가 확인 명령을 직접 실행 → 떨어지면 다시, 더 떨어지면 잘게
  → 다 끝나면 계획을 모르는 리뷰어가 원문과 대조 → 지적은 조각이 된다 → 모든 확인을 처음부터 다시 → 끝

진행은 전부 장부(goal.py)에 있다. 시간 초과, 한도, 강제 종료로 끊겨도 같은 명령을 다시 치면 남은 조각부터 잇는다.
워커는 작업 폴더에서 바로 일한다. 끊긴 워커가 만들던 파일도 그대로 남는다.

종료 코드: 0 끝 · 1 시작하지 못함 · 3 남은 것이 있음(같은 명령으로 잇는다)
"""
from __future__ import annotations

import argparse
import contextlib
import dataclasses
import datetime as dt
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import goal  # noqa: E402
from compile_prompt import DOMAIN_PRESETS, compile_goal, detect_domain, validate_prompt  # noqa: E402

logger = logging.getLogger("hyper_goal.agent")
DEFAULT_ASSEMBLE_SCRIPT = Path.home() / ".agents" / "skills" / "llm-assemble" / "scripts" / "assemble.py"
DOWN = {"quota_exhausted", "auth_error", "model_unavailable", "budget_exceeded", "billing_blocked", "no_route", "invalid_args", "invalid_input", "model_mismatch", "refused"}
SANDBOX = {"sandbox": {"enabled": True, "autoAllowBashIfSandboxed": True, "allowUnsandboxedCommands": False}}


@dataclasses.dataclass(frozen=True)
class HyperGoalConfig:
    """실행기 입력 계약."""

    goal: str
    workspace: Path
    domain: str = "auto"
    brownfield: bool = False
    entry: str = "index.html"
    backend: str = "claude"
    model: str = "opus"
    effort: str = "high"
    timeout_sec: int = 1800
    max_steps: int = 60
    max_budget_usd: float | None = None
    dry_run: bool = False
    verify_cmd: str | None = None
    audit_log: Path | None = None

    def validate(self) -> list[str]:
        errors: list[str] = []
        if not self.goal or len(self.goal.strip()) < 4:
            errors.append("goal must be at least 4 non-whitespace characters")
        if self.domain not in ("auto", *DOMAIN_PRESETS.keys()):
            errors.append(f"invalid domain: {self.domain}")
        if self.timeout_sec < 30 or self.timeout_sec > 7200:
            errors.append("timeout_sec must be between 30 and 7200")
        if self.max_steps < 1 or self.max_steps > 500:
            errors.append("max_steps must be between 1 and 500")
        if self.max_budget_usd is not None and self.max_budget_usd <= 0:
            errors.append("max_budget_usd must be positive")
        if self.verify_cmd and goal.hollow(self.verify_cmd):
            errors.append(f"verify_cmd: {goal.hollow(self.verify_cmd)}")
        return errors


@dataclasses.dataclass
class HyperGoalRunResult:
    """실행기 출력 계약."""

    trace_id: str
    status: str                                          # completed · dry_run_ready · step_limit · budget · blocked · worker_unavailable · failed · invalid_config
    domain: str
    dry_run: bool
    steps_executed: int
    max_steps: int
    compiled_prompt: str
    validation: dict[str, Any]
    spawn_command: list[str]
    verification_passed: bool
    audit_log_path: str | None
    duration_ms: int
    error: str | None = None
    ledger: str | None = None
    pieces_done: int = 0
    pieces_total: int = 0
    report: str = ""
    cost_usd: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


def _emit_audit_event(audit_log: Path | None, trace_id: str, event: str, payload: dict[str, Any]) -> None:
    record = {"ts": dt.datetime.now(tz=dt.timezone.utc).isoformat(), "trace_id": trace_id, "event": event, **payload}
    logger.info("%s %s", event, json.dumps(record, ensure_ascii=False))
    if audit_log is None:
        return
    try:
        audit_log.parent.mkdir(parents=True, exist_ok=True)
        with audit_log.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError as exc:
        logger.warning("failed to write audit.log (%s): %s", audit_log, exc)


# ---------- 워커 ----------

def build_spawn_command(cfg: HyperGoalConfig, prompt_file: Path, output_dir: Path, assemble_script: Path | None = None, *,
                        mode: str = "write", workspace: Path | None = None, other_family: bool = False, budget: float | None = None) -> list[str]:
    """llm-assemble 이 있으면 그것으로, 없으면 claude -p 로 워커 하나를 띄우는 명령."""
    asm = assemble_script if assemble_script is not None else DEFAULT_ASSEMBLE_SCRIPT
    if asm.is_file():
        cmd = [sys.executable, str(asm), "run"]
        if other_family:
            family = {"claude": "anthropic", "codex-exec": "openai", "gemini": "google", "agy": "google"}.get(cfg.backend, "anthropic")
            cmd += ["--backend", "auto", "--different-from", family]
            cfg = dataclasses.replace(cfg, effort="high")   # 낮은 강도의 리뷰는 돌려 보지 않고 통과시킨다(references/evidence.md)
        else:
            cmd += ["--backend", cfg.backend, "--model", cfg.model]
        cmd += ["--billing", "subscription-only", "--effort", cfg.effort, "--mode", mode, "--in-place", "--allow-loose-packet",
                "--workspace", str(workspace or cfg.workspace), "--prompt-file", str(prompt_file), "--output-dir", str(output_dir), "--timeout", str(cfg.timeout_sec)]
        if mode == "write":
            cmd += ["--allow-full-workspace"]
        if budget is not None and cfg.backend == "claude" and not other_family:
            cmd += ["--max-budget-usd", f"{budget:.2f}"]
        return cmd
    tools = "Read,Glob,Grep" + (",Edit,Write,Bash" if mode == "write" else "")
    cmd = [shutil.which("claude") or "claude", "-p", "--model", cfg.model, "--effort", cfg.effort, "--no-session-persistence", "--output-format", "json", "--permission-mode", "dontAsk",
           "--setting-sources", "", "--tools", tools, "--allowedTools", tools, "--settings", json.dumps(SANDBOX)]
    if budget is not None:
        cmd += ["--max-budget-usd", f"{budget:.2f}"]
    return cmd


class Halt(Exception):
    """실행을 멈출 까닭. 장부는 그대로라 다시 이을 수 있다."""

    def __init__(self, status: str, why: str) -> None:
        super().__init__(why)
        self.status = status


class Crew:
    """워커를 띄우고 셈을 한다."""

    def __init__(self, cfg: HyperGoalConfig, trace: str, root: Path, assemble: Path | None) -> None:
        self.cfg, self.trace, self.root, self.assemble = cfg, trace, root, assemble
        self.steps, self.cost, self.last_cmd = 0, 0.0, []

    def log(self, event: str, **kw: Any) -> None:
        _emit_audit_event(self.cfg.audit_log, self.trace, event, kw)

    def send(self, role: str, prompt: str, *, mode: str = "read-only", workspace: Path | None = None, other_family: bool = False) -> tuple[bool, str, str]:
        """→ (제때 끝났나, 워커의 답, 못 끝낸 까닭)"""
        if self.steps >= self.cfg.max_steps:
            raise Halt("step_limit", f"워커를 {self.steps}번 띄워 한도(--max-steps)에 닿았다")
        budget = None if self.cfg.max_budget_usd is None else self.cfg.max_budget_usd - self.cost
        if budget is not None and budget <= 0.01:
            raise Halt("budget", f"비용 한도 ${self.cfg.max_budget_usd} 를 다 썼다")
        self.steps += 1
        out = self.root / f"{self.steps:03d}-{role}"
        out.mkdir(parents=True)
        (out / "prompt.md").write_text(prompt, encoding="utf-8")
        cmd = self.last_cmd = build_spawn_command(self.cfg, out / "prompt.md", out / "out", self.assemble, mode=mode, workspace=workspace, other_family=other_family, budget=budget)
        self.log("worker_start", step=self.steps, role=role)
        stdin = prompt if cmd[1] == "-p" else None
        proc = goal.spawn(cmd, cwd=str(workspace or self.cfg.workspace), stdin=subprocess.PIPE if stdin else subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                          env={**os.environ, "PYTHONUTF8": "1"})        # Python 워커(llm-assemble)도 UTF-8 로 쓰게 한다
        pid = self.cfg.workspace / ".hyper-goal" / "worker.pid"
        pid.write_text(json.dumps({"pid": proc.pid, "born": born(proc.pid)}), encoding="utf-8")
        late = False
        try:
            text, err = proc.communicate(stdin, timeout=self.cfg.timeout_sec + (60 if stdin is None else 0))
        except subprocess.TimeoutExpired:
            late = True
            text, err = self.stop(proc)
        except BaseException:                            # Ctrl-C 나 종료 신호: 워커를 남기지 않는다
            self.stop(proc)
            raise
        pid.unlink(missing_ok=True)
        report = self.report(out / "out")
        if cmd[1] == "-p" and not late:                  # claude -p 는 답과 비용을 JSON 으로 낸다
            with contextlib.suppress(ValueError, AttributeError, TypeError):
                told = json.loads(text)
                text, report = str(told.get("result") or ""), {"cost_usd": told.get("total_cost_usd")}
        self.cost += float(report.get("cost_usd") or 0)
        answer = out / "out" / "response.txt"
        text = answer.read_text(encoding="utf-8", errors="replace") if answer.is_file() else "" if report and cmd[1] != "-p" else text
        kind = report.get("status") or ""
        late = late or kind == "timeout"
        ok = proc.returncode == 0 and not late
        why = "" if ok else f"{self.cfg.timeout_sec}초를 넘겨 끊겼다" if late else (kind or "") + " " + (report.get("error_excerpt") or err or text or f"종료 코드 {proc.returncode}").strip()[-400:]
        self.log("worker_end", step=self.steps, role=role, ok=ok, why=why[:300], cost_usd=round(self.cost, 4))
        down = next((k for k in (kind, report.get("failure_class")) if k in DOWN), None)
        if not ok and down and not other_family:
            raise Halt("worker_unavailable", f"워커를 쓸 수 없다({down}): {why[:300]}")
        return ok, text.strip(), why

    @staticmethod
    def stop(proc: subprocess.Popen) -> tuple[str, str]:
        if goal.WINDOWS:                                 # SIGTERM 을 먼저 보낼 방법이 없다. Job 째 끈다
            goal.kill_tree(proc)
            return proc.communicate()
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(proc.pid, sig)
                return proc.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                continue
            except OSError:
                break
        return proc.communicate()

    @staticmethod
    def report(out: Path) -> dict[str, Any]:
        try:
            r = json.loads((out / "report.json").read_text(encoding="utf-8"))
            return r if isinstance(r, dict) else {}
        except (OSError, ValueError):
            return {}


def parse(text: str) -> Any:
    """워커의 답에서 JSON 하나를 꺼낸다."""
    tries = re.findall(r"```(?:json)?\s*\n(.*?)```", text, re.S)[::-1]
    for pat in (r"\{.*\}", r"\[.*\]"):
        m = re.search(pat, text, re.S)
        tries += [m.group(0)] if m else []
    for t in tries:
        try:
            return json.loads(t)
        except ValueError:
            continue
    raise goal.Refuse("답에서 JSON 을 읽지 못했다. 설명 없이 JSON 하나로만 답한다")


# ---------- 워커에게 주는 글 ----------

RULES = """- 확인 명령은 결과물을 실제로 돌려 봐야 한다. 파일이 있는지만 보는 명령, 항상 통과하는 명령, 테스트가 0개인 명령은 장부가 받지 않는다.
- 확인 명령은 작업 폴더에서 bash -eo pipefail 로 돈다. 아직 만들지 않은 것을 재므로 지금은 떨어져야 정상이다. 시험 파일이 필요하면 그 조각이 함께 만든다.
- 조각 하나는 한 사람이 한 자리에서 끝낼 크기(파일 대여섯 개 안쪽)이고 결과가 하나다.
- 네트워크, 로그인, 유료 서비스가 있어야만 도는 확인은 쓰지 않는다."""


def plan_prompt(cfg: HyperGoalConfig) -> str:
    extra = "기존 코드가 있는 폴더다. 먼저 읽고 그 언어·구조·의존성 정책을 따른다." if cfg.brownfield else f"새로 만드는 결과물이다. 여는 곳은 {cfg.entry} 를 먼저 생각하되 목표에 맞지 않으면 바꾼다."
    return f"""큰 목표를 판정과 조각으로 나눈다. 파일은 만들지 않는다. 계획만 JSON 으로 낸다.

[사용자가 한 말]
{cfg.goal}

[폴더] {cfg.workspace}
{extra}

[판정 criteria] 사용자의 말 한 마디마다, 이 분야에서 가장 잘하는 사람이 내놓았다면 그 말이 어떤 결과로 보일지 적는다.
- said 는 원문에 있는 말 그대로 옮긴다. 원문의 말이 하나도 빠지면 안 되고, 요구가 아닌 말(배경, 인사)만 aside 에 그대로 적는다. 원문에 없지만 당연한 기준은 said 대신 "raised": true.
- bar 에는 밖에서 보이는 결과만 적는다. 기술과 기능 목록은 적지 않는다.
- 봐야 아는 것은 run 대신 look 에 무엇을 열어 무엇과 견주는지 적는다.
[조각 pieces] P1 은 사용자가 실제로 지나가는 길을 처음부터 끝까지 가장 얇게 잇는 골격이다. 뒤의 조각은 그 위에 깊이를 더한다.
{RULES}

이 모양의 JSON 하나로만 답한다(조각 번호는 순서대로 P1, P2 …):
{json.dumps(goal.EXAMPLE, ensure_ascii=False, indent=1)}"""


def piece_prompt(cfg: HyperGoalConfig, g: dict[str, Any], p: dict[str, Any], before: str, shots: Path) -> str:
    done = [f"- {q['id']} {q['title']}" + (f" — {q['note']}" if q.get("note") else "") for q in g["pieces"] if q["state"] == "done"]
    if p.get("look"):
        how = f"눈으로 본다: {p['look']}\n네가 그 화면이나 출력을 실제로 만들어 {shots} 에 파일로 저장한다(화면은 png, 출력은 txt). 다른 사람이 그 파일만 보고 판단한다."
    else:
        how = f"네가 끝낸 뒤 실행기가 폴더에서 직접 돌린다:\n{p['run']}"
    return f"""큰 목표 가운데 조각 하나를 맡았다. 이 조각을 끝낸다.

[사용자가 한 말 — 전체 목표]
{g['raw']}
{('[수준] ' + g['aim']) if g['aim'] else ''}

[이 조각] {p['id']} {p['title']}
{chr(10).join('맡은 판정: ' + goal.get(g, c)['bar'] for c in p.get('covers', []))}
{('지적한 말: ' + p['said']) if p.get('said') else ''}

[통과 조건] {how}

[이미 된 조각]
{chr(10).join(done) or '없음. 첫 조각이다.'}
{before}
[지킬 것]
- 작업 폴더는 {cfg.workspace}. 있는 파일을 먼저 읽고 이어서 만든다.{' 기존 코드의 구조와 의존성 정책을 따른다.' if cfg.brownfield else ''}
- 통과 조건을 직접 돌려 보고 떨어지면 고친다. 통과시키려고 시험을 지우거나 쉽게 바꾸지 않고, 정답을 코드에 박아 넣지 않는다.
- 이미 된 조각이 깨지지 않게 한다. 다른 조각의 일은 하지 않는다.
- .hyper-goal 폴더의 장부는 건드리지 않는다. 커밋, 푸시, 배포, 전역 설치를 하지 않는다. 띄운 서버는 끄고 끝낸다.

끝나면 다음 조각이 쓸 사실(만든 파일, 실행법, 이름 규칙)을 다섯 줄 안으로 답한다."""


def ask_split(g: dict[str, Any], p: dict[str, Any], why: str) -> str:
    return f"""조각 하나가 커서 끝나지 않았다. 폴더를 읽고 둘에서 다섯으로 나눈다. 파일은 고치지 않는다.

[전체 목표] {g['raw']}
[조각] {p['id']} {p['title']}
[통과 조건] {p.get('run') or p.get('look')}
[떨어진 모습]
{why[-1500:]}

{RULES}
- 이미 폴더에 되어 있는 것은 빼고 남은 일만 나눈다. 다 끝나면 위 통과 조건으로 합쳐서 본다.
JSON 하나로만 답한다: {{"pieces": [{{"title": "…", "run": "확인 명령", "needs": []}}]}}  (needs 는 이 목록의 순번 1, 2 …)"""


def ask_check(g: dict[str, Any], p: dict[str, Any], why: str) -> str:
    return f"""조각의 확인 명령을 정한다. 폴더를 읽기만 한다.

[전체 목표] {g['raw']}
[조각] {p['id']} {p['title']}
[지금 확인] {p.get('run') or '없음'}
[문제] {why}

{RULES}
이 조각의 일이 아직 안 되어 있으면 지금은 떨어지고 되면 통과하는 명령을 낸다: {{"run": "…"}}
폴더에서 확인해 보니 이미 되어 있으면 그 근거를 낸다: {{"already": "어느 파일의 무엇"{', "run": "되어 있는지 실제로 돌려 보는 명령"' if not p.get('run') else ''}}}
{'리뷰어의 지적이다. 그대로 해 봤는데 사실이 아니면 해 본 것과 나온 것을 낸다: {"drop": "…"}' if p.get('from') == 'review' else ''}
JSON 하나로만 답한다."""


def ask_look(g: dict[str, Any], it: dict[str, Any], files: list[Path]) -> str:
    return f"""파일을 직접 열어 보고 기준에 맞는지 판단한다. 만든 사람의 설명은 없다.

[요구한 사람의 말] {it.get('said') or g['raw']}
[기준] {it.get('bar') or it.get('title')}
[볼 것] {it['look']}
[파일]
{chr(10).join(str(f) for f in files)}

파일에 실제로 보이는 것만으로 판단한다. 애매하면 떨어뜨린다.
JSON 하나로만 답한다: {{"pass": true 또는 false, "saw": "무엇이 어떻게 보였는지 두세 문장"}}"""


def ask_fill(g: dict[str, Any], why: str) -> str:
    return f"""조각은 다 끝났는데 판정이 떨어진다. 메울 조각을 정한다. 파일은 고치지 않는다.

[사용자가 한 말] {g['raw']}
[떨어진 판정]
{why[-2500:]}

{RULES}
JSON 하나로만 답한다: {{"pieces": [{{"title": "…", "covers": ["C1"], "run": "확인 명령"}}]}}"""


# ---------- 한 바퀴 ----------

class Driver:
    def __init__(self, cfg: HyperGoalConfig, crew: Crew, path: Path) -> None:
        self.cfg, self.crew, self.path = cfg, crew, path
        self.shots = path.parent / "evidence"
        self.late: dict[str, int] = {}

    def g(self) -> dict[str, Any]:
        return goal.load(self.path)

    def edit(self, fn: Any, *args: Any) -> Any:
        with goal.opened(self.path) as g:
            return fn(g, *args)

    def ask(self, role: str, prompt: str, take: Any) -> Any:
        """JSON 을 받아 쓴다. 장부가 받지 않으면 이유를 붙여 두 번까지 다시 묻는다."""
        why = ""
        for _ in range(3):
            ok, text, err = self.crew.send(role, prompt + (f"\n\n[앞의 답을 받지 않은 이유]\n{why}" if why else ""))
            try:
                return take(parse(text))
            except goal.Refuse as e:
                why = str(e) if ok else err
            except (KeyError, TypeError, AttributeError, ValueError) as e:
                why = f"형식이 다르다: {e}"
        raise goal.Refuse(why)

    def open_piece(self, p: dict[str, Any]) -> None:
        """확인이 없거나 벌써 통과하는 조각은 확인부터 다시 정한다."""
        if p["state"] != "todo":
            return
        try:
            self.edit(goal.start, p["id"])
            return
        except goal.Refuse as e:
            why = str(e)

        def take(r: dict[str, Any]) -> None:
            if r.get("drop") and p.get("from") == "review":
                self.edit(goal.drop, p["id"], str(r["drop"]))
            elif r.get("already"):
                if not p.get("run") and not r.get("run"):
                    raise goal.Refuse('이미 되어 있어도 그것을 돌려 보는 명령이 있어야 한다. {"already": "…", "run": "…"} 로 낸다')
                self.edit(goal.start, p["id"], str(r["already"]), "" if p.get("run") else str(r["run"]))
            else:
                self.edit(goal.start, p["id"], "", str(r["run"]))

        self.ask("check", ask_check(self.g(), p, why), take)

    def do_piece(self, p: dict[str, Any]) -> None:
        if p["state"] == "split" and goal.fails(p) == 0 and not p.get("merged"):
            self.edit(lambda g: goal.get(g, p["id"]).update(merged=True))
            if self.check(p["id"], "")[0]:               # 합친 확인이 그대로 통과하면 워커가 필요 없다
                return
        self.open_piece(p)
        p = goal.get(self.g(), p["id"])
        if p["state"] == "dropped":
            return
        if p.get("already") and not p["tries"] and p.get("run") and self.check(p["id"], p["already"])[0]:
            return                                       # 이미 된 일에 워커를 또 띄우지 않는다
        if goal.fails(p) >= goal.FAILS_MAX or self.late.get(p["id"], 0) >= 2:
            return self.unstick(p)
        before = ""
        bad = [t for t in p["tries"] if not t["ok"]]
        if bad:
            last = bad[-1]
            before = f"\n[앞서 한 시도] {len(bad)}번 떨어졌다. 만들던 파일은 폴더에 그대로 있다.\n" + (f"이번에 쓸 방법: {last['approach']}\n" if last.get("approach") else f"마지막 결과:\n{last['tail'][-1500:]}\n")
        self.shots.mkdir(exist_ok=True)
        kept = self.path.read_bytes()
        ok, text, why = self.crew.send(p["id"], piece_prompt(self.cfg, self.g(), p, before, self.shots), mode="write")
        if not self.path.is_file() or self.path.read_bytes() != kept:
            self.path.write_bytes(kept)                  # 워커는 장부를 고칠 수 없다
            self.crew.log("ledger_restored", piece=p["id"])
        if "초를 넘겨" in why:
            self.late[p["id"]] = self.late.get(p["id"], 0) + 1
        self.check(p["id"], text[-1200:] if ok else "", why)

    def check(self, iid: str, memo: str, why: str = "") -> tuple[bool, str]:
        """워커가 무엇이라 하든 장부의 확인을 돌린다. 끊긴 워커의 결과도 통과하면 통과다."""
        it = goal.get(self.g(), iid)
        if it.get("look"):
            ok, msg = self.look(it, memo)
        else:
            ok, msg = goal.do_check(self.path, iid, memo=memo)
        self.crew.log("piece_check", item=iid, ok=ok, detail=msg[:300])
        print(f"{'✓' if ok else '✗'} {iid} {it.get('title') or it.get('bar')}" + (f" ({why})" if why else ""), file=sys.stderr, flush=True)
        return ok, msg

    def look(self, it: dict[str, Any], memo: str = "") -> tuple[bool, str]:
        since = goal.changed_at(self.g()) if it["id"].startswith("C") else it.get("started", 0)
        files = [f for f in sorted(self.shots.glob("*")) if f.is_file() and f.stat().st_size and f.stat().st_mtime >= since] if self.shots.is_dir() else []
        if not files:
            r = {"ok": False, "tail": f"볼 파일이 없다. {self.shots} 에 화면이나 출력을 새로 저장해야 한다", "at": goal.now()}
        else:
            got = self.ask("look", ask_look(self.g(), it, files), lambda r: {"pass": bool(r["pass"]), "saw": str(r["saw"])})
            try:
                r = goal.evidence(it, got["saw"], [str(f) for f in files], since) if got["pass"] else {"ok": False, "tail": got["saw"], "at": goal.now()}
            except goal.Refuse as e:
                r = {"ok": False, "tail": str(e), "at": goal.now()}
        return self.edit(goal.check, it["id"], r, None, memo)

    def unstick(self, p: dict[str, Any]) -> None:
        """세 번 떨어졌거나 시간을 두 번 넘긴 조각: 나누고, 못 나누면 방법을 바꾸고, 그것도 다 쓰면 사용자에게 묻는다."""
        self.late.pop(p["id"], None)
        why = next((t["tail"] for t in reversed(p["tries"]) if t.get("tail")), "시간 안에 끝나지 않았다")
        try:
            self.ask("split", ask_split(self.g(), p, why), lambda r: self.edit(goal.split, p["id"], r["pieces"] if isinstance(r, dict) else r))
            self.crew.log("split", piece=p["id"])
            return
        except goal.Refuse:
            pass
        n = sum(1 for t in p["tries"] if t.get("approach") and not t.get("auto"))
        try:
            self.edit(goal.retry, p["id"], f"{n + 1}번째 다른 방법: 앞서 쓴 구조를 버리고 가장 단순한 방법으로 통과 조건만 먼저 만족시킨다")
        except goal.Refuse:
            self.edit(lambda g: (goal.get(g, p["id"]).update(state="blocked", ask=f"여러 방법으로 떨어졌다. 어떻게 할까요? 마지막 결과: {why[-300:]}"), goal.note(g, "block", p["id"])))

    def review(self) -> None:
        """원문만 아는 리뷰어가 사본에서 직접 돌려 본다. 원본은 건드리지 못한다."""
        # 첫 바퀴는 새 세션과 다른 회사 모델이 함께 본다. 그 뒤로는 새 세션 하나, 안 되면 다른 회사 모델.
        got, first = 0, not self.g()["reviews"]
        asm = self.crew.assemble or DEFAULT_ASSEMBLE_SCRIPT
        for other in (False, True, False) if asm.is_file() else (False, False):
            if got and not (first and other):
                continue
            prompt, copy = goal.hand_out(self.path)
            try:
                ok, text, _ = self.crew.send("review", prompt, mode="write" if copy else "read-only", workspace=copy or self.cfg.workspace, other_family=other)
                if ok:
                    msg = self.edit(goal.take_review, "다른 회사 모델" if other else f"{self.cfg.model} 새 세션", text, goal.packets(self.path))
                    self.crew.log("review", other_family=other, result=msg[:300])
                    got += 1
            except goal.Refuse as e:
                self.crew.log("review_refused", why=str(e)[:200])
            finally:
                if copy:
                    goal.drop_copy(copy)
        if not got:
            raise Halt("worker_unavailable", "리뷰어에게서 쓸 수 있는 답을 받지 못했다")

    def look_criteria(self) -> None:
        """눈으로 볼 판정: 마지막 변경 뒤의 화면을 새로 만들고, 만들지 않은 쪽이 본다."""
        g = self.g()
        for c in [c for c in g["criteria"] if c.get("look") and c["state"] != "dropped" and (c["state"] != "pass" or c.get("seen_at", 0) < goal.changed_at(g))]:
            self.shots.mkdir(exist_ok=True)
            self.crew.send(c["id"], f"결과물을 실제로 열어 볼 파일을 만든다. 결과물은 고치지 않는다.\n[볼 것] {c['look']}\n[폴더] {self.cfg.workspace}\n"
                           f"화면은 png, 명령 출력은 txt 로 {self.shots} 에 {c['id']} 로 시작하는 이름으로 저장한다.", mode="write")
            self.check(c["id"], "")

    def go(self) -> str:
        """끝날 때까지 돈다. 멈출 일이 생기면 Halt."""
        while True:
            g = self.g()
            todo = goal.ready(g)
            if todo:
                self.do_piece(todo[0])
            elif goal.left(g):
                raise Halt("blocked", "사용자가 정해야 하는 조각만 남았다: " + " / ".join(f"{p['id']} {p['ask']}" for p in goal.waiting(g)))
            elif not goal.reviewed(g):
                self.review()
            else:
                self.look_criteria()
                ok, text = goal.finish(self.path)
                if ok:
                    return text
                if not goal.ready(self.g()):             # 다시 열린 조각이 없으면 판정이 떨어진 것이다
                    rounds = sum(1 for x in self.g()["log"] if x[1] == "add")
                    if rounds >= 3:
                        raise Halt("blocked", "메울 조각을 세 번 더했는데도 판정이 떨어진다:\n" + text)
                    self.ask("fill", ask_fill(self.g(), text), lambda r: self.edit(goal.extend, r if isinstance(r, dict) else {"pieces": r}))


born = goal.born


def reap(keep: Path) -> bool:
    """앞의 실행기가 강제로 죽어 홀로 남은 워커를 끝낸다. 새 워커와 같은 파일을 만지지 않게."""
    pid = keep / "worker.pid"
    try:
        old = json.loads(pid.read_text(encoding="utf-8"))
        if not old["born"] or born(old["pid"]) != old["born"]:     # 번호가 다른 프로세스에 다시 쓰였으면 건드리지 않는다
            return False
        goal.end_pid(old["pid"])
        return True
    except (OSError, ValueError, KeyError, TypeError) as e:
        return isinstance(e, ProcessLookupError)
    finally:
        pid.unlink(missing_ok=True)


def open_ledger(cfg: HyperGoalConfig) -> Path | None:
    """이 폴더에서 같은 말로 시작해 아직 끝나지 않은 장부."""
    for p in sorted(cfg.workspace.glob(".hyper-goal/*/goal.json"), reverse=True):
        try:
            g = goal.read(p)
        except (OSError, ValueError):
            continue
        if g["status"] != "done" and goal.squash(g["raw"]) == goal.squash(cfg.goal):
            return p
    return None


def make_plan(cfg: HyperGoalConfig, crew: Crew) -> Path:
    def take(plan: dict[str, Any]) -> Path:
        if cfg.verify_cmd:
            n = len(plan["criteria"]) + 1
            plan["criteria"].append({"raised": True, "bar": "맡긴 사람이 준 확인 명령이 통과한다", "run": cfg.verify_cmd})
            plan["pieces"][-1].setdefault("covers", []).append(f"C{n}")
        return goal.create(cfg.goal, plan, cfg.workspace, owner="")

    return Driver(cfg, crew, crew.root / "none").ask("plan", plan_prompt(cfg), take)


def run_hyper_goal_loop(cfg: HyperGoalConfig, *, assemble_script: Path | None = None) -> HyperGoalRunResult:
    """장부를 열거나 이어서 끝까지 돌린다."""
    t0 = time.monotonic()
    trace = f"hg-{uuid.uuid4().hex[:12]}"
    domain = detect_domain(cfg.goal) if cfg.domain == "auto" else cfg.domain

    def result(status: str, error: str | None = None, **kw: Any) -> HyperGoalRunResult:
        base: dict[str, Any] = {"steps_executed": 0, "compiled_prompt": "", "validation": {}, "spawn_command": [], "verification_passed": False}
        _emit_audit_event(cfg.audit_log, trace, "finished", {"status": status, "error": error, "steps": kw.get("steps_executed", 0)})
        return HyperGoalRunResult(trace_id=trace, status=status, domain=domain, dry_run=cfg.dry_run, max_steps=cfg.max_steps,
                                  audit_log_path=str(cfg.audit_log) if cfg.audit_log else None, duration_ms=round((time.monotonic() - t0) * 1000), error=error, **{**base, **kw})

    errors = cfg.validate()
    if errors:
        return result("invalid_config", "; ".join(errors), validation={"ok": False, "missing": errors})
    compiled = compile_goal(cfg.goal, domain=domain, brownfield=cfg.brownfield, entry_hint=cfg.entry)
    val = validate_prompt(compiled)
    _emit_audit_event(cfg.audit_log, trace, "compiled", {"domain": domain, "dry_run": cfg.dry_run, "validation_ok": val["ok"], "max_steps": cfg.max_steps})
    root = cfg.workspace / ".hyper-goal" / "runs" / trace
    if cfg.dry_run:
        return result("dry_run_ready", compiled_prompt=compiled, validation=val, verification_passed=bool(val["ok"]),
                      spawn_command=build_spawn_command(cfg, root / "prompt.md", root / "out", assemble_script))
    if not cfg.workspace.is_dir():
        return result("failed", f"workspace directory does not exist: {cfg.workspace}", compiled_prompt=compiled, validation=val)

    root.mkdir(parents=True)
    keep = cfg.workspace / ".hyper-goal"
    if not (keep / ".gitignore").exists():
        (keep / ".gitignore").write_text("*\n", encoding="utf-8")
    crew = Crew(cfg, trace, root, assemble_script)
    path, status, error, text = None, "failed", None, ""
    with goal.hold(keep / "runner.lock", wait=False) as got:
        if not got:
            return result("failed", "이 폴더에서 다른 실행기가 돌고 있다", compiled_prompt=compiled, validation=val)
        if reap(keep):
            crew.log("orphan_worker_stopped")
        try:
            path = open_ledger(cfg)
            if path:
                with goal.opened(path) as g:
                    g["status"] = "active"
                    goal.note(g, "resume", trace)
                crew.log("resumed", ledger=str(path))
            else:
                path = make_plan(cfg, crew)
                crew.log("planned", ledger=str(path))
            print(goal.picture(goal.read(path)), file=sys.stderr, flush=True)
            text = Driver(cfg, crew, path).go()
            status = "completed"
        except Halt as e:
            status, error = e.status, str(e)
        except goal.Refuse as e:
            status, error = "failed", str(e)
    g = goal.read(path) if path else {"pieces": []}
    live = [p for p in g["pieces"] if p["state"] != "dropped"]
    return result(status, error, steps_executed=crew.steps, compiled_prompt=compiled, validation=val, spawn_command=crew.last_cmd, verification_passed=status == "completed",
                  ledger=str(path.parent) if path else None, pieces_done=sum(p["state"] == "done" for p in live), pieces_total=len(live),
                  report=text or (goal.board(g) if path else ""), cost_usd=round(crew.cost, 4))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--goal", required=True, help="사용자가 한 말 그대로. 같은 말로 다시 부르면 남은 조각부터 잇는다")
    parser.add_argument("--workspace", default=".", help="작업 폴더")
    parser.add_argument("--domain", default="auto", choices=("auto", *DOMAIN_PRESETS.keys()))
    parser.add_argument("--brownfield", action="store_true", help="기존 코드의 구조와 정책을 따른다")
    parser.add_argument("--entry", default="index.html", help="새로 만들 때 여는 파일")
    parser.add_argument("--backend", default=os.environ.get("HYPER_GOAL_BACKEND", "claude"))
    parser.add_argument("--model", default=os.environ.get("HYPER_GOAL_MODEL", "opus"))
    parser.add_argument("--effort", default="high", choices=("low", "medium", "high", "xhigh"))
    parser.add_argument("--timeout", type=int, default=int(os.environ.get("HYPER_GOAL_TIMEOUT_SEC", "1800")), help="워커 하나의 시간 한도(초)")
    parser.add_argument("--max-steps", type=int, default=int(os.environ.get("HYPER_GOAL_MAX_STEPS", "60")), help="이번 실행에서 띄울 워커 수의 한도")
    parser.add_argument("--budget", type=float, default=None, help="이번 실행 전체의 비용 한도(USD, claude)")
    parser.add_argument("--verify-cmd", default=None, help="반드시 통과해야 하는 확인 명령. 판정으로 들어간다")
    parser.add_argument("--audit-log", default=None, help="JSONL 기록 경로")
    parser.add_argument("--dry-run", action="store_true", help="워커를 띄우지 않고 목표 문장과 명령만 본다")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    ws = Path(args.workspace).expanduser().resolve()
    audit = Path(args.audit_log).expanduser().resolve() if args.audit_log else ws / ".hyper-goal" / "audit.log"
    cfg = HyperGoalConfig(goal=args.goal, workspace=ws, domain=args.domain, brownfield=args.brownfield, entry=args.entry, backend=args.backend, model=args.model,
                          effort=args.effort, timeout_sec=args.timeout, max_steps=args.max_steps, max_budget_usd=args.budget, dry_run=args.dry_run, verify_cmd=args.verify_cmd, audit_log=audit)
    res = run_hyper_goal_loop(cfg)
    print(json.dumps(res.to_dict(), ensure_ascii=False, indent=2))
    return 0 if res.status in ("completed", "dry_run_ready") else 1 if res.status in ("failed", "invalid_config") else 3


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):                  # Windows 는 파이프로 나갈 때 cp949 로 쓴다
        if _s:
            _s.reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(main())
