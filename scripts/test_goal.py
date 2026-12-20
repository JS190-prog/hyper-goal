#!/usr/bin/env python3
"""장부 엔진 시험. 규칙마다 일부러 어겨 보고 막히는지 본다."""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import goal  # noqa: E402

TRIED = [{"did": f"{i}번째로 넣은 값", "got": "맞게 나왔다"} for i in range(3)]
RAW = "계산기를 만들어줘. 더하기가 되고 화면이 예뻐야 해"


def plan(**kw):
    p = {"aim": "", "criteria": [{"said": "계산기를 만들어줘. 더하기가 되고", "bar": "2+3=5", "run": "grep -q add app.txt"},
                                 {"said": "화면이 예뻐야", "bar": "견본과 나란히 놓아도 밀리지 않는다", "look": "shot.png 를 견본 옆에 놓고 본다"}],
         "pieces": [{"title": "골격", "covers": ["C1"], "run": "grep -q spine app.txt"},
                    {"title": "더하기", "covers": ["C1"], "needs": ["P1"], "run": "grep -q add app.txt"},
                    {"title": "화면", "covers": ["C2"], "run": "grep -q view app.txt"}]}
    p.update(kw)
    return p


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self.tmp.name).resolve() / "ws"
        self.ws.mkdir()
        self.env = dict(os.environ)
        os.environ.update(HYPER_GOAL_STATE_DIR=str(self.ws.parent / "state"), HYPER_GOAL_SESSION="s-1")
        os.environ.pop("HYPER_GOAL_AT", None)
        tempfile.tempdir = self.tmp.name                # 리뷰어에게 주는 사본도 여기 안에 만든다
        self.app = self.ws / "app.txt"
        self.app.write_text("")

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.env)
        tempfile.tempdir = None
        self.tmp.cleanup()

    def go(self, *args, stdin=None):
        """명령 줄 그대로 부른다 → (종료 코드, 나온 글)"""
        out, old = io.StringIO(), (sys.stdin, os.getcwd())
        sys.stdin = io.StringIO(stdin if isinstance(stdin, str) else json.dumps(stdin, ensure_ascii=False) if stdin is not None else "")
        os.chdir(self.ws)
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                code = goal.main(list(args))
        finally:
            sys.stdin = old[0]
            os.chdir(old[1])
        return code, out.getvalue()

    def begin(self, **kw):
        code, out = self.go("plan", "--goal", RAW, stdin=plan(**kw))
        self.assertEqual(code, 0, out)
        return out

    def g(self):
        return goal.read(goal.find(cwd=self.ws))

    def put(self, word):
        self.app.write_text(self.app.read_text() + word + "\n")

    def piece(self, pid, word):
        self.assertEqual(self.go("start", pid)[0], 0)
        self.put(word)
        code, out = self.go("check", pid)
        self.assertEqual(code, 0, out)

    def all_pieces(self):
        for pid, w in (("P1", "spine"), ("P2", "add"), ("P3", "view")):
            self.piece(pid, w)

    def packet(self):
        return re.search(r'"packet": "(\w+)"', self.go("review")[1]).group(1)

    def judge(self, by="남", packet=None, **kw):
        return self.go("review", "--by", by, "-", stdin={"packet": packet or self.packet(), "verdict": "gaps" if kw.get("gaps") else "pass", "tried": TRIED, "gaps": [], **kw})

    def ok_review(self):
        return self.judge()

    def look_c2(self):
        (self.ws / "shot.png").write_bytes(b"png")
        return self.go("check", "C2", "--saw", "견본 옆에 놓고 봤다. 여백과 글자 크기가 같은 급이다", "--file", str(self.ws / "shot.png"))


