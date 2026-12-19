"""The study plan: stages of topics laid over a person's study days, up to the first job.

Nothing about the calendar is stored. The plan is an ordered list of topics, each worth a
number of study days; where every topic falls is worked out from what has really happened:
a day with a report moves the plan one step on, a study day without one pushes everything
after it a day later. So the dates always tell the truth, and a report handed in late puts
the plan back by itself.
"""
from dataclasses import dataclass
from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import services
from .models import Plan, PlanPause, PlanStage, PlanTopic, Report, User
from .services import Group, day_month, excused_days

HORIZON = 4000  # days the engine is willing to walk; a plan cannot run for eleven years


@dataclass
class Step:
    """One study day's worth of a topic: part 2 of 3 of «Docker, сети»."""
    topic: PlanTopic
    part: int
    parts: int


@dataclass
class Shift:
    start: date
    end: date
    kind: str      # missed, excused, pause — the plan moved later; extra — it moved earlier
    days: int
    reason: str = ""


@dataclass
class Timeline:
    steps: list[Step]
    done: list[tuple[Step, date]]
    ahead: list[tuple[Step, date]]
    shifts: list[Shift]
    baseline: date | None    # the last day if nothing had ever been missed
    finish: date | None      # the last day as things stand
    gaps: dict               # study day without a report -> (missed | excused | pause, reason)

    @property
    def lag(self) -> int:
        """Calendar days the finish has moved; negative when ahead of the plan."""
        return (self.finish - self.baseline).days if self.finish and self.baseline else 0

    def count(self, kind: str) -> int:
        return sum(shift.days for shift in self.shifts if shift.kind == kind)


def paused_days(pauses: list[PlanPause], weekdays: list[int]) -> dict[date, str]:
    """A pause is so many study days off, counted from its first day."""
    off: dict[date, str] = {}
    for pause in pauses:
        day, left = date.fromisoformat(pause.day), pause.days
        for _ in range(HORIZON):
            if left <= 0:
                break
            if day.weekday() in weekdays:
                off[day] = pause.reason
                left -= 1
            day += timedelta(days=1)
    return off


def build(start: date, topics: list[PlanTopic], weekdays: list[int], reports: set[date],
          excused: set[date], paused: dict[date, str], today: date) -> Timeline:
    """Lays the topics over the calendar. Pure: the same facts always give the same dates."""
    steps = [Step(topic, part, topic.days) for topic in topics if not topic.skipped
             for part in range(1, topic.days + 1)]
    weekdays = weekdays or list(range(7))
    # If every study day from the start had a report.
    baseline, day, left = None, start, len(steps)
    for _ in range(HORIZON):
        if left <= 0:
            break
        if day.weekday() in weekdays:
            baseline, left = day, left - 1
        day += timedelta(days=1)

    done: list[tuple[Step, date]] = []
    shifts: list[Shift] = []
    gaps: dict[date, tuple[str, str]] = {}
    chain = False  # the previous study day was a shift too: one stretch, not two entries

    def shift(day: date, kind: str, reason: str = ""):
        nonlocal chain
        last = shifts[-1] if shifts else None
        if chain and last and (last.kind, last.reason) == (kind, reason):
            last.end, last.days = day, last.days + 1
        else:
            shifts.append(Shift(day, day, kind, 1, reason))
        chain = True
        if kind != "extra":
            gaps[day] = (kind, reason)

    day = start
    while day < today and (today - start).days < HORIZON:
        study = day.weekday() in weekdays
        if day in reports:
            if len(done) < len(steps):
                done.append((steps[len(done)], day))
                if not study or day in paused:
                    shift(day, "extra")  # worked on a day off: the plan moved a day closer
                else:
                    chain = False
        elif study and len(done) < len(steps):
            if day in paused:
                shift(day, "pause", paused[day])
            elif day in excused:
                shift(day, "excused")
            else:
                shift(day, "missed")
        day += timedelta(days=1)

    ahead: list[tuple[Step, date]] = []
    day = max(today, start)
    if day == today and today in reports and len(done) < len(steps):
        done.append((steps[len(done)], today))
        day += timedelta(days=1)
    index = len(done)
    for _ in range(HORIZON):
        if index >= len(steps):
            break
        if day.weekday() in weekdays and day not in paused:
            ahead.append((steps[index], day))
            index += 1
        elif day in paused and day.weekday() in weekdays:
            gaps[day] = ("pause", paused[day])
        day += timedelta(days=1)
    finish = ahead[-1][1] if ahead else done[-1][1] if done else None
    return Timeline(steps, done, ahead, shifts, baseline, finish, gaps)


