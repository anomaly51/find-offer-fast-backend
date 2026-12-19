"""Read models and shared rules. Money is whole hryvnias; dates follow the group calendar."""
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import and_, func, select
from sqlalchemy.orm import Session

from .models import (
    Attachment,
    AuditEvent,
    ChatRead,
    Decision,
    Excuse,
    Payout,
    Report,
    ReportMessage,
    Review,
    ReviewTarget,
    User,
    uid,
)

MONTHS_GENITIVE = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа",
                   "сентября", "октября", "ноября", "декабря"]
MONTHS = ["январь", "февраль", "март", "апрель", "май", "июнь", "июль", "август",
          "сентябрь", "октябрь", "ноябрь", "декабрь"]
MONTHS_IN = ["январе", "феврале", "марте", "апреле", "мае", "июне", "июле", "августе",
             "сентябре", "октябре", "ноябре", "декабре"]


def current_date(settings) -> date:
    return datetime.now(ZoneInfo(settings.group_timezone)).date()


def day_month(day: date) -> str:
    return f"{day.day} {MONTHS_GENITIVE[day.month - 1]}"


def day_range(start: date, end: date) -> str:
    if start.month == end.month:
        return f"{start.day}–{end.day} {MONTHS_GENITIVE[end.month - 1]}"
    return f"{day_month(start)} – {day_month(end)}"


def half_up(value, digits=0):
    quantum = Decimal(1).scaleb(-digits)
    result = Decimal(str(value)).quantize(quantum, rounding=ROUND_HALF_UP)
    return int(result) if digits == 0 else float(result)


def audit(db: Session, actor: User, action: str, object_id: str, **data):
    db.add(AuditEvent(group_id=actor.group_id, actor_id=actor.id, action=action,
                      object_id=object_id, data=data))


def scale_of(user: User) -> str:
    # The admin pays the others, so his own days are rated in points instead of money.
    return "score" if user.role == "admin" else "money"


class Group:
    """Everyone in the group, loaded once per request (the group is a handful of friends)."""

    def __init__(self, db: Session, group_id: int, settings):
        self.settings = settings
        self.group_id = group_id
        self.users = {user.id: user for user in db.scalars(
            select(User).where(User.group_id == group_id).order_by(User.created_at, User.id)
        )}
        letters = Counter(self._letters(user.name, 1) for user in self.users.values()
                          if user.status == "active")
        # "В" for Ваня and "Вл" for Влад: a second letter only where the first one collides.
        self._initials = {
            user.id: self._letters(user.name, 2 if letters[self._letters(user.name, 1)] > 1 else 1)
            for user in self.users.values()
        }

    @staticmethod
    def _letters(name: str, count: int) -> str:
        word = (name.strip().split() or ["?"])[0]
        return word[:count].capitalize()

    @property
    def active(self) -> list[User]:
        return [user for user in self.users.values() if user.status == "active"]

    def active_ids(self, role: str | None = None) -> list[str]:
        return [user.id for user in self.active if role is None or user.role == role]

    def brief(self, user_id: str) -> dict:
        user = self.users[user_id]
        return {"id": user.id, "name": user.name,
                "short_name": (user.name.strip().split() or [user.name])[0],
                "initials": self._initials[user.id], "role": user.role}

    def full(self, user: User) -> dict:
        return {
            **self.brief(user.id), "email": user.email, "status": user.status,
            "scale": scale_of(user), "daily_max": self.settings.daily_max,
            "amount_step": self.settings.amount_step,
            "reminder_time": user.reminder_time, "weekdays": user.weekdays,
            "timezone": user.timezone,
        }


def get_report(db: Session, report_id: str, user: User, lock: bool = False) -> Report:
    query = select(Report).where(Report.id == report_id, Report.group_id == user.group_id)
    if lock:
        query = query.with_for_update()
    report = db.scalar(query)
    if report is None or (report.status != "published" and report.author_id != user.id):
        raise HTTPException(404, "Отчёт не найден.")
    return report


def title_of(text: str) -> str:
    line = next((part.strip() for part in text.splitlines() if part.strip()), "Отчёт")
    return line if len(line) <= 80 else line[:79].rstrip() + "…"


def preview_of(text: str) -> str:
    """What follows the title, as a couple of lines for the feed."""
    lines = [part.strip() for part in text.splitlines() if part.strip()]
    rest = " ".join(lines[1:])
    return rest if len(rest) <= 160 else rest[:159].rstrip() + "…"