class Plan(Base):
    def refused(self, word, **kw):
        code, out = self.go("plan", "--goal", RAW, stdin=plan(**kw))
        self.assertEqual(code, 2, out)
        self.assertIn(word, out)

    def test_refuses_bad_plans(self):
        p = plan()
        self.refused("나눈 것이 아니다", pieces=p["pieces"][:1], criteria=p["criteria"][:1])
        self.refused("맡은 조각이 없다", pieces=p["pieces"][:2])
        self.refused("원문에 있는 말", criteria=[{"said": "곱하기가 되고", "bar": "x", "run": "grep -q a b"}])
        self.refused("원문을 옮긴 판정", criteria=[{"raised": True, "bar": "x", "run": "grep -q a b"}])
        self.refused("서로 물려", pieces=[p["pieces"][0], {**p["pieces"][1], "needs": ["P3"]}, {**p["pieces"][2], "needs": ["P2"]}])
        self.refused("골격", pieces=[{**p["pieces"][0], "needs": ["P2"]}, {**p["pieces"][1], "needs": []}, p["pieces"][2]])
        self.refused("확인이 비었다", pieces=[{**p["pieces"][0], "run": "test -s app.txt"}, *p["pieces"][1:]])
        self.refused("하나만 적는다", pieces=[{**p["pieces"][0], "run": ""}, *p["pieces"][1:]])

    def test_refuses_hollow_checks(self):
        for cmd in ("true", "echo ok", "test -s index.html", "ls out && cat out/a", "pytest || true", "pytest; exit 0", "set +e; pytest", "[ -f a ] && echo y"):
            self.assertIsNotNone(goal.hollow(cmd), cmd)
        for cmd in ("pytest -q", 'test "$(node run.js)" = 3', "cd app && npm test", "! grep -r TODO src", "PYTHONPATH=. python3 -m unittest", "curl -sf localhost:1 | grep -q ok"):
            self.assertIsNone(goal.hollow(cmd), cmd)

    def test_ledger_stays_out_of_git(self):
        self.begin()
        self.assertEqual((self.ws / ".hyper-goal" / ".gitignore").read_text(), "*\n")


class Conquer(Base):
    def test_spine_first(self):
        self.begin()
        code, out = self.go("start", "P3")
        self.assertEqual(code, 2)
        self.assertIn("골격", out)

    def test_check_that_already_passes_is_refused(self):
        self.put("spine")
        self.begin()
        self.assertEqual(self.go("start", "P1")[0], 2)
        self.assertEqual(self.go("start", "P1", "--already", "앞서 만들었다")[0], 0)

    def test_cannot_claim_without_start_or_with_failing_command(self):
        self.begin()
        self.assertEqual(self.go("check", "P1")[0], 2)
        self.go("start", "P1")
        self.assertEqual(self.go("check", "P1")[0], 1)
        self.assertEqual(self.g()["pieces"][0]["state"], "doing")

    def test_zero_tests_and_swallowed_exit_fail(self):
        self.assertFalse(goal.run("echo 'Ran 0 tests in 0.000s'", self.ws)["ok"])
        self.assertTrue(goal.run("echo 'running 0 tests'; echo '12 tests passed'", self.ws)["ok"])
        self.assertFalse(goal.run("false | tail -1", self.ws)["ok"])
        self.assertFalse(goal.run("false; echo done", self.ws)["ok"])

    def test_timeout_kills_children(self):
        t = time.time()
        r = goal.run("sleep 30 & sleep 30", self.ws, timeout=1)
        self.assertFalse(r["ok"])
        self.assertLess(time.time() - t, 5)

    def test_breaking_the_spine_fails_the_piece(self):
        self.begin()
        self.piece("P1", "spine")
        self.go("start", "P2")
        self.app.write_text("add\n")
        code, out = self.go("check", "P2")
        self.assertEqual(code, 1)
        self.assertIn("골격(P1)이 깨졌다", out)

    def test_three_failures_close_the_road(self):
        self.begin()
        self.go("start", "P1")
        for _ in range(3):
            self.assertEqual(self.go("check", "P1")[0], 1)
        self.assertEqual(self.go("check", "P1")[0], 2)
        self.assertEqual(self.go("retry", "P1", "--approach", "파서를 버리고 표준 라이브러리로")[0], 0)
        self.assertEqual(self.go("retry", "P1", "--approach", "파서를 버리고  표준 라이브러리로")[0], 2)
        self.assertEqual(self.go("check", "P1")[0], 1)

    def test_split_then_combine(self):
        self.begin()
        self.go("start", "P1")
        for _ in range(3):
            self.go("check", "P1")
        code, out = self.go("split", "P1", "-", stdin=[{"title": "앞", "run": "grep -q sp app.txt"}, {"title": "뒤", "needs": [1], "run": "grep -q ine app.txt"}])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.go("check", "P1")[0], 2, "자식이 남았는데 합친 확인을 볼 수 없다")
        self.assertEqual(self.go("start", "P1.2")[0], 2)
        self.assertEqual(self.go("start", "P2")[0], 2)
        self.piece("P1.1", "sp")
        self.piece("P1.2", "ine")
        self.assertIn("합쳐서", self.go("next")[1])
        self.assertEqual(self.go("check", "P1")[0], 1, "자식이 다 통과해도 합친 확인이 떨어지면 끝이 아니다")
        self.put("spine")
        self.assertEqual(self.go("check", "P1")[0], 0)
        self.assertEqual(self.go("start", "P2")[0], 0)

    def test_look_needs_fresh_file_and_words(self):
        self.begin()
        old = self.ws / "old.png"
        old.write_bytes(b"x")
        os.utime(old, (1, 1))
        self.all_pieces()
        self.assertEqual(self.go("check", "C2", "--saw", "좋다")[0], 2)
        self.assertEqual(self.go("check", "C2", "--saw", "견본과 나란히 놓고 보니 같은 급이다")[0], 2)
        self.assertEqual(self.go("check", "C2", "--saw", "견본과 나란히 놓고 보니 같은 급이다", "--file", str(old))[0], 2)
        self.assertEqual(self.look_c2()[0], 0)

    def test_dropping_the_users_word_needs_the_user(self):
        self.begin()
        self.assertEqual(self.go("drop", "C2", "--why", "시간이 모자란다")[0], 2)
        self.assertEqual(self.go("drop", "C2", "--user", "화면은 나중에 하자")[0], 0)

    def test_changed_check_is_reported(self):
        self.begin()
        self.go("start", "P1", "--run", "grep -q sp app.txt")
        self.assertIn("확인을 바꾼 조각 P1", goal.report(self.g()))