# ---- reading -----------------------------------------------------------------------------


def load(db: Session, user: User):
    plan = db.scalar(select(Plan).where(Plan.user_id == user.id))
    if plan is None:
        return None, [], [], []
    stages = list(db.scalars(select(PlanStage).where(PlanStage.plan_id == plan.id)
                             .order_by(PlanStage.position, PlanStage.id)))
    order = {stage.id: index for index, stage in enumerate(stages)}
    topics = sorted(db.scalars(select(PlanTopic).where(PlanTopic.plan_id == plan.id)),
                    key=lambda topic: (order.get(topic.stage_id, 0), topic.position, topic.id))
    pauses = list(db.scalars(select(PlanPause).where(PlanPause.plan_id == plan.id)
                             .order_by(PlanPause.day)))
    return plan, stages, topics, pauses


def timeline(db: Session, user: User, plan: Plan, topics, pauses, today: date) -> Timeline:
    start = date.fromisoformat(plan.start_date)
    reports = {date.fromisoformat(day) for day in db.scalars(select(Report.learning_date).where(
        Report.author_id == user.id, Report.status == "published",
        Report.learning_date >= plan.start_date))}
    excused = excused_days(db, user.group_id, user.id)[user.id]
    return build(start, topics, user.weekdays, reports, excused,
                 paused_days(pauses, user.weekdays or list(range(7))), today)


def day_label(day: date, today: date) -> str:
    if day == today:
        return "сегодня"
    if day == today + timedelta(days=1):
        return "завтра"
    if day == today - timedelta(days=1):
        return "вчера"
    return day_month(day) + ("" if day.year == today.year else f" {day.year}")


def topic_brief(topic: PlanTopic, stage_title: str, part: int = 1) -> dict:
    return {"id": topic.id, "title": topic.title, "stage": stage_title, "body": topic.body,
            "task": topic.task, "links": topic.links or [], "days": topic.days, "part": part}


WEEKDAYS = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]


def days_json(line: Timeline, start: date, today: date, titles: dict) -> list[dict]:
    """The plan day by day, from its first day to the finish.

    Days off in a row come as one narrow entry; a study day without a report says why."""
    steps = {day: (step, "done") for step, day in line.done}
    steps |= {day: (step, "todo") for step, day in line.ahead}
    day = start
    last = max(line.finish or today, today)
    out: list[dict] = []
    while day <= last and len(out) < 1500:
        name = f"{WEEKDAYS[day.weekday()]} {day.day} {services.MONTHS_GENITIVE[day.month - 1][:3]}"
        rel = "сегодня" if day == today else "завтра" if day == today + timedelta(days=1) else ""
        base = {"date": day.isoformat(), "label": name, "rel": rel}
        if day in steps:
            step, kind = steps[day]
            out.append({**base, "kind": kind, "topic_id": step.topic.id,
                        "stage_id": step.topic.stage_id,
                        "stage": titles.get(step.topic.stage_id, ""), "title": step.topic.title,
                        "part": step.part, "parts": step.parts})
        elif day in line.gaps:
            kind, reason = line.gaps[day]
            out.append({**base, "kind": kind, "words": reason or SHIFT_WORDS[kind]})
        elif out and out[-1]["kind"] == "off" and not rel and not out[-1]["rel"]:
            out[-1]["label"] = out[-1]["label"].split("–")[0].split()[0] + "–" + WEEKDAYS[day.weekday()]
        else:
            out.append({**base, "kind": "off", "label": WEEKDAYS[day.weekday()] if not rel else name})
        day += timedelta(days=1)
    return out


SHIFT_WORDS = {"missed": "пропуск", "excused": "разрешённый пропуск", "pause": "пауза",
               "extra": "учёба в выходной"}