def attachment_json(item: Attachment) -> dict:
    return {"id": item.id, "kind": item.kind, "name": item.name, "size": item.size,
            "content_type": item.content_type, "url": f"/attachments/{item.id}",
            "thumb_url": f"/attachments/{item.id}?thumb=1" if item.thumb else None}


# ---- the chat under a report ------------------------------------------------------------

# Lines that give away a rating. Someone who still has to rate does not get them.
RATING_KINDS = ("rating", "change")


def message_json(group: Group, item: ReportMessage, viewer: User) -> dict:
    created = datetime.fromtimestamp(item.created_at, ZoneInfo(group.settings.group_timezone))
    today, day = current_date(group.settings), created.date()
    return {
        "id": item.id, "seq": item.seq, "kind": item.kind, "text": item.text,
        "old_value": item.old_value, "new_value": item.new_value,
        "author": group.brief(item.author_id), "is_mine": item.author_id == viewer.id,
        "created_at": item.created_at, "time": f"{created:%H:%M}",
        "day": ("сегодня" if day == today else "вчера" if day == today - timedelta(days=1)
                else day_month(day)),
    }


def last_seq(db: Session, report_id: str) -> int:
    return db.scalar(select(func.max(ReportMessage.seq)).where(
        ReportMessage.report_id == report_id)) or 0


def mark_read(db: Session, report_id: str, user_id: str, seq: int) -> bool:
    """Remembers that the person has read the chat up to this line. True if that is news."""
    item = db.get(ChatRead, (report_id, user_id))
    if item is None:
        item = ChatRead(report_id=report_id, user_id=user_id, seq=0)
        db.add(item)
    if seq <= item.seq:
        return False
    item.seq = seq
    return True


def add_message(db: Session, report_id: str, author: User, *, kind: str = "text",
                body: str = "", old: int | None = None, new: int | None = None,
                operation_id: str | None = None) -> ReportMessage:
    """Appends a line. The caller holds the report's row lock, so numbers never collide."""
    seq = last_seq(db, report_id) + 1
    item = ReportMessage(report_id=report_id, author_id=author.id,
                         operation_id=operation_id or uid(), seq=seq, kind=kind, text=body,
                         old_value=old, new_value=new)
    db.add(item)
    mark_read(db, report_id, author.id, seq)  # whoever writes has read the rest
    return item


def chat_lines(db: Session, report_ids: list[str], viewer: User):
    """All lines of these chats in order, and how far the viewer has read each chat."""
    if not report_ids:
        return defaultdict(list), {}
    lines = defaultdict(list)
    for item in db.scalars(select(ReportMessage).where(ReportMessage.report_id.in_(report_ids))
                           .order_by(ReportMessage.report_id, ReportMessage.seq)):
        lines[item.report_id].append(item)
    read = {item.report_id: item.seq for item in db.scalars(
        select(ChatRead).where(ChatRead.report_id.in_(report_ids),
                               ChatRead.user_id == viewer.id))}
    return lines, read


def chat_json(group: Group, items: list[ReportMessage], read_seq: int, hidden: bool,
              viewer: User, full: bool) -> dict:
    """The chat as one person sees it. `full` adds the lines themselves."""
    shown = [item for item in items if not (hidden and item.kind in RATING_KINDS)]
    fresh = [item for item in shown if item.author_id != viewer.id and item.seq > read_seq]
    data = {
        # A changed rating or a decision without words is an event, not a message.
        "count": sum(1 for item in shown if item.text),
        "unread": len(fresh),
        "last": message_json(group, shown[-1], viewer) if shown else None,
    }
    if full:
        data.update({
            "can_write": True, "read_seq": read_seq,
            # Words said with ratings stay out of sight until the viewer has rated.
            "hidden": len(items) - len(shown),
            "messages": [message_json(group, item, viewer) for item in shown],
        })
    return data


