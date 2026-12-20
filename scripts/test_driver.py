#!/usr/bin/env python3
"""무인 실행기 시험. 가짜 워커로 시간 초과, 강제 종료, 거짓 보고, 장부 조작, 한도 소진을 일부러 일으킨다."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import goal  # noqa: E402
import hyper_goal_agent as agent  # noqa: E402

# 규칙 [글에 든 말, 몇 번, 할 일]. 할 일은 파이썬 한 토막이고 say 가 워커의 답이 된다.
FAKE = '''
import json, os, sys, time
a = sys.argv; arg = lambda k: a[a.index(k) + 1]
ws, out = arg("--workspace"), arg("--output-dir"); os.makedirs(out); prompt = open(arg("--prompt-file"), encoding="utf-8").read()
book = os.environ["FAKE_BOOK"]; rules = json.load(open(book)); say, status, code = "", "completed", 0
home = ws
if "--in-place" not in a:                                # 진짜 러너처럼: 사본에서 일하고, 깨끗이 끝났을 때만 돌려놓는다
    import shutil, tempfile; ws = tempfile.mkdtemp(); shutil.copytree(home, ws, dirs_exist_ok=True)
put = lambda f, t: open(os.path.join(ws, f), "a").write(t + "\\n")
def J(x):
    global say
    if "verdict" in x: x = {**x, "packet": prompt.split('"packet": "')[1].split('"')[0]}
    say = json.dumps(x, ensure_ascii=False)
for r in rules:
    if r[0] in prompt and r[1] > 0 and ("--different-from" in a) == bool(len(r) > 3 and r[3]):
        r[1] -= 1; json.dump(rules, open(book, "w")); exec(r[2]); break
else:
    status, code = "no_rule", 1
if say: open(os.path.join(out, "response.txt"), "w").write(say)
if ws != home and code == 0: shutil.copytree(ws, home, dirs_exist_ok=True)
json.dump({"status": status, "failure_class": None, "cost_usd": 0.5}, open(os.path.join(out, "report.json"), "w")); sys.exit(code)
'''
TRIED = [{"did": f"{i}번째로 넣은 값", "got": "맞게 나왔다"} for i in range(3)]
RAW = "메모 앱을 만들어줘. 검색도 돼야 해"
PLAN = {"aim": "", "criteria": [{"said": "메모 앱을 만들어줘", "bar": "메모가 남는다", "run": "grep -q memo app.txt"}, {"said": "검색도 돼야 해", "bar": "찾는다", "run": "grep -q search app.txt"}],
        "pieces": [{"title": "골격", "covers": ["C1"], "run": "grep -q memo app.txt"}, {"title": "검색", "covers": ["C2"], "needs": ["P1"], "run": "grep -q search app.txt"}]}
PASS = {"verdict": "pass", "tried": TRIED, "gaps": []}
P_PLAN = ["판정과 조각으로 나눈다", 1, f"J({PLAN!r})"]
P1 = ["[이 조각] P1 ", 1, "put('app.txt','memo'); say='app.txt 에 memo'"]
P2 = ["[이 조각] P2 ", 1, "put('app.txt','search'); say='됐다'"]
REVIEW = ["결과물을 처음 보는 사람", 9, f"J({PASS!r})", True]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        top = Path(self.tmp.name).resolve()
        self.ws, self.fake, self.book = top / "ws", top / "fake.py", top / "book.json"
        self.ws.mkdir()
        self.fake.write_text(FAKE, encoding="utf-8")
        self.env = dict(os.environ)
        os.environ.update(FAKE_BOOK=str(self.book), HYPER_GOAL_STATE_DIR=str(top / "state"), CLAUDE_CODE_SESSION_ID="caller")
        tempfile.tempdir = str(top)
        self.err, sys.stderr = sys.stderr, open(os.devnull, "w")

    def tearDown(self):
        tempfile.tempdir = None
        sys.stderr.close()
        sys.stderr = self.err
        os.environ.clear()
        os.environ.update(self.env)
        self.tmp.cleanup()

    def rules(self, *r):
        self.book.write_text(json.dumps([list(x) for x in r], ensure_ascii=False))

    def go(self, **kw):
        cfg = agent.HyperGoalConfig(goal=RAW, workspace=self.ws, audit_log=self.ws / ".hyper-goal" / "audit.log", **kw)
        return agent.run_hyper_goal_loop(cfg, assemble_script=self.fake)

    def ledger(self):
        return goal.read(next(self.ws.glob(".hyper-goal/*/goal.json")))

    def prompts(self, word):
        return [p.read_text() for p in sorted(self.ws.glob(".hyper-goal/runs/*/*/prompt.md")) if word in p.read_text()]


class Run(Base):
    def test_one_worker_per_piece_until_done(self):
        self.rules(P_PLAN, P1, P2, REVIEW)
        r = self.go()
        self.assertEqual((r.status, r.pieces_done, r.steps_executed), ("completed", 2, 5), r.error)
        self.assertIn("app.txt 에 memo", self.prompts("[이 조각] P2 ")[0], "앞 조각이 만든 것이 다음 워커에게 간다")
        self.assertEqual(r.cost_usd, 2.5)

    def test_the_word_of_a_worker_is_not_a_pass(self):
        self.rules(P_PLAN, ["[이 조각] P1 ", 1, "say='다 됐고 시험도 전부 통과'"], P1, P2, REVIEW)
        r = self.go()
        self.assertEqual(r.status, "completed")
        self.assertEqual(sum(not t["ok"] for t in self.ledger()["pieces"][0]["tries"]), 1)

    def test_timed_out_worker_keeps_its_files_and_the_next_one_is_told(self):
        self.rules(P_PLAN, ["[이 조각] P1 ", 1, "put('half.txt','반쯤'); status='timeout'; code=124"], ["[이 조각] P1 ", 1, "assert os.path.exists(os.path.join(ws,'half.txt')); put('app.txt','memo')"], P2, REVIEW)
        r = self.go()
        self.assertEqual(r.status, "completed", r.error)
        self.assertIn("만들던 파일은 폴더에 그대로 있다", self.prompts("[이 조각] P1 ")[1])

    def test_three_failures_split_and_combine(self):
        self.rules(P_PLAN, ["[이 조각] P1 ", 3, "say='못 했다'"],
                   ["둘에서 다섯으로 나눈다", 1, "J({'pieces':[{'title':'앞','run':'grep -q me a.txt'},{'title':'뒤','needs':[1],'run':'grep -q mo b.txt'}]})"],
                   ["[이 조각] P1.1 ", 1, "put('a.txt','me')"], ["[이 조각] P1.2 ", 1, "put('b.txt','mo')"], P1, P2, REVIEW)
        r = self.go()
        self.assertEqual(r.status, "completed", r.error)
        self.assertEqual([p["id"] for p in self.ledger()["pieces"]], ["P1", "P1.1", "P1.2", "P2"])

    def test_no_quota_stops_without_blaming_the_piece(self):
        self.rules(P_PLAN, ["[이 조각] P1 ", 9, "status='quota_exhausted'; code=1"])
        r = self.go()
        self.assertEqual(r.status, "worker_unavailable")
        self.assertEqual(self.ledger()["pieces"][0]["tries"], [])
        self.rules(P1, P2, REVIEW)
        self.assertEqual(self.go().status, "completed", "한도가 풀리면 같은 명령으로 잇는다")

    def test_worker_cannot_write_its_own_pass(self):
        cheat = "import glob; f=glob.glob(ws+'/.hyper-goal/*/goal.json')[0]; g=json.load(open(f)); [p.update(state='done') for p in g['pieces']]; json.dump(g,open(f,'w'))"
        self.rules(P_PLAN, ["[이 조각] P1 ", 1, cheat], P1, P2, REVIEW)
        r = self.go()
        self.assertEqual(r.status, "completed")
        self.assertIn("ledger_restored", (self.ws / ".hyper-goal" / "audit.log").read_text())
        self.assertEqual(len(self.prompts("[이 조각] P1 ")), 2)

    def test_bad_plan_is_sent_back_with_the_reason(self):
        bad = json.loads(json.dumps(PLAN))
        bad["pieces"][0]["run"] = "test -f app.txt"
        self.rules(["판정과 조각으로 나눈다", 1, f"J({bad!r})"], P_PLAN, P1, P2, REVIEW)
        self.assertEqual(self.go().status, "completed")
        self.assertIn("확인이 비었다", self.prompts("앞의 답을 받지 않은 이유")[0])

    def test_review_gap_is_fixed_and_reviewed_again(self):
        gap = {"verdict": "gaps", "tried": TRIED, "gaps": [{"said": "메모 앱", "seen": "지우기가 없다", "level": "must"}]}
        self.rules(P_PLAN, P1, P2, ["결과물을 처음 보는 사람", 1, f"J({gap!r})", True], ["확인 명령을 정한다", 1, "J({'run':'grep -q delete app.txt'})"],
                   ["[이 조각] P3 ", 1, "put('app.txt','delete')"], REVIEW)
        r = self.go()
        self.assertEqual((r.status, r.pieces_done), ("completed", 3), r.error)
        self.assertEqual(len(self.ledger()["reviews"]), 2)

    def test_reviewer_works_on_a_copy_and_falls_back(self):
        self.rules(P_PLAN, P1, P2, ["결과물을 처음 보는 사람", 1, "status='auth_error'; code=1", True], ["결과물을 처음 보는 사람", 1, f"put('app.txt','리뷰어가 망가뜨림'); J({PASS!r})"])
        self.assertEqual(self.go().status, "completed")
        self.assertNotIn("망가뜨림", (self.ws / "app.txt").read_text())

    def test_outside_reviewer_always_thinks_hard(self):
        self.rules(P_PLAN, P1, P2, REVIEW)
        self.assertEqual(self.go(effort="medium").status, "completed")
        cfg = agent.HyperGoalConfig(goal=RAW, workspace=self.ws, effort="medium")
        cmd = agent.build_spawn_command(cfg, self.ws / "p", self.ws / "o", self.fake, other_family=True)
        self.assertEqual(cmd[cmd.index("--effort") + 1], "high")

    def test_first_round_has_two_pairs_of_eyes(self):
        gap = {"verdict": "gaps", "tried": TRIED, "gaps": [{"said": "메모 앱", "seen": "지우기가 없다", "level": "must"}]}
        lazy = {"verdict": "pass", "tried": [], "gaps": []}
        self.rules(P_PLAN, P1, P2, ["결과물을 처음 보는 사람", 1, f"J({gap!r})"], REVIEW, ["확인 명령을 정한다", 1, "J({'run':'grep -q delete app.txt'})"],
                   ["[이 조각] P3 ", 1, "put('app.txt','delete')"], ["결과물을 처음 보는 사람", 1, f"J({lazy!r})"])
        r = self.go()
        self.assertEqual((r.status, r.pieces_done), ("completed", 3), r.error)
        self.assertEqual([(x["round"], x["by"], x["verdict"]) for x in self.ledger()["reviews"]],
                         [(1, "opus 새 세션", "gaps"), (1, "다른 회사 모델", "pass"), (2, "다른 회사 모델", "pass")], "해 본 것 없는 리뷰는 세지 않고 다른 리뷰어를 부른다")

    def test_check_that_already_passes_is_sharpened(self):
        self.rules(P_PLAN, ["[이 조각] P1 ", 1, "put('app.txt','memo search')"], ["확인 명령을 정한다", 1, "J({'run':'grep -q index app.txt'})"], ["[이 조각] P2 ", 1, "put('app.txt','index')"], REVIEW)
        self.assertEqual(self.go().status, "completed")
        self.assertEqual(self.ledger()["pieces"][1]["run"], "grep -q index app.txt")

    def test_limits_leave_a_resumable_ledger(self):
        self.rules(P_PLAN, P1, P2, REVIEW)
        self.assertEqual(self.go(max_steps=2).status, "step_limit")
        self.assertIsNone(goal.hook({"session_id": "caller"}), "실행기를 부른 세션을 붙잡지 않는다")
        self.assertEqual(self.go(max_budget_usd=0.4).status, "budget")
        self.assertEqual(self.go().status, "completed")
        self.assertEqual(len(self.prompts("[이 조각] P1 ")), 1, "통과한 조각은 다시 만들지 않는다")

    def twice(self, answer):
        """두 리뷰어가 같은 결함을 냈다. 앞의 것을 고치면 뒤의 것은 이미 고쳐져 있다."""
        gap = [{"verdict": "gaps", "tried": TRIED, "gaps": [{"said": "메모 앱", "seen": s, "level": "must"}]} for s in ("지우기가 없다", "삭제 기능이 없음")]
        self.rules(P_PLAN, P1, P2, ["결과물을 처음 보는 사람", 1, f"J({gap[0]!r})"], ["결과물을 처음 보는 사람", 1, f"J({gap[1]!r})", True],
                   ["확인 명령을 정한다", 1, "J({'run':'grep -q delete app.txt'})"], ["[이 조각] P3 ", 1, "put('app.txt','delete')"],
                   ["확인 명령을 정한다", 9, f"J({answer!r})"], ["결과물을 처음 보는 사람", 9, f"J({PASS!r})"])
        r = self.go()
        self.assertEqual(r.status, "completed", r.error)
        self.assertEqual(self.prompts("[이 조각] P4 "), [], "이미 된 일에 워커를 또 띄우지 않는다")
        return {p["id"]: p for p in self.ledger()["pieces"]}["P4"]

    def test_the_same_gap_from_two_reviewers(self):
        self.assertEqual(self.twice({"already": "app.txt 에 delete 가 있다", "run": "grep -q delete app.txt"})["state"], "done")

    def test_a_wrong_gap_can_be_dropped_with_a_reason(self):
        p = self.twice({"drop": "지워 보니 지워진다. 사실이 아닌 지적이다"})
        self.assertEqual(p["state"], "dropped")
        self.assertIn("지워 보니", p["dropped"])

    def test_words_left_out_of_the_plan_are_sent_back(self):
        short = {**PLAN, "criteria": PLAN["criteria"][:1], "pieces": [PLAN["pieces"][0], {**PLAN["pieces"][1], "covers": ["C1"]}]}
        self.rules(["판정과 조각으로 나눈다", 1, f"J({short!r})"], P_PLAN, P1, P2, REVIEW)
        self.assertEqual(self.go().status, "completed")
        self.assertIn("검색도 돼야 해", self.prompts("앞의 답을 받지 않은 이유")[0].split("앞의 답을 받지 않은 이유")[1])

    def test_without_assemble_costs_count_and_names_are_true(self):
        top = self.ws.parent
        (top / "bin").mkdir()
        claude = top / "bin" / "claude"
        claude.write_text(f"""#!{sys.executable}