def summary(line: Timeline, today: date) -> dict:
    """The few numbers every screen shows about a plan."""
    total, done = len(line.steps), len(line.done)
    return {
        "total_days": total, "done_days": done,
        "percent": round(100 * done / total) if total else 0,
        "finished": total > 0 and done >= total,
        "finish": line.finish.isoformat() if line.finish else None,
        "finish_label": day_label(line.finish, today) if line.finish else None,
        "baseline": line.baseline.isoformat() if line.baseline else None,
        "baseline_label": day_label(line.baseline, today) if line.baseline else None,
        "lag_days": line.lag,
        "missed": line.count("missed"), "excused": line.count("excused"),
        "paused": line.count("pause"), "extra": line.count("extra"),
    }


def plan_json(db: Session, group: Group, viewer: User, target: User) -> dict:
    today = services.current_date(group.settings)
    plan, stages, topics, pauses = load(db, target)
    base = {"user": group.brief(target.id), "can_edit": viewer.role == "admin",
            "is_mine": viewer.id == target.id}
    if plan is None:
        return {**base, "exists": False}
    line = timeline(db, target, plan, topics, pauses, today)
    titles = {stage.id: stage.title for stage in stages}
    done_parts: dict[str, int] = {}
    last_done: dict[str, date] = {}
    for step, day in line.done:
        done_parts[step.topic.id] = done_parts.get(step.topic.id, 0) + 1
        last_done[step.topic.id] = day
    first_ahead: dict[str, date] = {}
    for step, day in line.ahead:
        first_ahead.setdefault(step.topic.id, day)
    current = line.ahead[0][0].topic.id if line.ahead else None

    def topic_json(topic: PlanTopic) -> dict:
        parts = done_parts.get(topic.id, 0)
        state = ("skipped" if topic.skipped else "done" if parts >= topic.days
                 else "current" if topic.id == current else "todo")
        day = last_done.get(topic.id) if state == "done" else first_ahead.get(topic.id)
        return {**topic_brief(topic, titles.get(topic.stage_id, "")), "skipped": topic.skipped,
                "state": state, "done_days": parts,
                "date": day.isoformat() if day else None,
                "date_label": day_label(day, today) if day else None}

    stage_rows = []
    for stage in stages:
        rows = [topic_json(topic) for topic in topics if topic.stage_id == stage.id]
        live = [row for row in rows if not row["skipped"]]
        total = sum(row["days"] for row in live)
        passed = sum(row["done_days"] for row in live)
        stage_rows.append({
            "id": stage.id, "title": stage.title, "total_days": total, "done_days": passed,
            "state": "done" if total and passed >= total
            else "current" if any(row["state"] == "current" for row in rows) else "todo",
            "topics": rows})
    today_step = None
    if today in {day for _, day in line.done}:
        step = next(step for step, day in line.done if day == today)
        today_step = {**topic_brief(step.topic, titles.get(step.topic.stage_id, ""), step.part),
                      "done": True}
    elif line.ahead and line.ahead[0][1] == today:
        step = line.ahead[0][0]
        today_step = {**topic_brief(step.topic, titles.get(step.topic.stage_id, ""), step.part),
                      "done": False}
    upcoming = [{"date": day.isoformat(), "label": day_label(day, today),
                 "title": step.topic.title, "stage": titles.get(step.topic.stage_id, ""),
                 "topic_id": step.topic.id, "part": step.part, "parts": step.parts}
                for step, day in line.ahead if day > today][:7]
    shifts = [{"start": item.start.isoformat(),
               "label": day_month(item.start) if item.start == item.end
               else f"{day_month(item.start)} – {day_month(item.end)}",
               "kind": item.kind, "words": item.reason or SHIFT_WORDS[item.kind],
               "days": -item.days if item.kind == "extra" else item.days}
              for item in reversed(line.shifts)][:60]
    return {
        **base, "exists": True, "id": plan.id, "title": plan.title, "goal": plan.goal,
        "start": plan.start_date, "start_label": day_label(date.fromisoformat(plan.start_date), today),
        **summary(line, today),
        "today": today_step, "upcoming": upcoming, "stages": stage_rows, "shifts": shifts,
        "days": days_json(line, date.fromisoformat(plan.start_date), today, titles),
        "pauses": [{"id": pause.id, "day": pause.day, "days": pause.days, "reason": pause.reason,
                    "label": day_month(date.fromisoformat(pause.day))} for pause in pauses],
    }