def unread_chats(db: Session, group: Group, viewer: User) -> list[dict]:
    """Reports under which someone wrote something the viewer has not seen yet."""
    reports = list(db.scalars(
        select(Report).where(
            Report.group_id == viewer.group_id, Report.status == "published",
            Report.id.in_(
                select(ReportMessage.report_id)
                .outerjoin(ChatRead, and_(ChatRead.report_id == ReportMessage.report_id,
                                          ChatRead.user_id == viewer.id))
                .where(ReportMessage.author_id != viewer.id,
                       ReportMessage.seq > func.coalesce(ChatRead.seq, 0))))))
    rows = [{
        "report_id": card["id"], "author": card["author"], "is_mine": card["is_mine"],
        "title": card["title"], "scale": card["scale"], "unread": card["chat"]["unread"],
        "last": card["chat"]["last"],
    } for card in report_cards(db, group, reports, viewer) if card["chat"]["unread"]]
    rows.sort(key=lambda row: -row["last"]["created_at"])
    return rows


def report_cards(db: Session, group: Group, reports: list[Report], viewer: User,
                 detail: bool = False) -> list[dict]:
    """One query per table for the whole list instead of one per report."""
    if not reports:
        return []
    ids = [report.id for report in reports]
    reviews = defaultdict(list)
    for review in db.scalars(select(Review).where(Review.report_id.in_(ids))):
        reviews[review.report_id].append(review)
    for items in reviews.values():
        # The admin's rating first, then the others in the order they arrived.
        items.sort(key=lambda item: (group.users[item.reviewer_id].role != "admin",
                                     item.updated_at, group.users[item.reviewer_id].name))
    decisions = {item.report_id: item for item in db.scalars(
        select(Decision).where(Decision.report_id.in_(ids)))}
    targets = defaultdict(set)
    for target in db.scalars(select(ReviewTarget).where(ReviewTarget.report_id.in_(ids))):
        targets[target.report_id].add(target.user_id)
    attachments = defaultdict(list)
    if detail:
        for item in db.scalars(select(Attachment).where(Attachment.report_id.in_(ids))
                               .order_by(Attachment.position, Attachment.id)):
            attachments[item.report_id].append(item)
    lines, read = chat_lines(db, ids, viewer)
    zone = ZoneInfo(group.settings.group_timezone)
    today = current_date(group.settings)
    result = []
    for report in reports:
        mine = reviews[report.id]
        voters = {review.reviewer_id for review in mine}
        expected = sum(1 for user_id in targets[report.id]
                       if user_id in voters or group.users[user_id].status == "active")
        decision = decisions.get(report.id)
        my_review = next((review for review in mine if review.reviewer_id == viewer.id), None)
        can_review = (report.status == "published" and viewer.id in targets[report.id]
                      and viewer.id != report.author_id and decision is None)
        # Until you rate, other people's numbers stay hidden so they do not anchor yours.
        hidden = can_review and my_review is None and viewer.role != "admin"
        average = sum(review.value for review in mine) / len(mine) if mine else None
        if report.scale == "money":
            state = "decided" if decision else "reviewing"
        else:
            state = "scored" if mine and len(mine) >= expected else "reviewing"
        published = (datetime.fromtimestamp(report.published_at, zone)
                     if report.published_at else None)
        when = ""
        if published:
            day = date.fromisoformat(report.learning_date)
            prefix = ("сегодня" if day == today else "вчера" if day == today - timedelta(days=1)
                      else day_month(day))
            when = f"{prefix}, {published:%H:%M}"
        card = {
            "id": report.id, "author": group.brief(report.author_id),
            "is_mine": report.author_id == viewer.id, "title": title_of(report.text),
            "preview": preview_of(report.text),
            "date": report.learning_date, "published_at": report.published_at,
            "time": f"{published:%H:%M}" if published else None, "when": when,
            "minutes": report.minutes, "scale": report.scale, "state": state,
            "reviews_count": len(mine), "reviews_expected": expected,
            "my_review": None if my_review is None else {
                "value": my_review.value, "comment": my_review.comment},
            "can_review": can_review,
            "final_amount": decision.amount if decision else None,
            "paid": bool(decision and decision.amount and decision.paid >= decision.amount),
            "avg_score": half_up(average, 1) if report.scale == "score" and mine and not hidden
            else None,
            "avg_amount": half_up(average) if report.scale == "money" and mine and not hidden
            else None,
            "chat": chat_json(group, lines[report.id], read.get(report.id, 0), hidden, viewer,
                              full=detail),
            # The author may still fix a report while its result is not final.
            "edited_at": report.edited_at,
            "late": report.late,
            "topic": report.topic_title,
            "can_edit": (report.author_id == viewer.id and report.status == "published"
                         and state == "reviewing"),
        }
        if detail:
            card.update({
                "status": report.status, "text": report.text,
                "attachments": [attachment_json(item) for item in attachments[report.id]],
                "reviews": [] if hidden else [{
                    "reviewer": group.brief(review.reviewer_id), "value": review.value,
                    "comment": review.comment, "is_mine": review.reviewer_id == viewer.id,
                } for review in mine],
                "reviews_hidden": hidden,
                "decision": None if decision is None else {
                    "amount": decision.amount, "comment": decision.reason,
                    "decided_by": group.brief(decision.approved_by),
                    "created_at": decision.created_at,
                },
            })
            card["chat"]["can_write"] = report.status == "published"
        result.append(card)
    return result


