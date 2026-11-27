import asyncio
import csv
import io
import json

import qrcode
import qrcode.constants
import qrcode.image.svg
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy import select
from sqlalchemy.orm import Session
from sse_starlette.sse import EventSourceResponse
from starlette.concurrency import run_in_threadpool

from .. import access, service
from ..auth import (
    current_teacher,
    current_user,
    guest_for_session,
    optional_user,
    read_guest,
)
from ..config import Settings, get_settings
from ..db import SessionLocal, get_db, writing
from ..events import broadcaster
from ..models import (
    Answer,
    Choice,
    Phase,
    Question,
    QuestionKind,
    QuestionMode,
    Quiz,
    QuizSession,
    Round,
    User,
    utcnow,
)
from ..public_base import public_base_url
from ..schemas import (
    AnswerIn,
    ComparisonOut,
    HistogramOut,
    LeaderboardOut,
    LiveCountOut,
    MyResultOut,
    NicknameIn,
    OpenRoundIn,
    ParticipantsOut,
    ParticipationReportOut,
    RoundOut,
    SessionOut,
    SessionState,
    StandingOut,
)
from .reports import CANVAS_STUDENT_COLUMNS, canvas_student_cells

router = APIRouter(prefix="/api/sessions", tags=["sessions"])

KEEPALIVE_SECONDS = 15  # keeps the SSE stream alive through Serve's proxy


def _session_by_code(db: Session, code: str) -> QuizSession:
    session = db.scalar(select(QuizSession).where(QuizSession.code == code))
    if session is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Session not found")
    return session


def _state(db: Session, session: QuizSession, user: User | None) -> SessionState:
    open_round = service.get_open_round(db, session)
    question = open_round.question if open_round else None
    my_choice_id = None
    my_answer = None
    if open_round and user:
        answer = db.scalar(
            select(Answer).where(
                Answer.round_id == open_round.id, Answer.user_id == user.id
            )
        )
        my_choice_id = answer.choice_id if answer else None
        my_answer = service.answer_out(answer)

    # Once a round is halted and nothing new has opened yet, students see the
    # same bar chart the teacher's Report view does — see SessionState's
    # docstring for why this only fires while open_round is None.
    closed_round = None
    closed_round_question = None
    closed_round_histogram = None
    closed_round_pre_histogram = None
    closed_round_result = None
    closed_round_pre_result = None
    if open_round is None:
        closed_round = service.get_last_closed_round(db, session)
        if closed_round is not None:
            closed_round_question = closed_round.question
            mode = closed_round_question.mode
            if (
                closed_round.phase == Phase.pre
                and mode == QuestionMode.twice_end
                and not session.is_competition
            ):
                # Discussion time: the round and question are sent so the
                # student's page can say so, but the result stays hidden
                # until the post round has been halted.
                pass
            else:
                closed_round_histogram = service.round_histogram(db, closed_round)
                closed_round_result = service.round_result(db, closed_round)
            if closed_round.phase == Phase.post:
                pre = service.get_round(db, session, closed_round.question_id, Phase.pre)
                if pre is not None:
                    closed_round_pre_histogram = service.round_histogram(db, pre)
                    closed_round_pre_result = service.round_result(db, pre)

    return SessionState(
        code=session.code,
        # The teacher view loads the session's questions from this; matching on
        # the title instead breaks as soon as two quizzes share one.
        quiz_id=session.quiz_id,
        quiz_title=session.quiz.title,
        open_round=RoundOut.model_validate(open_round) if open_round else None,
        question=question,
        my_choice_id=my_choice_id,
        my_answer=my_answer,
        closed_round=RoundOut.model_validate(closed_round) if closed_round else None,
        closed_round_question=closed_round_question,
        closed_round_histogram=closed_round_histogram,
        closed_round_pre_histogram=closed_round_pre_histogram,
        closed_round_result=closed_round_result,
        closed_round_pre_result=closed_round_pre_result,
        anonymous=session.is_anonymous,
        competition=session.is_competition,
        time_limit=session.time_limit,
        round_deadline=(
            service.round_deadline(open_round)
            if open_round is not None and session.is_competition
            else None
        ),
        server_time=utcnow(),
    )


