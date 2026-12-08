#!/usr/bin/env python3
"""Тест acf_runner_guard (t_ea04a09c): негативные кейсы — гард обязан падать с сигнатурой.

Кейс 4 (end-to-end) — ровно по карточке: подмена `gh api` стабом с total_count:0 →
guard exit!=0 и сигнатура RUNNERS_ZERO в выводе.
"""
import json
import os
import subprocess
import sys
import tempfile
import datetime
import pathlib

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import acf_runner_guard as g  # noqa: E402

NOW = datetime.datetime(2026, 11, 22, 18, 0, tzinfo=datetime.timezone.utc)
SCHED = {"daily-owning.yml", "post-analytics.yml"}
OK_RUNNERS = {"total_count": 1, "runners": [{"name": "pc-acf-release", "status": "online"}]}
OK_WF = {"workflows": [{"path": ".github/workflows/daily-owning.yml", "state": "active"},
                       {"path": ".github/workflows/post-analytics.yml", "state": "active"}]}
OK_RUNS = {"workflow_runs": [{"created_at": (NOW - datetime.timedelta(hours=1)).isoformat()}]}


def case_healthy():
    assert g.check(OK_RUNNERS, OK_WF, OK_RUNS, now=NOW, sched=SCHED) == []


def case_zero_runners():
    sig = g.check({"total_count": 0, "runners": []}, OK_WF, OK_RUNS, now=NOW, sched=SCHED)
    assert sig == ["RUNNERS_ZERO"], sig
    # все offline — то же самое: раннер есть в списке, но джобу взять некому
    off = {"total_count": 1, "runners": [{"name": "pc-acf-release", "status": "offline"}]}
    assert g.check(off, OK_WF, OK_RUNS, now=NOW, sched=SCHED) == ["RUNNERS_ZERO"]


def case_disabled_workflow():
    wf = {"workflows": [{"path": ".github/workflows/daily-owning.yml", "state": "disabled_manually"},
                        {"path": ".github/workflows/post-analytics.yml", "state": "active"},
                        # ручной одноразовый workflow выключен — не сигнал
                        {"path": ".github/workflows/oneoff-thing.yml", "state": "disabled_manually"}]}
    assert g.check(OK_RUNNERS, wf, OK_RUNS, now=NOW, sched=SCHED) == ["WORKFLOW_DISABLED daily-owning.yml"]


def case_stale_runs():
    old = {"workflow_runs": [{"created_at": (NOW - datetime.timedelta(hours=7)).isoformat()}]}
    assert g.check(OK_RUNNERS, OK_WF, old, now=NOW, sched=SCHED) == ["NO_RUNS_6H"]
    assert g.check(OK_RUNNERS, OK_WF, {"workflow_runs": []}, now=NOW, sched=SCHED) == ["NO_RUNS_6H"]


def case_slot_rate():
    """Критерий замера t_c87cd624: green-доля слотов за 7 дней < 90% = сигнал."""
    slots_ok = ([{"conclusion": "success"}] * 13 + [{"conclusion": "failure"}], 14)   # 92.9%
    assert g.check(OK_RUNNERS, OK_WF, OK_RUNS, now=NOW, sched=SCHED, slots=slots_ok) == []
    slots_low = ([{"conclusion": "success"}] * 12 + [{"conclusion": "failure"}] * 2, 14)  # 85.7%
    assert g.check(OK_RUNNERS, OK_WF, OK_RUNS, now=NOW, sched=SCHED,
                   slots=slots_low) == ["OWNING_SLOT_RATE 12/14 86%"]
    # слоты молча не пришли (инцидент 12.11): 2 прогона из 14 ожидаемых — провал, не «нет данных»
    starved = ([{"conclusion": "success"}] * 2, 14)
    assert g.check(OK_RUNNERS, OK_WF, OK_RUNS, now=NOW, sched=SCHED,
                   slots=starved) == ["OWNING_SLOT_RATE 2/14 14%"]
    # skipped-слот с warning (rc=3) в GitHub = зелёный run -> считается success
    skipped_green = ([{"conclusion": "success"}] * 14, 14)
    assert g.check(OK_RUNNERS, OK_WF, OK_RUNS, now=NOW, sched=SCHED, slots=skipped_green) == []


