import enum
import json
import secrets
import string
from datetime import datetime, timezone

from sqlalchemy import (
    Boolean,
    DateTime,
    Enum,
    ForeignKey,
    String,
    Text,
    UniqueConstraint,
    false,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Role(str, enum.Enum):
    teacher = "teacher"
    student = "student"


class Phase(str, enum.Enum):
    pre = "pre"
    post = "post"


class QuestionMode(str, enum.Enum):
    """How many times a question is asked, and when students see the result.

    - `once`: a single round; the result is shown when it is halted.
    - `twice`: pre and post rounds, each result shown as soon as that round
      is halted (the default).
    - `twice_end`: pre and post rounds, but nothing is shown until the post
      round is halted, and then both distributions are. The class discusses
      without knowing how everyone else voted.
    """

    once = "once"
    twice = "twice"
    twice_end = "twice_end"

    @property
    def phases(self) -> tuple["Phase", ...]:
        """The rounds this question is asked in."""
        return (Phase.pre,) if self is QuestionMode.once else (Phase.pre, Phase.post)


class QuestionKind(str, enum.Enum):
    """What a student gives as an answer, and so how the result is shown.

    - `choice`: one of the choices. At most one is correct; none makes it a poll.
    - `multi`: any number of the choices ("choose all that apply"). Any number
      may be correct; the answer is right when it picks exactly those.
    - `rank`: every choice, put in order. No right answer; the result is the
      average rank of each choice.
    - `number`: any number, optionally within `min`/`max`. Optionally right
      within `tolerance` of `answer`. Shown as a histogram.
    - `scale`: a whole number from `min` to `max` (e.g. 1-5), with labels for
      the two ends. Shown as a bar per value.
    - `word`: up to `max_words` short words or phrases. Shown as a word cloud.
    - `text`: a few sentences. Shown as anonymous cards the teacher can hide.
    - `point`: a tap on the question's figure (`image_url`). Shown as the taps
      on the figure.

    Choices belong to `choice`, `multi` and `rank` only.
    """

    choice = "choice"
    multi = "multi"
    rank = "rank"
    number = "number"
    scale = "scale"
    word = "word"
    text = "text"
    point = "point"

    @property
    def has_choices(self) -> bool:
        return self in (QuestionKind.choice, QuestionKind.multi, QuestionKind.rank)


#: Settings that would give the answer away; never sent to students.
SECRET_SETTINGS = ("answer", "tolerance")


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    # KTH username, e.g. "lukask" — the stable user key.
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    display_name: Mapped[str] = mapped_column(String(128))
    role: Mapped[Role] = mapped_column(Enum(Role), default=Role.student)
    #: A throwaway identity for one anonymous session, created when a browser
    #: joins it without logging in (see `QuizSession.is_anonymous`). It is
    #: never a person, so it is left out of every report that names people.
    is_guest: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )


class RosterEntry(Base):
    """A student enrolled in a Canvas course, as of the last sync.

    Two jobs. It records who is *supposed* to be in the room, and it maps a
    Canvas user id to a KTH identity — which is what makes Canvas login usable
    without asking for extra API scopes on the developer key: the login itself
    returns only a Canvas user id, and this table turns that into a person.

    `kthid` (Canvas `sis_user_id`, a `u1…` value) is the identifier to match
    on. It outlives a username change, and it is the same identifier KTH's own
    IdP exposes — so a student who authenticates through Canvas today and
    through KTH tomorrow stays one person rather than becoming two.

    Personal data: names of real students. Kept to the minimum needed to
    identify them; the email Canvas also returns is deliberately not stored,
    because the app never sends mail.
    """

    __tablename__ = "roster_entries"
    __table_args__ = (
        UniqueConstraint("course_id", "canvas_user_id", name="uq_roster_course_user"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    # The Canvas course this enrolment belongs to.
    course_id: Mapped[int] = mapped_column(index=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    canvas_user_id: Mapped[int] = mapped_column(index=True)
    # Canvas sis_user_id: KTH's permanent person id. May be absent for a
    # Canvas account with no SIS record, so it is nullable rather than assumed.
    kthid: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    # Local part of Canvas login_id ("shiraza@kth.se" -> "shiraza").
    username: Mapped[str] = mapped_column(String(64), index=True)
    display_name: Mapped[str] = mapped_column(String(128))
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    owner: Mapped[User] = relationship()


class DeviceClaim(Base):
    """Which student identity a browser has claimed, and when.

    Roster identification has one obvious hole: nothing stops a student
    signing in as three classmates in turn and answering for all of them. A
    device that has claimed one identity is held to it for a while, which
    closes that hole without preventing anything legitimate — a student
    answers from their own phone as themselves.

    It does not stop a *different* device claiming someone else's address.
    Only real authentication does that.

    The id is an opaque random value in a cookie. It identifies a browser,
    never a person: there is no fingerprinting here, and nothing about the
    device is recorded beyond this identifier.
    """

    __tablename__ = "device_claims"

    id: Mapped[int] = mapped_column(primary_key=True)
    device_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    username: Mapped[str] = mapped_column(String(64), index=True)
    claimed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Quiz(Base):
    __tablename__ = "quizzes"

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(200))
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    #: Set when the teacher puts the quiz away at the end of a course. Nothing
    #: is deleted: an archived quiz keeps its questions, lectures and answers,
    #: and is only left out of the dashboard list and of the term reports, so
    #: a new course starts from a clean slate without last year's lectures in
    #: its gradebook denominator.
    archived_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    owner: Mapped[User] = relationship()
    questions: Mapped[list["Question"]] = relationship(
        back_populates="quiz", order_by="Question.position", cascade="all, delete-orphan"
    )


class Question(Base):
    __tablename__ = "questions"

    id: Mapped[int] = mapped_column(primary_key=True)
    quiz_id: Mapped[int] = mapped_column(ForeignKey("quizzes.id"))
    position: Mapped[int] = mapped_column(default=0)
    text: Mapped[str] = mapped_column(Text)  # markdown allowed
    image_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    # Stored as its string value: a native enum would need a migration of its
    # own on Postgres every time a mode is added.
    mode: Mapped[QuestionMode] = mapped_column(
        Enum(QuestionMode, native_enum=False, length=16),
        default=QuestionMode.twice,
        server_default=QuestionMode.twice.value,
    )
    kind: Mapped[QuestionKind] = mapped_column(
        Enum(QuestionKind, native_enum=False, length=16),
        default=QuestionKind.choice,
        server_default=QuestionKind.choice.value,
    )
    #: Per-kind settings as JSON (see `QuestionKind`): min, max, unit, answer,
    #: tolerance, min_label, max_label, max_words, max_length.
    settings: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: Why the right answer is right, in Markdown. For the teacher: shown in the
    #: Report view once the second bout is halted, and in the handout with
    #: answers. Never sent to a student's phone, since it gives the answer away.
    explanation: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")

    quiz: Mapped[Quiz] = relationship(back_populates="questions")
    choices: Mapped[list["Choice"]] = relationship(
        back_populates="question", order_by="Choice.position", cascade="all, delete-orphan"
    )

    @property
    def config(self) -> dict:
        """`settings` as a dict; empty when none are set."""
        return json.loads(self.settings) if self.settings else {}

    @config.setter
    def config(self, value: dict | None) -> None:
        clean = {k: v for k, v in (value or {}).items() if v is not None and v != ""}
        self.settings = json.dumps(clean, sort_keys=True) if clean else None

    @property
    def public_config(self) -> dict:
        """The settings a student may see: without the answer."""
        return {k: v for k, v in self.config.items() if k not in SECRET_SETTINGS}

    @property
    def graded(self) -> bool:
        """Whether answers to this question can be right or wrong."""
        if self.kind in (QuestionKind.choice, QuestionKind.multi):
            return any(c.is_correct for c in self.choices)
        if self.kind is QuestionKind.number:
            return self.config.get("answer") is not None
        return False


class Choice(Base):
    __tablename__ = "choices"

    id: Mapped[int] = mapped_column(primary_key=True)
    question_id: Mapped[int] = mapped_column(ForeignKey("questions.id"))
    position: Mapped[int] = mapped_column(default=0)
    text: Mapped[str] = mapped_column(Text)
    # At most one for a `choice` question, any number for `multi`; none makes
    # the question ungraded. Enforced at the API layer.
    is_correct: Mapped[bool] = mapped_column(Boolean, default=False)

    question: Mapped[Question] = relationship(back_populates="choices")


def new_session_code() -> str:
    # Unambiguous lowercase alphabet for a code students may have to type.
    alphabet = "".join(c for c in string.ascii_lowercase + string.digits if c not in "l1o0")
    return "".join(secrets.choice(alphabet) for _ in range(6))


class QuizSession(Base):
    """A lecture run of a quiz; owns the short code in the QR URL."""

    __tablename__ = "sessions"

    id: Mapped[int] = mapped_column(primary_key=True)
    quiz_id: Mapped[int] = mapped_column(ForeignKey("quizzes.id"))
    code: Mapped[str] = mapped_column(String(12), unique=True, index=True, default=new_session_code)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    #: A rehearsal against this deployment, not a lecture that happened.
    #:
    #: It exists because the attendance reports walk *every* session their
    #: owner has run, and a session that ran rounds is a lecture to them — so
    #: a load test against the live app would enter the Canvas gradebook
    #: denominator and mark the whole real class absent from a lecture nobody
    #: attended. `service.sessions_in_range` filters these out, which is the
    #: single place that has to hold for every report at once.
    is_loadtest: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )

    #: Students join without logging in, and their answers are not linked to
    #: them. Each browser gets a guest identity for this session only, held
    #: in its own cookie and separate from any real login, so even a student
    #: who is already signed in answers anonymously here. The session is left
    #: out of attendance, the per-student views and the name draw.
    is_anonymous: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )

    #: A Kahoot-style game rather than peer instruction. Every question is
    #: asked once, against a clock of `time_limit` seconds; a right answer
    #: scores more the faster it came, and a leaderboard of *nicknames* is
    #: projected between questions. See `service.leaderboard`.
    is_competition: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    #: Seconds each question stays open in a competition; None otherwise.
    time_limit: Mapped[int | None] = mapped_column(nullable=True)

    quiz: Mapped[Quiz] = relationship()
    rounds: Mapped[list["Round"]] = relationship(
        back_populates="session", cascade="all, delete-orphan"
    )