def _state_snapshot(session_code: str) -> dict | None:
    """Read the session state with its own short-lived database session."""
    db = SessionLocal()
    try:
        session = db.scalar(select(QuizSession).where(QuizSession.code == session_code))
        if session is None:
            return None
        return _state(db, session, user=None).model_dump(mode="json")
    finally:
        db.close()


async def _broadcast_state(session_code: str) -> None:
    """Publish the (user-independent) session state to all SSE subscribers.

    The read happens in a thread and only the publish happens here. It used to
    query directly, and that was a deadlock: this runs from `async def`
    endpoints, so a synchronous query executes *on the event loop*, and since
    every SQLite transaction now opens with `BEGIN IMMEDIATE` it may have to
    wait for the write lock. Whoever holds that lock is a worker thread that
    needs the event loop to finish its response — so neither can proceed, and
    the app unsticks only when `busy_timeout` expires fifteen seconds later.

    That is almost certainly what a 728-second request looked like from the
    inside. Nothing synchronous may touch the database from a coroutine here.
    """
    payload = await run_in_threadpool(_state_snapshot, session_code)
    if payload is not None:
        await broadcaster.publish(session_code, payload)


# --- teacher endpoints -----------------------------------------------------


@router.post("", response_model=SessionOut, status_code=status.HTTP_201_CREATED)
def create_session(
    quiz_id: int,
    loadtest: bool = False,
    anonymous: bool = False,
    competition: bool = False,
    time_limit: int | None = Query(
        None, ge=service.TIME_LIMITS[0], le=service.TIME_LIMITS[1]
    ),
    db: Session = Depends(get_db),
    teacher: User = Depends(current_teacher),
) -> QuizSession:
    """Start a lecture run of a quiz.

    `loadtest=true` marks it a rehearsal rather than a lecture, which keeps it
    out of every attendance report — see `QuizSession.is_loadtest`. It is worth
    passing for any run that is not a real class, because nothing in the app
    deletes a session afterwards except `DELETE /api/sessions/{code}`, which
    refuses anything but a rehearsal.

    `anonymous=true` lets students join without logging in and keeps their
    answers unlinked to them — see `QuizSession.is_anonymous`.

    `competition=true` runs it as a Kahoot-style game: every question once,
    `time_limit` seconds each (default 20), scored, with a leaderboard of
    nicknames — see `QuizSession.is_competition`.
    """
    quiz = db.get(Quiz, quiz_id)
    if quiz is None or not access.can_manage(quiz, teacher):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Quiz not found")
    if quiz.archived_at is not None:
        # Its lectures are left out of the term reports, so a lecture run from
        # it would silently count for nobody. Copy it, or restore it first.
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "This quiz is archived. Copy it into a new quiz, or restore it, to run it.",
        )
    with writing(db):
        session = QuizSession(
            quiz_id=quiz.id,
            is_loadtest=loadtest,
            is_anonymous=anonymous,
            is_competition=competition,
            time_limit=(time_limit or service.DEFAULT_TIME_LIMIT) if competition else None,
        )
        db.add(session)
        db.commit()
        db.refresh(session)
    return session


@router.delete("/{code}")
def delete_loadtest_session(
    code: str,
    db: Session = Depends(get_db),
    teacher: User = Depends(current_teacher),
) -> dict:
    """Remove a rehearsal and everything it wrote.

    The counterpart to `loadtest=true`, and the only way anything deletes a
    session. It refuses a real one outright — answers are the one
    irreplaceable thing in this app, and an endpoint that could take a
    lecture's away by mistyping a six-character code would be worth more harm
    than it saves. A rehearsal's rows were never worth anything, which is
    exactly why they are safe to remove and worth removing: the throwaway
    students it signed in are otherwise permanent residents of a database that
    holds a real class.

    Cascades through the session's rounds to their answers, then drops the
    participant rows, then the throwaway students left with nothing to their
    name. A student with answers in some *other* session is kept, which cannot
    happen for a real student here but is checked rather than assumed.
    """
    session = _owned_session(db, code, teacher)
    if not session.is_loadtest:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "This is a real session. Only a load-test session can be deleted, "
            "because its answers are the only ones that were never worth keeping.",
        )
    removed = service.delete_loadtest_session(db, session)
    return removed


@router.get("/{code}/join-url")
def join_url(
    code: str,
    request: Request,
    db: Session = Depends(get_db),
    teacher: User = Depends(current_teacher),
    settings: Settings = Depends(get_settings),
) -> dict:
    """The URL the projected QR code should encode."""
    session = _session_by_code(db, code)
    return {"url": f"{public_base_url(request, settings)}/s/{session.code}"}