def report_detail(db: Session, group: Group, report: Report, viewer: User) -> dict:
    return report_cards(db, group, [report], viewer, detail=True)[0]


# ---- rating -----------------------------------------------------------------------------


@dataclass
class Day:
    """One published report as the rating sees it."""
    scale: str
    amount: int | None      # final amount, money reports with a decision
    average: float | None   # mean of the group's ratings
    reviews: int

    def share(self, daily_max: int) -> float | None:
        """Part of the maximum earned that day; None while the result is not known yet."""
        if self.scale == "money":
            return None if self.amount is None else min(1.0, self.amount / daily_max)
        return None if not self.reviews else min(1.0, self.average / 10)

    def brightness(self, daily_max: int) -> int:
        share = self.share(daily_max)
        if share is None:  # still being rated: show what the group thinks so far
            share = 0.5 if not self.reviews else self.average / (
                daily_max if self.scale == "money" else 10)
        return 1 if share < 0.4 else 2 if share < 0.8 else 3


def load_days(db: Session, group_id: int, start: date | None = None, end: date | None = None,
              author_id: str | None = None) -> dict[str, dict[date, Day]]:
    query = (
        select(Report.author_id, Report.learning_date, Report.scale, Decision.amount,
               func.avg(Review.value), func.count(Review.value))
        .outerjoin(Decision, Decision.report_id == Report.id)
        .outerjoin(Review, Review.report_id == Report.id)
        .where(Report.group_id == group_id, Report.status == "published")
        .group_by(Report.id, Decision.amount)
    )
    if start:
        query = query.where(Report.learning_date >= start.isoformat())
    if end:
        query = query.where(Report.learning_date <= end.isoformat())
    if author_id:
        query = query.where(Report.author_id == author_id)
    days: dict[str, dict[date, Day]] = defaultdict(dict)
    for author, learning_date, scale, amount, average, count in db.execute(query):
        days[author][date.fromisoformat(learning_date)] = Day(
            scale, amount, float(average) if average is not None else None, count)
    return days


def first_report_days(db: Session, group_id: int) -> dict[str, date]:
    return {author: date.fromisoformat(day) for author, day in db.execute(
        select(Report.author_id, func.min(Report.learning_date))
        .where(Report.group_id == group_id, Report.status == "published")
        .group_by(Report.author_id))}


FIX_DAYS = 2  # how long a missed day can still be made up or excused


def excused_days(db: Session, group_id: int, user_id: str | None = None) -> dict[str, set[date]]:
    """Study days the admin agreed not to count, per person."""
    query = select(Excuse.user_id, Excuse.day).where(
        Excuse.group_id == group_id, Excuse.status == "approved")
    if user_id:
        query = query.where(Excuse.user_id == user_id)
    off: dict[str, set[date]] = defaultdict(set)
    for person, day in db.execute(query):
        off[person].add(date.fromisoformat(day))
    return off