def plans_json(db: Session, group: Group) -> dict:
    """Everyone's plan in one line each: how far, when it ends, how much it has slipped."""
    today = services.current_date(group.settings)
    rows = []
    for user in group.active:
        plan, _, topics, pauses = load(db, user)
        row = {"user": group.brief(user.id), "exists": plan is not None}
        if plan is not None:
            row |= {"title": plan.title, **summary(timeline(db, user, plan, topics, pauses, today),
                                                   today)}
        rows.append(row)
    rows.sort(key=lambda row: (not row["exists"], row.get("finish") or "9999"))
    return {"rows": rows}


def step_today(db: Session, group: Group, user: User, day: date | None = None) -> dict | None:
    """What the plan asks for on the given day (today by default): for the report form."""
    today = services.current_date(group.settings)
    plan, stages, topics, pauses = load(db, user)
    if plan is None:
        return None
    line = timeline(db, user, plan, topics, pauses, today)
    titles = {stage.id: stage.title for stage in stages}
    wanted = day or today
    for step, when in line.done + line.ahead:
        if when == wanted:
            return topic_brief(step.topic, titles.get(step.topic.stage_id, ""), step.part)
    # A missed day being made up, or work on a day off: the topic that is waiting next.
    if line.ahead:
        step = line.ahead[0][0]
        return topic_brief(step.topic, titles.get(step.topic.stage_id, ""), step.part)
    return None


# ---- a ready-made plan --------------------------------------------------------------------