@router.get("/{code}/qr.svg", include_in_schema=False)
def join_qr(
    code: str,
    request: Request,
    db: Session = Depends(get_db),
    teacher: User = Depends(current_teacher),
    settings: Settings = Depends(get_settings),
) -> Response:
    """The projected QR code, rendered server-side as SVG.

    Generated here rather than in the browser because this code is the only
    way students reach the app: a bundling or interop problem in a client-side
    QR library would leave the teacher projecting a broken image, which is not
    recoverable in the middle of a lecture. SVG also scales losslessly for
    projection.
    """
    session = _session_by_code(db, code)
    url = f"{public_base_url(request, settings)}/s/{session.code}"
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=10,
        border=4,
    )
    qr.add_data(url)
    qr.make(fit=True)
    buf = io.BytesIO()
    qr.make_image(image_factory=qrcode.image.svg.SvgPathImage).save(buf)
    return Response(
        content=buf.getvalue(),
        media_type="image/svg+xml",
        # The session code is stable, but the derived host is not; keep it fresh.
        headers={"Cache-Control": "no-store"},
    )


@router.post("/{code}/rounds", response_model=RoundOut, status_code=status.HTTP_201_CREATED)
async def open_round(
    code: str,
    body: OpenRoundIn,
    db: Session = Depends(get_db),
    teacher: User = Depends(current_teacher),
):
    """Open a bout. The database work runs in a thread, never on the loop.

    See `_broadcast_state` for what happens when it does not: this endpoint
    takes SQLite's write lock and then awaits a broadcast that wants the same
    lock, while the thread holding it waits for the event loop this coroutine
    is sitting on.
    """
    round_, time_limit = await run_in_threadpool(_open_round_sync, db, code, body, teacher)
    await _broadcast_state(code)
    if time_limit is not None:
        _schedule_auto_close(code, round_.id, time_limit + service.DEADLINE_GRACE)
    return round_


#: Pending clock-outs, kept so the event loop does not drop them mid-sleep.
_auto_close_tasks: set[asyncio.Task] = set()


def _schedule_auto_close(code: str, round_id: int, seconds: float) -> None:
    """Close a competition round when its clock runs out, and tell the room.

    In memory, like the broadcaster, so it assumes the single replica the app
    already does. If the process restarts mid-question the round simply stays
    open until the teacher halts it — no answer is accepted after the deadline
    either way, because `submit_answer` checks the clock itself.
    """

    async def run() -> None:
        await asyncio.sleep(seconds)
        if await run_in_threadpool(_auto_close_sync, round_id):
            await _broadcast_state(code)

    task = asyncio.create_task(run())
    _auto_close_tasks.add(task)
    task.add_done_callback(_auto_close_tasks.discard)


def _auto_close_sync(round_id: int) -> bool:
    """Close the round if it is still open; False if the teacher got there first."""
    db = SessionLocal()
    try:
        round_ = db.get(Round, round_id)
        if round_ is None or not round_.is_open:
            db.commit()
            return False
        try:
            service.close_round(db, round_)
        except service.RuleViolation:
            return False
        return True
    finally:
        db.close()


def _open_round_sync(
    db: Session, code: str, body: OpenRoundIn, teacher: User
) -> tuple[RoundOut, int | None]:
    session = _session_by_code(db, code)
    if not access.can_manage(session.quiz, teacher):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not your session")
    question = db.get(Question, body.question_id)
    if question is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Question not found")
    try:
        round_ = service.open_round(db, session, question, body.phase)
    except service.RuleViolation as e:
        raise HTTPException(status.HTTP_409_CONFLICT, str(e))
    # Serialised here rather than returned as an ORM object: FastAPI would
    # otherwise read its attributes on the event loop, which can lazy-load.
    out = RoundOut.model_validate(round_)
    time_limit = (session.time_limit or service.DEFAULT_TIME_LIMIT) if session.is_competition else None
    # End the transaction before returning. The caller broadcasts next, which
    # needs a connection of its own, and a request still holding SQLite's
    # write lock would be waiting for itself — the rule `current_user`
    # already follows: never hold a transaction across a boundary.
    db.commit()
    return out, time_limit


