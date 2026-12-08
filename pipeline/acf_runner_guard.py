#!/usr/bin/env python3
"""acf_runner_guard — сторож самоподнятия CI-инфры aicontent-factory (t_ea04a09c).

Инцидент 12.11: контейнеры gh-runner-* удалены, scheduled workflows disabled_manually,
прогонов не было 10 дней, а разборы списывали простой на «мёртвые модели». Гард падает
(exit 1) с сигнатурами:
  RUNNERS_ZERO        — 0 online self-hosted раннеров в репо (total_count==0 или все offline);
  WORKFLOW_DISABLED   — у планового (schedule) workflow state != active;
  NO_RUNS_6H          — ни одного прогона за последние 6 ч при активных планировщиках;
  OWNING_SLOT_RATE    — green-доля слотов daily-owning за 7 дней < 90% (критерий замера
                        t_c3cb2ecb/t_c87cd624). Считается по ОЖИДАЕМЫМ слотам (2/день из
                        cron в workflow), поэтому молча пропущенный слот = провал, как и
                        красный run: приёмка «>=90% scheduled success» меряется непрерывно,
                        а не разовой карточкой.
Тихий прогон (0 сигнатур) = exit 0, одна строка ok. Алерт — в Telegram (TG_BOT_TOKEN/
TG_CHAT_ID[/TG_THREAD_ID]); без секретов — только печать.

t_cdbb640d (H6), два изменения:
1) НАЙДЕННЫЙ выключенный плановый workflow, при наличии online-раннера, гард САМ включает обратно
   (PUT .../enable, allowlist RE_ENABLE_WF=daily-owning.yml) — не ждём ручного PUT.
2) exit-код: находки (RUNNERS_ZERO/WORKFLOW_DISABLED/NO_RUNS_6H/OWNING_SLOT_RATE) = алерт + exit 0,
   задача остаётся живой. Ненулевой код только при собственной поломке гарда (gh слеп, rc=2).
   Причина: 23.11 exit 1 на 5 подряд OWNING_SLOT_RATE дал auto-pause cron-задачи — сторож умер
   ровно тогда, когда был нужен, и disabled daily-owning простоял 26 дней.

Подмена gh для теста: env ACF_GUARD_GH=/path/to/stub (stub получает `api <path>`).
--dry-run только печатает. Тест: pipeline/test_acf_runner_guard.py.
"""
import datetime
import json
import os
import pathlib
import subprocess
import sys
import urllib.parse
import urllib.request

REPO = "mytab0r/aicontent-factory"
STALE_H = 6
# Замер слота (t_c87cd624): scheduled-слоты daily-owning и порог приёмки.
RATE_WF = "daily-owning.yml"
RATE_SLOTS_PER_DAY = 2   # cron "0 15,21 * * *" в .github/workflows/daily-owning.yml
RATE_WINDOW_D = 7
RATE_MIN = 0.90
GH = os.environ.get("ACF_GUARD_GH", "gh")
STATE = pathlib.Path(os.environ.get("ACF_GUARD_STATE", "/opt/data/state/acf_runner_guard.state"))
WF_DIR = pathlib.Path(__file__).resolve().parent.parent / ".github" / "workflows"

# t_cdbb640d (H6): авто-включение планового workflow, который выключен, когда online-раннер есть.
# Инцидент: daily-owning.yml был disabled_manually 26 дней — публикации стояли, никто не заметил,
# хотя сторож видел state!=active и слал алерт (пока сам не был выключен). Теперь: если раннер
# онлайн, гард сам делает PUT .../enable. Список намеренно узкий — только daily-owning: слепое
# включение ВСЕХ плановых может оживить канал/эксперимент, который владелец осознанно поставил на
# паузу. Расширяется через ACF_GUARD_REENABLE_WF (comma). ACF_GUARD_REENABLE=0 — выключить авто-включение.
REENABLE = os.environ.get("ACF_GUARD_REENABLE", "1") != "0"
RE_ENABLE_WF = set(filter(None, (os.environ.get("ACF_GUARD_REENABLE_WF", "daily-owning.yml")
                                .replace(" ", "").split(","))))