class Finish(Base):
    def test_not_done_until_everything_is(self):
        self.begin()
        self.assertIn("P2 더하기", self.go("finish")[1])
        self.all_pieces()
        self.assertIn("대조", self.go("finish")[1])
        self.ok_review()
        code, out = self.go("finish")
        self.assertEqual(code, 1)
        self.assertIn("눈으로 다시 본다", out)
        self.look_c2()
        code, out = self.go("finish")
        self.assertEqual(code, 0, out)
        self.assertEqual(goal.read(goal.attached("s-1"))["status"], "done")

    def test_finish_reruns_everything(self):
        self.begin()
        self.all_pieces()
        self.ok_review()
        self.look_c2()
        self.app.write_text("spine\nadd\n")                # 통과한 뒤에 화면을 망가뜨린다
        code, out = self.go("finish")
        self.assertEqual(code, 1)
        self.assertIn("전에는 통과했는데", out)
        self.assertEqual(self.g()["pieces"][2]["state"], "doing")

    def test_a_look_expires_when_the_work_changes(self):
        self.begin()
        self.all_pieces()
        self.look_c2()
        self.go("add", "-", stdin={"pieces": [{"title": "색", "covers": ["C2"], "run": "grep -q color app.txt"}]})
        self.piece("P4", "color")
        self.ok_review()
        code, out = self.go("finish")
        self.assertEqual(code, 1)
        self.assertIn("눈으로 다시 본다", out)
        self.look_c2()
        self.assertEqual(self.go("finish")[0], 0)

    def test_review_gaps_become_pieces(self):
        self.begin()
        self.assertEqual(self.ok_review()[0], 2, "조각이 남았으면 대조를 받지 않는다")
        self.all_pieces()
        bad = {"gaps": [{"said": "더하기가 되고", "seen": "음수를 못 더한다", "level": "must"}, {"seen": "글꼴", "level": "nice"}]}
        self.assertEqual(self.judge(**bad, tried=TRIED[:2])[0], 2)
        self.assertEqual(self.judge(**bad)[0], 0)
        self.assertEqual(self.go("start", "P4")[0], 2, "확인 없는 지적 조각은 열리지 않는다")
        self.assertEqual(self.go("start", "P4", "--run", "grep -q minus app.txt")[0], 0)
        self.put("minus")
        self.assertEqual(self.go("check", "P4")[0], 0)
        self.look_c2()
        self.assertEqual(self.go("finish")[0], 1, "고친 뒤에는 다시 대조한다")
        self.ok_review()
        self.assertEqual(self.go("finish")[0], 0)

    def test_review_packet_hides_the_plan(self):
        self.begin()
        self.app.write_text("내용")
        text = self.go("review")[1]
        self.assertIn(RAW, text)
        self.assertNotIn("골격", text)
        self.assertNotIn("P1", text)
        copy = Path(re.search(r"^(?:/|[A-Za-z]:[\\/]).*hyper-goal-review-.*$", text, re.M).group(0))
        self.assertEqual([p.name for p in copy.iterdir()], ["app.txt"], "장부는 사본에 없다")
        (copy / "app.txt").write_text("리뷰어가 망가뜨림")
        self.assertEqual(self.app.read_text(), "내용")

    def test_copies_last_one_round(self):
        def copy():
            return Path(re.search(r"^(?:/|[A-Za-z]:[\\/]).*hyper-goal-review-.*$", self.go("review")[1], re.M).group(0))

        self.begin()
        self.all_pieces()
        a, b = copy(), copy()
        self.ok_review()
        self.assertTrue(a.is_dir() and b.is_dir(), "한 리뷰가 먼저 와도 다른 리뷰어가 보던 사본은 남는다")
        self.go("add", stdin={"pieces": [{"title": "더", "covers": ["C1"], "run": "grep -q more app.txt"}]})
        self.piece("P4", "more")
        c = copy()
        self.assertFalse(a.parent.exists() or b.parent.exists(), "고친 뒤에는 옛 사본을 치운다")
        self.ok_review()
        self.look_c2()
        self.assertEqual(self.go("finish")[0], 0)
        self.assertFalse(c.parent.exists())

    def test_a_review_counts_only_for_the_state_it_saw(self):
        self.begin()
        self.all_pieces()
        seen = self.packet()
        self.go("add", stdin={"pieces": [{"title": "리뷰를 보고 먼저 고침", "covers": ["C1"], "run": "grep -q more app.txt"}]})
        self.piece("P4", "more")
        self.assertEqual(self.judge(packet=seen)[0], 2, "고치기 전을 본 리뷰로 끝낼 수 없다")
        self.assertEqual(self.judge(packet="지어냄")[0], 2)
        self.assertEqual(self.g()["reviews"], [])
        fresh = self.packet()
        self.assertEqual(self.judge(packet=fresh)[0], 0)
        self.assertEqual(self.judge(packet=fresh)[0], 2, "같은 리뷰를 두 번 세지 않는다")

    def test_two_reviewers_in_one_round(self):
        def gap(seen):
            return self.judge(seen, gaps=[{"said": "더하기", "seen": seen, "level": "must"}])

        self.begin()
        self.all_pieces()
        self.assertEqual(gap("음수를 못 더한다")[0], 0)
        self.assertEqual(gap("소수를 못 더한다")[0], 0, "첫 리뷰의 지적이 조각이 됐어도 같은 바퀴의 둘째 리뷰를 받는다")
        self.assertEqual([(r["round"], r["by"]) for r in self.g()["reviews"]], [(1, "음수를 못 더한다"), (1, "소수를 못 더한다")])
        self.assertEqual(self.go("start", "P4", "--run", "grep -q minus app.txt")[0], 0)
        self.put("minus")
        self.assertEqual(self.go("check", "P4")[0], 0)
        self.assertEqual(gap("늦게 온 리뷰")[0], 2, "고치기 시작했으면 남은 지적부터 끝낸다")
        self.go("start", "P5", "--run", "grep -q dot app.txt")
        self.put("dot")
        self.go("check", "P5")
        self.ok_review()
        self.assertEqual(self.g()["reviews"][-1]["round"], 2)


