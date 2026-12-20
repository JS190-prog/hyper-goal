#!/usr/bin/env python3
"""hyper-goal 장부 — 큰 목표를 판정(C)과 조각(P)으로 나누고, 확인을 통과한 것만 끝난 것으로 적는다.

  goal.py plan --goal "사용자 원문" [파일|-]     판정과 조각을 받아 장부를 만든다 (형식: plan --example)
  goal.py next                                  지금 할 조각과 남은 것
  goal.py start P3                              조각을 연다. 확인이 지금은 떨어지는지 먼저 본다
  goal.py check P3 [--note "만든 파일·실행법"]   확인 명령을 이 스크립트가 직접 돌린다
  goal.py check C2 --saw "본 것" --file a.png     눈으로 보는 확인
  goal.py retry P3 --approach "바꿔 쓸 방법"
  goal.py split P3 [파일|-]                     막힌 조각을 더 잘게 나눈다
  goal.py add [파일|-]                          새로 드러난 조각·판정을 더한다
  goal.py block P4 --ask "물을 것"  ·  open P4   사용자만 정할 수 있는 조각을 세워 둔다
  goal.py drop P5 --why "…"  ·  drop C3 --user "사용자가 빼라고 한 말"
  goal.py review [--by 누구 파일|-]              원문만 아는 눈과 대조한다 (인자가 없으면 리뷰어에게 줄 글을 낸다)
  goal.py finish                                모든 확인을 처음부터 다시 돌린다. 전부 통과해야 끝이다
  goal.py pause --user "…"  ·  resume  ·  status [--json]
  goal.py hook                                  Claude Code Stop 훅

종료 코드: 0 통과 · 1 떨어짐/아직 남음 · 2 받지 않음(이유를 적는다). 장부는 <작업 폴더>/.hyper-goal/<id>/goal.json.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:                                      # Windows: msvcrt 로 잠그고 Job 으로 끈다
    fcntl = None
    import ctypes
    import msvcrt
    from ctypes import wintypes

FAILS_MAX = 3                                            # 같은 방법으로 떨어질 수 있는 횟수
REVIEWS_MAX = 3
PIECES_MAX = 80
DEPTH_MAX = 3
IDLE_BLOCKS = 3                                          # 장부에 아무 변화 없이 되돌릴 수 있는 횟수
TRIED_MIN = 3                                            # 리뷰어가 직접 해 봐야 하는 최소 횟수
TREE_MAX = 20_000                                        # 이보다 소스가 많은 폴더는 바뀐 파일을 살피지 않는다
SOURCE = set(".py .js .mjs .cjs .ts .tsx .jsx .vue .svelte .css .scss .html .htm .md .mdx .tex .svg .swift .kt .java .go .rs .c .h .cc .cpp .m .cs .rb .php .sh .sql .lua .dart .ex".split())
SKIP_DIRS = {"node_modules", "__pycache__", "venv", "dist", "build", "out", "target", "coverage", "vendor", "Pods", "DerivedData"}
COPY_LIMIT = 500_000_000                                 # 리뷰어에게 줄 사본의 크기 한도
CHECK_TIMEOUT = 900
PROBE_TIMEOUT = 120
CLOSED = {"done", "dropped"}

# ---------- 프로세스와 잠금 ----------
# POSIX 는 프로세스 그룹(start_new_session · killpg)과 flock 을 쓴다. Windows 에는 둘 다 없다.
# 그래서 확인 명령과 워커를 일시정지 상태로 띄워 kill-on-close Job 에 넣은 뒤 재개하고(부모가 먼저
# 끝나도 자손이 Job 에 남는다), 끌 때는 Job 을 통째로 끝낸다. 잠금은 msvcrt 로 한다.

WINDOWS = os.name == "nt"

if WINDOWS:
    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _ntdll = ctypes.WinDLL("ntdll")
    _H, _P = wintypes.HANDLE, ctypes.c_void_p
    for _f, _args, _res in (("CreateJobObjectW", (_P, wintypes.LPCWSTR), _H),
                            ("SetInformationJobObject", (_H, ctypes.c_int, _P, wintypes.DWORD), wintypes.BOOL),
                            ("AssignProcessToJobObject", (_H, _H), wintypes.BOOL),
                            ("TerminateJobObject", (_H, wintypes.UINT), wintypes.BOOL),
                            ("CloseHandle", (_H,), wintypes.BOOL),
                            ("OpenProcess", (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD), _H),
                            ("GetExitCodeProcess", (_H, ctypes.POINTER(wintypes.DWORD)), wintypes.BOOL),
                            ("GetProcessTimes", (_H, *[ctypes.POINTER(wintypes.FILETIME)] * 4), wintypes.BOOL)):
        getattr(_k32, _f).argtypes, getattr(_k32, _f).restype = _args, _res
    _ntdll.NtResumeProcess.argtypes, _ntdll.NtResumeProcess.restype = (_H,), ctypes.c_long

    class _JobLimits(ctypes.Structure):                  # JOBOBJECT_EXTENDED_LIMIT_INFORMATION
        _fields_ = [("user_time", ctypes.c_int64), ("job_time", ctypes.c_int64), ("flags", wintypes.DWORD),
                    ("min_ws", ctypes.c_size_t), ("max_ws", ctypes.c_size_t), ("active", wintypes.DWORD),
                    ("affinity", ctypes.c_size_t), ("priority", wintypes.DWORD), ("scheduling", wintypes.DWORD),
                    ("io", ctypes.c_uint64 * 6), ("proc_mem", ctypes.c_size_t), ("job_mem", ctypes.c_size_t),
                    ("peak_proc_mem", ctypes.c_size_t), ("peak_job_mem", ctypes.c_size_t)]


def bash() -> str:
    """확인 명령을 돌릴 bash. Windows 에서 이름만 주면 PATH 보다 먼저 System32 의 WSL bash 가 잡힌다."""
    if not WINDOWS:
        return "bash"
    if os.environ.get("HYPER_GOAL_BASH"):
        return os.environ["HYPER_GOAL_BASH"]
    git = shutil.which("git")
    roots = list(Path(git).resolve().parents)[:3] if git else []
    roots += [Path(os.environ[v]) / sub for v, sub in (("ProgramFiles", "Git"), ("ProgramW6432", "Git"), ("LOCALAPPDATA", "Programs/Git")) if os.environ.get(v)]
    for r in roots:
        for c in (r / "bin" / "bash.exe", r / "usr" / "bin" / "bash.exe"):
            if c.is_file():
                return str(c)
    raise Refuse("Git Bash(bash.exe)를 찾지 못했다. HYPER_GOAL_BASH 에 경로를 적는다(System32 의 WSL bash 는 쓰지 않는다)")


def spawn(cmd: list[str], **kw: Any) -> subprocess.Popen:
    """자손까지 한 번에 끌 수 있게 띄운다."""
    if not WINDOWS:
        return subprocess.Popen(cmd, start_new_session=True, **kw)
    p = subprocess.Popen(cmd, creationflags=0x4 | 0x08000000, **kw)    # CREATE_SUSPENDED | CREATE_NO_WINDOW
    handle = wintypes.HANDLE(int(p._handle))
    try:
        job = _k32.CreateJobObjectW(None, None)
        limits = _JobLimits(flags=0x2000)                # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if job and not (_k32.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits))
                        and _k32.AssignProcessToJobObject(job, handle)):
            _k32.CloseHandle(job)
            job = None
        p.job = job                                      # 없으면 끌 때 taskkill 로 나무를 끈다
    finally:
        if _ntdll.NtResumeProcess(handle) != 0:
            p.kill()
            raise OSError(f"띄운 프로세스를 재개하지 못했다: {cmd[0]}")
    return p


def kill_tree(p: subprocess.Popen) -> None:
    """프로세스와 그 자손을 모두 끈다."""
    if not WINDOWS:
        with contextlib.suppress(OSError):
            os.killpg(p.pid, signal.SIGKILL)
        return
    job, p.job = getattr(p, "job", None), None
    if job:
        _k32.TerminateJobObject(job, 1)
        _k32.CloseHandle(job)
    elif p.poll() is None:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], capture_output=True)


def end_pid(pid: int) -> None:
    """번호로만 아는 프로세스 무리를 끈다. 없으면 ProcessLookupError."""
    if WINDOWS:
        if not born(pid):
            raise ProcessLookupError(pid)
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True)
        return
    os.killpg(pid, signal.SIGTERM)
    for _ in range(50):
        time.sleep(0.1)
        os.killpg(pid, 0)
    os.killpg(pid, signal.SIGKILL)


def born(pid: int) -> str:
    """프로세스가 태어난 때. 살아 있지 않으면 빈 글. 같은 번호를 다시 쓴 다른 프로세스와 가린다."""
    if not WINDOWS:
        try:
            return subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
        except OSError:
            return ""
    h = _k32.OpenProcess(0x1000, False, pid)             # PROCESS_QUERY_LIMITED_INFORMATION. os.kill 은 Windows 에서 프로세스를 죽인다
    if not h:
        return ""
    try:
        code, times = wintypes.DWORD(), [wintypes.FILETIME() for _ in range(4)]
        if not _k32.GetExitCodeProcess(h, ctypes.byref(code)) or code.value != 259:     # STILL_ACTIVE
            return ""
        if not _k32.GetProcessTimes(h, *(ctypes.byref(t) for t in times)):
            return ""
        return str(times[0].dwHighDateTime << 32 | times[0].dwLowDateTime)
    finally:
        _k32.CloseHandle(h)


def _lock(lk: Any, wait: bool) -> bool:
    if fcntl:
        if wait:
            fcntl.flock(lk, fcntl.LOCK_EX)
            return True
        try:
            fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False
    lk.seek(0)
    while True:
        try:
            msvcrt.locking(lk.fileno(), msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            if not wait:
                return False
            time.sleep(0.05)


@contextlib.contextmanager
def hold(path: Path, wait: bool = True):
    """파일을 잠근다. wait=False 이면 다른 쪽이 쥐고 있을 때 False 를 낸다."""
    with open(path, "a", encoding="utf-8") as lk:
        got = _lock(lk, wait)
        try:
            yield got
        finally:
            if got and not fcntl:
                lk.seek(0)
                with contextlib.suppress(OSError):
                    msvcrt.locking(lk.fileno(), msvcrt.LK_UNLCK, 1)

EXAMPLE = {
    "aim": "한두 문장. 이 결과물이 어느 수준이어야 하는지",
    "criteria": [
        {"said": "사용자 원문에서 그대로 옮긴 말", "bar": "그 말이 이뤄졌을 때 밖에서 보이는 결과", "run": "그 결과를 실제로 시험하는 명령"},
        {"said": "사용자 원문의 다른 말", "bar": "눈으로 봐야 아는 결과", "look": "무엇을 열어 무엇과 견줘 보는지"},
        {"raised": True, "bar": "원문에는 없지만 최고 수준이면 당연한 결과", "run": "…"},
    ],
    "pieces": [
        {"title": "처음부터 끝까지 한 번 관통하는 가장 얇은 골격", "covers": ["C1"], "run": "사용자 경로를 끝까지 한 번 도는 명령"},
        {"title": "다음 조각", "covers": ["C1", "C2"], "needs": ["P1"], "run": "…"},
    ],
    "aside": ["원문에 있지만 요구가 아닌 말(배경, 인사). 없으면 이 줄을 뺀다"],
}


class Refuse(Exception):
    """받지 않는 요청. 이유를 그대로 보여 준다."""


def now() -> float:
    return time.time()


def clock(t: float) -> str:
    return dt.datetime.fromtimestamp(t).strftime("%m-%d %H:%M")


def squash(s: str) -> str:
    return re.sub(r"\s+", "", s or "")


# ---------- 저장 ----------

def state_home() -> Path:
    return Path(os.path.expanduser(os.environ.get("HYPER_GOAL_STATE_DIR") or "~/.local/share/hyper-goal"))


def session_id() -> str:
    return re.sub(r"[^\w-]", "", os.environ.get("HYPER_GOAL_SESSION") or os.environ.get("CLAUDE_CODE_SESSION_ID") or "")


def attach(path: Path, sid: str) -> None:
    if sid:
        link = state_home() / "sessions" / sid
        link.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        link.write_text(str(path), encoding="utf-8")


def attached(sid: str) -> Path | None:
    try:
        p = Path((state_home() / "sessions" / sid).read_text(encoding="utf-8").strip()) if sid else None
    except OSError:
        return None
    return p if p and p.is_file() else None


def read(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError as e:
        raise Refuse(f"장부가 깨져 읽지 못한다: {path} ({e})") from e


def find(at: str | None = None, cwd: Path | None = None) -> Path:
    """이 세션의 장부 → 없으면 지금 폴더에서 위로 올라가며 찾은 하나뿐인 장부."""
    at = at or os.environ.get("HYPER_GOAL_AT")
    if at:
        p = Path(at).expanduser().resolve()
        p = p if p.name == "goal.json" else p / "goal.json"
        if not p.is_file():
            raise Refuse(f"장부가 없다: {p}")
        return p
    mine = attached(session_id())
    if mine and read(mine)["status"] != "done":
        return mine
    here = (cwd or Path.cwd()).resolve()
    for d in (here, *here.parents):
        live = [p for p in sorted(d.glob(".hyper-goal/*/goal.json")) if read(p)["status"] != "done"]
        if len(live) == 1:
            return live[0]
        if live:
            raise Refuse("끝나지 않은 목표가 여럿이다. --at 으로 고른다:\n" + "\n".join(f"  {p.parent} — {read(p)['raw'][:70]}" for p in live))
    if mine:
        return mine
    raise Refuse("이 폴더에 열린 목표가 없다. plan 으로 시작한다(형식: plan --example)")


def tree(root: Path) -> dict[str, str] | None:
    """사람이 고치는 소스와 문서의 내용 지문. 파일이 너무 많으면 None."""
    out: dict[str, str] = {}
    for d, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if not x.startswith(".") and x not in SKIP_DIRS]
        for f in files:
            if os.path.splitext(f)[1].lower() in SOURCE:
                p = os.path.join(d, f)
                with contextlib.suppress(OSError):
                    if os.path.getsize(p) < 2_000_000:
                        out[os.path.relpath(p, root)] = hashlib.sha1(Path(p).read_bytes()).hexdigest()
                if len(out) > TREE_MAX:
                    return None
    return out


def sense(path: Path, g: dict[str, Any], own: bool = False) -> dict[str, Any]:
    """있던 소스가 바뀌거나 사라졌으면 그때를 적는다. own 은 확인 명령이 스스로 쓴 것이라 세지 않는다."""
    side, seen = path.with_name("tree.json"), tree(Path(g["workspace"]))
    old: dict[str, Any] = {}
    with contextlib.suppress(OSError, ValueError):
        old = json.loads(side.read_text(encoding="utf-8"))
    at = old.get("at", 0)
    if seen is not None:
        if old and not own:
            for rel, sha in old["files"].items():
                if seen.get(rel) != sha:
                    with contextlib.suppress(OSError):
                        t = (Path(g["workspace"]) / rel).stat().st_mtime
                        at = max(at, t if t > old["when"] else now())
                    if rel not in seen:
                        at = now()
        if old.get("files") != seen or old.get("at") != at:
            tmp = side.with_name(f".tree.{os.getpid()}")
            tmp.write_text(json.dumps({"at": at, "when": now(), "files": seen}), encoding="utf-8")
            os.replace(tmp, side)
    g["touched_at"] = at
    return g


def load(path: Path) -> dict[str, Any]:
    return sense(path, read(path))


@contextlib.contextmanager
def opened(path: Path):
    """잠그고 읽고, 블록이 예외 없이 끝나면 저장한다."""
    with hold(path.with_name("lock")):
        g = load(path)
        yield g
        if g["status"] == "done" and left(g):            # 끝난 목표에 새 일이 생기면 다시 연다
            g["status"] = "active"
        save(path, g)


def save(path: Path, g: dict[str, Any]) -> None:
    g["updated"] = now()
    tmp = path.with_name(f".goal.{os.getpid()}")
    tmp.write_text(json.dumps(g, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def note(g: dict[str, Any], event: str, who: str = "", text: str = "") -> None:
    g["log"].append([round(now(), 1), event, who, text[:600]])


# ---------- 확인 명령 ----------

PEEK = {"true", ":", "echo", "printf", "ls", "test", "[", "[[", "cat", "stat", "wc", "pwd", "cd", "mkdir", "touch", "head", "tail", "find", "sleep", "exit", "file", "du", "mktemp", "rm", "cp", "mv", "set", "export"}
CODE_FILE = re.compile(r"\.(?:py|m?js|cjs|tsx?|jsx|vue|svelte|s?css|swift|kt|java|go|rs|c|cc|cpp|cs|rb|php|sh|lua|dart)\b")
BUILD = re.compile(r"\bpy_compile\b|\bcompileall\b|\b(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?(?:build|compile|lint|format|typecheck|type-check|ci|install|i)\b|\btsc\b|\beslint\b|\bruff\b|\bmypy\b|\bpip3?\s+install\b|\bcargo\s+(?:build|check|clippy|fmt)\b|\bgo\s+(?:build|vet)\b|\bswift\s+build\b|\b(?:node|bash|sh|ruby|php)\s+(?:--check|-n|-c|-l)\s+\S+\.\w+")
BUILD_GOAL = re.compile(r"빌드|컴파일|타입|린트|문법|설치|build|compile|type|lint|install", re.I)
NO_TESTS = re.compile(r"\b(?:ran|executed|running|found) 0 tests?\b|\b0 (?:passing|passed|examples|specs)\b|\b0 tests? (?:passed|ran|run|executed|found|completed)\b|\bcollected 0 items\b"
                      r"|\bno tests? (?:ran|found|to run|files)\b|(?<!failed )(?<!failing )(?<!skipped )\btests:?\s+0\b", re.I)
SOME_TESTS = re.compile(r"\b(?:ran|executed|running|collected|found) [1-9]\d*\b|\b[1-9]\d* (?:tests? )?(?:passed|passing|pass|examples?|specs?)\b|\bpass(?:ed|ing)?:? [1-9]\d*\b|\btests:?\s+[1-9]", re.I)


def hollow(cmd: str, about: str = "") -> str | None:
    """아무것도 재지 않는 확인 명령이면 이유를 돌려준다. 흔한 것만 잡는다."""
    c = (cmd or "").strip()
    if not c:
        return "명령이 비었다"
    if re.search(r"\|\|\s*(?:true|:|echo\b[^|&;]*|exit 0)\s*;?\s*$", c) or re.search(r"\bset \+e\b|;\s*exit 0\s*$", c):
        return "실패해도 통과로 끝난다"
    inner = []
    while m := re.search(r"\$\(([^()]*)\)|`([^`]*)`", c):     # 안쪽 명령도 본다
        inner.append(m[1] or m[2] or "")
        c = c[:m.start()] + "_" + c[m.end():]
    if "$(" in c:
        return None
    parts = []
    for part in re.split(r"&&|\|\||[;|&\n]", "\n".join([c, *inner])):
        w = re.sub(r"^\s*(?:!\s*)?(?:\w+=\S*(?:\s+|$))*", "", part).split()
        if w:
            parts.append((w[0].rsplit("/", 1)[-1], part))
    kinds = {"peek" if w in PEEK else "source" if w in ("grep", "rg") and CODE_FILE.search(part) else "build" if BUILD.search(part) else "real" for w, part in parts}
    if not kinds or "real" in kinds:
        return None
    if "source" in kinds:
        return "소스에 글자가 있는지만 본다. 그 코드가 하는 일을 실제로 돌려 본다"
    if "build" in kinds:
        return None if BUILD_GOAL.search(about) else "빌드나 문법만 본다. 빌드한 것을 실제로 돌려 보는 명령이어야 한다"
    return "파일이 있는지만 보거나 항상 통과한다. 결과물을 실제로 돌려 보는 명령이어야 한다"


def run(cmd: str, cwd: str | Path, timeout: float = CHECK_TIMEOUT) -> dict[str, Any]:
    t0 = now()
    sh = bash()
    with tempfile.TemporaryFile() as log:                # 파이프로 받으면 뒤에 남은 프로세스가 닫을 때까지 기다리게 된다
        try:
            p = spawn([sh, "-eo", "pipefail", "-c", cmd], cwd=str(cwd), stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
        except OSError as e:
            return {"ok": False, "code": None, "secs": 0, "tail": str(e), "at": t0}
        try:
            code = p.wait(timeout)
        except subprocess.TimeoutExpired:
            code = None
        kill_tree(p)                                     # 통과해도 끈다. 남은 서버에 다음 확인이 붙으면 죽은 결과물도 통과한다
        p.wait()
        log.seek(0)
        out = log.read().decode("utf-8", "replace")
    if code is None:
        out += f"\n[{timeout:.0f}초를 넘겨 끊었다]"
    ok = code == 0
    if ok and NO_TESTS.search(out) and not SOME_TESTS.search(out):
        ok, out = False, out + "\n[종료 코드는 0이지만 실행된 테스트가 0개다]"
    if not ok and not out.strip():
        out = f"[출력 없이 종료 코드 {code}" + ("로 끝났다. 파이프 앞쪽 명령이 실패해도 떨어진다 — 실패가 정상인 명령은 out=$(명령 2>&1 || true) 로 받아서 본다]" if "|" in cmd else "로 끝났다]")
    return {"ok": ok, "code": code, "secs": round(now() - t0, 1), "tail": out.strip()[-1500:], "at": t0}


def run_item(g: dict[str, Any], it: dict[str, Any], limit: float | None = None) -> dict[str, Any]:
    t = float(it.get("timeout") or CHECK_TIMEOUT)
    return run(it["run"], Path(g["workspace"]) / (it.get("cwd") or "."), min(t, limit) if limit else t)


# ---------- 계획 ----------

def items(g: dict[str, Any]) -> list[dict[str, Any]]:
    return g["criteria"] + g["pieces"]


def get(g: dict[str, Any], iid: str) -> dict[str, Any]:
    for it in items(g):
        if it["id"].lower() == (iid or "").lower():
            return it
    raise Refuse(f"{iid} 가 없다. 있는 것: " + ", ".join(i["id"] for i in items(g)))


def make(src: dict[str, Any], iid: str) -> dict[str, Any]:
    keys = ("said", "raised", "bar", "title", "covers", "needs", "run", "look", "cwd", "timeout", "from", "parent")
    odd = [k for k in ("said", "bar", "title", "run", "look", "cwd") if not isinstance(src.get(k) or "", str)] + [k for k in ("covers", "needs") if not isinstance(src.get(k) or [], list)]
    if odd:
        raise Refuse(f"{iid}: {', '.join(odd)} 의 모양이 다르다(형식: plan --example)")
    return {"id": iid, **{k: src[k] for k in keys if src.get(k)}, "state": "todo", "tries": []}


ASKING = re.compile(r"^(?:을|를|은|는|이|가|도|의|에|에서|에게|으로|로|와|과|랑|이랑|하고|하는|하면|해서|하며|되고|되는|되게|돼야|되어야|해야|있는|있게|있고|있어야|그리고|또|및|좀|꼭|것|거|수)*"
                    r"(?:(?:만들|해|내|써|고쳐|바꿔|바꾸|추가|개선|정리|알려|보여)\S{0,4}(?:줘|주세요|줄래|라)|해|해요|함|한다|줘|주세요)?$")


def unquoted(g: dict[str, Any]) -> list[str]:
    """원문에서 어느 판정에도, 요구가 아닌 말(aside)에도 들어가지 않은 말."""
    chars = list(g["raw"])
    for said in [c["said"] for c in g["criteria"] if c.get("said")] + g.get("aside", []):
        for m in re.finditer(r"\s*".join(re.escape(ch) for ch in squash(said)), g["raw"]):
            chars[m.start():m.end()] = "\0" * (m.end() - m.start())
    rest = re.sub("\0+", "\0", "".join(chars))
    out = []
    for part in re.split(r"[\n,!?]+|\.(?=\s|$)", rest):
        bits = [b.strip() for b in part.split("\0")]
        # 통째로 빠진 마디는 짧아도 알린다. 옮기고 남은 부스러기는 토씨와 "만들어줘" 같은 말끝을 뺀다
        out += [b for b in bits if len(squash(b)) >= 2 and not (len(bits) > 1 and ASKING.match(squash(b)))]
    return out


def lint(g: dict[str, Any]) -> None:
    bad: list[str] = []
    cs = {c["id"] for c in g["criteria"] if c["state"] != "dropped"}
    ps = {p["id"]: p for p in g["pieces"]}
    raw = squash(g["raw"])
    if not any(c.get("said") for c in g["criteria"]):
        bad.append("사용자 원문을 옮긴 판정이 하나도 없다")
    for c in g["criteria"]:
        if not c.get("bar"):
            bad.append(f"{c['id']}: bar(밖에서 보이는 결과)가 없다")
        if c.get("said") and squash(c["said"]) not in raw:
            bad.append(f"{c['id']}: said 는 원문에 있는 말 그대로여야 한다 — \"{c['said'][:50]}\"")
        if not c.get("said") and not c.get("raised"):
            bad.append(f"{c['id']}: 원문에서 온 판정이면 said, 스스로 올린 기준이면 raised: true 를 적는다")
        if c["state"] != "dropped" and not any(c["id"] in p.get("covers", []) and p["state"] != "dropped" for p in g["pieces"]):
            bad.append(f"{c['id']}: 맡은 조각이 없다")
    if len(g["pieces"]) < 2:
        bad.append("조각이 하나면 나눈 것이 아니다")
    if sum(p["state"] != "dropped" and p.get("from") != "review" for p in g["pieces"]) > PIECES_MAX:
        bad.append(f"조각이 {PIECES_MAX}개를 넘는다")
    if g["pieces"] and g["pieces"][0].get("needs"):
        bad.append("P1 은 처음부터 끝까지 관통하는 골격이라 앞선 조각이 있을 수 없다")
    for it in items(g):
        if it["state"] == "dropped":
            continue
        if bool(it.get("run")) == bool(it.get("look")):
            if it.get("from") == "review" and not it.get("run"):
                continue                                 # 지적에서 온 조각은 start 때 확인을 붙인다
            bad.append(f"{it['id']}: run(명령)과 look(눈으로 볼 것) 중 하나만 적는다")
        elif it.get("run") and hollow(it["run"], f"{it.get('bar', '')} {it.get('title', '')}"):
            bad.append(f"{it['id']}: 확인이 비었다 — {hollow(it['run'])}: {it['run'][:80]}")
    for p in g["pieces"]:
        if not p.get("title"):
            bad.append(f"{p['id']}: title 이 없다")
        if not p.get("covers") and p.get("from") != "review":
            bad.append(f"{p['id']}: 어느 판정을 위한 조각인지(covers) 없다")
        bad += [f"{p['id']}: 없는 판정 {c}" for c in p.get("covers", []) if c not in {x["id"] for x in g["criteria"]}]
        bad += [f"{p['id']}: 없는 조각 {n}" for n in p.get("needs", []) if n not in ps]
    seen: dict[str, int] = {}

    def loops(pid: str) -> bool:
        if seen.get(pid) == 1:
            return True
        if seen.get(pid) == 2 or pid not in ps:
            return False
        seen[pid] = 1
        kids = [k for k, p in ps.items() if p.get("parent") == pid] if ps[pid]["state"] == "split" else []
        hit = any(loops(n) for n in ps[pid].get("needs", []) + kids)
        seen[pid] = 2
        return hit

    if any(loops(pid) for pid in ps):
        bad.append('조각의 앞뒤(needs)가 서로 물려 돈다. split 으로 나눈 조각의 needs 에는 나누는 조각의 번호가 아니라 묶음 안의 순서를 적는다: 첫째를 기다리면 "needs": ["1"]')
    if bad:
        raise Refuse("계획을 받지 않는다:\n" + "\n".join(f"  - {b}" for b in bad))


def create(raw: str, plan: dict[str, Any], workspace: Path, owner: str | None = None) -> Path:
    if len(squash(raw)) < 4:
        raise Refuse("--goal 에 사용자가 한 말을 그대로 적는다")
    lists = [plan.get(k) or [] for k in ("criteria", "pieces")] if isinstance(plan, dict) else [None]
    if not all(isinstance(x, list) and all(isinstance(i, dict) for i in x) for x in lists) or any(not isinstance(i.get("said") or "", str) for i in lists[0]):
        raise Refuse("계획의 모양이 다르다. criteria 와 pieces 는 객체의 목록이다(형식: plan --example)")
    aside = [a for a in plan.get("aside") or [] if isinstance(a, str) and squash(a)]
    if any(squash(a) not in squash(raw) for a in aside):
        raise Refuse("aside 는 원문에 있는 말 그대로여야 한다")
    gid = f"g{dt.datetime.now():%m%d-%H%M}-{uuid.uuid4().hex[:4]}"
    g = {"id": gid, "raw": raw.strip(), "aim": (plan.get("aim") or "").strip(), "workspace": str(workspace.resolve()), "status": "active",
         "session": session_id() if owner is None else owner, "created": now(), "updated": now(), "reviews": [], "log": [], "hook": {}, "aside": aside,
         "criteria": [make(c, f"C{i}") for i, c in enumerate(plan.get("criteria") or [], 1)],
         "pieces": [make(p, f"P{i}") for i, p in enumerate(plan.get("pieces") or [], 1)]}
    lint(g)
    rest = unquoted(g)
    if rest:
        raise Refuse("원문에서 어느 판정에도 들어가지 않은 말이 있다: " + " / ".join(rest) + "\n요구면 판정의 said 로 옮기고, 요구가 아닌 말(배경, 인사)이면 aside 에 그대로 적는다. aside 는 보고에 나온다")
    root = workspace.resolve() / ".hyper-goal"
    path = root / gid / "goal.json"
    path.parent.mkdir(parents=True)
    if not (root / ".gitignore").exists():
        (root / ".gitignore").write_text("*\n", encoding="utf-8")
    note(g, "plan", "", f"판정 {len(g['criteria'])} · 조각 {len(g['pieces'])}")
    save(path, g)
    attach(path, g["session"])
    return path


def extend(g: dict[str, Any], extra: dict[str, Any]) -> list[str]:
    nc = max([int(c["id"][1:]) for c in g["criteria"]] or [0])
    np = max([int(p["id"][1:].split(".")[0]) for p in g["pieces"]] or [0])
    new = [make(c, f"C{nc + i}") for i, c in enumerate(extra.get("criteria") or [], 1)]
    more = [make(p, f"P{np + i}") for i, p in enumerate(extra.get("pieces") or [], 1)]
    if not new and not more:
        raise Refuse("더할 criteria 나 pieces 가 없다")
    g["criteria"] += new
    g["pieces"] += more
    lint(g)
    ids = [x["id"] for x in new + more]
    note(g, "add", ",".join(ids))
    return ids


def split(g: dict[str, Any], pid: str, parts: list[dict[str, Any]]) -> list[str]:
    p = get(g, pid)
    if p["id"].startswith("C") or p["state"] in CLOSED | {"split"}:
        raise Refuse(f"{p['id']} 는 나눌 수 없다({p['state']})")
    if len(parts) < 2:
        raise Refuse("둘 이상으로 나눈다")
    if p["id"].count(".") + 1 >= DEPTH_MAX:
        raise Refuse(f"{p['id']} 는 이미 {DEPTH_MAX}단이다. 더 나누지 말고 방법을 바꾸거나(retry) 사용자에게 묻는다(block)")
    if not p.get("run") and not p.get("look"):
        raise Refuse(f"{p['id']} 에 확인이 없다. 합친 뒤 무엇으로 볼지 start 에서 먼저 붙인다")
    n = max([int(k["id"].rsplit(".", 1)[1]) for k in kids_of(g, p)] or [0])     # 다시 나누면 번호를 이어 붙인다
    ids = [f"{p['id']}.{n + i}" for i in range(1, len(parts) + 1)]
    kids = []
    for iid, part in zip(ids, parts):
        needs = [ids[int(n) - 1] if str(n).isdigit() and 0 < int(n) <= len(ids) else n for n in part.get("needs") or []]
        kids.append(make({**part, "needs": needs + [n for n in p.get("needs", []) if n not in needs], "covers": part.get("covers") or p.get("covers") or [],
                          "parent": p["id"], "from": p.get("from")}, iid))
    at = g["pieces"].index(p)
    g["pieces"][at + 1:at + 1] = kids
    p["state"] = "split"
    p["tries"].append({"ok": False, "approach": "나눠서 한 뒤 합친다", "auto": True, "at": now(), "tail": ""})
    lint(g)
    note(g, "split", p["id"], ",".join(ids))
    return ids


# ---------- 진행 ----------

def state_of(g: dict[str, Any], iid: str) -> str:
    return get(g, iid)["state"]


def kids_of(g: dict[str, Any], p: dict[str, Any]) -> list[dict[str, Any]]:
    return [k for k in g["pieces"] if k.get("parent") == p["id"]]


def within(g: dict[str, Any], p: dict[str, Any], top: dict[str, Any]) -> bool:
    while p:
        if p["id"] == top["id"]:
            return True
        p = next((x for x in g["pieces"] if x["id"] == p.get("parent")), None)
    return False


def ready(g: dict[str, Any]) -> list[dict[str, Any]]:
    """지금 할 수 있는 조각. 하던 것이 먼저, 나눈 조각은 자식이 다 끝나면 합쳐서 확인할 차례가 된다."""
    spine = g["pieces"][0]
    out = []
    for p in g["pieces"]:
        if p["state"] == "split":
            if all(k["state"] in CLOSED for k in kids_of(g, p)):
                out.append(p)
        elif p["state"] in ("todo", "doing") and all(state_of(g, n) in CLOSED for n in p.get("needs", [])):
            if spine["state"] in CLOSED or within(g, p, spine):
                out.append(p)
    return sorted(out, key=lambda p: p["state"] != "doing")


def waiting(g: dict[str, Any]) -> list[dict[str, Any]]:
    return [p for p in g["pieces"] if p["state"] == "blocked"]


def left(g: dict[str, Any]) -> list[dict[str, Any]]:
    return [p for p in g["pieces"] if p["state"] not in CLOSED]


def fails(p: dict[str, Any]) -> int:
    n = 0
    for t in reversed(p["tries"]):
        if t.get("approach") or t["ok"]:
            break
        n += 1
    return n


def changed_at(g: dict[str, Any]) -> float:
    """마지막으로 고친 때: 조각이 통과한 때와 소스가 바뀐 때 가운데 늦은 것."""
    return max([p.get("done_at", 0) for p in g["pieces"]] + [g.get("touched_at", 0)])


def start(g: dict[str, Any], pid: str, already: str = "", cmd: str = "", look: str = "") -> str:
    p = get(g, pid)
    if p["id"].startswith("C"):
        raise Refuse("판정은 여는 것이 아니라 check 로 본다")
    if p["state"] not in ("todo", "doing"):
        raise Refuse(f"{p['id']} 는 열 수 없다({p['state']})")
    if p not in ready(g):
        wait = [n for n in p.get("needs", []) if state_of(g, n) not in CLOSED]
        raise Refuse(f"{p['id']} 보다 먼저: " + (", ".join(wait) or f"{g['pieces'][0]['id']}(전체를 관통하는 골격)"))
    if cmd or look:
        old = p.get("run") or p.get("look")
        p.pop("run", None), p.pop("look", None)
        p["run" if cmd else "look"] = cmd or look
        if old:
            p["recheck"] = p.get("recheck", []) + [old]
            note(g, "recheck", p["id"], f"{old} → {cmd or look}")
        lint(g)
    if not p.get("run") and not p.get("look"):
        raise Refuse(f"{p['id']} 에 확인이 없다. --run \"명령\" 이나 --look \"열어서 볼 것\" 을 붙여 연다")
    said = ""
    if p.get("run") and p["state"] == "todo":            # 하던 조각을 다시 열 때는 이미 반쯤 되어 있어 재 봐도 뜻이 없다
        r = run_item(g, p, PROBE_TIMEOUT)
        if r["ok"] and not already:
            raise Refuse(f"{p['id']} 의 확인이 일을 하기 전인데 벌써 통과한다. 이 조각을 재지 못하는 확인이다.\n"
                         f"  - 확인을 바꾼다: start {p['id']} --run \"…\"\n  - 정말 이미 되어 있거나 깨지지 않는지 보는 확인이면: start {p['id']} --already \"이미 된 근거\"")
        said = "확인이 지금은 떨어진다(정상). " if not r["ok"] else f"처음부터 통과하던 확인이다: {already}. "
        if r["ok"]:
            p["already"] = already
    p["state"], p["started"] = "doing", p.get("started") or now()
    note(g, "start", p["id"], already)
    return said + f"{p['id']} 를 연다: {p['title']}\n  통과 조건: {p.get('run') or '눈으로 — ' + p['look']}"


def evidence(it: dict[str, Any], saw: str, files: list[str], since: float) -> dict[str, Any]:
    if len(squash(saw)) < 15:
        raise Refuse(f"{it['id']} 는 눈으로 보는 확인이다({it['look']}). --saw 에 무엇이 어떻게 보였는지 적는다")
    if not files:
        raise Refuse("--file 로 본 것을 남긴다(화면 사진, 실행 기록). 파일 없는 '봤다'는 근거가 아니다")
    kept = []
    for f in files:
        p = Path(f).expanduser().resolve()
        if not p.is_file() or not p.stat().st_size:
            raise Refuse(f"근거 파일이 없거나 비었다: {p}")
        if p.stat().st_mtime < since:
            raise Refuse(f"마지막으로 고친 뒤에 만든 파일이 아니다: {p} — 다시 찍는다")
        kept.append({"path": str(p), "sha256": hashlib.sha256(p.read_bytes()).hexdigest()[:16]})
    return {"ok": True, "saw": saw.strip()[:1000], "files": kept, "at": now()}


def check(g: dict[str, Any], iid: str, result: dict[str, Any] | None, spine: dict[str, Any] | None = None, memo: str = "") -> tuple[bool, str]:
    """확인 결과를 장부에 적는다. result 는 이 스크립트가 돌린 것이거나 evidence 다."""
    it = get(g, iid)
    it["tries"].append(result)
    if it["id"].startswith("C"):
        it["state"], it["seen_at"] = ("pass" if result["ok"] else "fail"), now()
        note(g, "check", it["id"], it["state"])
        return result["ok"], f"{it['id']} {'통과' if result['ok'] else '미달'}: {it['bar']}" + ("" if result["ok"] else f"\n{result['tail']}")
    if result["ok"] and spine and not spine["ok"]:
        result["ok"] = False
        result["tail"] = f"{it['id']} 자체는 통과했지만 골격({g['pieces'][0]['id']})이 깨졌다:\n{spine['tail']}"
    if result["ok"]:
        it["state"], it["done_at"] = "done", now()
        if memo:
            it["note"] = memo.strip()[:1500]
        note(g, "done", it["id"], memo)
        return True, f"{it['id']} 통과."
    n = fails(it)
    note(g, "fail", it["id"], result["tail"][-300:])
    tip = ("원인을 확인하고 고친 뒤 다시 check 한다." if n < FAILS_MAX - 1 else "한 번 더 떨어지면 이 방법은 닫힌다. 원인이 확인된 것인지 먼저 본다." if n < FAILS_MAX
           else f"{n}번 떨어져 이 방법은 닫혔다. 더 잘게 나누거나(split) 다른 방법을 적고 잇는다(retry --approach).")
    return False, f"{it['id']} 떨어짐 ({n}/{FAILS_MAX}):\n{result['tail']}\n→ {tip}"


def checkable(g: dict[str, Any], iid: str) -> dict[str, Any]:
    it = get(g, iid)
    if it["state"] == "dropped":
        raise Refuse(f"{it['id']} 는 뺀 것이다")
    if it["id"].startswith("C"):
        return it
    if it["state"] == "split":
        if it not in ready(g):
            raise Refuse(f"{it['id']} 는 나눈 조각이 다 끝난 뒤 합쳐서 본다: " + ", ".join(k["id"] for k in kids_of(g, it) if k["state"] not in CLOSED))
    elif it["state"] != "doing":
        raise Refuse(f"{it['id']} 를 먼저 연다: start {it['id']}" if it["state"] == "todo" else f"{it['id']} 는 이미 {it['state']}")
    if fails(it) >= FAILS_MAX:
        raise Refuse(f"{it['id']} 는 같은 방법으로 {FAILS_MAX}번 떨어졌다. split {it['id']} 로 나누거나 retry {it['id']} --approach \"바꿔 쓸 방법\" 을 적는다")
    return it


def do_check(path: Path, iid: str, saw: str = "", files: list[str] | None = None, memo: str = "") -> tuple[bool, str]:
    """명령은 잠금 밖에서 돌리고 결과만 잠그고 적는다."""
    g = load(path)
    it = checkable(g, iid)
    spine = None
    if it.get("look"):
        since = changed_at(g) if it["id"].startswith("C") else it.get("started", 0)
        result = evidence(it, saw, files or [], since)
    else:
        result = run_item(g, it)
    first = g["pieces"][0]
    if result["ok"] and not it["id"].startswith("C") and not within(g, it, first) and first["state"] == "done" and first.get("run"):
        spine = run_item(g, first)
    sense(path, g, own=True)                             # 확인이 쓴 파일은 고친 것이 아니다
    with opened(path) as g:
        checkable(g, iid)
        return check(g, iid, result, spine, memo)


def retry(g: dict[str, Any], pid: str, approach: str) -> str:
    p = get(g, pid)
    if len(squash(approach)) < 8:
        raise Refuse("--approach 에 바꿔 쓸 방법을 적는다")
    used = [t["approach"] for t in p["tries"] if t.get("approach") and not t.get("auto")]
    if any(squash(a) == squash(approach) for a in used):
        raise Refuse("이미 써 본 방법이다: " + " / ".join(used))
    if len(used) >= 3:
        raise Refuse(f"{p['id']} 는 방법을 세 번 바꿨다. 나누거나(split) 사용자에게 묻는다(block)")
    p["tries"].append({"ok": False, "approach": approach.strip(), "at": now(), "tail": ""})
    note(g, "retry", p["id"], approach)
    return f"{p['id']} 를 다른 방법으로 잇는다: {approach}"


def drop(g: dict[str, Any], iid: str, why: str = "", user: str = "") -> str:
    it = get(g, iid)
    if it["id"].startswith("C") and it.get("said") and len(squash(user)) < 2:
        raise Refuse(f"{it['id']} 는 사용자가 한 말에서 왔다. 사용자가 빼라고 한 말(--user)이 있어야 뺀다")
    if len(squash(why + user)) < 4:
        raise Refuse("빼는 이유를 적는다")
    if it is g["pieces"][0]:
        raise Refuse("골격은 뺄 수 없다")
    it["state"], it["dropped"] = "dropped", (f"사용자: {user}" if user else why)
    for k in g["pieces"]:
        if k is not it and k["state"] != "dropped" and within(g, k, it):
            k["state"], k["dropped"] = "dropped", f"{it['id']} 와 함께"
    lint(g)
    note(g, "drop", it["id"], it["dropped"])
    return f"{it['id']} 를 뺐다: {it['dropped']}"


# ---------- 대조와 끝 ----------

def tree_size(root: Path) -> int:
    total = 0
    for d, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if x not in (".git", ".hyper-goal")]
        for f in files:
            with contextlib.suppress(OSError):
                total += os.lstat(os.path.join(d, f)).st_size
        if total > COPY_LIMIT:
            break
    return total


def review_copy(ws: Path) -> Path | None:
    """리뷰어가 마음껏 돌려 볼 사본. 장부와 커밋 기록은 빼서 계획이 보이지 않게 한다. 너무 크면 None."""
    if tree_size(ws) > COPY_LIMIT:
        return None
    tmp = Path(tempfile.mkdtemp(prefix="hyper-goal-review-"))
    try:
        shutil.copytree(ws, tmp / ws.name, symlinks=True, ignore=shutil.ignore_patterns(".git", ".hyper-goal"))
    except (OSError, shutil.Error):
        shutil.rmtree(tmp, ignore_errors=True)
        return None
    return tmp / ws.name


def drop_copy(copy: Path) -> None:
    if copy.parent.name.startswith("hyper-goal-review-"):
        shutil.rmtree(copy.parent, ignore_errors=True)


def packets(path: Path) -> dict[str, dict[str, Any]]:
    """내준 리뷰 글: 번호 → 언제, 어느 사본."""
    try:
        return {d["id"]: d for d in map(json.loads, path.with_name("packets").read_text(encoding="utf-8").splitlines())}
    except (OSError, ValueError, KeyError):
        return {}


def hand_out(path: Path, how: str = "") -> tuple[str, Path | None]:
    """사본을 뜨고 리뷰어에게 줄 글을 만든다 → (글, 사본). 사본은 다음 바퀴나 끝날 때 지운다."""
    g = load(path)
    if any(d["at"] < changed_at(g) for d in packets(path).values()):
        take_back(path)                                  # 고치기 전의 사본은 더 볼 것이 없다
    copy = review_copy(Path(g["workspace"]))
    pid = uuid.uuid4().hex[:6]
    with open(path.with_name("packets"), "a", encoding="utf-8") as f:
        f.write(json.dumps({"id": pid, "at": now(), "copy": str(copy or "")}) + "\n")
    return review_packet({**g, "workspace": str(copy or g["workspace"])}, how, pid), copy


def take_back(path: Path) -> None:
    for d in packets(path).values():
        if d["copy"]:
            drop_copy(Path(d["copy"]))
    path.with_name("packets").unlink(missing_ok=True)


def review_packet(g: dict[str, Any], how: str, pid: str) -> str:
    """만든 쪽의 계획을 보여 주지 않는다. 원문과 결과물만 준다."""
    return f"""너는 이 결과물을 처음 보는 사람이다. 만든 사람의 설명이나 계획이 아니라 요구한 사람의 말만 기준으로 본다.