# t_cdbb640d: дедуп повторного алерта о той же находке (часы). 48 одинаковых сообщений/сутки —
# повод выключить сторожа руками (инцидент 23.11: paused ровно после серии OWNING_SLOT_RATE).
DEDUP_H = int(os.environ.get("ACF_GUARD_DEDUP_H", "6"))


def gh_json(path):
    r = subprocess.run([GH, "api", f"repos/{REPO}/{path}"], capture_output=True, text=True, timeout=120)
    if r.returncode:
        raise RuntimeError(f"gh api {path}: rc={r.returncode} {r.stderr[:200]}")
    return json.loads(r.stdout)


def scheduled_paths():
    """Имена файлов workflow с schedule-триггером из репо (по состоянию файлов на диске)."""
    out = set()
    for p in WF_DIR.glob("*.yml"):
        try:
            txt = p.read_text()
        except OSError:
            continue
        if "\nschedule:" in txt or txt.startswith("schedule:"):
            out.add(p.name)
    return out


def gh_put(path):
    """PUT через gh api (идемпотентно: enable у активного workflow = 204 без изменений)."""
    r = subprocess.run([GH, "api", "-X", "PUT", f"repos/{REPO}/{path}"],
                       capture_output=True, text=True, timeout=120)
    if r.returncode:
        raise RuntimeError(f"gh api PUT {path}: rc={r.returncode} {r.stderr[:200]}")


def re_enable(workflows, online):
    """t_cdbb640d: включить обратно разрешённые плановые workflow (RE_ENABLE_WF), которые
    выключены, пока есть online-раннер. Без раннера не включаем — джобу всё равно некому взять,
    а тихое включение в пустоту маскирует, что раннера нет (сигнал RUNNERS_ZERO остаётся).
    Идемпотентно; ошибка PUT по одному файлу не валит остальные. Возвращает список включённых."""
    if not REENABLE or not online:
        return []
    healed = []
    for w in workflows.get("workflows", []):
        name = w["path"].split("/")[-1]
        if name in RE_ENABLE_WF and w.get("state") != "active":
            try:
                gh_put(f"actions/workflows/{name}/enable")
                healed.append(name)
            except Exception as e:
                print(f"::warning::re-enable {name} failed: {e}")
    return healed