@router.post("/{code}/rounds/{round_id}/close", response_model=RoundOut)
async def close_round(
    code: str,
    round_id: int,
    db: Session = Depends(get_db),
    teacher: User = Depends(current_teacher),
):
    """Halt a bout — in a thread, for the reason given on `open_round`."""
    round_ = await run_in_threadpool(_close_round_sync, db, code, round_id, teacher)
    await _broadcast_state(code)
    return round_


def _close_round_sync(
    db: Session, code: str, round_id: int, teacher: User
) -> RoundOut:
    session = _session_by_code(db, code)
    if not access.can_manage(session.quiz, teacher):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not your session")
    round_ = next((r for r in session.rounds if r.id == round_id), None)
    if round_ is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Round not found")
    try:
        round_ = service.close_round(db, round_)
    except service.RuleViolation as e:
        raise HTTPException(status.HTTP_409_CONFLICT, str(e))
    out = RoundOut.model_validate(round_)
    # End the transaction before returning. The caller broadcasts next, which
    # needs a connection of its own, and a request still holding SQLite's
    # write lock would be waiting for itself — the rule `current_user`
    # already follows: never hold a transaction across a boundary.
    db.commit()
    return out


@router.delete("/{code}/questions/{question_id}/rounds")
async def reset_question(
    code: str,
    question_id: int,
    db: Session = Depends(get_db),
    teacher: User = Depends(current_teacher),
) -> dict:
    """Discard this question's rounds so it can be run again.

    Destructive — it deletes the answers students already gave for this
    question in this session. Offered because a question can otherwise be
    asked only once per session, which makes rehearsing awkward.
    """
    removed = await run_in_threadpool(_reset_question_sync, db, code, question_id, teacher)
    await _broadcast_state(code)
    return {"removed_rounds": removed}


def _reset_question_sync(db: Session, code: str, question_id: int, teacher: User) -> int:
    """In a thread, for the reason given on `open_round`."""
    session = _owned_session(db, code, teacher)
    question = db.get(Question, question_id)
    if question is None or question.quiz_id != session.quiz_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Question not found")
    removed = service.reset_question(db, session, question)
    # End the transaction before returning. The caller broadcasts next, which
    # needs a connection of its own, and a request still holding SQLite's
    # write lock would be waiting for itself — the rule `current_user`
    # already follows: never hold a transaction across a boundary.
    db.commit()
    return removed


@router.get("/{code}/rounds/{round_id}/histogram", response_model=HistogramOut)
def histogram(
    code: str,
    round_id: int,
    db: Session = Depends(get_db),
    teacher: User = Depends(current_teacher),
) -> HistogramOut:
    session = _session_by_code(db, code)
    if not access.can_manage(session.quiz, teacher):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not your session")
    round_ = next((r for r in session.rounds if r.id == round_id), None)
    if round_ is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Round not found")
    counts = service.round_histogram(db, round_)
    return HistogramOut(
        round_id=round_.id, phase=round_.phase, counts=counts, total=len(round_.answers),
        result=service.round_result(db, round_, include_hidden=True),
    )


@router.get("/{code}/participants", response_model=ParticipantsOut)
def participants(
    code: str,
    db: Session = Depends(get_db),
    teacher: User = Depends(current_teacher),
) -> ParticipantsOut:
    """How many students are in the session — a count, never a list of names.

    `joined` is everyone who has opened it; `connected` is how many streams are
    open right now, which drops when phones sleep, so `joined` is the number
    worth projecting.
    """
    session = _session_by_code(db, code)
    if not access.can_manage(session.quiz, teacher):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not your session")
    return ParticipantsOut(
        joined=service.participant_count(db, session),
        connected=broadcaster.connected(session.code),
    )


def _owned_session(db: Session, code: str, teacher: User) -> QuizSession:
    session = _session_by_code(db, code)
    if not access.can_manage(session.quiz, teacher):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not your session")
    return session


def _named_session(db: Session, code: str, teacher: User) -> QuizSession:
    """`_owned_session` for the views that name students one by one.

    An anonymous session has nobody to name: its members are throwaway guests,
    so a per-student file or a name draw would be meaningless at best.
    """
    session = _owned_session(db, code, teacher)
    if session.is_anonymous:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "This is an anonymous session: nobody is named in it"
        )
    return session


