from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from .models import (
    ChatRead,
    Decision,
    Report,
    ReportMessage,
    Review,
    ReviewTarget,
    User,
    now,
    uid,
)
from .services import current_date


def bootstrap(engine, settings):
    with Session(engine) as db:
        db.execute(text("SELECT pg_advisory_xact_lock(77002841)"))
        if settings.demo_mode:
            seed_demo(db, settings)
            seed_demo_plans(db, settings)
        elif db.scalar(select(User).where(User.email == settings.admin_email)) is None:
            db.add(User(email=settings.admin_email, name="Влад", role="admin", status="active"))
        db.commit()


DEMO_PLANS = {
    "vanya@demo.invalid": ("devops", "DevOps-инженер", "Найти первую работу DevOps"),
    "ira@demo.invalid": ("frontend", "Frontend-разработчик", "Оффер на React"),
    "oleg@demo.invalid": ("qa", "Тестировщик", "Работа QA с автотестами"),
    "admin@demo.invalid": ("python", "Python-бэкенд", "Писать свои сервисы"),
}


def seed_demo_plans(db: Session, settings):
    """Everyone in the demo group studies for something else: a plan each, if there is none."""
    from . import plan as plans
    from .models import Plan
    start = current_date(settings) - timedelta(days=47)
    start -= timedelta(days=start.weekday())
    for email, (template, title, goal) in DEMO_PLANS.items():
        user = db.scalar(select(User).where(User.email == email))
        if user is None or db.scalar(select(Plan.id).where(Plan.user_id == user.id)):
            continue
        plan = Plan(group_id=user.group_id, user_id=user.id, title=title, goal=goal,
                    start_date=start.isoformat())
        db.add(plan)
        db.flush()
        plans.fill_from_template(db, plan, plans.TEMPLATES[template])