def slot_rate_runs(now=None):
    """Schedule-прогоны RATE_WF за окно (gh api). Возвращает (runs, expected_slots)."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    start = (now - datetime.timedelta(days=RATE_WINDOW_D)).date().isoformat()
    data = gh_json(f"actions/workflows/{RATE_WF}/runs?per_page=100&created=%3E%3D{start}")
    runs = [r for r in data.get("workflow_runs", []) if r.get("event") == "schedule"]
    return runs, RATE_SLOTS_PER_DAY * RATE_WINDOW_D


def check(runners, workflows, runs, now=None, sched=None, slots=None, healed=()):
    """Чистая функция: (runners, workflows, runs[, slots]) -> список сигнатур. Тестируется без сети.

    slots = (schedule_runs_RATE_WF, expected_slots) — замер доли зелёных слотов; None = не мерить
    (gh не отдал данные — молчать нельзя, но и врать нулём нельзя: сигнал NO_RUNS_6H уже сработает).
    healed = уже включённые авто-re-enable файлы — их WORKFLOW_DISABLED не сигналим (already repaired).
    """
    now = now or datetime.datetime.now(datetime.timezone.utc)
    sig = []
    online = [r for r in runners.get("runners", []) if r.get("status") == "online"]
    if runners.get("total_count", 0) == 0 or not online:
        sig.append("RUNNERS_ZERO")
    sched = sched if sched is not None else scheduled_paths()
    for w in workflows.get("workflows", []):
        name = w["path"].split("/")[-1]
        if name in sched and w["state"] != "active" and name not in healed:
            sig.append(f"WORKFLOW_DISABLED {name}")
    newest = max((r["created_at"] for r in runs.get("workflow_runs", [])), default=None)
    if not newest or (now - datetime.datetime.fromisoformat(newest)) > datetime.timedelta(hours=STALE_H):
        sig.append(f"NO_RUNS_{STALE_H}H")
    if slots:
        slot_runs, expected = slots
        green = sum(1 for r in slot_runs if r.get("conclusion") == "success")
        if expected and green / expected < RATE_MIN:
            sig.append(f"OWNING_SLOT_RATE {green}/{expected} {100 * green / expected:.0f}%")
    return sig


def alert(text):
    token, chat = os.environ.get("TG_BOT_TOKEN"), os.environ.get("TG_CHAT_ID")
    print(f"TG: {text}")
    if not token or not chat:
        print("TG skip: нет TG_BOT_TOKEN/TG_CHAT_ID")
        return False
    import urllib.parse
    data = {"chat_id": chat, "text": text[:4000], "disable_web_page_preview": "true"}
    if os.environ.get("TG_THREAD_ID"):
        data["message_thread_id"] = os.environ["TG_THREAD_ID"]
    try:
        urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage",
                               data=urllib.parse.urlencode(data).encode(), timeout=20)
        return True
    except Exception as e:
        print(f"TG fail: {type(e).__name__}")
        return False


def _load_state():
    """Предыдущее состояние: legacy = голая iso-метка времени -> без истории алертов."""
    try:
        data = json.loads(STATE.read_text())
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {}


def _save_state(now, alert_sig, alerted_at):
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps({"ts": now.isoformat(), "alert_sig": alert_sig,
                                 "alerted_at": alerted_at}))


def main():
    try:
        runners = gh_json("actions/runners?per_page=100")
        workflows = gh_json("actions/workflows?per_page=100")
        runs = gh_json("actions/runs?per_page=50")
        slots = slot_rate_runs()
    except Exception as e:
        print(f"ALERT acf-runner-guard: gh слеп: {e}")
        alert(f"🚨 acf-runner-guard: gh api недоступен: {e}")
        return 2
    now = datetime.datetime.now(datetime.timezone.utc)
    prev = _load_state()
    healed = re_enable(workflows, [r for r in runners.get("runners", []) if r.get("status") == "online"])
    sig = check(runners, workflows, runs, slots=slots, healed=healed)
    slot_runs, expected = slots
    green = sum(1 for r in slot_runs if r.get("conclusion") == "success")
    print(f"owning slots {RATE_WINDOW_D}d: green {green}/{expected}, fired {len(slot_runs)}")
    if healed:
        # t_cdbb640d: не молчаливый пропуск — включение обратно видно в TG (иначе «26 дней стояло»
        # повторится: state починили, но никто не узнал, что канал стоял).
        print("RE_ENABLED " + "; ".join(healed))
        alert(f"♻️ acf-runner-guard: раннер онлайн — включил обратно плановые workflow: "
              f"{', '.join(healed)}")
    if not sig:
        _save_state(now, [], None)
        print("ok: runners online, scheduled workflows active, runs fresh")
        return 0
    # t_cdbb640d (класс «сторож убил сам себя»): НАХОДКА != поломка сторожа. Раньше exit 1 на
    # RUNNERS_ZERO/WORKFLOW_DISABLED/OWNING_SLOT_RATE копил failure_streak; 23.11 5 подряд
    # OWNING_SLOT_RATE дали auto-pause задачи — сторож умер ровно тогда, когда был нужен, и
    # disabled daily-owning стоял 26 дней. Теперь находки = алерт в TG + exit 0 (задача жива).
    # Ненулевой код только на собственную поломку (gh слеп, rc=2): тогда сторожа надо чинить.
    print("ALERT acf-runner-guard: " + "; ".join(sig))
    # Дедуп: та же находка не спамит TG каждые 30 мин — только при смене набора сигналов или раз в
    # DEDUP_H ч (владелец всё равно видит, что проблема не ушла). Иначе 48 алертов/сутки = повод
    # выключить сторожа руками, что и случилось 23.11.
    changed = sig != prev.get("alert_sig")
    last = prev.get("alerted_at")
    stale = True
    if last:
        try:
            stale = (now - datetime.datetime.fromisoformat(last)) >= datetime.timedelta(hours=DEDUP_H)
        except Exception:
            stale = True
    if changed or stale:
        alert(f"🚨 acf-runner-guard: {'; '.join(sig)}. Диагностика: gh api repos/{REPO}/actions/runners")
        _save_state(now, sig, now.isoformat())
    else:
        print(f"(дедуп: тот же набор сигналов, следующий алерт <= {DEDUP_H} ч)")
        _save_state(now, sig, last)
    return 0


if __name__ == "__main__":
    sys.exit(main())
