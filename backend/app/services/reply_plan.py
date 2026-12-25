"""返信の骨格をコードが作り、LLMには言い回しだけを任せる。

これまでは逆だった。LLMが返信の全文を書き、コードが後から検査して、
おかしければ書き直させていた。その形では、状態と文面が食い違う余地が残り続ける。
実機で起きたことがそれを示している（2026-09-04〜09-06）。

- コードは確認を待っていないのに、LLMが「はい・いいえで」と聞いた
- コードは予約を作っていないのに、LLMが「ご予約を承りました」と書いた
- コードは日時を受け取っているのに、LLMが「日時を教えてください」と聞き直した

穴を1つ塞ぐたび、LLMは別の言い方で同じことをする。検査を足し続ける限り終わらない。

そこで向きを変える。

    コードが骨格（伝える事実・選ばせる候補・尋ねること）を決める
        ↓
    LLM は言い回しだけを整える（事実と質問の増減はできない）
        ↓
    整えた結果が骨格を壊していたら、骨格をそのまま送る

骨格は単体で送れる完成した文面なので、LLMが使えなくても会話は止まらない。
「テンプレートに戻す」のとは違う。決めるのは骨格だけで、語り口はLLMが作る。
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

# 「はい/いいえ」で答えさせる形。骨格が求めていなければ現れてはいけない。
_YES_NO_REQUEST = re.compile(r"はい[\s・/／、や]{0,3}いいえ|いいえ[\s・/／、や]{0,3}はい")
# 疑問符が無くても質問になる言い方があるので、そこまで数える。
_QUESTION_HINT = re.compile(r"[?？]|ましょうか|いかがでしょうか|いただけますか")
# 「済んだ」と伝える言い方。骨格が言っていなければ、その処理は実行されていない。
_OUTCOME_CLAIM = re.compile(
    r"(?:予約|お席)(?:を|が|も)?\s*(?:承り|確定し|お取りし|お取りいたし|完了し|承っ)(?:ました|ております)"
    r"|キャンセル(?:しました|いたしました|を承りました)"
    r"|(?:取消|取り消)(?:しました|いたしました)"
    r"|変更(?:しました|いたしました|を承りました)"
)


# 別の日を案内する言い方。骨格が言っていなければ、日付は動いていない。
_OTHER_DAY_CLAIM = re.compile(r"別の日|別日程|他の日")
# 「あとで院の人が連絡・返事をする」という約束。自動予約の人にスタッフが手で返すことはない（正解 A10・I3）ので、書くと
# 患者さんを待たせたままにする。患者さんへのお願い（「担当者からの電話をお受けください」「改めてご連絡をお願いします」）は約束ではない。
# 骨格の整え直し（下の検査）と、AI が文を書く返事（line_composer.compose_reply）の両方で使う
_ASKED_OF_THE_PATIENT = r"(?!を?(?:いただ|頂|くださ|お受け|お願))"
_THE_CLINIC_WILL = r"を?(?:(?:いた|致)?します|差し上げ|さしあげ|させていただ|させて頂|申し上げ)"
PROMISES_STAFF_REPLY = re.compile(
    r"(?:スタッフ|担当者|担当の者|院長)(?:から|より)[^。\n]{0,12}(?:連絡|案内|返信|返事|回答|お答え|お伝え|お知らせ|お電話)" + _ASKED_OF_THE_PATIENT
    + r"|(?:スタッフ|担当者|担当の者)が(?:内容を)?(?:ご)?(?:確認|対応|連絡|案内|返信|回答|お答え)"
    r"|(?:当院|医院)(?:から|より)[^。\n]{0,12}(?:連絡|返信|返事|回答|お電話)" + _ASKED_OF_THE_PATIENT
    + r"|(?:あらためて|改めて|のちほど|後ほど|追って)[^。\n]{0,8}(?:連絡|返信|返事|回答|お答え|お電話)" + _ASKED_OF_THE_PATIENT
    # 院がこれからする言い方（「ご連絡いたします」「お電話差し上げます」）。「お知らせします」は、いま伝える言い方でもあるので、
    # あとで・確かめてからと言っているときだけ
    + r"|(?:連絡|返信|返事|電話)" + _THE_CLINIC_WILL
    + r"|(?:のちほど|後ほど|追って|確認(?:して|のうえ|の上|次第|でき次第)|調べして|分かり次第|わかり次第)[^。\n]{0,8}お知らせ" + _THE_CLINIC_WILL
    + r"|折り?返し|(?:少々|しばらく)お待ち"
)

# 骨格に根拠が無ければ書いてはいけない主張。
_GROUNDED_CLAIMS = (
    (_OUTCOME_CLAIM, "完了"),
    (_OTHER_DAY_CLAIM, "別日の案内"),
    (PROMISES_STAFF_REPLY, "あとで人が返すという約束"),
)

_DIGITS = re.compile(r"\d+")

# 「メニュー：〜」「担当：〜」のように、予約の中身を項目の名前つきで書く形。骨格に無い項目を足していないかを見る。
# 2026-12-14 本番の複製のテスト：メニューの無い予約の確認に「メニュー：施術時間」という行を足して送った（正解 B1）。
_LABELED_FIELD = re.compile(r"(メニュー|担当|施術時間|料金|金額)\s*[:：]")


def _labeled_fields(text: str) -> set[str]:
    return set(_LABELED_FIELD.findall(unicodedata.normalize("NFKC", text or "")))


# 時刻（15:30・15時30分・15時半）と、施術時間の分（30分）。数字の1つずつではなく、まとまりで見る。
_CLOCK_TIME = re.compile(r"(\d{1,2})[:：](\d{2})|(\d{1,2})時(?!間)(?:(\d{1,2})分?|(半))?")
_MINUTES = re.compile(r"(\d{1,3})\s*分(?!後|前)")


def _clock_times(text: str) -> set[str]:
    """文に出てくる時刻を「15:30」の形にそろえた集合（全角・「15時30分」「15時半」も同じに見る）。"""
    body = unicodedata.normalize("NFKC", text or "")
    found: set[str] = set()
    for match in _CLOCK_TIME.finditer(body):
        if match.group(1) is not None:
            found.add(f"{int(match.group(1))}:{match.group(2)}")
        else:
            minute = 30 if match.group(5) else int(match.group(4) or 0)
            found.add(f"{int(match.group(3))}:{minute:02d}")
    return found


def _minute_values(text: str) -> set[int]:
    """文に出てくる施術時間の分（時刻の「30分」は数えない）。"""
    body = _CLOCK_TIME.sub(" ", unicodedata.normalize("NFKC", text or ""))
    return {int(value) for value in _MINUTES.findall(body)}


def _numbers(text: str) -> set[str]:
    """文に出てくる数字（全角も同じに見る・先頭の0は落とす。13:00 → 13 と 0）。"""
    return {digits.lstrip("0") or "0" for digits in _DIGITS.findall(unicodedata.normalize("NFKC", text or ""))}


# 番号つきの候補の行（「1. 12/17(木) 15:00〜（担当: 時田）」）と、その中の担当の名前
_NUMBERED_LINE = re.compile(r"(?m)^[ \t]*(\d{1,2})\.[ \t]*(\S.*)$")
_IN_CHARGE = re.compile(r"担当[ \t]*:[ \t]*([^)・\s]+)")


def _candidate_facts(line: str) -> tuple[list[int], list[str]]:
    """候補1行の中身（日付・時刻・分数の数字を書いてある順に、と担当の名前）。10/8 と 10月8日 は同じになる。"""
    body = unicodedata.normalize("NFKC", line)
    return [int(digits) for digits in _DIGITS.findall(body)], _IN_CHARGE.findall(body)


def _numbered_candidates(text: str) -> list[tuple[int, tuple[list[int], list[str]]]]:
    body = unicodedata.normalize("NFKC", text or "")
    return [(int(number), _candidate_facts(line)) for number, line in _NUMBERED_LINE.findall(body)]


@dataclass
class ReplyPlan:
    """1通の返信に入れてよいものの全部。ここに無いものは書けない。"""

    # 患者へ伝える確定事実。DBから取った値だけを入れる。
    facts: list[str] = field(default_factory=list)
    # 番号で選ばせる候補。
    options: list[str] = field(default_factory=list)
    # 尋ねること。1通に1つだけ。
    ask: str | None = None
    # その質問が何についてのものか。質問文が別の話へ差し替えられていないかを見る。
    ask_about: str | None = None
    # 「はい / いいえ」で答えてもらうか。
    yes_no: bool = False
    # 一字も変えさせない語（日付・時刻・担当者名・メニュー名など）。
    keep: list[str] = field(default_factory=list)
    # 前置きの一言（初回の持ち物案内など）。
    note: str | None = None
    # True なら、整えた文に骨格に無い時刻・施術時間（分）が出たら止める。数字の1つずつでなく「15:30」「30分」の
    # まとまりで見るので、骨格に 15:00 と 30分 しか無いときの「15:30」も止まる（正解 D16・D17）。
    strict_times: bool = False

    # ── 骨格 ────────────────────────────────────────────
    def render(self) -> str:
        """コードだけで作る、そのまま送れる文面。"""
        lines: list[str] = []
        if self.note:
            lines.append(self.note)
        lines.extend(self.facts)
        for index, option in enumerate(self.options, 1):
            lines.append(f"{index}. {option}")
        if self.ask:
            lines.append(self.ask)
        if self.yes_no:
            lines.append("はい / いいえ")
        return "\n".join(line for line in lines if line)

    # ── 整えた結果を受け入れてよいか ───────────────────────
    def rejects(self, polished: str) -> str | None:
        """骨格を壊していれば、その理由を返す。問題なければ None。

        検査する項目は骨格から決まる。場面ごとの規則を足していく必要がない。
        """
        if not polished or not polished.strip():
            return "空の返信"

        for term in self.keep:
            if term and term not in polished:
                return f"確定事実が消えている: {term}"

        for index in range(1, len(self.options) + 1):
            if f"{index}." not in polished and f"{index}．" not in polished:
                return f"候補の番号が消えている: {index}"

        # 骨格が言っていないことを足していないか。
        # 実際には何も実行していないのに「ご予約を承りました」と書いた（2026-09-06 実機）。
        # 同じ日の候補なのに「別の日をご案内します」と書くのも同じ種類の作り話。
        skeleton = self.render()
        for pattern, label in _GROUNDED_CLAIMS:
            if pattern.search(polished) and not pattern.search(skeleton):
                return f"骨格に無い{label}を伝えている"

        # 「1番」が骨格の1番と同じ候補のままか。ボタンと会話の箱は骨格の順なので、本文だけ並べ替わると、
        # 「1」と答えた患者さんの予約が別の時刻で進む（2026-12-25 本物の AI で、近い順を時刻の順に並べ替えた）。
        expected = [(index, _candidate_facts(option)) for index, option in enumerate(self.options, 1)]
        if expected and _numbered_candidates(polished) != expected:
            return "候補の番号と中身が違う"

        added_fields = _labeled_fields(polished) - _labeled_fields(skeleton)
        if added_fields:
            return f"骨格に無い項目を書き足している: {', '.join(sorted(added_fields))}"

        # 骨格に無い数字（日付・時刻・分数）を足していないか。言い換え（10/8 → 10月8日）は数字が同じなので通る。
        # 「最初からやり直してください」の1文に、存在しない予約（2024年5月20日・10:00・60分）を
        # 書き足して送った（2026-10-07 夜の実機）。
        extra = _numbers(polished) - _numbers(skeleton)
        if extra:
            return f"骨格に無い数字を書いている: {', '.join(sorted(extra)[:3])}"

        if self.strict_times:
            extra_times = _clock_times(polished) - _clock_times(skeleton)
            if extra_times:
                return f"骨格に無い時刻を書いている: {', '.join(sorted(extra_times)[:3])}"
            extra_minutes = _minute_values(polished) - _minute_values(skeleton)
            if extra_minutes:
                return f"骨格に無い施術時間を書いている: {', '.join(str(m) for m in sorted(extra_minutes)[:3])}分"

        asks_yes_no = bool(_YES_NO_REQUEST.search(polished))
        if asks_yes_no and not self.yes_no:
            return "聞いていない「はい/いいえ」を求めている"
        if self.yes_no and not asks_yes_no:
            return "「はい/いいえ」の案内が消えている"

        sentences = [part.strip() for part in re.split(r"[。\n]", polished) if part.strip()]
        questions = [part for part in sentences if _QUESTION_HINT.search(part)]
        allowed = 1 if (self.ask or self.yes_no) else 0
        if len(questions) > allowed:
            return f"質問が増えている（{len(questions)}件／許可{allowed}件）"

        # 質問そのものが別の話へ差し替えられていないか。
        # 「キャンセルしてよろしいですか」が「別の日程をお取りしましょうか」に
        # 変わると、返ってきた「はい」の意味が反転する（2026-09-04 実機）。
        if self.ask_about and questions and self.ask_about not in questions[0]:
            return f"質問が別の話に変わっている（{self.ask_about} を尋ねていない）"

        return None


def _slot_times(candidate: dict) -> list[str]:
    return [str(candidate.get(key)) for key in ("start", "end") if candidate.get(key)]


def _offer_plan(context: dict) -> ReplyPlan | None:
    """候補提示の骨格。候補の中身と番号はコードが決める。"""
    candidates = [c for c in (context.get("alternatives") or []) if isinstance(c, dict)]
    if not candidates:
        return None

    facts: list[str] = []
    keep: list[str] = []

    # 言われた時刻の結果（「13:30〜は空いております」「15:00〜は空きがございません」）を先に置く
    # lead_note は、今日の15分後より前の時刻を受けられないこと／案内した時刻が近くなったことの一言（正解 A11）。
    # short_request_note は、短い施術時間を言われたときの断り（時間が決まっているメニュー・初回の60分。CD44・CD45）。
    # apology_note は、今日が取れなかったあとで別の日を言われたときのおわび（正解 D19）
    # fit_note は、このあとすぐ（D16）の案内の、収まる最長の施術時間と、より短い施術時間でも可能なことの一文
    # own_booking_note は、言われた時刻が患者さん自身の別の予約と重なることの一文（日時・担当。line.py の _own_booking_notice）
    for key in (
        "apology_note", "own_booking_note", "requested_note", "unavailable_note", "lead_note", "fit_note", "short_request_note",
    ):
        if context.get(key):
            facts.append(str(context[key]))
    own_booking = bool(context.get("own_booking_note"))
    keep.extend(str(term) for term in context.get("own_booking_keep") or [])
    if context.get("fit_scope"):
        # 「午後は」「14:00以降は」。落とすと、その日のどの時間にも空きが無いと読める
        keep.append(str(context["fit_scope"]))
    # 短い枠しか空いていない事情とおわび（正解 D23）。落とすと、短い施術時間を押しつけているように読める
    keep.extend(str(term) for term in context.get("fit_keep") or [])

    # 希望の担当を出せていないなら、候補と同じ重みでその事実を先に置く。
    preferred = context.get("preferred_practitioner")
    if isinstance(preferred, dict) and preferred.get("name") and not preferred.get("has_candidate"):
        name = str(preferred["name"]).split()[0]
        # 言われた時刻を塞いでいるのが患者さん自身の予約のときは、担当の空きが無いとは言わない（事実と違う・正解 D9）
        condition = "重ならないお時間に" if own_booking else "ご希望の条件では"
        facts.append(f"{name}は、{condition}空きがございませんでした。")
        keep.append(name)

    # 別の日を出すなら、黙って日付を動かさない。
    if context.get("candidates_on_other_dates"):
        requested = context.get("requested_date")
        if requested:
            facts.append(f"{requested}はご希望に沿う空きがなく、別の日をご案内します。")
            keep.append(str(requested))
        else:
            facts.append("ご希望の日に空きがなく、別の日をご案内します。")
    else:
        facts.append("空いているお時間をご案内します。")

    # 施術時間（分）をはっきり案内する候補（正解 D17：「15:30〜でしたら30分の施術が可能です」）。
    show_minutes = bool(context.get("show_minutes"))
    options: list[str] = []
    for candidate in candidates:
        label = candidate.get("label")
        start = str(candidate.get("start") or "")
        if not label:
            label = f"{start}〜" if start else ""
        minutes = candidate.get("duration_minutes")
        if show_minutes and minutes and label:
            # 「12/22(火) 15:30〜（担当: 時田）」→「12/22(火) 15:30〜（担当: 時田・30分）」
            label = f"{label[:-1]}・{minutes}分）" if str(label).endswith("）") else f"{label}（{minutes}分）"
            keep.append(f"{minutes}分")
        options.append(str(label))
        # 開始時刻だけを残させる。終了時刻は言わない（正解 D3）
        if start:
            keep.append(f"{start}〜")

    # 候補が3つだけだと「ここしか空いていない」と受け取られるので、ほかの時間も
    # 選べることを伝える（正解 D5・オーナー 2026-10-07）。空いているとは言わない（事実が無いので）。
    keep.append("ほかのお時間")
    other = "ほかのお時間をご希望でしたら、お時間をお知らせください。"
    if context.get("other_day"):
        # 短い枠しか無い日の案内。その日を選ぶしかないように読ませない（正解 D23）。今日の話では付けない（D18）
        keep.append("ほかの日")
        other = "ほかのお時間・ほかの日をご希望でしたら、お知らせください。"
    return ReplyPlan(
        facts=facts,
        options=options,
        note=context.get("first_visit_note"),
        ask=f"ご希望の番号を教えていただけますか？{other}",
        ask_about="番号",
        keep=[term for term in keep if term],
        strict_times=show_minutes,
    )


_ASK_LABELS = {
    "date": "ご希望日",
    "time": "ご希望のお時間",
    "menu_name": "ご希望のメニュー",
    "menu": "ご希望のメニュー",
    "duration_minutes": "ご希望の施術時間",
    "practitioner": "ご希望の担当者",
}


def _ask_plan(situation: str, context: dict) -> ReplyPlan | None:
    """足りない項目だけを尋ねる骨格。受け取った項目は事実として先に置く。"""
    form = context.get("booking_form")
    filled = (form or {}).get("filled") if isinstance(form, dict) else None
    missing = (form or {}).get("missing") if isinstance(form, dict) else None

    facts: list[str] = []
    keep: list[str] = []
    for key in ("date", "time", "menu"):
        value = context.get(key)
        if value:
            facts.append(f"{value}ですね。")
            keep.append(str(value))
    if not facts and isinstance(filled, dict):
        for key in ("date", "time"):
            if filled.get(key):
                facts.append(f"{filled[key]}ですね。")
                keep.append(str(filled[key]))

    wanted: list[str] = []
    for key in context.get("missing_fields") or []:
        label = _ASK_LABELS.get(str(key))
        if label and label not in wanted:
            wanted.append(label)
    if not wanted and situation == "ask_time_for_date":
        wanted = ["ご希望のお時間"]
    if not wanted and situation == "ask_date_for_time":
        wanted = ["ご希望日"]
    if not wanted and situation == "ask_menu":
        wanted = ["ご希望のメニュー"]
    if not wanted and isinstance(missing, list):
        for key in missing:
            label = _ASK_LABELS.get(str(key))
            if label and label not in wanted:
                wanted.append(label)
    if not wanted:
        return None

    return ReplyPlan(
        facts=facts,
        note=context.get("first_visit_note"),
        ask=f"{'と'.join(wanted)}を教えていただけますか？",
        ask_about=wanted[0],
        keep=keep,
    )


def _usual_confirm_plan(context: dict) -> ReplyPlan | None:
    """「いつもの」内容の確認の骨格。"""
    menu = context.get("menu")
    if not menu:
        return None
    parts = [str(menu)]
    keep = [str(menu)]
    duration = context.get("duration") or context.get("duration_minutes")
    if duration:
        parts.append(f"{duration}分")
        keep.append(str(duration))
    practitioner = context.get("practitioner")
    if practitioner:
        parts.append(f"担当: {practitioner}")
        keep.append(str(practitioner))
    return ReplyPlan(
        facts=["いつもの " + "・".join(parts)],
        ask="こちらの内容でお探ししてよろしいですか？",
        ask_about="よろしい",
        yes_no=True,
        keep=keep,
    )


# 処理が済んだことを伝える文（確定・変更・取消）の、最初の一文と結び
_DONE_SENTENCES = {
    "confirmed": ("ご予約を確定しました。", "ご来院をお待ちしております。"),
    "change_done": ("ご予約を変更しました。", "ご来院をお待ちしております。"),
}


def done_plan(situation: str, context: dict) -> ReplyPlan | None:
    """完了の文（確定・変更・取消）の骨格。済んだ予約の事実（月日・曜日・時刻・分数・担当）を1行で入れる。

    Claude Code が決めたこと（2026-12-23。根拠は E6・D13・D8）：確認の文と同じ事実を患者さんの手元に残す。
    以前は確定の文から日付や担当が消えることがあり、取消の文には担当と分数が無かった。done_line は文の1行、done_keep は
    言い回しを整えたときに消えてはいけない語。どちらも済んだあとの予約の行から作る（line.py の _done_context）。
    今は AI に整えさせず、この骨格をそのまま送る（line_composer.compose_reply）。
    """
    line = str(context.get("done_line") or "")
    if not line:
        return None
    keep = [str(term) for term in context.get("done_keep") or [] if term]
    if situation == "cancel_done":
        return ReplyPlan(facts=[f"{line}のご予約をキャンセルしました。"], keep=keep)
    sentences = _DONE_SENTENCES.get(situation)
    if sentences is None:
        return None
    head, tail = sentences
    return ReplyPlan(facts=[head, line, tail], keep=keep)


def plan_for(situation: str, context: dict) -> ReplyPlan | None:
    """その場面の骨格を組み立てる。組み立てられない場面は None を返す。

    None のときは従来どおりLLMが全文を書く。移行が済んでいない場面がそれ。
    """
    if situation == "offer_alternatives":
        return _offer_plan(context)
    if situation == "usual_confirm":
        return _usual_confirm_plan(context)
    if situation in {"ask_datetime", "ask_time_for_date", "ask_date_for_time", "ask_menu", "ask_missing"}:
        return _ask_plan(situation, context)
    return None


POLISH_PROMPT = """あなたは接骨院の受付です。次の文面を、患者へ送る自然で温かい日本語に整えてください。

守ること（破ったら送信されません）:
- 書かれている事実（日付・時刻・担当者・メニュー・施術時間）は一字も変えない。省略もしない
- 質問を増やさない。減らさない
- 書かれていない提案（別の日程・別の担当・料金・再予約の案内）を足さない
- 番号付きの候補は、番号と内容をそのまま残す
- 「はい / いいえ」の案内は、元の文面にあるときだけ残す。無ければ書かない

整えてよいのは、語順・接続・敬語・語尾・短いねぎらいの一言だけです。
JSONや説明は書かず、患者へ送る文面だけを返してください。

--- 文面 ---
{skeleton}
"""