# (stage, [(topic, study days, what to learn, what to do)])
DEVOPS = [
    ("Linux", [
        ("Командная строка", 3, "Навигация, файлы, права, pipes, перенаправления, man.",
         "Пройти 30 заданий в терминале без мыши; записать 20 команд, которые пригодились."),
        ("Пользователи и права", 2, "Пользователи, группы, chmod, chown, sudo, umask.",
         "Завести пользователя для сервиса с доступом только к своей папке."),
        ("Процессы и systemd", 3, "ps, top, сигналы, systemctl, journalctl, свои unit-файлы.",
         "Написать unit, который поднимает свой скрипт и перезапускает его при падении."),
        ("Пакеты, диски, файловые системы", 2, "apt, df, du, lsblk, mount, fstab, LVM в общих чертах.",
         "Подключить второй диск, смонтировать и прописать в fstab."),
        ("Bash-скрипты", 4, "Переменные, условия, циклы, функции, коды возврата, set -euo pipefail.",
         "Скрипт бэкапа папки с ротацией и логом; запуск по cron."),
        ("SSH и работа с удалённым сервером", 2, "Ключи, config, scp, rsync, туннели, tmux.",
         "Поднять VPS, закрыть вход по паролю, настроить вход по ключу."),
    ]),
    ("Сети", [
        ("Модель сети и IP", 3, "OSI/TCP-IP, адреса, маски, маршруты, NAT, порты.",
         "Нарисовать путь запроса от браузера до сервера; посчитать 10 подсетей."),
        ("DNS и HTTP", 3, "Записи DNS, dig, HTTP-методы и коды, заголовки, TLS, curl.",
         "Разобрать запрос к сайту через curl -v и dig +trace, описать каждый шаг."),
        ("Диагностика сети", 2, "ping, traceroute, ss, tcpdump, iptables/nftables в общих чертах.",
         "Найти, почему не отвечает порт: три разных поломки на своей VM."),
        ("Nginx", 3, "Виртуальные хосты, reverse proxy, TLS, логи, базовый тюнинг.",
         "Поднять сайт за Nginx с сертификатом Let's Encrypt и проксированием на приложение."),
    ]),
    ("Git", [
        ("Основы Git", 2, "Коммиты, ветки, merge, remote, .gitignore.",
         "Вести свой репозиторий с заметками: по коммиту на каждую тему."),
        ("Командная работа", 3, "Pull request, rebase, конфликты, cherry-pick, revert, git flow и trunk.",
         "Сделать PR с конфликтом и разрешить его двумя способами."),
    ]),
    ("Python для автоматизации", [
        ("Основы Python", 4, "Типы, функции, модули, исключения, venv, pip.",
         "Скрипт, который разбирает лог Nginx и считает топ адресов и кодов ответа."),
        ("Работа с API и файлами", 3, "requests, json, yaml, argparse, subprocess.",
         "CLI-утилита: проверяет список сайтов и пишет отчёт в файл."),
    ]),
    ("Docker", [
        ("Контейнеры и образы", 3, "Что такое контейнер, образы, слои, реестр, базовые команды.",
         "Запустить три готовых сервиса, зайти внутрь, посмотреть логи и ресурсы."),
        ("Dockerfile", 3, "Инструкции, кэш слоёв, multi-stage, размер и безопасность образа.",
         "Упаковать своё приложение; уменьшить образ минимум вдвое."),
        ("Сети и тома", 2, "bridge, host, пользовательские сети, volumes, bind mounts.",
         "Два контейнера в своей сети находят друг друга по имени; данные переживают пересоздание."),
        ("Docker Compose", 4, "Сервисы, зависимости, переменные, healthcheck, профили.",
         "Приложение + база + Nginx одной командой; описать в README."),
    ]),
    ("CI/CD", [
        ("Идея CI/CD и GitHub Actions", 3, "Пайплайн, стадии, раннеры, секреты, артефакты, кэш.",
         "Пайплайн: линтер и тесты на каждый PR."),
        ("Сборка и публикация образов", 3, "Теги, реестр, сборка в CI, сканирование образов.",
         "По пушу в main образ собирается и уезжает в реестр с тегом коммита."),
        ("Деплой из пайплайна", 4, "Окружения, ручное подтверждение, откат, стратегии выкладки.",
         "Автодеплой на свой VPS с возможностью отката на прошлую версию."),
    ]),
    ("Облако", [
        ("Основы облака", 3, "Регионы, IAM, сети (VPC), виртуальные машины, диски, стоимость.",
         "Поднять VM в облаке руками, закрыть лишние порты, посчитать цену в месяц."),
        ("Хранилища и базы", 3, "Объектное хранилище, управляемые базы, бэкапы.",
         "Бэкап базы в объектное хранилище по расписанию с проверкой восстановления."),
        ("Балансировка и масштабирование", 2, "Load balancer, группы машин, health checks.",
         "Два экземпляра приложения за балансировщиком; убить один и проверить, что сайт жив."),
    ]),
    ("Terraform и Ansible", [
        ("Terraform: основы", 4, "Провайдеры, ресурсы, state, переменные, outputs, plan/apply.",
         "Описать кодом VM, сеть и правила доступа; уничтожить и поднять заново."),
        ("Terraform: модули и state", 3, "Модули, удалённый state, блокировки, окружения.",
         "Вынести сеть в модуль, хранить state удалённо, завести dev и prod."),
        ("Ansible", 5, "Inventory, playbook, роли, шаблоны, handlers, vault.",
         "Роль, которая из чистой VM делает сервер с Docker, Nginx и своим приложением."),
    ]),
    ("Kubernetes", [
        ("Архитектура и первые объекты", 4, "Control plane, nodes, Pod, Deployment, Service, kubectl.",
         "Локальный кластер (kind/minikube): выкатить приложение и открыть его наружу."),
        ("Конфигурация и хранение", 3, "ConfigMap, Secret, volumes, PVC, StatefulSet.",
         "Приложение с базой: настройки из ConfigMap, пароль из Secret, данные на PVC."),
        ("Сеть и доступ", 4, "Service-типы, Ingress, DNS в кластере, NetworkPolicy.",
         "Два сервиса за одним Ingress с TLS; запретить лишний трафик политикой."),
        ("Надёжность", 4, "Probes, requests/limits, HPA, rolling update, откат, PDB.",
         "Выкатить сломанную версию и откатить; настроить автоскейлинг под нагрузкой."),
        ("Helm", 4, "Чарты, values, шаблоны, зависимости, релизы.",
         "Свой чарт для приложения с разными values для dev и prod."),
        ("GitOps", 3, "Argo CD: приложения, синхронизация, откат через Git.",
         "Кластер сам подтягивает изменения из репозитория; откат одним revert."),
    ]),
    ("Наблюдаемость", [
        ("Метрики: Prometheus и Grafana", 4, "Экспортёры, PromQL, дашборды, alertmanager.",
         "Дашборд по своему приложению и алерт в Telegram, когда оно недоступно."),
        ("Логи и трассировка", 3, "Сбор логов (Loki/ELK), структурированные логи, основы трейсинга.",
         "Логи приложения ищутся по запросу в одном месте."),
        ("Инциденты", 2, "SLI/SLO, on-call, postmortem.",
         "Устроить себе аварию и написать разбор по шаблону postmortem."),
    ]),
    ("Безопасность", [
        ("Секреты и доступы", 2, "Хранение секретов, наименьшие права, ротация ключей.",
         "Убрать все секреты из репозитория и пайплайна в хранилище секретов."),
        ("Безопасность контейнеров и кластера", 3, "Сканирование образов, non-root, RBAC, политики.",
         "Образ без root и уязвимостей high; сервисный аккаунт с минимальными правами."),
    ]),
    ("Проект и поиск работы", [
        ("Итоговый проект", 10, "Всё вместе: код → CI → образ → Terraform → Kubernetes → мониторинг.",
         "Публичный репозиторий с проектом и README, по которому его можно поднять с нуля."),
        ("Резюме и профиль", 3, "Резюме на одну страницу, GitHub, LinkedIn, описание проекта.",
         "Резюме на русском и английском; оформленный профиль с проектом."),
        ("Подготовка к собеседованиям", 6, "Типовые вопросы по Linux, сетям, Docker, Kubernetes, CI/CD.",
         "Письменно ответить на 100 вопросов; два пробных собеседования."),
        ("Отклики и собеседования", 15, "Каждый день: отклики, тестовые, разбор вопросов после собеседований.",
         "5 откликов в день; после каждого собеседования — список вопросов и что подтянуть."),
    ]),
]


