"""変更の途中で頼まれた内容（担当・施術時間・メニュー・時間帯・時刻）の置き場所（正解 原則1・D8・F2・F13・CD54・P34）。

変更の下書きのうち、確認待ちの中身（autopilot_change_start_time_iso など）は、候補を出し直す・日時を聞き直すたびに捨てる。
頼まれた内容までそこに置くと、候補に無い時刻や別の日を言われただけで、元の予約の内容で探し直してしまう。
そこで「頼まれた内容」だけは、変更の話が終わるまでここ1か所に残す。

- その1通で言い直されたところだけ差し替え、言われなかったところは残す（原則1）
- 予約の番号と一緒に持つ。別の予約の変更に移ったら、前の内容は読まない
- 変更の話が終わったら捨てる（下書きごと消える・line.py が drop で消す）
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, replace

from app.utils.normalize import normalize_input_text

KEY = "autopilot_change_said"

# 頼んだ担当をやめて、今の予約の担当に戻す言い方（正解 Q18・CD57）。「どなたでも」は confirmation.releases_nomination が読む
_CURRENT = r"(?:今|いま|現在|元|もと)"
_KEEPS_CURRENT_PRACTITIONER = re.compile(
    rf"(?:担当者?|施術者|先生)(?:の方)?(?:は|も)?{_CURRENT}?の?(?:その)?まま(?!(?:で|じゃ|では)な)"
    rf"|{_CURRENT}の(?:担当者?|施術者|先生)(?:の方)?の?(?:まま)?(?:で(?![なは])|が(?:いい|良い|よい))"
)


# 今の担当でない人を望む言い方（「時田先生じゃない方がいい」「別の先生なら誰でも」「時田先生以外なら」）。「どなたでも」と同じには読まない
_WANTS_SOMEONE_ELSE = re.compile(
    r"(?:別|ほか|他|違う)の?(?:先生|担当|施術者|スタッフ|人|方)(?!でも|でか)"
    r"|以外(?!でも)|(?:じゃ|で|では)な(?:い(?:方|ほう)|ければ)"
)


def asks_for_the_current_practitioner(text: str | None) -> bool:
    """「担当は今のままで」「今の先生でお願いします」か。"""
    return bool(_KEEPS_CURRENT_PRACTITIONER.search(normalize_input_text(text)))


def wants_someone_else(text: str | None) -> bool:
    """「時田先生じゃない方がいい」「別の先生なら誰でも」のように、ほかの人を望む文か。"""
    return bool(_WANTS_SOMEONE_ELSE.search(normalize_input_text(text)))


@dataclass(frozen=True)
class Said:
    """変更の途中で頼まれた内容。言われていない項目は None（今の予約のまま）。"""

    reservation_id: int | None = None
    # 名指しした担当。None は指名なし（別の担当の枠も案内してよい・F2・CD48）。候補から選んだだけの担当は入れない
    practitioner_id: int | None = None
    # 本人が言った施術時間
    minutes: int | None = None
    # 取れなかった日に収めるために縮めた施術時間（F13）。別の日の話になったら外し、本人が言った施術時間に戻す（CD49・CD53）
    fitted_minutes: int | None = None
    menu_kind: str | None = None
    menu_id: int | None = None
    # 時間帯の希望（0時からの分。「午後で」）。時刻を言われたら外す
    window_start: int | None = None
    window_end: int | None = None
    # 日にちを聞いている間に覚えている時刻（"17:00"・CD82）
    time: str | None = None
    # 休診日と伝えて日にちを聞いている間だけ、その日（"2026-12-27"・CD82）
    closed_day: str | None = None

    @property
    def effective_minutes(self) -> int | None:
        return self.fitted_minutes or self.minutes

    @property
    def window(self) -> tuple[int | None, int | None] | None:
        return None if self.window_start is None and self.window_end is None else (self.window_start, self.window_end)

    def with_window(self, window: tuple[int | None, int | None] | None) -> Said:
        start, end = window or (None, None)
        return replace(self, window_start=start, window_end=end)

    def for_another_day(self) -> Said:
        """別の日の話になった。その日に収めるための短縮は持ち越さない（CD49・CD53）。"""
        return replace(self, fitted_minutes=None)

    def to_draft(self) -> dict:
        return {KEY: {name: value for name, value in asdict(self).items() if value is not None}}


_NUMBERS = ("reservation_id", "practitioner_id", "minutes", "fitted_minutes", "menu_id", "window_start", "window_end")
_TEXTS = ("menu_kind", "time", "closed_day")


def from_draft(draft: dict | None, reservation_id: int) -> Said:
    """下書きに残っている、この予約の変更で頼まれた内容。別の予約のもの・読めない値なら空。"""
    saved = (draft or {}).get(KEY)
    empty = Said(reservation_id=reservation_id)
    if not isinstance(saved, dict) or saved.get("reservation_id") != reservation_id:
        return empty
    values = {name: saved[name] for name in _NUMBERS if type(saved.get(name)) is int}
    values.update({name: saved[name] for name in _TEXTS if isinstance(saved.get(name), str)})
    return Said(**values)