@router.get("/{code}/participation", response_model=ParticipationReportOut)
def participation(
    code: str,
    db: Session = Depends(get_db),
    teacher: User = Depends(current_teacher),
) -> ParticipationReportOut:
    """Who answered what, per student — the one personal-data view in the app.

    Teacher-only, and only for their own session. Intended for formative use:
    seeing who is following along, not grading.
    """
    session = _owned_session(db, code, teacher)
    return ParticipationReportOut(
        questions=session.quiz.questions,
        # Anonymous: the rows would only be guests, so there are none.
        rows=[] if session.is_anonymous else service.participation_report(db, session),
    )


@router.get("/{code}/canvas-readiness")
def session_canvas_readiness(
    code: str,
    course_id: int | None = None,
    db: Session = Depends(get_db),
    teacher: User = Depends(current_teacher),
    settings: Settings = Depends(get_settings),
) -> dict:
    """What the Canvas file below will and will not carry.

    Read before the download rather than discovered after the import: Canvas
    skips a row with no id of its own and says so nowhere the teacher looks.

    Names usernames, so teacher-only and the session's own owner, like every
    other view on this page.
    """
    session = _named_session(db, code, teacher)
    course = course_id or service.current_course_id(db, settings.canvas_course_id)
    return service.canvas_match_summary(db, session, course)


@router.get("/{code}/canvas-participation.csv", include_in_schema=False)
def session_canvas_participation_csv(
    code: str,
    assignment: str | None = None,
    threshold: float = Query(service.DEFAULT_ANSWER_THRESHOLD, ge=0.0, le=1.0),
    course_id: int | None = None,
    db: Session = Depends(get_db),
    teacher: User = Depends(current_teacher),
    settings: Settings = Depends(get_settings),
) -> Response:
    """This one lecture's attendance, in Canvas's gradebook-import format.

    One point, scored on the same bar as the end-of-term file: the student
    answered at least `threshold` of this session's bouts. It goes into Canvas
    as its own assignment, so the column is named for the lecture and its date
    by default — two runs of the same quiz would otherwise land in one column.

    Personal data, like every other view of who did what: teacher-only, and
    restricted to the session's own owner.
    """
    session = _named_session(db, code, teacher)
    course = course_id or service.current_course_id(db, settings.canvas_course_id)
    report = service.session_canvas_participation(db, session, course, threshold)
    column = assignment or f"{report['title']} {report['date']}"

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(CANVAS_STUDENT_COLUMNS + [column])
    writer.writerow(
        ["    Points Possible"] + [""] * (len(CANVAS_STUDENT_COLUMNS) - 1) + [1]
    )
    for row in report["students"]:
        writer.writerow(canvas_student_cells(row) + [row["attended"]])

    return Response(
        content=buf.getvalue(),
        media_type="text/csv",
        headers={
            "Content-Disposition": (
                f'attachment; filename="canvas-participation-{code}.csv"'
            ),
            "Cache-Control": "no-store",
        },
    )


@router.get("/{code}/participation.csv", include_in_schema=False)
def participation_csv(
    code: str,
    db: Session = Depends(get_db),
    teacher: User = Depends(current_teacher),
) -> Response:
    """The same report as CSV, for keeping a participation record."""
    session = _named_session(db, code, teacher)
    questions = session.quiz.questions
    rows = service.participation_report(db, session)

    def mark(value: bool | None) -> str:
        if value is None:
            return "-"
        return "correct" if value else "wrong"

    buf = io.StringIO()
    writer = csv.writer(buf)
    header = ["username", "name"]
    for i, _ in enumerate(questions, start=1):
        header += [f"q{i}_pre", f"q{i}_post"]
    header += ["answered", "pre_correct", "post_correct"]
    writer.writerow(header)
    for row in rows:
        line = [row["username"], row["display_name"]]
        for answer in row["answers"]:
            line += [mark(answer["pre"]), mark(answer["post"])]
        line += [row["answered"], row["pre_correct"], row["post_correct"]]
        writer.writerow(line)

    return Response(
        content=buf.getvalue(),
        media_type="text/csv",
        headers={
            "Content-Disposition": f'attachment; filename="quizbinf-{session.code}.csv"',
            "Cache-Control": "no-store",
        },
    )