FRONTEND = [
    ("Вёрстка", [
        ("HTML и семантика", 3, "Теги, формы, доступность, структура страницы.",
         "Сверстать страницу статьи и форму заявки без единого div там, где есть тег."),
        ("CSS: основа", 4, "Каскад, специфичность, блочная модель, единицы, переменные.",
         "Сверстать карточку товара по макету пиксель в пиксель."),
        ("Flexbox и Grid", 4, "Оси, выравнивание, сетки, auto-fit, области.",
         "Собрать сетку каталога и шапку, которые не ломаются от 320 до 1920."),
        ("Адаптив", 3, "Media и container queries, clamp, картинки под экран.",
         "Адаптировать лендинг под телефон, планшет и ноутбук."),
    ]),
    ("JavaScript", [
        ("Язык", 6, "Типы, функции, замыкания, this, прототипы, классы, модули.",
         "Решить 40 задач; объяснить вслух замыкание и this на своих примерах."),
        ("Асинхронность", 4, "Event loop, промисы, async/await, fetch, отмена запросов.",
         "Поиск с подсказками: debounce, отмена старого запроса, состояния загрузки."),
        ("DOM и события", 3, "Дерево, делегирование, формы, хранилища браузера.",
         "Список дел без библиотек: добавление, фильтры, сохранение."),
    ]),
    ("TypeScript", [
        ("Типы", 4, "Примитивы, объединения, сужение, интерфейсы, дженерики.",
         "Перевести список дел на TypeScript со strict без any."),
        ("Типы в деле", 3, "Утилиты, типы для API, zod, tsconfig.",
         "Описать типами ответы настоящего API и проверить их на входе."),
    ]),
    ("React", [
        ("Компоненты и состояние", 5, "JSX, props, state, списки, формы, подъём состояния.",
         "Каталог с фильтрами и корзиной на одном экране."),
        ("Хуки", 4, "useEffect, useMemo, useRef, свои хуки, правила хуков.",
         "Вынести загрузку данных и работу с формой в свои хуки."),
        ("Маршруты и данные", 4, "React Router, загрузка, кеш запросов, ошибки и пустые состояния.",
         "Каталог, страница товара и корзина с настоящим API."),
        ("Состояние приложения", 3, "Context, Zustand или Redux Toolkit: когда что.",
         "Перенести корзину и вход в общее хранилище."),
    ]),
    ("Инструменты", [
        ("Git и командная работа", 2, "Ветки, rebase, pull request, ревью.",
         "Провести три pull request через ревью в своём проекте."),
        ("Сборка и качество", 3, "Vite, ESLint, Prettier, переменные окружения.",
         "Настроить проект с нуля: сборка, линтер, проверки перед коммитом."),
        ("Тесты", 4, "Vitest, Testing Library, что стоит тестировать.",
         "Покрыть тестами корзину и форму заказа."),
    ]),
    ("Продакшен", [
        ("Скорость и доступность", 4, "Core Web Vitals, ленивая загрузка, клавиатура, скринридер.",
         "Довести свой проект до 90+ в Lighthouse по всем четырём оценкам."),
        ("Next.js", 5, "Серверные компоненты, маршруты, загрузка данных, выкладка.",
         "Переписать каталог на Next.js и выложить его."),
    ]),
    ("Проект и работа", [
        ("Большой проект", 12, "Приложение целиком: вход, данные, формы, тесты, выкладка.",
         "Проект в портфолио с README, демо и историей коммитов."),
        ("Резюме и собеседования", 12, "Резюме, вопросы по JS и React, задачи на код вживую.",
         "5 откликов в день; после каждого собеседования — список вопросов."),
    ]),
]