class Outsider(Base):
    """2026-12-17 이 스킬을 처음 본 리뷰어가 실제로 뚫은 길들."""

    def done(self):
        self.begin()
        self.all_pieces()
        self.ok_review()
        self.look_c2()
        self.assertEqual(self.go("finish")[0], 0)

    def test_every_word_is_placed(self):
        raw = "가계부 앱 만들어줘. 예쁘게. 빨라야 해. 오프라인도 돼야 해"
        one = {"criteria": [{"said": "가계부 앱", "bar": "적고 본다", "run": "grep -q a app.txt"}],
               "pieces": [{"title": "골격", "covers": ["C1"], "run": "grep -q a app.txt"}, {"title": "둘", "covers": ["C1"], "run": "grep -q b app.txt"}]}
        code, out = self.go("plan", "--goal", raw, stdin=one)
        self.assertEqual(code, 2)
        for word in ("예쁘게", "빨라야 해", "오프라인도 돼야 해"):
            self.assertIn(word, out)
        self.assertNotIn("만들어줘 /", out, "시키는 말끝은 요구가 아니다")
        self.assertEqual(self.go("plan", "--goal", raw, stdin={**one, "aside": ["없는 말", "예쁘게", "빨라야 해", "오프라인도 돼야 해"]})[0], 2)
        code, out = self.go("plan", "--goal", raw, stdin={**one, "aside": ["예쁘게", "빨라야 해", "오프라인도 돼야 해"]})
        self.assertEqual(code, 0, out)
        self.assertIn("예쁘게 / 빨라야 해", goal.report(self.g()), "판정에 넣지 않은 말은 보고에 나온다")

    def test_finish_always_looks_again(self):
        self.done()
        self.app.write_text("망가짐")
        code, out = self.go("finish")
        self.assertEqual(code, 1, out)
        self.assertEqual(self.g()["status"], "active")
        self.assertEqual(goal.hook({"session_id": "s-1"})["decision"], "block")

    def test_a_criterion_that_breaks_later_reopens_the_goal(self):
        c = plan()["criteria"]
        c[0]["run"] = "grep -q add app.txt && ! grep -q bad app.txt"
        self.begin(criteria=c)
        self.all_pieces()
        self.ok_review()
        self.look_c2()
        self.assertEqual(self.go("finish")[0], 0)
        self.put("bad")                                  # 조각의 확인은 그대로 통과하고 판정만 떨어진다
        self.assertEqual(self.go("finish")[0], 1)
        self.assertEqual(self.g()["status"], "active")

    def test_new_work_reopens_a_finished_goal(self):
        self.done()
        self.assertEqual(self.go("add", stdin={"pieces": [{"title": "더", "covers": ["C1"], "run": "grep -q more app.txt"}]})[0], 0)
        self.assertEqual(self.go("finish")[0], 1)
        self.assertEqual(goal.hook({"session_id": "s-1"})["decision"], "block")

    def test_split_again_after_a_break(self):
        def parts():
            return self.go("split", "P2", stdin=[{"title": "가", "run": "grep -q left app.txt"}, {"title": "나", "needs": ["1"], "run": "grep -q right app.txt"}])

        self.begin()
        self.piece("P1", "spine")
        self.go("start", "P2")
        self.assertEqual(parts()[0], 0)
        self.piece("P2.1", "left")
        self.piece("P2.2", "right")
        self.put("add")
        self.assertEqual(self.go("check", "P2")[0], 0)
        self.piece("P3", "view")
        self.ok_review()
        self.app.write_text("spine\nview\n")
        self.assertEqual(self.go("finish")[0], 1)
        self.assertEqual(parts()[0], 0)
        ids = [p["id"] for p in self.g()["pieces"]]
        self.assertEqual(len(ids), len(set(ids)), ids)
        self.assertEqual([p.get("needs") for p in self.g()["pieces"] if p["id"] == "P2.4"], [["P2.3", "P1"]])
        self.piece("P2.3", "left")
        self.piece("P2.4", "right")
        self.put("add")
        self.assertEqual([self.go("check", k)[0] for k in ("P2.1", "P2.2")], [0, 0], "함께 떨어졌던 옛 조각도 다시 확인된다")
        self.assertEqual(self.go("check", "P2")[0], 0)

    def test_no_tests_in_any_language(self):
        for out in ("ℹ tests 0\nℹ pass 0\nℹ fail 0", "# tests 0\n# pass 0", "Tests:       0 total", "running 0 tests", "test result: ok. 0 passed; 0 failed", "?   pkg [no test files]", "0 examples, 0 failures", "collected 0 items", "Ran 0 tests in 0.000s"):
            self.assertFalse(goal.run(f"cat <<'X'\n{out}\nX", self.ws)["ok"], out)
        for out in ("ℹ tests 3\nℹ pass 3\nℹ fail 0\nℹ skipped 0", "Tests: 12 passed, 12 total", "failed tests: 0, passed: 12", "running 5 tests\ntest result: ok. 5 passed\nrunning 0 tests\ntest result: ok. 0 passed", "10 tests passed", "3 examples, 0 failures", "결과가 맞다"):
            self.assertTrue(goal.run(f"cat <<'X'\n{out}\nX", self.ws)["ok"], out)

    def test_drop_takes_the_whole_branch(self):
        self.begin()
        self.piece("P1", "spine")
        self.go("split", "P2", stdin=[{"title": "가", "run": "grep -q x app.txt"}, {"title": "나", "run": "grep -q y app.txt"}])
        self.go("split", "P2.1", stdin=[{"title": "가1", "run": "grep -q x1 app.txt"}, {"title": "가2", "run": "grep -q x2 app.txt"}])
        self.go("add", stdin={"pieces": [{"title": "대신", "covers": ["C1"], "run": "grep -q z app.txt"}]})
        self.assertEqual(self.go("drop", "P2", "--why", "다른 길로 간다")[0], 0)
        self.assertEqual({p["state"] for p in self.g()["pieces"] if p["id"].startswith("P2")}, {"dropped"})

    def test_odd_shapes_are_refused_not_crashed(self):
        for odd in ([], {"criteria": ["글"], "pieces": []}, {"criteria": {"a": 1}}, {"criteria": [{"said": 3}], "pieces": ["x"]}):
            self.assertEqual(self.go("plan", "--goal", RAW, stdin=odd)[0], 2, odd)
        self.begin()
        goal.find(cwd=self.ws).write_text("{깨짐")
        self.assertEqual(self.go("next")[0], 2)

    def test_children_cannot_wait_for_their_parent(self):
        self.begin()
        code, out = self.go("split", "P1", stdin=[{"title": "가", "run": "grep -q x app.txt"}, {"title": "나", "needs": ["P1"], "run": "grep -q y app.txt"}])
        self.assertEqual(code, 2)
        self.assertIn('"needs": ["1"]', out, "올바르게 적는 법을 알려 준다")
        self.assertEqual(self.go("split", "P1", stdin=[{"title": "가", "run": "grep -q x app.txt"}, {"title": "나", "needs": [1], "run": "grep -q y app.txt"}])[0], 0)
        self.assertEqual(self.go("add", stdin={"pieces": [{"title": "다", "covers": ["C1"], "run": "grep -q z app.txt"}]})[0], 0)
        with goal.opened(goal.find(cwd=self.ws)) as g:   # 그래도 물려 버린 장부라면 조용히 놓아주지 않는다
            for p in g["pieces"]:
                p["needs"] = ["P1"]
        self.assertEqual(goal.hook({"session_id": "s-1"})["decision"], "block")

    def source(self, text):
        (self.ws / "main.py").write_text(text)

    def test_a_quiet_edit_after_the_review_is_noticed(self):
        self.source("print(1)")
        self.begin()
        self.all_pieces()
        self.ok_review()
        self.look_c2()
        time.sleep(0.02)
        self.source("print('엉터리')")                   # 조각 없이 바로 고침
        shot = self.ws / "shot.png"
        self.assertEqual(self.go("check", "C2", "--saw", "견본 옆에 놓고 봤다. 여백과 글자 크기가 같은 급이다", "--file", str(shot))[0], 2, "고치기 전 화면")
        self.assertIn("대조", self.go("finish")[1])
        self.ok_review()
        self.look_c2()
        self.assertEqual(self.go("finish")[0], 0)

    def test_files_the_checks_write_are_not_edits(self):
        c = plan()["criteria"]
        c[0]["run"] = "date +%s%N > stamp.py; echo x >> shot.log; grep -q add app.txt"
        self.begin(criteria=c)
        self.all_pieces()
        self.go("check", "C1")
        self.ok_review()
        self.look_c2()
        self.assertEqual(self.go("finish")[0], 0, "확인이 만든 파일 때문에 대조를 되풀이하지 않는다")
        self.source("print(1)")
        self.assertEqual(self.go("finish")[0], 0, "새로 생긴 파일만으로는 되돌리지 않는다")

    def test_a_server_left_by_a_check_dies(self):
        mark = self.ws.as_posix() + "/pid"
        pid = "$(cat /proc/$!/winpid)" if goal.WINDOWS else "$!"   # Git Bash 의 $! 는 Windows 프로세스 번호가 아니다
        for cmd in (f"sleep 300 >/dev/null 2>&1 & echo {pid} > {mark}; true && cat {mark}", f"sleep 300 & echo {pid} > {mark}; cat {mark}"):
            t = time.time()
            self.assertTrue(goal.run(cmd, self.ws, 20)["ok"])
            self.assertLess(time.time() - t, 5, "뒤에 남은 프로세스를 기다리지 않는다")
            time.sleep(0.1)
            left = int(Path(mark).read_text())
            if goal.WINDOWS:                             # os.kill(pid, 0) 은 Windows 에서 그 프로세스를 끝내 버린다
                self.assertEqual(goal.born(left), "", "확인이 띄운 프로세스가 남았다")
            else:
                with self.assertRaises(ProcessLookupError):
                    os.kill(left, 0)

    def test_build_or_grep_on_source_is_no_check(self):
        for cmd in ("npm run build", "python3 -m py_compile c.py", "grep -q sub c.py", 'test -s "$(pwd)/app.py"', "cd x && npm ci && npm run lint", "npx tsc --noEmit", "cargo build", 'test "$(ls src | wc -l)" -ge 3'):
            self.assertIsNotNone(goal.hollow(cmd), cmd)
        for cmd in ("npm run build && node dist/a.js | grep -q ok", 'test "$(python3 c.py 2 3)" = 5', 'test "$(python3 -c "print(1)")" = 1', "grep -q 합계 out.txt", "npm test", "cargo test", 't=$(mktemp -d); python3 a.py "$t" && test -s "$t/o.html"'):
            self.assertIsNone(goal.hollow(cmd), cmd)
        self.assertIsNone(goal.hollow("npm run build", "깨진 빌드가 다시 된다"), "빌드가 목표면 빌드가 확인이다")

    def test_a_short_leftover_word_is_not_lost(self):
        def left(raw, *said):
            return goal.unquoted({"raw": raw, "criteria": [{"said": s} for s in said]})

        self.assertEqual(left("예쁜 할일앱 만들어줘", "할일앱 만들어줘"), ["예쁜"])
        self.assertEqual(left("빠르고 예쁜 로그인 화면 만들어줘", "로그인 화면"), ["빠르고 예쁜"])
        self.assertEqual(left("가계부 앱을 만들어줘. 검색도 되고 빨라야 해", "가계부 앱", "검색도 되고", "빨라야"), [])

    def test_a_full_ledger_still_takes_review_gaps(self):
        n = goal.PIECES_MAX
        self.begin(pieces=[{"title": f"{i}", "covers": ["C1", "C2"], "run": "grep -q all app.txt"} for i in range(n)])
        self.assertEqual(self.go("add", stdin={"pieces": [{"title": "하나 더", "covers": ["C1"], "run": "grep -q x app.txt"}]})[0], 2)
        self.piece("P1", "all")
        with goal.opened(goal.find(cwd=self.ws)) as g:
            for p in g["pieces"]:
                p.update(state="done", done_at=time.time())
        self.assertEqual(self.judge(gaps=[{"said": "더하기", "seen": "하나", "level": "must"}, {"said": "더하기", "seen": "둘", "level": "must"}])[0], 0)
        self.assertEqual(self.go("start", f"P{n + 1}", "--run", "grep -q fixed app.txt")[0], 0)
        self.assertEqual(self.go("drop", f"P{n + 2}", "--why", "해 보니 사실이 아니다")[0], 0)

    def test_overlapping_quotes_in_any_order(self):
        for said in (["할 일 앱", "할 일 앱을 예쁘게"], ["할 일 앱을 예쁘게", "할 일 앱"]):
            self.assertEqual(goal.unquoted({"raw": "할 일 앱을 예쁘게 만들어줘", "criteria": [{"said": s} for s in said]}), [])

    def test_another_session_is_told_so(self):
        self.begin()
        with goal.opened(goal.find(cwd=self.ws)) as g:
            g["updated"] = 0
        os.environ["HYPER_GOAL_SESSION"] = "s-2"
        self.assertIn("resume", self.go("next")[1])
        self.assertEqual(self.go("start", "P1")[0], 2, "오래 쉬었어도 이어받는다고 말해야 훅이 걸린다")
        self.assertEqual(self.go("plan", "--goal", RAW, stdin=plan(pieces=[{"title": "가", "covers": ["C1", "C2"], "run": ["ls"]}, {"title": "나", "covers": ["C1"], "run": "x"}]))[0], 2)