@router.get("/{code}/live", response_model=LiveCountOut)
def live_count(
    code: str,
    db: Session = Depends(get_db),
    teacher: User = Depends(current_teacher),
) -> LiveCountOut:
    """How many answers have arrived in the currently open round.

    Deliberately a *count only*, never the per-choice breakdown: the teacher's
    screen is the projected one, and showing the distribution while the round
    is open would bias the peer discussion that follows.
    """
    session = _session_by_code(db, code)
    if not access.can_manage(session.quiz, teacher):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not your session")
    round_ = service.get_open_round(db, session)
    if round_ is None:
        return LiveCountOut(open_round=None, answered=0)
    return LiveCountOut(
        open_round=RoundOut.model_validate(round_), answered=len(round_.answers)
    )


@router.get("/{code}/questions/{question_id}/comparison", response_model=ComparisonOut)
def comparison(
    code: str,
    question_id: int,
    db: Session = Depends(get_db),
    teacher: User = Depends(current_teacher),
) -> ComparisonOut:
    session = _session_by_code(db, code)
    if not access.can_manage(session.quiz, teacher):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not your session")
    question = db.get(Question, question_id)
    if question is None or question.quiz_id != session.quiz_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Question not found")
    return ComparisonOut(**service.pre_post_comparison(db, session, question))


@router.get("/{code}/questions/{question_id}/discussants")
def discussants(
    code: str,
    question_id: int,
    count: int = 2,
    db: Session = Depends(get_db),
    teacher: User = Depends(current_teacher),
) -> dict:
    """Two students, at random, to say how they reasoned.

    The one place besides the Participants view where individuals are named,
    and the only one meant to be *projected* — so it is worth being exact
    about what it discloses. It returns who answered, never what they
    answered: the names go under the whole distribution rather than beside a
    bar, so being drawn says nothing about which choice a student picked.

    Drawn on request rather than automatically, so the teacher decides when
    names appear on a screen a lecture hall is looking at, and can draw again
    if someone is absent.
    """
    session = _named_session(db, code, teacher)
    question = db.get(Question, question_id)
    if question is None or question.quiz_id != session.quiz_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Question not found")
    drawn = service.draw_discussants(db, session, question, max(1, min(count, 5)))
    # `reel` is only for the spin the projected view plays before the names
    # settle: it comes from everyone who joined, so it says nothing about who
    # answered. The draw itself is `names`.
    names = [u.display_name for u in drawn]
    return {"names": names, "reel": service.reel_names(db, session, include=names)}


def _competition(db: Session, code: str) -> QuizSession:
    session = _session_by_code(db, code)
    if not session.is_competition:
        raise HTTPException(status.HTTP_409_CONFLICT, "This session is not a competition")
    return session


@router.get("/{code}/leaderboard", response_model=LeaderboardOut)
def leaderboard(
    code: str,
    db: Session = Depends(get_db),
    teacher: User = Depends(current_teacher),
) -> LeaderboardOut:
    """The competition's ranking, for the projected screen.

    Nicknames only — the names students chose to be projected under — and
    only closed rounds count, so it never moves while a question is open.
    Teacher-only all the same: the bottom of the table is nobody's business
    but the teacher's, and the projected view shows the top of it.
    """
    session = _competition(db, code)
    if not access.can_manage(session.quiz, teacher):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not your session")
    board = service.leaderboard(db, session)
    return LeaderboardOut(
        players=board["players"],
        rounds_played=board["rounds_played"],
        questions=len(session.quiz.questions),
        last_question_id=board["last_question_id"],
        entries=board["entries"],
    )


@router.delete("/{code}/players/{participant_id}/nickname")
def clear_nickname(
    code: str,
    participant_id: int,
    db: Session = Depends(get_db),
    teacher: User = Depends(current_teacher),
) -> dict:
    """Take a nickname off the leaderboard; that student is asked for a new one."""
    session = _competition(db, code)
    if not access.can_manage(session.quiz, teacher):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not your session")
    try:
        service.clear_nickname(db, session, participant_id)
    except service.RuleViolation as e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(e))
    return {"ok": True}


# --- student endpoints -----------------------------------------------------