QA = [
    ("Основы тестирования", [
        ("Что такое качество", 2, "Цели тестирования, виды, уровни, жизненный цикл дефекта.",
         "Описать своими словами 10 видов тестирования с примером на знакомом приложении."),
        ("Тест-дизайн", 5, "Классы эквивалентности, границы, таблицы решений, состояния, попарное.",
         "Составить проверки для формы регистрации каждой техникой."),
        ("Документация", 3, "Чек-листы, тест-кейсы, баг-репорты, тест-план.",
         "Написать 30 кейсов и 10 баг-репортов на настоящий сайт."),
    ]),
    ("Веб и API", [
        ("Как работает веб", 3, "HTTP, методы, статусы, cookies, кеш, DevTools.",
         "Разобрать в DevTools вход на сайт: запросы, ответы, хранилища."),
        ("Тестирование API", 5, "REST, JSON, Postman, коллекции, переменные, проверки.",
         "Коллекция из 40 запросов с проверками для открытого API."),
        ("Базы данных", 4, "SQL: select, join, group by, подзапросы.",
         "Решить 50 задач на SQL; проверить данные приложения запросами."),
    ]),
    ("Мобильное и инструменты", [
        ("Мобильное тестирование", 4, "Android и iOS, прерывания, сеть, разрешения, логи.",
         "Протестировать приложение на телефоне по своему чек-листу, снять логи."),
        ("Трекеры и процессы", 2, "Jira, Scrum, Kanban, оценки, релизы.",
         "Провести воображаемый спринт: задачи, баги, отчёт о тестировании."),
        ("Git и командная строка", 3, "Команды терминала, ветки, pull request.",
         "Хранить свои кейсы и коллекции в репозитории с историей."),
    ]),
    ("Автоматизация", [
        ("Python для тестировщика", 8, "Синтаксис, функции, коллекции, классы, pytest.",
         "20 тестов на pytest для своих функций, с параметрами и фикстурами."),
        ("Автотесты API", 5, "requests, схемы, фикстуры, отчёты Allure.",
         "Перевести коллекцию Postman в автотесты с отчётом."),
        ("Автотесты интерфейса", 7, "Playwright, локаторы, ожидания, Page Object.",
         "15 сценариев для интернет-магазина: вход, поиск, корзина, заказ."),
        ("CI", 3, "GitHub Actions: запуск тестов на каждый коммит, отчёты.",
         "Тесты сами запускаются на pull request и публикуют отчёт."),
    ]),
    ("Проект и работа", [
        ("Проект в портфолио", 10, "Тест-план, кейсы, баги и автотесты для одного продукта.",
         "Репозиторий, по которому видно весь путь: от плана до отчёта."),
        ("Резюме и собеседования", 10, "Резюме, теория, задачи на тест-дизайн, SQL вживую.",
         "5 откликов в день; после каждого собеседования — список вопросов."),
    ]),
]