def summarize(user: User, days: dict[date, Day], start: date | None, end: date, today: date,
              settings, began: date | None, off: set[date] = frozenset()) -> dict:
    """Share of the possible maximum between start and end.

    A study day without a report counts as zero. A day whose result is not known yet
    (no decision, no ratings) is left out so the percentage does not dip while it waits.
    Counting begins with the person's first report ever: nobody is fined for the days
    before they started.
    """
    last = min(end, today)
    first = last + timedelta(days=1) if began is None else max(start, began) if start else began
    scale = scale_of(user)
    earned, counted, reported, possible = 0.0, 0, 0, 0
    total, scores, decided = 0, [], 0
    day = first
    while day <= last:
        item = days.get(day)
        study_day = day.weekday() in user.weekdays
        if item is not None:
            reported += 1
            possible += 1
            share = item.share(settings.daily_max)
            if share is not None:
                earned += share
                counted += 1
                if item.scale == "money":
                    total += item.amount
                    decided += 1
                else:
                    scores.append(item.average)
        elif study_day and day not in off:  # an excused day is as good as a day off
            possible += 1
            if day < today:  # today is not missed until it is over
                counted += 1
        day += timedelta(days=1)
    return {
        "scale": scale,
        "percent": half_up(100 * earned / counted) if counted else 0,
        "days": reported, "days_possible": possible,
        "total": total if scale == "money" else None,
        "avg_score": half_up(sum(scores) / len(scores), 1) if scale == "score" and scores
        else None,
        "average": half_up(total / decided) if scale == "money" and decided else None,
    }


def period_bounds(period: str, today: date) -> tuple[date | None, date]:
    if period == "week":
        start = today - timedelta(days=today.weekday())
        return start, start + timedelta(days=6)
    if period == "month":
        start = today.replace(day=1)
        return start, (start + timedelta(days=32)).replace(day=1) - timedelta(days=1)
    return None, today


def strip(days: dict[date, Day], start: date, end: date, daily_max: int) -> list[dict]:
    result, day = [], start
    while day <= end:
        item = days.get(day)
        result.append({"date": day.isoformat(),
                       "level": item.brightness(daily_max) if item else 0})
        day += timedelta(days=1)
    return result


def hero(user: User, days: dict[date, Day], period: str, today: date, settings,
         place: int, members: int, label: str, began: date | None,
         off: set[date] = frozenset()) -> dict:
    start, end = period_bounds(period, today)
    data = summarize(user, days, start, end, today, settings, began, off)
    cells, caption = [], ""
    if period == "week":
        cells = strip(days, start, end, settings.daily_max)
        caption = f"{day_range(start, end)}, ярче — выше оценка"
    elif period == "month":
        cells = strip(days, start, today, settings.daily_max)
        caption = f"{day_range(start, today)}, ярче — выше оценка"
    return {**data, "label": label, "place": place, "members": members,
            "strip": cells, "strip_caption": caption}


def ranking(db: Session, group: Group, period: str, today: date) -> list[dict]:
    """Active members ordered by their share of the maximum."""
    start, end = period_bounds(period, today)
    days = load_days(db, group.group_id, start, end)
    began = first_report_days(db, group.group_id)
    off = excused_days(db, group.group_id)
    rows = []
    for user in group.active:
        data = summarize(user, days.get(user.id, {}), start, end, today, group.settings,
                         began.get(user.id), off[user.id])
        rows.append({"user": group.brief(user.id), **data, "_days": days.get(user.id, {}),
                     "_began": began.get(user.id), "_off": off[user.id]})
    rows.sort(key=lambda row: (-row["percent"], -row["days"], row["user"]["name"]))
    for index, row in enumerate(rows, 1):
        row["place"] = index
    return rows


def rating_json(db: Session, group: Group, viewer: User, period: str) -> dict:
    settings = group.settings
    today = current_date(settings)
    rows = ranking(db, group, period, today)
    mine = next(row for row in rows if row["user"]["id"] == viewer.id)
    month = today.month - 1
    title = {"week": "Неделя", "month": MONTHS[month].capitalize(), "all": "Всё время"}[period]
    label = {"week": "Ты за неделю", "month": f"Ты в {MONTHS_IN[month]}",
             "all": "Ты за всё время"}[period]
    return {
        "period": period, "title": title,
        "hero": hero(viewer, mine["_days"], period, today, settings, mine["place"], len(rows),
                     label, mine["_began"], mine["_off"]),
        "rows": [{key: value for key, value in row.items() if not key.startswith("_")}
                 | {"is_me": row["user"]["id"] == viewer.id} for row in rows],
    }


def streak(user: User, days: dict[date, Day], today: date,
           off: set[date] = frozenset()) -> int:
    """Study days in a row with a report. Days off and excused days neither add nor break."""
    count, day = 0, today
    for _ in range(730):
        if day in days:
            count += 1
        elif day != today and day.weekday() in user.weekdays and day not in off:
            break
        elif day < min(days, default=today):
            break
        day -= timedelta(days=1)
    return count