[요구한 사람의 말 — 원문]
{g['raw']}

[결과물]
{g['workspace']}
{'여는 법: ' + how if how else '여는 법은 폴더에서 직접 찾는다. 찾기 어려우면 그것도 지적이다.'}

할 일: 결과물을 직접 열어 쓰고, 원문을 한 마디씩 짚으며 그 말이 실제로 이뤄졌는지 본다. 결과물은 고치지 않는다.
- 원문이 바란 것과 다른 것을 만들지 않았는지 먼저 본다. 테스트가 통과한다는 말은 근거가 아니다.
- 만든 사람이 시험하지 않았을 입력과 조작을 직접 만들어 해 본다: 요구한 사람이 실제로 가져올 모양, 빈 것, 깨진 것, 순서나 부호가 뒤바뀐 것, 아주 큰 것. 나온 값은 손으로 셈한 값과 견준다. 시험 자료는 임시 폴더에 둔다.
- 코드를 읽고 떠오른 의심은 해 보고 맞을 때만 적는다.
- 있다고 적혀 있는데 실제로는 동작하지 않는 것, 가짜 자료, 눌러도 아무 일 없는 것을 찾는다.
- 원문에 없는 기능을 더 넣으라고 하지 않는다.

JSON 하나로만 답한다:
{{"packet": "{pid}", "verdict": "pass 또는 gaps", "tried": [{{"did": "직접 해 본 것과 넣은 입력", "got": "실제로 나온 것"}}], "gaps": [{{"said": "원문의 말", "seen": "실제로 본 것과 다시 보는 법", "level": "must 또는 nice"}}]}}
packet 은 적힌 그대로 둔다. tried 가 셋보다 적으면 받지 않는다. must 는 요구한 사람이 다시 해 오라고 할 것, nice 는 있으면 좋은 것이다."""


def rounds(g: dict[str, Any]) -> int:
    """대조를 몇 바퀴 돌았나. 고친 것 없이 이어서 받은 리뷰는 같은 바퀴다."""
    return g["reviews"][-1]["round"] if g["reviews"] else 0


def take_review(g: dict[str, Any], by: str, text: str, given: dict[str, dict[str, Any]]) -> str:
    m = re.search(r"\{.*\}", text, re.S)
    try:
        r = json.loads(m.group(0)) if m else None
    except ValueError:
        r = None
    if not isinstance(r, dict) or r.get("verdict") not in ("pass", "gaps"):
        raise Refuse("리뷰 결과를 읽지 못했다. packet · verdict · tried · gaps 가 든 JSON 이어야 한다")
    pid = str(r.get("packet") or "")
    if given.get(pid, {}).get("at", -1) < changed_at(g):
        raise Refuse("지금 결과물을 본 리뷰가 아니다(packet 번호가 없거나, 고치기 전에 내준 글이다). 리뷰를 받으면 고치기 전에 그대로 넣는다. 이미 고쳤으면 review 로 새 글을 받아 다시 대조한다")
    if any(x.get("packet") == pid for x in g["reviews"]):
        raise Refuse("이미 받은 리뷰다. 리뷰어마다 review 로 글을 따로 받는다")
    tried = [t for t in r.get("tried") or [] if isinstance(t, dict) and t.get("did") and t.get("got")]
    if len(tried) < TRIED_MIN:
        raise Refuse(f"직접 해 본 것(tried 의 did · got)이 {TRIED_MIN}개는 있어야 한다. 코드나 문서만 읽은 리뷰는 대조가 아니다")
    same = bool(g["reviews"] and g["reviews"][-1]["at"] >= changed_at(g))
    rest = [p["id"] for p in left(g) if not (same and p.get("from") == "review" and p["state"] == "todo")]
    if rest:
        raise Refuse("조각이 남아 있다. 다 끝낸 뒤에 대조한다: " + ", ".join(rest))
    gaps = [x for x in r.get("gaps") or [] if isinstance(x, dict) and x.get("seen")]
    must = [x for x in gaps if x.get("level") != "nice"]
    if r["verdict"] == "gaps" and not gaps:
        raise Refuse("gaps 라고 했는데 지적이 없다")
    g["reviews"].append({"by": by, "at": now(), "round": rounds(g) + (not same), "packet": pid, "verdict": "gaps" if must else "pass", "tried": tried, "gaps": gaps})
    over = rounds(g) > REVIEWS_MAX
    ids = []
    if not over:
        top = max(int(p["id"][1:].split(".")[0]) for p in g["pieces"])
        for i, x in enumerate(must, 1):
            g["pieces"].append(make({"title": f"지적 메우기: {x['seen']}"[:300], "said": x.get("said"), "from": "review"}, f"P{top + i}"))
            ids.append(f"P{top + i}")
    note(g, "review", by, f"must {len(must)} · nice {len(gaps) - len(must)}")
    if ids:
        return f"지적 {len(ids)}건이 조각이 됐다: {', '.join(ids)}. start 할 때 확인을 붙인다. 먼저 그대로 해 보고, 틀린 지적이면 drop --why 로 뺀다."
    return f"대조 통과({by})." if not must else f"대조를 {REVIEWS_MAX}번 넘겨 남은 지적은 보고에 적는다."


def reviewed(g: dict[str, Any]) -> bool:
    return rounds(g) >= REVIEWS_MAX or bool(g["reviews"] and g["reviews"][-1]["at"] >= changed_at(g))


def finish(path: Path) -> tuple[bool, str]:
    g = load(path)
    if left(g):
        return False, "아직 끝이 아니다. 남은 조각:\n" + "\n".join(f"  {p['id']} {p['title']} ({p['state']}{': ' + p['ask'] if p.get('ask') else ''})" for p in left(g))
    if not reviewed(g):
        return False, "아직 끝이 아니다. 마지막으로 고친 뒤 원문과 대조한 사람이 없다: review 로 글을 받아 계획을 모르는 리뷰어에게 준다."
    memo: dict[tuple[str, str], dict[str, Any]] = {}
    got = {}
    for it in items(g):
        if it.get("run") and it["state"] != "dropped":
            key = (it["run"], it.get("cwd") or "")
            got[it["id"]] = memo[key] = memo.get(key) or run_item(g, it)
    sense(path, g, own=True)
    with opened(path) as g:
        bad = []
        for it in items(g):
            r = got.get(it["id"])
            if it["state"] == "dropped":
                continue
            if it["id"].startswith("C"):
                if r:
                    it["state"], it["seen_at"] = ("pass" if r["ok"] else "fail"), r["at"]
                elif it["state"] == "pass" and it.get("seen_at", 0) < changed_at(g):
                    it["state"] = "todo"
                if it["state"] != "pass":
                    seen = next((t["tail"] for t in reversed(it["tries"]) if t.get("tail")), "") if it["state"] == "fail" else ""
                    bad.append(f"{it['id']} {it['bar']}\n    " + (r["tail"][-400:] if r else f"눈으로 다시 본다: {it['look']} {seen[-400:]}"))
            elif r and not r["ok"]:
                it["state"] = "doing"
                it["tries"].append(dict(r))
                bad.append(f"{it['id']} {it['title']} — 전에는 통과했는데 지금은 떨어진다\n    {r['tail'][-400:]}")
        if bad:
            g["status"] = "active" if g["status"] == "done" else g["status"]
            note(g, "finish", "", f"미달 {len(bad)}")
            return False, "아직 끝이 아니다:\n" + "\n".join(f"  {b}" for b in bad) + "\n판정이 떨어졌는데 맡을 조각이 없으면 add 로 메울 조각을 더한다."
        g["status"] = "done"
        note(g, "finish", "", "전부 통과")
        text = report(g)
        path.with_name("report.md").write_text(text + "\n", encoding="utf-8")
        take_back(path)
        return True, text


def brief(s: str, n: int = 100) -> str:
    s = re.sub(r"\s+", " ", s or "").strip()
    return s[:n] + ("…" if len(s) > n else "")


def report(g: dict[str, Any]) -> str:
    out = [f"목표: {g['raw']}", "", "| 판정 | 사용자의 말 | 결과 | 확인한 방법 |", "|---|---|---|---|"]
    word = {"pass": "통과", "fail": "미달", "todo": "아직", "dropped": "뺌"}
    for c in g["criteria"]:
        how = c.get("dropped") or (f"`{brief(c['run'])}`" if c.get("run") else next((t["saw"] for t in reversed(c["tries"]) if t.get("saw")), c["look"]))
        out.append("| " + " | ".join(re.sub(r"\s+", " ", str(x)).replace("|", "\\|") for x in (f"{c['id']} {c['bar']}", c.get("said") or "(스스로 올린 기준)", word.get(c["state"], c["state"]), how)) + " |")
    out += ["", f"조각 {sum(p['state'] == 'done' for p in g['pieces'])}개 통과 · 대조 {rounds(g)}바퀴(리뷰 {len(g['reviews'])}건)"]
    if g.get("aside"):
        out.append("- 요구가 아니라고 보고 판정에 넣지 않은 말: " + " / ".join(g["aside"]))
    for p in g["pieces"]:
        if p["state"] == "dropped":
            out.append(f"- 뺀 조각 {p['id']} {p['title']}: {p['dropped']}")
        elif p["state"] != "done":
            out.append(f"- 남은 조각 {p['id']} {p['title']}" + (f": {p['ask']}" if p.get("ask") else ""))
        if p.get("recheck"):
            out.append(f"- 확인을 바꾼 조각 {p['id']}: {' → '.join(brief(x) for x in p['recheck'] + [p.get('run') or p['look']])}")
        if p.get("already"):
            out.append(f"- 처음부터 통과하던 확인 {p['id']}: {brief(p['already'], 200)}")
    for r in [r for r in g["reviews"] if r["round"] == rounds(g)]:
        out += [f"- 남은 지적({r['by']}): {x['seen']}" for x in r["gaps"] if x.get("level") == "nice" or rounds(g) > REVIEWS_MAX]
    return "\n".join(out)


def board(g: dict[str, Any]) -> str:
    live = [p for p in g["pieces"] if p["state"] != "dropped"]
    cs = [c for c in g["criteria"] if c["state"] != "dropped"]
    out = [f"[{g['id']}] 조각 {sum(p['state'] == 'done' for p in live)}/{len(live)} 통과 · 판정 {sum(c['state'] == 'pass' for c in cs)}/{len(cs)} 통과" + ("" if g["status"] == "active" else f" · {g['status']}")]
    todo = ready(g)
    if todo:
        p = todo[0]
        verb = "합쳐서 확인한다(자식 조각이 모두 끝남)" if p["state"] == "split" else "하던 조각" if p["state"] == "doing" else "지금 할 조각"
        out += [f"▶ {p['id']} {p['title']}  — {verb}", f"   통과 조건: {p.get('run') or ('눈으로 — ' + p['look'] if p.get('look') else '없음. start 에서 붙인다')}"]
        if p.get("covers"):
            out.append("   맡은 판정: " + " / ".join(f"{c} {get(g, c)['bar']}" for c in p["covers"]))
        out += [f"   {n} 에서 만든 것: {get(g, n)['note']}" for n in p.get("needs", []) if get(g, n).get("note")]
        bad = [t for t in p["tries"] if not t["ok"]]
        if bad:
            out.append(f"   지금까지 {len([t for t in bad if not t.get('approach')])}번 떨어짐. 마지막: " + (bad[-1].get("approach") or bad[-1]["tail"][-300:]).replace("\n", "\n     "))
        rest = [q["id"] for q in todo[1:]]
        if rest:
            out.append("   서로 기다리지 않는 조각: " + ", ".join(rest))
    elif waiting(g):
        out.append("할 수 있는 조각이 없다. 사용자 답을 기다린다:")
    elif left(g):
        out.append("조각이 서로를 기다려 아무것도 열리지 않는다. drop 이나 split 으로 푼다: " + ", ".join(f"{p['id']}({p['state']}, 먼저: {', '.join(p.get('needs', [])) or '자식'})" for p in left(g)))
    elif not reviewed(g):
        out.append("▶ 조각이 모두 끝났다. review 로 글을 받아, 계획을 모르는 리뷰어에게 원문과 대조시킨다.")
    elif g["status"] != "done":
        look = [c for c in cs if c.get("look") and (c["state"] != "pass" or c.get("seen_at", 0) < changed_at(g))]
        out += [f"▶ {c['id']} 를 눈으로 본다: {c['look']}" for c in look] or ["▶ finish 로 모든 확인을 처음부터 다시 돌린다."]
    out += [f"   {p['id']} 사용자 답 대기: {p['ask']}" for p in waiting(g)]
    return "\n".join(out)


def picture(g: dict[str, Any]) -> str:
    mark = {"done": "✓", "doing": "▶", "todo": "·", "split": "÷", "blocked": "?", "dropped": "×", "pass": "✓", "fail": "✗"}
    out = [f"원문: {g['raw']}"] + ([f"겨눔: {g['aim']}"] if g["aim"] else []) + ["판정"]
    out += [f"  {mark[c['state']]} {c['id']} {c['bar']}" for c in g["criteria"]] + ["조각"]
    out += [f"  {'  ' * p['id'].count('.')}{mark[p['state']]} {p['id']} {p['title']}" + (f"  ← {', '.join(p['needs'])}" if p.get("needs") else "") for p in g["pieces"]]
    return "\n".join(out)


# ---------- Stop 훅 ----------

def hook(d: dict[str, Any]) -> dict[str, Any] | None:
    """이 세션이 연 목표가 남아 있으면 되돌린다. 장부에 변화가 없이 되풀이되면 놓아준다."""
    sid = re.sub(r"[^\w-]", "", d.get("session_id") or "")
    path = None if d.get("agent_id") else attached(sid)
    if not path or read(path).get("session") != sid:     # 다른 세션이 이어받은 목표는 붙잡지 않는다
        return None
    if any(not isinstance(t, dict) or t.get("status") in (None, "running", "pending") for t in d.get("background_tasks") or []):
        return None                                      # 뒤에서 도는 일이 끝나면 다시 깨어난다
    with opened(path) as g:
        if g["status"] != "active" or (waiting(g) and not ready(g)):
            return None
        h = g["hook"]
        if h.get("log") != len(g["log"]):
            h.update(log=len(g["log"]), idle=0)
        h["idle"] = h.get("idle", 0) + 1
        if h["idle"] > IDLE_BLOCKS:
            return {"systemMessage": f"[hyper-goal] 장부에 변화 없이 {IDLE_BLOCKS}번 되돌려져 놓아준다. 남은 것은 그대로 있다: {path.parent}"}
        h["blocks"] = h.get("blocks", 0) + 1
        return {"decision": "block", "reason": f"[hyper-goal] 목표가 아직 끝나지 않았다. 이어서 한다.\n{board(g)}\n"
                "사용자만 정할 수 있는 일이면 그 조각만 block 으로 세우고 다른 조각을 한다. 사용자가 멈추라고 했으면 pause 로 멈춘다. "
                f"명령: python3 {Path(__file__).resolve().as_posix()} next"}


# ---------- 명령 ----------

def load_json(src: str | None) -> Any:
    raw = sys.stdin.read() if src in (None, "-") else Path(src).expanduser().read_text(encoding="utf-8")
    m = re.search(r"[\[{].*[\]}]", raw, re.S)
    try:
        return json.loads(m.group(0) if m else raw)
    except ValueError as e:
        raise Refuse(f"JSON 을 읽지 못했다: {e}. 형식은 plan --example") from e


def stranger(g: dict[str, Any]) -> str:
    """다른 세션의 목표면 이어받는 법을 돌려준다. 이어받아야 훅이 이 세션을 지킨다."""
    sid = session_id()
    if not sid or not g.get("session") or g["session"] == sid or g["status"] == "done":
        return ""
    return f"다른 세션이 하던 목표다(마지막 {int((now() - g['updated']) / 60)}분 전). 사용자가 이어서 하라고 했으면 먼저: resume --at {Path(g['workspace']) / '.hyper-goal' / g['id']}"


def owned(path: Path) -> None:
    why = stranger(read(path))
    if why:
        raise Refuse(why)


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def cmd(name: str, *args: tuple[str, dict[str, Any]]) -> None:
        p = sub.add_parser(name)
        p.add_argument("--at", help="장부 폴더 (.hyper-goal/<id>)")
        for flag, kw in args:
            p.add_argument(flag, **kw)

    text = {"default": ""}
    iid, src = ("id", {}), ("src", {"nargs": "?", "help": "JSON 파일. 없으면 표준 입력"})
    cmd("plan", src, ("--goal", text), ("--workspace", {"default": "."}), ("--example", {"action": "store_true"}))
    cmd("next"), cmd("finish"), cmd("resume"), cmd("hook")
    cmd("status", ("--json", {"action": "store_true"}))
    cmd("start", iid, ("--already", text), ("--run", text), ("--look", text))
    cmd("check", iid, ("--saw", text), ("--file", {"action": "append", "default": []}), ("--note", text))
    cmd("retry", iid, ("--approach", text))
    cmd("split", iid, src)
    cmd("add", src)
    cmd("block", iid, ("--ask", text))
    cmd("open", iid)
    cmd("drop", iid, ("--why", text), ("--user", text))
    cmd("review", src, ("--by", text), ("--how", text))
    cmd("pause", ("--user", text))
    return ap


def act(a: argparse.Namespace) -> tuple[int, str]:
    if a.cmd == "plan":
        if a.example:
            return 0, json.dumps(EXAMPLE, ensure_ascii=False, indent=1)
        mine = attached(session_id())
        if mine and read(mine)["status"] == "active":
            raise Refuse(f"이 세션에 끝나지 않은 목표가 있다: {mine.parent}. 더할 일이면 add, 새 목표면 먼저 finish 나 pause")
        path = create(a.goal, load_json(a.src), Path(a.workspace).expanduser())
        g = read(path)
        return 0, f"{picture(g)}\n\n{board(g)}"
    path = find(a.at)
    if a.cmd == "status":
        g = load(path)
        return 0, json.dumps(g, ensure_ascii=False, indent=1) if a.json else picture(g) + "\n\n" + board(g)
    if a.cmd == "next":
        g = load(path)
        return 0, "\n".join(x for x in (board(g), stranger(g)) if x)
    if a.cmd == "resume":
        with opened(path) as g:
            g["session"] = session_id()
            g["status"] = "active" if g["status"] == "paused" else g["status"]
            note(g, "resume", g["session"])
            attach(path, g["session"])
            return 0, picture(g) + "\n\n" + board(g)
    if a.cmd == "review" and not a.by:                    # 글만 내는 것은 장부를 바꾸지 않는다
        return 0, hand_out(path, a.how)[0]
    owned(path)
    if a.cmd == "check":
        ok, msg = do_check(path, a.id, a.saw, a.file, a.note)
        return (0 if ok else 1), msg + ("\n" + board(load(path)) if ok else "")
    if a.cmd == "finish":
        ok, msg = finish(path)
        return (0 if ok else 1), msg
    extra = load_json(a.src) if a.cmd in ("add", "split") else None
    said = (sys.stdin.read() if a.src in (None, "-") else Path(a.src).expanduser().read_text(encoding="utf-8")) if a.cmd == "review" else ""
    with opened(path) as g:
        if a.cmd == "start":
            return 0, start(g, a.id, a.already, a.run, a.look)
        if a.cmd == "retry":
            return 0, retry(g, a.id, a.approach)
        if a.cmd == "split":
            ids = split(g, a.id, extra if isinstance(extra, list) else extra.get("pieces") or [])
            return 0, f"{a.id} 를 나눴다: {', '.join(ids)}. 다 끝나면 {a.id} 의 확인으로 합쳐서 본다.\n{board(g)}"
        if a.cmd == "add":
            return 0, f"더했다: {', '.join(extend(g, extra if isinstance(extra, dict) else {'pieces': extra}))}\n{board(g)}"
        if a.cmd == "drop":
            return 0, drop(g, a.id, a.why, a.user) + "\n" + board(g)
        if a.cmd == "review":
            return 0, take_review(g, a.by, said, packets(path)) + "\n" + board(g)
        if a.cmd == "pause":
            if len(squash(a.user)) < 1:
                raise Refuse("--user 에 사용자가 멈추라고 한 말을 적는다. 스스로 멈추는 데 쓰지 않는다")
            g["status"] = "paused"
            note(g, "pause", "", a.user)
            return 0, f"멈췄다. 이어서 하려면: resume --at {path.parent}"
        p = get(g, a.id)
        if a.cmd == "block":
            if p["id"].startswith("C") or p["state"] in CLOSED:
                raise Refuse(f"{p['id']} 는 세울 수 없다")
            if len(squash(a.ask)) < 6:
                raise Refuse("--ask 에 사용자에게 물을 것을 적는다")
            p["state"], p["ask"] = "blocked", a.ask
        else:
            if p["state"] != "blocked":
                raise Refuse(f"{p['id']} 는 세워 둔 조각이 아니다")
            p["state"] = "split" if kids_of(g, p) else "todo"
            p.pop("ask", None)
        note(g, a.cmd, p["id"], a.ask if a.cmd == "block" else "")
        return 0, board(g)


def main(argv: list[str] | None = None) -> int:
    a = parser().parse_args(argv)
    if a.cmd == "hook":                                  # 훅은 무슨 일이 있어도 세션을 막지 않는다
        try:
            out = hook(json.load(sys.stdin))
        except Exception as e:
            out = {"systemMessage": f"[hyper-goal] 훅 오류: {type(e).__name__}: {e}"}
        if out:
            print(json.dumps(out, ensure_ascii=False))
        return 0
    try:
        code, msg = act(a)
    except Refuse as e:
        print(e, file=sys.stderr)
        return 2
    print(msg)
    return code


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):                  # Windows 는 파이프로 나갈 때 cp949 로 써서 훅·로그의 한글이 깨진다
        if _s:                                           # pythonw 는 핸들이 없으면 None
            _s.reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(main())