def case_e2e_stub_gh():
    """Стаб вместо gh: runners=0 → exit!=0 + RUNNERS_ZERO; здоровые фикстуры → exit 0."""
    # e2e идёт по стенным часам (не NOW): иначе через 6 ч после NOW кейс «здоровый»
    # падал NO_RUNS_6H — тест-бомба замедленного действия.
    fresh_runs = {"workflow_runs": [{"created_at": (
        datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=30)).isoformat()}]}
    with tempfile.TemporaryDirectory() as td:
        stub = pathlib.Path(td, "gh")
        stub.write_text(f"""#!/bin/sh
case "$2" in
  *daily-owning.yml/runs*) cat <<'J'
{json.dumps({"workflow_runs": [{"event": "schedule", "conclusion": "success",
                                "created_at": (NOW - datetime.timedelta(hours=i)).isoformat()} for i in range(14)]})}
J
  ;;
  *actions/runners*) cat <<'J'
{json.dumps({"total_count": 0, "runners": []})}
J
  ;;
  *actions/workflows*) cat <<'J'
{json.dumps(OK_WF)}
J
  ;;
  *) cat <<'J'
{json.dumps(fresh_runs)}
J
  ;;
esac
""")
        stub.chmod(0o755)
        env = dict(os.environ, ACF_GUARD_GH=str(stub), ACF_GUARD_STATE=str(pathlib.Path(td, "state")))
        env.pop("TG_BOT_TOKEN", None)
        env.pop("TG_CHAT_ID", None)
        r = subprocess.run([sys.executable, g.__file__], capture_output=True, text=True, env=env, timeout=120)
        # t_cdbb640d: находка = алерт + exit 0 (задача жива, иначе auto-pause убивает сторожа);
        # сигнал по-прежнему в stdout — именно он уходит в TG.
        assert r.returncode == 0, (r.returncode, r.stdout, r.stderr)
        assert "RUNNERS_ZERO" in r.stdout, r.stdout
        print("e2e stub output:", r.stdout.strip())

        stub.write_text(stub.read_text().replace('"total_count": 0', '"total_count": 1')
                        .replace('"runners": []', '"runners": [{"name": "pc-acf-release", "status": "online"}]'))
        r = subprocess.run([sys.executable, g.__file__], capture_output=True, text=True, env=env, timeout=120)
        assert r.returncode == 0, (r.returncode, r.stdout, r.stderr)


def case_re_enable():
    """t_cdbb640d (H6): disabled daily-owning + online runner -> PUT enable, WORKFLOW_DISABLED
    по нему больше не сигналится; прочие disabled (вне allowlist) остаются сигналом; без раннера
    не включаем."""
    calls = []
    orig = g.gh_put
    g.gh_put = lambda path: calls.append(path)
    try:
        wf = {"workflows": [
            {"path": ".github/workflows/daily-owning.yml", "state": "disabled_manually"},
            {"path": ".github/workflows/post-analytics.yml", "state": "disabled_manually"},
            {"path": ".github/workflows/ci.yml", "state": "active"}]}
        healed = g.re_enable(wf, online=[{"status": "online"}])
        assert healed == ["daily-owning.yml"], healed
        assert calls == ["actions/workflows/daily-owning.yml/enable"], calls
        sig = g.check(OK_RUNNERS, wf, OK_RUNS, now=NOW,
                      sched={"daily-owning.yml", "post-analytics.yml", "ci.yml"}, healed=healed)
        assert sig == ["WORKFLOW_DISABLED post-analytics.yml"], sig
        # нет online-раннера -> не включаем (тихое включение в пустоту маскировало бы RUNNERS_ZERO)
        calls.clear()
        assert g.re_enable(wf, online=[]) == [] and calls == []
        # уже active -> PUT не шлём (идемпотентно тихо)
        calls.clear()
        assert g.re_enable({"workflows": [{"path": ".github/workflows/daily-owning.yml",
                                           "state": "active"}]}, online=[{"status": "online"}]) == []
        assert calls == []
    finally:
        g.gh_put = orig


def case_dedup():
    """t_cdbb640d: одна и та же находка не алертит каждые 30 мин (спам -> ручной pause сторожа);
    смена набора сигналов алертит сразу."""
    sent = []
    orig = (g.gh_json, g.re_enable, g.alert, g.STATE)
    with tempfile.TemporaryDirectory() as td:
        g.STATE = pathlib.Path(td, "state")
        g.re_enable = lambda wf, online: []

        def fake_gh(path):
            if "actions/runners" in path:
                return {"total_count": 0, "runners": []}          # RUNNERS_ZERO
            if "actions/workflows" in path:
                return OK_WF                                        # все активны
            if "daily-owning.yml/runs" in path:
                return {"workflow_runs": []}                        # нет слотов
            return {"workflow_runs": [{"created_at": datetime.datetime.now(
                datetime.timezone.utc).isoformat()}]}
        g.gh_json = fake_gh
        g.alert = lambda text: sent.append(text)
        try:
            assert g.main() == 0 and len(sent) == 1, sent           # первая находка -> алерт
            assert g.main() == 0 and len(sent) == 1, sent           # та же находка -> дедуп, тихо
            g.gh_json = lambda path: (
                OK_RUNNERS if "actions/runners" in path else
                OK_WF if "actions/workflows?" in path else
                {"workflow_runs": [{"event": "schedule", "conclusion": "success",
                                    "created_at": datetime.datetime.now(
                                        datetime.timezone.utc).isoformat()} for _ in range(14)]}
                if "daily-owning.yml/runs" in path else fake_gh(path))
            assert g.main() == 0 and len(sent) == 1, sent           # стало хорошо -> алертов нет
            g.gh_json = fake_gh
            assert g.main() == 0 and len(sent) == 2, sent           # RUNNERS_ZERO вернулся -> снова алерт
        finally:
            g.gh_json, g.re_enable, g.alert, g.STATE = orig


for fn in (case_healthy, case_zero_runners, case_disabled_workflow, case_stale_runs, case_slot_rate,
           case_re_enable, case_dedup, case_e2e_stub_gh):
    fn()
    print("ok", fn.__name__)
print("ALL OK")