def profile_json(db: Session, group: Group, viewer: User, target: User) -> dict:
    settings = group.settings
    today = current_date(settings)
    rows = ranking(db, group, "month", today)
    row = next((item for item in rows if item["user"]["id"] == target.id), None)
    all_days = load_days(db, target.group_id, author_id=target.id).get(target.id, {})
    off = excused_days(db, target.group_id, target.id)[target.id]
    month_start, _ = period_bounds("month", today)
    month_days = {day: item for day, item in all_days.items() if day >= month_start}
    best = None
    shares = [(item.share(settings.daily_max), item) for item in all_days.values()]
    known = [(share, item) for share, item in shares if share is not None]
    if known:
        _, top = max(known, key=lambda pair: pair[0])
        best = {"scale": top.scale,
                "value": top.amount if top.scale == "money" else half_up(top.average, 1)}
    reports = list(db.scalars(
        select(Report).where(Report.author_id == target.id, Report.status == "published")
        .order_by(Report.learning_date.desc(), Report.published_at.desc()).limit(60)))
    return {
        "user": group.brief(target.id),
        "hero": hero(target, month_days, "month", today, settings,
                     row["place"] if row else 0, len(rows), MONTHS[today.month - 1].capitalize(),
                     min(all_days, default=None), off),
        "streak": streak(target, all_days, today, off),
        "best": best,
        "reports_total": len(all_days),
        "reports": report_cards(db, group, reports, viewer),
    }


def feed_json(db: Session, group: Group, viewer: User) -> dict:
    settings = group.settings
    today = current_date(settings)
    since = today - timedelta(days=13)
    reports = list(db.scalars(
        select(Report).where(Report.group_id == viewer.group_id, Report.status == "published",
                             Report.learning_date >= since.isoformat())
        .order_by(Report.learning_date.desc(), Report.published_at.desc())))
    queue = list(db.scalars(review_queue_query(viewer)))
    known = {report.id for report in reports}
    cards = {card["id"]: card for card in report_cards(
        db, group, reports + [report for report in queue if report.id not in known], viewer)}
    sections = []
    for report in reports:
        day = date.fromisoformat(report.learning_date)
        if not sections or sections[-1]["date"] != report.learning_date:
            title = ("Сегодня" if day == today else "Вчера" if day == today - timedelta(days=1)
                     else day_month(day))
            sections.append({"date": report.learning_date, "title": title, "reports": []})
        sections[-1]["reports"].append(cards[report.id])
    mine = next((report for report in reports if report.author_id == viewer.id
                 and report.learning_date == today.isoformat()), None)
    own_days = load_days(db, viewer.group_id, author_id=viewer.id).get(viewer.id, {})
    off = excused_days(db, viewer.group_id, viewer.id)[viewer.id]
    return {
        "today": {"date": today.isoformat(), "label": f"Сегодня, {day_month(today)}",
                  "deadline": "23:59", "study_day": today.weekday() in viewer.weekdays,
                  "my_report": cards[mine.id] if mine else None},
        "streak": streak(viewer, own_days, today, off),
        "missed": missed_json(db, viewer, own_days, today, since),
        "statements": own_statements(db, group, viewer, today),
        "chats": unread_chats(db, group, viewer),
        "to_review": [cards[report.id] for report in queue],
        "sections": sections,
        # Where the feed stops: older reports are read from /reports, page by page.
        "since": since.isoformat(),
    }


def can_fix(user: User, day: date, today: date) -> bool:
    """A missed study day can be made up or excused for a couple of days after it."""
    return (today - timedelta(days=FIX_DAYS) <= day < today) and day.weekday() in user.weekdays