PYTHON = [
    ("Python", [
        ("Основа языка", 6, "Типы, условия, циклы, функции, коллекции, исключения.",
         "Решить 60 задач; написать консольный учёт расходов."),
        ("Классы и модули", 4, "Классы, dataclass, протоколы, пакеты, виртуальные окружения.",
         "Переписать учёт расходов на классах, разложить по модулям."),
        ("Итераторы и декораторы", 3, "Генераторы, контекстные менеджеры, декораторы, typing.",
         "Свой декоратор повторов и кеша с тестами."),
        ("Тесты", 3, "pytest, фикстуры, параметры, моки.",
         "Покрыть учёт расходов тестами на 90%."),
    ]),
    ("Данные", [
        ("SQL и PostgreSQL", 6, "Запросы, join, индексы, транзакции, планы запросов.",
         "Спроектировать базу магазина; 50 запросов к ней."),
        ("ORM и миграции", 4, "SQLAlchemy, сессии, связи, Alembic.",
         "Перевести магазин на SQLAlchemy с миграциями."),
        ("Redis", 2, "Ключи, время жизни, кеш, очереди.",
         "Закешировать тяжёлый запрос и замерить разницу."),
    ]),
    ("Веб", [
        ("HTTP и REST", 3, "Методы, статусы, заголовки, авторизация, проектирование API.",
         "Описать API магазина в OpenAPI до написания кода."),
        ("FastAPI", 7, "Маршруты, pydantic, зависимости, ошибки, фоновые задачи.",
         "API магазина: товары, корзина, заказы, вход по токену."),
        ("Асинхронность", 4, "asyncio, async/await, httpx, где это нужно, а где нет.",
         "Сервис, который опрашивает 100 адресов одновременно, с ограничением."),
        ("Очереди и фоновые задачи", 3, "Celery или arq, повторы, идемпотентность.",
         "Отправка писем о заказе через очередь с повторами."),
    ]),
    ("Инфраструктура", [
        ("Git и ревью", 2, "Ветки, rebase, pull request, осмысленные коммиты.",
         "Провести проект через pull request с ревью."),
        ("Docker", 4, "Образы, Dockerfile, compose, тома, сети.",
         "API, база и Redis поднимаются одной командой."),
        ("CI и выкладка", 4, "GitHub Actions, линтеры, тесты, деплой на VPS.",
         "Каждый коммит в main сам проверяется и выкладывается."),
        ("Логи и ошибки", 2, "Структурные логи, Sentry, метрики.",
         "По логам можно восстановить путь любого заказа."),
    ]),
    ("Проект и работа", [
        ("Большой проект", 12, "Сервис целиком: API, база, очередь, тесты, выкладка.",
         "Проект в портфолио с README, схемой и работающим адресом."),
        ("Алгоритмы для собеседований", 6, "Сложность, массивы, строки, хеш-таблицы, деревья.",
         "60 задач уровня easy и medium."),
        ("Резюме и собеседования", 10, "Резюме, вопросы по Python, базам и вебу.",
         "5 откликов в день; после каждого собеседования — список вопросов."),
    ]),
]

TEMPLATES = {"devops": DEVOPS, "frontend": FRONTEND, "qa": QA, "python": PYTHON}


def fill_from_template(db: Session, plan: Plan, template=DEVOPS):
    for index, (stage_title, topics) in enumerate(template):
        stage = PlanStage(plan_id=plan.id, title=stage_title, position=index)
        db.add(stage)
        db.flush()
        for place, (title, days, body, task) in enumerate(topics):
            db.add(PlanTopic(plan_id=plan.id, stage_id=stage.id, position=place, title=title,
                             days=days, body=body, task=task, links=[]))


def copy_plan(db: Session, source: User, plan: Plan):
    _, stages, topics, _ = load(db, source)
    for stage in stages:
        twin = PlanStage(plan_id=plan.id, title=stage.title, position=stage.position)
        db.add(twin)
        db.flush()
        for topic in topics:
            if topic.stage_id == stage.id:
                db.add(PlanTopic(plan_id=plan.id, stage_id=twin.id, position=topic.position,
                                 title=topic.title, days=topic.days, body=topic.body,
                                 task=topic.task, links=list(topic.links or []),
                                 skipped=topic.skipped))