def seed_demo(db: Session, settings):
    """A lived-in group for trying the app without Google accounts: two weeks of reports."""
    if db.scalar(select(User).where(User.email == "admin@demo.invalid")) is not None:
        return
    zone = ZoneInfo(settings.group_timezone)
    today = current_date(settings)
    joined = int(datetime.combine(today - timedelta(days=40), time(12), zone).timestamp())
    people = {
        "admin": User(email="admin@demo.invalid", name="Влад", role="admin", status="active"),
        "ira": User(email="ira@demo.invalid", name="Ира Мельник", status="active"),
        "vanya": User(email="vanya@demo.invalid", name="Ваня Петренко", status="active"),
        "oleg": User(email="oleg@demo.invalid", name="Олег Бондар", status="active"),
        "max": User(email="max@demo.invalid", name="Макс Коваль", status="pending"),
    }
    for index, user in enumerate(people.values()):
        user.created_at = joined + index
    db.add_all(people.values())
    db.flush()
    active = [people[key] for key in ("admin", "ira", "vanya", "oleg")]

    def report(author, days_ago, clock, body, minutes, ratings, final=None, comment="",
               fresh=False, chat=()):
        day = today - timedelta(days=days_ago)
        hour, minute = clock
        published = int(datetime.combine(day, time(hour, minute), zone).timestamp())
        published = min(published, now() - 120)  # nothing is published in the future
        item = Report(author_id=people[author].id, operation_id=uid(), learning_date=str(day),
                      text=body, minutes=minutes, status="published", published_at=published,
                      scale="score" if author == "admin" else "money", created_at=published)
        db.add(item)
        db.flush()
        for member in active:
            if member is not people[author]:
                db.add(ReviewTarget(report_id=item.id, user_id=member.id))
        seq = 0

        def say(person, at, kind, body="", value=None):
            nonlocal seq
            seq += 1
            db.add(ReportMessage(report_id=item.id, author_id=people[person].id, seq=seq,
                                 kind=kind, text=body, new_value=value,
                                 created_at=min(at, now() - 60 + seq)))

        for index, (reviewer, (value, note)) in enumerate(ratings.items()):
            db.add(Review(report_id=item.id, reviewer_id=people[reviewer].id, value=value,
                          comment=note, updated_at=published + 600))
            if note:  # what is said with a rating is a line in the report's chat
                say(reviewer, published + 600 + index, "rating", note, value)
        for person, body in chat:
            say(person, published + 1500 + seq, "text", body)
        if final is not None:
            db.add(Decision(report_id=item.id, approved_by=people["admin"].id, amount=final,
                            reason=comment, review_snapshot=[], created_at=published + 3600))
            say("admin", published + 3600, "decision", comment, final)
        if seq and not fresh:  # old chats are read; today's wait for an answer
            for member in active:
                db.add(ChatRead(report_id=item.id, user_id=member.id, seq=seq))

    ira_topics = ["English B2, unit {n}\nРазобрала грамматику и сделала упражнения.",
                  "Слова, 60 карточек\nПовторила и добавила новые по теме работы.",
                  "Аудирование, 2 лекции\nКонспект и список незнакомых слов."]
    vanya_topics = ["SQL, JOIN\nПрошёл 3 урока: JOIN, GROUP BY, оконные функции. Решил 12 задач.",
                    "SQL, индексы\nРазобрал планы запросов и когда индекс не помогает.",
                    "Python, asyncio\nПереписал парсер на корутины, замерил время."]
    # Skipped days are counted in study days, so the picture is the same on any weekday.
    study = [n for n in range(1, 13) if (today - timedelta(days=n)).weekday() < 5]
    vanya_missed, admin_missed = {study[3], study[6]}, {study[2], study[7]}
    for days_ago in range(1, 13):
        weekday = (today - timedelta(days=days_ago)).weekday()
        if weekday < 5 or days_ago % 3 == 0:
            amount = 500 if days_ago % 4 == 1 else 400
            report("ira", days_ago, (20, 15), ira_topics[days_ago % 3].format(n=13 - days_ago),
                   120, {"admin": (amount, ""), "vanya": (amount, "красавчик" if amount == 500
                                                              else ""),
                         "oleg": (max(amount - 100, 0), "")}, amount)
        if weekday < 5 and days_ago not in vanya_missed:
            amount = 400 if days_ago % 2 else 300
            report("vanya", days_ago, (21, 40), vanya_topics[days_ago % 3], 120,
                   {"admin": (amount, ""), "oleg": (300, "мало практики"),
                    "ira": (min(amount + 100, 500), "красавчик")}, amount,
                   "Хороший день, но добавь практики на своих данных."
                   if days_ago == study[0] else "")
        if days_ago in (2, 6, 9):
            report("oleg", days_ago, (18, 2),
                   "Docker, образы\nСобрал образ и уменьшил его в 4 раза.", 60, {"admin": (300, ""), "ira": (350, ""), "vanya": (300, "")},
                   300 if days_ago != 9 else 350)
        if weekday < 5 and days_ago not in admin_missed:
            score = 7 + days_ago % 3
            report("admin", days_ago, (16, 40),
                   "Kubernetes\nРазобрал автоскейлинг нод: Cluster Autoscaler и Karpenter.", 180,
                   {"ira": (score, ""), "vanya": (min(score + 1, 10), ""), "oleg": (score, "")})
    # Today: two friends are waiting for ratings, Vanya has not reported yet.
    report("ira", 0, (20, 15), "English B2, unit 13\nPresent Perfect Continuous, 40 упражнений "
           "и эссе на 200 слов.", 120, {"oleg": (400, "")})
    report("oleg", 0, (18, 2), "Docker, сети\nBridge, host и overlay. Поднял два контейнера "
           "в одной сети и связал их по имени.", 60,
           {"ira": (300, ""), "admin": (200, "Мало практики: покажи compose-файл.")},
           fresh=True, chat=[("ira", "А мне понравилось: сети — тема непростая.")])
    report("admin", 0, (16, 40), "Kubernetes\nРазобрал автоскейлинг нод в Kubernetes: Cluster "
           "Autoscaler и Karpenter. Поднял тестовый кластер, записал конспект.", 180,
           {"ira": (8, ""), "oleg": (9, "")})