def missed_json(db: Session, viewer: User, days: dict[date, Day], today: date,
                since: date) -> list[dict]:
    """The viewer's study days without a report inside the feed's two weeks, newest first."""
    began = min(days, default=None)
    if began is None:
        return []
    asked = {item.day: item for item in db.scalars(select(Excuse).where(
        Excuse.user_id == viewer.id, Excuse.day >= since.isoformat()))}
    out = []
    day = today - timedelta(days=1)
    while day >= max(since, began):
        if day not in days and day.weekday() in viewer.weekdays:
            excuse = asked.get(day.isoformat())
            label = "Вчера" if day == today - timedelta(days=1) else day_month(day).capitalize()
            open_ = can_fix(viewer, day, today) and (excuse is None or excuse.status == "pending")
            out.append({
                "date": day.isoformat(), "label": f"{label}, {day_month(day)}"
                if label == "Вчера" else label,
                "can_fix": open_ and excuse is None,
                "fix_until": day_month(day + timedelta(days=FIX_DAYS)) if open_ else None,
                "excuse": None if excuse is None else {
                    "id": excuse.id, "status": excuse.status, "reason": excuse.reason},
            })
        day -= timedelta(days=1)
    return out


def month_of(day: date) -> str:
    return day.isoformat()[:7]


def month_title(month: str) -> str:
    year, number = month.split("-")
    return f"{MONTHS[int(number) - 1].capitalize()} {year}"


def month_money(db: Session, group_id: int, user_id: str | None = None) -> dict:
    """(user, month) -> reports, approved sum, what has been handed over, and the unpaid days."""
    query = (select(Report.author_id, Report.learning_date, Decision.amount, Decision.paid,
                    Decision.paid_at)
             .outerjoin(Decision, Decision.report_id == Report.id)
             .where(Report.group_id == group_id, Report.status == "published",
                    Report.scale == "money").order_by(Report.learning_date))
    if user_id:
        query = query.where(Report.author_id == user_id)
    months: dict = {}
    for person, day, amount, paid, at in db.execute(query):
        row = months.setdefault((person, day[:7]), {
            "reports": 0, "earned": 0, "paid": 0, "at": None, "days": []})
        row["reports"] += 1
        if amount is None:
            continue
        row["earned"] += amount
        row["paid"] += min(paid, amount)
        if at and (row["at"] is None or at > row["at"]):
            row["at"] = at
        if amount > paid:
            row["days"].append({"date": day, "day": int(day[8:]), "due": amount - paid})
    return months


def statement_row(months: dict, key, zone, days: bool = False) -> dict:
    row = months.get(key) or {"reports": 0, "earned": 0, "paid": 0, "at": None, "days": []}
    out = {
        "reports": row["reports"], "earned": row["earned"], "paid": row["paid"],
        "due": row["earned"] - row["paid"],
        "paid_on": day_month(datetime.fromtimestamp(row["at"], zone).date())
        if row["at"] else None,
    }
    return out | {"days": row["days"]} if days else out


def own_statements(db: Session, group: Group, viewer: User, today: date) -> list[dict]:
    """A friend's months, newest first: what was approved and whether it has been paid."""
    if scale_of(viewer) != "money":
        return []
    money = month_money(db, viewer.group_id, viewer.id)
    zone = ZoneInfo(group.settings.group_timezone)
    current = month_of(today)
    months = sorted({key for _, key in money} | {current}, reverse=True)[:12]
    return [{"month": key, "title": month_title(key), "open": key == current,
             **statement_row(money, (viewer.id, key), zone)}
            for key in months if key == current or money.get((viewer.id, key), {}).get("earned")]


def group_statements(db: Session, group: Group, today: date) -> list[dict]:
    """Months the admin pays for: every month with money still owed, and the last finished one.

    The running month is here too once something in it is approved: a week or single days
    can be paid without waiting for the month to end."""
    money = month_money(db, group.group_id)
    zone = ZoneInfo(group.settings.group_timezone)
    current = month_of(today)
    keys = sorted({key for _, key in money}, reverse=True)
    last_finished = next((key for key in keys if key < current), None)
    # What was handed over, by person and month, newest first: each can be taken back.
    paid = defaultdict(list)
    for item in db.scalars(select(Payout).where(Payout.group_id == group.group_id)
                           .order_by(Payout.created_at.desc())):
        days = item.days or []
        entry = {"id": item.id, "amount": item.amount, "days": len(days),
                 "on": day_month(datetime.fromtimestamp(item.created_at, zone).date())}
        for month in sorted({day[:7] for day in days} or {item.month}):
            paid[(item.user_id, month)].append(entry)
    out = []
    for key in keys:
        rows = [{"user": group.brief(person), "payouts": paid[(person, key)],
                 **statement_row(money, (person, key), zone, True)}
                for person, month in money if month == key]
        rows = sorted((row for row in rows if row["earned"]),
                      key=lambda row: (-row["earned"], row["user"]["name"]))
        left = sum(row["due"] for row in rows)
        if rows and (left or key == last_finished):
            out.append({"month": key, "title": month_title(key), "open": key == current,
                        "rows": rows, "total": sum(row["earned"] for row in rows), "left": left})
    return out


