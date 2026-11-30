from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from .models import (
    Assignment,
    Decision,
    Plan,
    Report,
    Review,
    ReviewTarget,
    Task,
    Transfer,
    User,
    now,
)


def bootstrap(engine, settings):
    with Session(engine) as db:
        db.execute(text("SELECT pg_advisory_xact_lock(77002841)"))
        if db.scalar(select(User).where(User.email == settings.admin_email)) is None:
            db.add(User(email=settings.admin_email, name="Administrator", role="admin", status="active"))
        db.commit()
        if settings.demo_mode:
            seed_demo(db)


def seed_demo(db: Session):
    if db.scalar(select(User).where(User.email == "admin@demo.invalid")) is not None:
        return
    admin = User(email="admin@demo.invalid", name="Demo administrator", role="admin", status="active")
    anya = User(email="anya@demo.invalid", name="Anya", status="active")
    ilya = User(email="ilya@demo.invalid", name="Ilya", status="active")
    db.add_all([admin, anya, ilya])
    db.flush()
    today = datetime.now(ZoneInfo("Europe/Kyiv")).date()
    start = today.replace(day=1)
    end = (start.replace(year=start.year + 1) - timedelta(days=1))
    backend = Plan(title="Backend in a year", direction="Backend", goal="Prepare for a junior backend role",
                   start_date=str(start), end_date=str(end), created_by=admin.id)
    devops = Plan(title="DevOps in a year", direction="DevOps", goal="Deploy services independently",
                  start_date=str(start), end_date=str(end), created_by=admin.id)
    db.add_all([backend, devops])
    db.flush()
    backend_topics = ["Coroutines", "PostgreSQL", "HTTP and APIs", "FastAPI", "Testing", "Authentication",
                      "Queues", "Caching", "Docker", "Observability", "Project", "Interview preparation"]
    devops_topics = ["Docker Compose", "Linux", "Networking", "CI/CD", "Ansible", "Terraform",
                     "Kubernetes", "Monitoring", "Logging", "Security", "Project", "Interview preparation"]
    created_tasks = {}
    for plan, topics, members in [(backend, backend_topics, [admin]), (devops, devops_topics, [anya, ilya])]:
        for member in members:
            db.add(Assignment(plan_id=plan.id, user_id=member.id))
        for index, title in enumerate(topics, 1):
            task = Task(plan_id=plan.id, title=title, month=index,
                        description="Study the topic and share your results in a report.",
                        due_date=str(today) if index == 1 else None)
            db.add(task)
            db.flush()
            created_tasks[(plan.direction, index)] = task
    report = Report(author_id=anya.id, operation_id="00000000-0000-0000-0000-000000000001",
                    task_id=created_tasks[("DevOps", 1)].id, learning_date=str(today),
                    text="Set up the application, PostgreSQL and nginx. Verified startup.",
                    status="published", published_at=now())
    own = Report(author_id=admin.id, operation_id="00000000-0000-0000-0000-000000000002",
                 task_id=created_tasks[("Backend", 1)].id, learning_date=str(today - timedelta(days=1)),
                 text="Built a REST API and tested error handling.", status="published", published_at=now()-86400)
    db.add_all([report, own])
    db.flush()
    for target in [admin, ilya]:
        db.add(ReviewTarget(report_id=report.id, user_id=target.id))
    for target in [anya, ilya]:
        db.add(ReviewTarget(report_id=own.id, user_id=target.id))
    db.add(Review(report_id=report.id, reviewer_id=ilya.id, amount_minor=30000))
    db.add(Decision(report_id=own.id, approved_by=admin.id, amount_minor=40000,
                    reason="Independent work", review_snapshot=[], self_approved=True))
    db.flush()
    db.add(Transfer(report_id=own.id, amount_minor=40000, sent_by=admin.id, sent_at=now()))
    db.commit()