def _member(
    request: Request, response: Response, db: Session, settings: Settings, session: QuizSession
) -> User:
    """Who is acting in `session`: the logged-in user, or in an anonymous
    session this browser's guest.

    Staff (the quiz's teachers) keep their real identity even in an anonymous
    session, so the teacher's own screens work as usual; everyone else answers
    as a guest whether or not they happen to be logged in.
    """
    if not session.is_anonymous:
        return current_user(request, db, settings)
    real = optional_user(request, db, settings)
    if access.is_staff(session, real):
        return real
    return guest_for_session(request, response, db, settings, session.code)


@router.get("/{code}/state", response_model=SessionState)
def session_state(
    code: str,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> SessionState:
    """Full state snapshot; clients call this on connect/reconnect to resync."""
    session = _session_by_code(db, code)
    user = _member(request, response, db, settings, session)
    # Opening the session is what "joining" means — the projected join screen
    # shows this count so the teacher can see the room filling up before any
    # round is open. The teachers running it are not members of the room, and
    # their own views poll this endpoint, so exclude them.
    if not access.is_staff(session, user):
        service.record_participant(db, session, user)
    return _state(db, session, user)


@router.get("/{code}/my-results", response_model=list[MyResultOut])
def my_results(
    code: str,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> list[dict]:
    """The questions this lecture has finished, for the student's phone.

    Each with the student's own two answers and the class's distribution
    before and after the discussion, newest first. A question is listed only
    once its second bout is halted; see `service.my_results`.
    """
    session = _session_by_code(db, code)
    # `_member`, not `current_user`: an anonymous session's students are guests.
    user = _member(request, response, db, settings, session)
    return service.my_results(db, session, user)


@router.post("/{code}/answers")
def submit_answer(
    code: str,
    body: AnswerIn,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict:
    """Record one student's answer.

    Deliberately a plain `def`. SQLAlchemy here is synchronous, so an
    `async def` runs those queries *on the event loop* — and this is the one
    endpoint a whole class calls at the same moment. Every answer then blocks
    every other request the process is serving, including the SSE keep-alives
    and the teacher's own screen, for as long as SQLite takes to commit. As a
    `def` FastAPI runs it in the thread pool, where the waiting is bounded and
    concurrent. It broadcasts nothing, so there is nothing here that needs to
    be awaited.
    """
    session = _session_by_code(db, code)
    user = _member(request, response, db, settings, session)
    round_ = service.get_open_round(db, session)
    if round_ is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "No round is open")
    question = round_.question
    choice = None
    if question.kind is QuestionKind.choice:
        choice = db.get(Choice, body.choice_id) if body.choice_id is not None else None
        if choice is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Choice not found")
    try:
        _, value = service.answer_value(question, body)
        service.submit_answer(db, round_, user, choice, value)
    except service.RuleViolation as e:
        raise HTTPException(status.HTTP_409_CONFLICT, str(e))
    return {"ok": True, "choice_id": choice.id if choice else None}


@router.put("/{code}/nickname")
def set_nickname(
    code: str,
    body: NicknameIn,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict:
    """Choose the name this student plays a competition under."""
    session = _competition(db, code)
    user = _member(request, response, db, settings, session)
    if access.is_staff(session, user):
        raise HTTPException(status.HTTP_409_CONFLICT, "Teachers do not play")
    try:
        nickname = service.set_nickname(db, session, user, body.nickname)
    except service.RuleViolation as e:
        raise HTTPException(status.HTTP_409_CONFLICT, str(e))
    return {"nickname": nickname}


@router.get("/{code}/standing", response_model=StandingOut)
def standing(
    code: str,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> StandingOut:
    """This student's own nickname, score and place — and nobody else's."""
    session = _competition(db, code)
    user = _member(request, response, db, settings, session)
    nickname = service.nickname_of(db, session, user)
    board = service.leaderboard(db, session)
    mine = next((e for e in board["entries"] if e["user_id"] == user.id), None)
    last_round_open = service.get_open_round(db, session) is not None
    out = StandingOut(
        nickname=nickname,
        players=board["players"],
        rounds_played=board["rounds_played"],
        last_question_id=board["last_question_id"],
    )
    if mine is not None:
        out.score = mine["score"]
        out.rank = mine["rank"]
        if not last_round_open and board["rounds_played"]:
            out.last_points = mine["gained"]
            out.last_correct = mine["last_correct"]
            out.last_answered = mine["last_answered"]
    # A read: end the transaction so the connection goes back to the pool.
    db.commit()
    return out


def _hide_answer_sync(db: Session, code: str, answer_id: int, hidden: bool, teacher: User) -> None:
    session = _session_by_code(db, code)
    if not access.can_manage(session.quiz, teacher):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not your session")
    try:
        service.set_answer_hidden(db, session, answer_id, hidden)
    except service.RuleViolation as e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(e))


@router.post("/{code}/answers/{answer_id}/hidden")
async def hide_answer(
    code: str,
    answer_id: int,
    hidden: bool = True,
    db: Session = Depends(get_db),
    teacher: User = Depends(current_teacher),
) -> dict:
    """Take a text answer off the projected results (`hidden=false` puts it back).

    Students' phones follow: the broadcast state leaves hidden answers out. The
    database work runs in a thread, as in `open_round`.
    """
    await run_in_threadpool(_hide_answer_sync, db, code, answer_id, hidden, teacher)
    await _broadcast_state(code)
    return {"ok": True, "hidden": hidden}


def _join_session(code: str, user_id: int | None) -> str:
    """Find the session, note that the user is following it, return its code.

    Opens and closes its own Session so it borrows a pooled connection only
    while it is actually running — see `events()` for why that matters.
    """
    db = SessionLocal()
    try:
        session = db.scalar(select(QuizSession).where(QuizSession.code == code))
        if session is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Session not found")
        user = db.get(User, user_id) if user_id is not None else None
        if user is not None and not access.is_staff(session, user):
            service.record_participant(db, session, user)
        return session.code
    finally:
        db.close()


def _stream_user(
    code: str,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> User | None:
    """Who is following the stream, for `events()`.

    In an anonymous session the stream needs no identity at all: the guest
    cookie is issued by /state, which the client calls first, and a browser
    that has none yet is simply not counted until it does. A dependency rather
    than a lookup in `events()` itself, so that the endpoint's own body still
    starts by releasing the connection.
    """
    session = _session_by_code(db, code)
    if not session.is_anonymous:
        return current_user(request, db, settings)
    real = optional_user(request, db, settings)
    if access.is_staff(session, real):
        return real
    return read_guest(request, db, settings, session.code)


@router.get("/{code}/events")
async def events(
    code: str,
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(_stream_user),
):
    """SSE stream of session-state changes.

    Clients should treat every event as a full state snapshot and additionally
    call /state after (re)connecting — events sent while disconnected are lost.
    """
    # Release the request's database session before this function awaits
    # anything at all — not merely before it starts streaming.
    #
    # Two reasons, both learned the hard way. FastAPI holds a `yield`
    # dependency open until the response *completes*, and an SSE response
    # completes only when the client goes away, so `get_db`'s session would
    # otherwise live as long as the stream; a Session with an open transaction
    # keeps a pooled connection checked out for all of it. The student path
    # escaped that by accident, because `record_participant` commits and a
    # commit returns the connection, while the teacher path skipped the
    # commit — so every reconnect of the projected browser leaked one
    # connection permanently and the app froze mid-question, with /health,
    # which needs no database, still answering.
    #
    # The second reason is why the close moved *above* the join. By the time
    # this body runs, `_stream_user` has already run a SELECT on this session,
    # so it holds a connection. Await anything while that is true and the
    # connection is pinned for the duration of the wait — and a class scanning
    # the QR code opens hundreds of these streams at once, all waiting
    # together. Connections were held by requests that were doing nothing,
    # outnumbering the threads actually working, and the pool ran dry again
    # from the opposite direction. Nothing below needs the request's session:
    # `_join_session` takes its own for the moment it runs.
    user_id = user.id if user is not None else None
    db.close()

    # Off the event loop: this handler must be `async def` because it returns
    # a streaming response, but the work below is synchronous SQLAlchemy and
    # one of its steps is a *write*. Run on the loop, a class arriving
    # together would take it in turns to stall every other request in the
    # process — and arriving together is what a class does.
    session_code = await run_in_threadpool(_join_session, code, user_id)

    async def stream():
        queue = broadcaster.subscribe(session_code)
        try:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    payload = await asyncio.wait_for(queue.get(), timeout=KEEPALIVE_SECONDS)
                    yield {"event": "state", "data": json.dumps(payload)}
                except asyncio.TimeoutError:
                    yield {"comment": "keepalive"}
        finally:
            broadcaster.unsubscribe(session_code, queue)

    return EventSourceResponse(stream())