def excuses_json(db: Session, group: Group) -> list[dict]:
    """Requests not to count a missed day that still wait for the admin."""
    items = db.scalars(select(Excuse).where(
        Excuse.group_id == group.group_id, Excuse.status == "pending")
        .order_by(Excuse.created_at))
    return [{"id": item.id, "user": group.brief(item.user_id), "date": item.day,
             "label": day_month(date.fromisoformat(item.day)), "reason": item.reason}
            for item in items]


ARCHIVE_DAYS = 14


def archive_json(db: Session, group: Group, viewer: User, scope: str,
                 before: date | None) -> dict:
    """Reports older than the feed shows: the next two weeks that have any, newest first."""
    today = current_date(group.settings)
    edge = min(before or today, today - timedelta(days=13)).isoformat()
    own = Report.author_id == viewer.id
    where = [Report.group_id == viewer.group_id, Report.status == "published",
             own if scope == "mine" else ~own]
    newest = db.scalar(select(func.max(Report.learning_date)).where(
        *where, Report.learning_date < edge))
    if newest is None:
        return {"reports": [], "next": None}
    start = (date.fromisoformat(newest) - timedelta(days=ARCHIVE_DAYS - 1)).isoformat()
    reports = list(db.scalars(
        select(Report).where(*where, Report.learning_date < edge, Report.learning_date >= start)
        .order_by(Report.learning_date.desc(), Report.published_at.desc())))
    more = db.scalar(select(Report.id).where(*where, Report.learning_date < start).limit(1))
    return {"reports": report_cards(db, group, reports, viewer),
            "next": start if more else None}


def review_queue_query(viewer: User):
    """Published reports this person was asked to rate and has not rated yet."""
    reviewed = select(Review.report_id).where(Review.reviewer_id == viewer.id)
    decided = select(Decision.report_id)
    return (
        select(Report).join(ReviewTarget, ReviewTarget.report_id == Report.id)
        .where(ReviewTarget.user_id == viewer.id, Report.group_id == viewer.group_id,
               Report.status == "published", Report.author_id != viewer.id,
               Report.id.not_in(reviewed), Report.id.not_in(decided))
        .order_by(Report.published_at, Report.id)
    )


def decisions_json(db: Session, group: Group, viewer: User) -> dict:
    today = current_date(group.settings)
    start, end = period_bounds("month", today)
    pending = list(db.scalars(
        select(Report).where(Report.group_id == viewer.group_id, Report.status == "published",
                             Report.scale == "money",
                             Report.id.not_in(select(Decision.report_id)))
        .order_by(Report.published_at, Report.id)))
    totals = dict(db.execute(
        select(Report.author_id, func.sum(Decision.amount))
        .join(Decision, Decision.report_id == Report.id)
        .where(Report.group_id == viewer.group_id, Report.learning_date >= start.isoformat(),
               Report.learning_date <= end.isoformat())
        .group_by(Report.author_id)).all())
    decided = db.scalar(
        select(func.count()).select_from(Decision)
        .join(Report, Decision.report_id == Report.id)
        .where(Report.group_id == viewer.group_id, Report.learning_date >= start.isoformat(),
               Report.learning_date <= end.isoformat()))
    friends = [user for user in group.active if user.role != "admin"]
    # Someone switched off mid-month is still owed what was already approved.
    for user_id in totals:
        if user_id not in {user.id for user in friends} and group.users[user_id].role != "admin":
            friends.append(group.users[user_id])
    by_person = sorted(({"user": group.brief(user.id), "total": int(totals.get(user.id, 0))}
                        for user in friends), key=lambda row: (-row["total"], row["user"]["name"]))
    return {
        "month_title": MONTHS[today.month - 1],
        "month_total": sum(row["total"] for row in by_person),
        "people_count": len(by_person), "pending_count": len(pending),
        "decided_count": decided or 0,
        "pending": report_cards(db, group, pending, viewer),
        "by_person": by_person,
        "excuses": excuses_json(db, group),
        "statements": group_statements(db, group, today),
    }