class Round(Base):
    """One asking of a question in a session: question x phase (pre/post)."""

    __tablename__ = "rounds"
    __table_args__ = (
        UniqueConstraint("session_id", "question_id", "phase", name="uq_round_per_phase"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    session_id: Mapped[int] = mapped_column(ForeignKey("sessions.id"))
    question_id: Mapped[int] = mapped_column(ForeignKey("questions.id"))
    phase: Mapped[Phase] = mapped_column(Enum(Phase))
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    session: Mapped[QuizSession] = relationship(back_populates="rounds")
    question: Mapped[Question] = relationship()
    answers: Mapped[list["Answer"]] = relationship(
        back_populates="round", cascade="all, delete-orphan"
    )

    @property
    def is_open(self) -> bool:
        return self.closed_at is None


class SessionParticipant(Base):
    """A student who has opened this session at least once.

    Answers alone cannot tell the teacher how many people are in the room
    before a round opens, which is what the projected join screen needs.
    """

    __tablename__ = "session_participants"
    __table_args__ = (
        UniqueConstraint("session_id", "user_id", name="uq_participant_per_session"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    session_id: Mapped[int] = mapped_column(ForeignKey("sessions.id"))
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    joined_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    #: What a competition's leaderboard calls this student. Chosen by the
    #: student, unique within the session, and the only name a competition
    #: ever projects: the real one stays on the teacher-only Participants view.
    nickname: Mapped[str | None] = mapped_column(String(24), nullable=True)

    session: Mapped[QuizSession] = relationship()
    user: Mapped[User] = relationship()


class Answer(Base):
    __tablename__ = "answers"
    __table_args__ = (
        UniqueConstraint("round_id", "user_id", name="uq_one_answer_per_user_per_round"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    round_id: Mapped[int] = mapped_column(ForeignKey("rounds.id"))
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    #: The chosen choice of a `choice` question; None for every other kind.
    choice_id: Mapped[int | None] = mapped_column(ForeignKey("choices.id"), nullable=True)
    #: Every other kind's answer, as JSON: a list of choice ids (`multi`, and
    #: `rank` in order), a number (`number`, `scale`), a list of words
    #: (`word`), a string (`text`) or [x, y] in 0..1 (`point`).
    value: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: A `text` answer the teacher has taken off the projected results.
    hidden: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    submitted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    round: Mapped[Round] = relationship(back_populates="answers")
    user: Mapped[User] = relationship()
    choice: Mapped[Choice | None] = relationship()

    @property
    def data(self):
        """`value` decoded; None for a `choice` answer."""
        return json.loads(self.value) if self.value is not None else None