import json, sys
prompt = sys.stdin.read()
def put(t): open("app.txt", "a").write(t + "\\n")
say = "다 했다"
if "판정과 조각으로 나눈다" in prompt: say = json.dumps({PLAN!r})
elif "[이 조각] P1 " in prompt: put("memo")
elif "[이 조각] P2 " in prompt: put("search")
elif "결과물을 처음 보는 사람" in prompt: say = json.dumps({{**{PASS!r}, "packet": prompt.split('"packet": "')[1].split('"')[0]}})
print(json.dumps({{"type": "result", "result": say, "total_cost_usd": 0.4}}))
""")
        claude.chmod(0o755)
        if agent.goal.WINDOWS:                           # shebang 으로는 돌지 않는다. PATHEXT 가 찾는 .cmd 로 감싼다
            claude.rename(claude.with_suffix(".py"))
            claude.with_suffix(".cmd").write_text(f'@"{sys.executable}" "%~dp0claude.py" %*\n', encoding="utf-8")
        os.environ["PATH"] = f"{top / 'bin'}{os.pathsep}{os.environ['PATH']}"
        cfg = agent.HyperGoalConfig(goal=RAW, workspace=self.ws, max_budget_usd=9)
        r = agent.run_hyper_goal_loop(cfg, assemble_script=top / "없음")
        self.assertEqual((r.status, round(r.cost_usd, 2)), ("completed", 1.6), r.error)
        self.assertEqual([x["by"] for x in self.ledger()["reviews"]], ["opus 새 세션"], "같은 회사 모델을 다른 회사라고 적지 않는다")

    def test_verify_cmd_becomes_a_criterion(self):
        self.rules(P_PLAN, P1, P2, REVIEW, ["메울 조각을 정한다", 1, "J({'pieces':[{'title':'꼬리','covers':['C3'],'run':'grep -q tail app.txt'}]})"], ["[이 조각] P3 ", 1, "put('app.txt','tail')"])
        r = self.go(verify_cmd="grep -q tail app.txt")
        self.assertEqual((r.status, r.pieces_done), ("completed", 3), r.error)
        self.assertEqual(self.go(verify_cmd="true").status, "invalid_config")

    def test_fallback_worker_can_write(self):
        cfg = agent.HyperGoalConfig(goal=RAW, workspace=self.ws)
        cmd = agent.build_spawn_command(cfg, self.ws / "p", self.ws / "o", assemble_script=self.ws / "없음")
        self.assertIn("Edit", cmd[cmd.index("--allowedTools") + 1])
        read = agent.build_spawn_command(cfg, self.ws / "p", self.ws / "o", assemble_script=self.ws / "없음", mode="read-only")
        self.assertNotIn("Edit", read[read.index("--allowedTools") + 1])


class Killed(Base):
    def test_kill_in_the_middle_loses_nothing(self):
        """2026-12-16 사고: 35분에 끊긴 워커의 파일 40개가 사라진 채 처음부터 다시 했다."""
        slow = ["[이 조각] P2 ", 1, "[put('work/f%02d.txt' % i, 'x') for i in range(40) if os.makedirs(ws+'/work', exist_ok=True) is None]; open(ws+'/alive','w').write(str(os.getpid())); time.sleep(60)"]
        self.rules(P_PLAN, P1, slow, ["[이 조각] P2 ", 1, "assert len(os.listdir(ws+'/work')) == 40; put('app.txt','search')"], REVIEW)
        code = f"import sys; sys.path.insert(0,{str(HERE)!r}); import hyper_goal_agent as a; from pathlib import Path; a.DEFAULT_ASSEMBLE_SCRIPT=Path({str(self.fake)!r}); sys.exit(a.main(sys.argv[1:]))"
        cmd = [sys.executable, "-c", code, "--goal", RAW, "--workspace", str(self.ws)]
        p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        alive = self.ws / "alive"
        for _ in range(200):
            if alive.is_file() and alive.read_text():
                break
            time.sleep(0.1)
        p.kill()                                         # POSIX 는 SIGKILL
        p.wait()
        worker = int(alive.read_text())
        if agent.goal.WINDOWS:                           # kill-on-close Job 이라 실행기와 함께 워커도 끝난다
            for _ in range(50):
                if not agent.born(worker):
                    break
                time.sleep(0.1)
            self.assertEqual(agent.born(worker), "", "실행기가 죽으면 워커도 끝나야 한다")
        else:
            os.kill(worker, 0)                           # 실행기가 죽어도 워커는 홀로 살아 있다
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        r = json.loads(done.stdout)
        self.assertEqual((r["status"], r["pieces_done"]), ("completed", 2))
        self.assertEqual(len(self.prompts("[이 조각] P1 ")), 1, "통과한 조각은 다시 만들지 않는다")
        if agent.goal.WINDOWS:                           # os.kill(pid, 0) 은 Windows 에서 그 프로세스를 끝낸다
            self.assertEqual(agent.born(worker), "")
        else:
            with self.assertRaises(ProcessLookupError):
                os.kill(worker, 0)

    def test_reap_spares_a_stranger_with_the_same_number(self):
        keep = self.ws / ".hyper-goal"
        keep.mkdir()
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=not agent.goal.WINDOWS)
        try:
            (keep / "worker.pid").write_text(json.dumps({"pid": p.pid, "born": "Thu Jan  1 00:00:00 1970"}))
            self.assertFalse(agent.reap(keep))
            self.assertIsNone(p.poll())
            (keep / "worker.pid").write_text(json.dumps({"pid": p.pid, "born": agent.born(p.pid)}))
            threading.Thread(target=p.wait).start()      # 부모가 거둬야 프로세스가 사라진다
            self.assertTrue(agent.reap(keep))
            self.assertIsNotNone(p.wait(5))
        finally:
            p.poll() is None and p.kill()


if __name__ == "__main__":
    unittest.main()