class Hook(Base):
    def stop(self, **kw):
        out = goal.hook({"session_id": "s-1", **kw})
        return (out or {}).get("decision"), out

    def test_blocks_only_the_owner(self):
        self.begin()
        self.assertEqual(self.stop()[0], "block")
        self.assertIsNone(goal.hook({"session_id": "other"}))
        self.assertIsNone(self.stop(agent_id="a1")[0])
        self.assertIsNone(self.stop(background_tasks=[{"status": "running"}])[0])

    def test_lets_go_when_nothing_moves_and_catches_again_after_progress(self):
        self.begin()
        self.assertEqual([self.stop()[0] for _ in range(4)], ["block", "block", "block", None])
        self.go("start", "P1")
        self.assertEqual(self.stop()[0], "block")

    def test_waits_for_the_user_only_when_nothing_else_is_possible(self):
        self.begin()
        self.piece("P1", "spine")
        self.go("block", "P2", "--ask", "유료로 할까요?")
        self.assertEqual(self.stop()[0], "block")
        self.piece("P3", "view")
        self.assertIsNone(self.stop()[0])
        self.go("open", "P2")
        self.assertEqual(self.stop()[0], "block")

    def test_pause_and_resume(self):
        self.begin()
        self.assertEqual(self.go("pause")[0], 2)
        self.go("pause", "--user", "잠깐 멈춰")
        self.assertIsNone(self.stop()[0])
        self.go("resume")
        self.assertEqual(self.stop()[0], "block")

    def test_hook_never_breaks_the_session(self):
        self.begin()
        goal.attached("s-1").write_text("{깨짐")
        p = subprocess.run([sys.executable, str(HERE / "goal.py"), "hook"], input='{"session_id":"s-1"}', capture_output=True, text=True, encoding="utf-8", env=os.environ)
        self.assertEqual(p.returncode, 0)
        self.assertNotIn("block", p.stdout)


class Handover(Base):
    def test_another_session_must_ask_to_take_over(self):
        self.begin()
        self.piece("P1", "spine")
        os.environ["HYPER_GOAL_SESSION"] = "s-2"
        self.assertEqual(self.go("next")[0], 0)
        self.assertEqual(self.go("review")[0], 0, "리뷰어에게 줄 글은 장부를 바꾸지 않으니 누구나 볼 수 있다")
        self.assertEqual(self.ok_review()[0], 2)
        self.assertEqual(self.go("start", "P2")[0], 2)
        self.assertEqual(self.go("resume")[0], 0)
        self.assertEqual(self.go("start", "P2")[0], 0)
        self.assertIsNone(goal.hook({"session_id": "s-1"}), "넘겨준 세션은 더 붙잡지 않는다")


if __name__ == "__main__":
    unittest.main()
