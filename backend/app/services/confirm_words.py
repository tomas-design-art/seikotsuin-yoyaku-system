"""確認への文字の答えの、言葉の読み取り。文だけを見る（予約表も AI の読み取りも見ない）。

はい・いいえ・どちらでもない を決めるのは `confirmation.read_answer` の1か所。ここは、その材料になる「何と言っているか」を返す。

- 取消のほかの確認は `hear`。文を「。」「、」や改行で切り、ひと区切りの**全部の言葉**が読めて、その中に承知の言葉がある
  ときだけ承知とする（正解 D13・Q36：はっきりした「はい」で取る）。「お願いします」が入っているかだけで見ると、
  「早めにお願いします」「駐車場を教えてください。よろしくお願いします」で予約が確定する。読めない言葉があれば、
  同じ確認をもう一度出すだけで済む（Claude Code が決めたこと）
- 取消の確認は、取り消す意思・残したい意思の言い方で読む（下の「取消の確認」）。取消⇄変更の乗り換え・遅刻の連絡の
  見分けも、同じ言い方の表を使う
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from app.utils.normalize import normalize_input_text

# ─── 確認の種類。同じ言葉でも、聞いていることが違えば答えの意味が違う ───
BOOKING = "booking"    # 新しい予約の最終確認・選んだ枠・日付の聞き返し・前回と同じ施術時間
USUAL = "usual"        # いつもの（メニュー・施術時間・担当）でよいか。日時は一緒に言われてもよい
CHANGE = "change"      # 予約の変更の最終確認
KEEP = "keep"          # 今の予約と同じ内容なので、このままでよいか
REGISTER = "register"  # 新しい登録として進めるか
CANCEL = "cancel"      # 取消の確認

# 文の中の日付・時刻・施術時間は、読む前に1字の印に置きかえておく（`confirmation._mark_values`）
SAME = "\ue000"   # いま確認している値と同じ
OTHER = "\ue001"  # 違う値
WHEN = "\ue002"   # 日時を聞いていない確認（いつもの）で一緒に言われた日時
_THINKING = "\ue003"
_CHUNK = re.compile(rf"([\w{SAME}-{_THINKING}]+)([^\w{SAME}-{_THINKING}]*)")  # ひと区切りと、その後ろの記号

# ─── 言葉の表。ひと区切りを頭から、読めるいちばん長い言葉で読んでいく ───
_MAY_I = r"(?:いい|良い|よい|よろしい|宜しい|大丈夫)(?:です|でしょう)?か"
_PLEASE = (
    r"(?:ください(?:ませ)?|下さい(?:ませ)?|(?:ほしい|欲しい)(?:です)?|(?:もらえ|いただけ|頂け|くれ)(?:ます|ません)(?:でしょう)?か"
    r"|(?:もらえ|いただけ|頂け)(?:ると|れば)(?:助かります|嬉しいです|うれしいです|幸いです|と思います)?|もらって|いただいて|頂いて)"
)
_DO = rf"(?:し(?:ます|て(?:おき|い)?ます|て(?:おいて)?{_PLEASE}|といて(?:{_PLEASE})?|ときます)|(?:いた|致)します)"
_REQUEST = (
    r"(?:(?:お|御)願い|おねがい)(?:(?:いた|致)?し(?:ます|たい(?:です|と思います)?|とき(?:ます|たいです)|ておきます"
    rf"|ても?{_MAY_I})|(?:でき|出来)ます(?:でしょう)?か|(?:でき|出来)(?:れば|たら|ましたら|ると)"
    r"(?:と思います|幸いです|助かります|嬉しいです|うれしいです)?|申し上げます)?"
)
_THIS = (
    r"それ|これ|そちら|こちら|上記|(?:その|この|上記の|同じ)(?:お?時間帯?|時刻|日時|日程|日にち|日付|日|内容|枠|ご?予約|通り|とおり"
    r"|担当者?|先生|方|メニュー|コース|条件|予定|形|感じ|方向|曜日)|そんな感じ|そういう(?:形|感じ)|そこ|そのよう"
    r"|(?:ご?(?:案内|提示|提案)の|ご?(?:案内|提示|提案|連絡)?(?:いただい|頂い)た|変更後の)(?:お?時間|日時|内容|枠)"
)
_USUAL_ONE = r"(?:いつもの|(?:いつも|前回|前)と同じ)(?:メニュー|内容|通り|とおり|感じ|コース|やつ|もの|先生|施術時間|時間)?"
_PARTICLE = r"(?:で(?!す)|に|が|を|なら|でしたら|だったら|だと|でも)"
_VALUE_TAIL = rf"(?:から|まで|より|の(?:方|ほう)?|は|開始|スタート|{_PARTICLE})*"
_GREETING = (
    r"夜分(?:遅く)?に|(?:お?返事|返信|連絡)(?:が)?遅(?:くな(?:りました|って)|れて)|こんにちは|こんばんは|おはようございます|はじめまして|初めまして|お忙しい(?:中|ところ)(?:を)?|(?:すみ|すい)ません(?:が)?|ごめんなさい"
    r"|申し訳(?:ありません|ございません|ないです)(?:が)?|お?手数(?:です|を?お?(?:かけ|掛け)(?:(?:いた|致)?し)?ます)?(?:が|けど)?"
    r"|恐れ入ります(?:が)?|恐縮です(?:が)?|お世話(?:に)?(?:になります|なります|(?:に)?なっております)|こちらこそ|(?:今日|本日|当日|今回)は"
    r"|ご?(?:返信|連絡|確認|対応|案内|返事)"
)
_IF_YOU_CAN = (
    r"(?:もし)?(?:(?:よろし|宜し|よ|良)(?:ければ|かったら)|(?:でき|出来)(?:れば|ましたら|たら)|(?:差し支え|問題)(?:が)?なければ"
    r"|(?:可能|大丈夫)(?:なら|でしたら|であれば|だったら)|空いて(?:い)?(?:る(?:の)?(?:なら|でしたら)|れば|たら))"
)


def _lexicon(kind: str) -> tuple[tuple[str, re.Pattern[str]], ...]:
    # 「進めてください」と言うときの名詞。変更の確認での「予約」・ほかの確認での「変更」は別の用件なので入れない
    noun = {
        CHANGE: r"(?:(?:予約(?:の|を))?変更|確定|決定|手続き)",
        KEEP: r"(?:確定|決定)",
    }.get(kind, r"(?:予約|(?:新規|新しく)?登録|確定|決定|手続き)")
    this = _THIS
    if kind != CHANGE:  # 変更の確認の「そのままで」は、今の予約のままにしたいのか、変更してよいのか決まらない
        this += "|そのまま|このまま"
    if kind == USUAL:
        this += "|" + _USUAL_ONE
    newcomer = r"|新規(?:登録|利用|予約)?|(?:初めて|はじめて)(?:の利用|です)?|登録(?:したい(?:です)?)?" if kind == REGISTER else ""
    table = (
        # H：返事の「はい」。「料金はいくら」「予約はいつ」「はいります」の「はい」は返事ではない
        ("H", r"はい(?!く[らつ]|つ|かが|[らりるれろたて]|って|った|っぱ|じゃな|ではな)|ハイ|うん|ええ|もちろん|ぜひ|是非|オッケー?|おっけ|オーケー|おけ"
              r"|okay|ok|yes|yeah|yep|sure|please|好的?|可以|是的?|没问题|沒問題|네|예|응"),
        # R：頼む言葉
        ("R", rf"(?:どうぞ|どうか)?(?:よろしく|宜しく)?{_REQUEST}|(?:どうぞ|どうか)?(?:よろしく|宜しく)(?:どうぞ|頼みます|たのみます)?"
              r"|(?:頼|たの)(?:みます|む|みたいです)"),
        # D：決める・進める言葉
        ("D", rf"{noun}(?:を|で|に|の)?{_DO}|{noun}で|(?:(?:その|この)まま|話を|手続きを)?(?:進め|取っ|とっ|押さえ|おさえ|入れ|決め|確保し|そうし)て(?:おいて)?{_PLEASE}?"
              rf"|進め(?:ます|たいです)|に?決め(?:ます|ました)|そうします|決まりで{newcomer}"),
        # N：差し支えないと言い切る言葉
        ("N", r"(?:いい|良い|よい)(?:です|っす)?よ|(?:構|かま)(?:いません|わない)|(?:(?:日時|時間|内容|日程|日にち|担当|メニュー)(?:も|は|に)?|特に|全く|何も)?"
              r"問題(?:は|も)?(?:な[いし]|無[いし]|ありません|ございません)|間違い?(?:は)?(?:な[いし]|ありません|ございません)|(?:合|あ)ってい?ます"
              r"|(?:その|この|お?っしゃる)(?:通り|とおり)です|そうです(?!ね|か|け|が|よね)|差し支え(?:ない|ありません)"),
        # P：いま確認している内容を指す言葉　S：同じ値　X：違う値　T：日時を聞いていない確認で言われた日時
        ("P", rf"(?:{this}){_PARTICLE}?"),
        ("S", SAME + _VALUE_TAIL),
        ("X", OTHER + _VALUE_TAIL),
        ("T", WHEN + _VALUE_TAIL),
        # W：用件の名前・「します」。指す言葉（それ・同じ値）と一緒のときだけ承知（「それにします」「14時で予約したいです」）
        ("W", rf"{noun}(?:を|の)?(?:したい(?:です)?|希望(?:です|します)?)?|{_DO}|し(?:たい(?:です)?|て)"),
        # V：これだけでは はい と決まらない言葉（正解 Q34・Q36）。指す言葉と一緒のときは承知（「それで大丈夫です」）
        ("V", r"大丈夫|だいじょうぶ|いい|良い|よい|よろしい|宜しい|結構|けっこう|平気|(?:了解|りょう?かい|承知)(?:しました|(?:いた|致)しました|っす)?|(?:内容を?)?確認(?:しました|(?:いた|致)しました)|りょ"
              r"|(?:わか|分か)(?:りました|った)|承りました|(?:どうも)?(?:ありがとう|有難う|有り難う)(?:ござ(?:い)?ま(?:す|した))?|助かり(?:ます|ました)"
              r"|うれしい|嬉しい|(?:行き|いき|伺い|うかがい)ます|(?:行け|いけ|伺え|来れ|来られ)(?:ます|る)|可能|希望(?:します)?|空いてい?(?:ます|る)"
              r"|楽しみ(?:に(?:しています|してます|しております))?|ご?都合(?:が|も)?(?:いい|良い|よい|大丈夫|合います)"),
        # F：つなぎ・あいさつ・迷いの声
        ("F", rf"{_IF_YOU_CAN}|{_GREETING}|{_THINKING}|です|でした|だ|じゃあ?|では|それでは(?!い)|それじゃあ?|それなら|それでしたら|そうですね|そしたら|なるほど"
              r"|とりあえず|ひとまず|いったん|一旦|まずは?|今回も|いつも|引き続き|先生|どうぞ|やっぱり|やはり|本当に|誠に|大変|とても|早速|ちょっと|少々"
              r"|[ねよわっあw笑mー]"),
    )
    return tuple((name, re.compile(pattern)) for name, pattern in table)


_LEXICONS = {kind: _lexicon(kind) for kind in (BOOKING, USUAL, CHANGE, KEEP, REGISTER)}

# 「うーん」「えーと」「んー」。長音を落とす前に除く（「うーん」を「うん」と読まない）
_THINKING_SOUND = re.compile(r"う[ー〜~]+ん?|え(?:[ー〜~]+|え*[ー〜~]*っ?と(?!て))(?:っ?と)?|ん[ー〜~]+")
# 「14時に伺いますからお願いします」「料金は分かっているのでお願いします」の、理由と頼む言葉の継ぎ目
_REASON = re.compile(r"ので|んで|(?:です|ます|[たいるうんだ])(?:から|けど|けれど)|(?:です|ます|した)が")
# ほかのことを尋ねる・頼む言い方
_ASKS_ELSE = re.compile(
    r"教え|知りた|聞きた|て(?:ください|下さい|ほしい|欲しい)|(?:もらえ|いただけ|頂け|くれ)(?:ます|ません)か|(?:です|ます|ません|でしょう)か(?:ね|な)?$|かな$"
)
_IF = re.compile(r"なら(?![なびいん])|[ただ]ら(?!な)|[れけせえべめ]ば|場合(?:は|に)?|もし(?!わけ|か|も)")
# 承知のあとに続くと、まだ決めていない文になる言葉（「はい、ちょっと考えます」「はい、でも料金が気になります」）
_WAVERS = re.compile(
    r"かも|かな(?!ら)|考え|たぶん|多分|おそらく|迷|悩|検討|どうしよう|まだ(?:いい|.*(?:な[いく]|ません))|(?:相談|確認)し(?:てから|てみ|ます)|聞いて(?:から|み)|待って(?![いまるお])|あとで|後で|また(?:今度|後|あと)|次回|後日|改めて|未定"
    r"|[わ分]か(?:らな|りません)|^(?:でも|ただ(?!いま)|だけど|けど|しかし)|(?:けど|けれども?|[すた]が)$"
)
# 「はい、女性の先生で」「はい、短くしてください」「はい、保留で」「はい、間違えました」の、承知に並んだ読めない頼み。
# 確認に出した内容のままでよいのか決まらない。知りたいことが並ぶだけの文（「はい、住所を教えてください」）は含めない
_ASKS_FOR_MORE = re.compile(
    rf"(?:(?<![のん])で|に|(?<!よろしく)(?<!宜しく){_REQUEST}|て(?:おいて)?{_PLEASE}|がいい(?:です)?)$|.変え"
    r"|間違(?:え(?!な)|い(?:です|でし|まし))|(?:決ま|[わ分]か)(?:っ|りまし)たら"
)
_WANTS_TO_KNOW = re.compile(r"教え|知りた|聞きた|知らせ")
# 「はい、来月分もお願いします」。いまの予約に足した、これからの予約の話（正解 D8・D13）
_NEXT_TIMES_TOO = re.compile(rf"(?:また)?{WHEN}分?も")
_LEADS_IN = re.compile(r"^(?:(?:日時|時間|日にち|担当|先生|メニュー|内容)[はも]|(?:また)?当日(?:も|は)?|(?:予定|案内|内容)の?(?:通り|とおり|どおり)[でに]?)")
# 断りの言葉。尋ねている区切り（「難しいですか？」）の中のものは数えない
_REFUSES_AT_HEAD = re.compile(r"(?:いいえ|いえ(?![ばる])|いや|ううん|(?:no|nope|not)(?![a-z]))")
_REFUSES = re.compile(
    r"違(?:い(?:ます|ました)|う(?!日|時|曜|先生|担当|の|メ|枠|人)|って)|ちが(?:い(?:ます|ました)|う(?!日|時|曜|先生|担当|の|メ|枠|人)|って)"
    # 「はやめに」「はやめで」は時刻の早め
    r"|(?:^|[^は])やめ(?!な[いく])|はやめ(?:ます|たい|て(?!な)|と[くき]|る)|止め(?:ます|と[くき]|て(?:おき|くだ|下さ))"
    r"|(?:だめ|ダメ|駄目)(?!なら|で(?:な|も))|無理(?!を|言|し|せ|の|な(?!の|ん)|で(?:な|も|き))|(?:難し|むずかし|厳し|きびし)(?!け|くな[いけ]|いなら)"
    r"|嫌(?!じゃな)|やだ|遠慮|見送|断[りる]|不要|(?:い|要)(?:りません|らない(?!なら))|合わ(?:ない(?!なら)|ません)|(?<!で)[はも]ちょっと$"
    r"|(?:大丈夫|だいじょうぶ|(?:よろし|宜し|よ|良)く|いい)(?:では|じゃ|で)?(?:な[いくか]|ありません)"
    r"|(?:進め|登録し|予約し|確定し|決め|取ら|変え|変更し|入れ)ないで|(?:お願い|おねがい)(?:(?:いた|致)?し|でき)ません"
    r"|(?:予約|登録|変更|確定)[はを]?(?:し(?:ません|たくな|ない(?:です)?$)|[な無]しで)|(?:もう|今回は)(?:いい|良い|結構|けっこう|大丈夫)(?:です)?$"
)
# 「別の日でお願いします」は、日時を確認しているときは、その日時への断り
_ANOTHER_TIME = re.compile(r"(?:別|他|ほか|違う|ちがう)の?(?:お?日|時間|時刻|曜日|枠)(?:[でにが]|$)")
_SAYS_ANOTHER = re.compile(r"以外[でがのをに]|(?:別|他|ほか|違う|ちがう)の?(?:お?日|時間|時刻|曜日|先生|担当|枠|メニュー)")

# かなの無い外国語の文。単語で見る（「now」を no と読まない）
_FOREIGN = re.compile(r"[a-z\uac00-\ud7a3]")
_KANA = re.compile(r"[ぁ-んァ-ヶ]")
_FOREIGN_FINE = re.compile(r"\b(?:no|not a) problem\b")
_FOREIGN_YES = re.compile(r"\W*(?:yes|yeah|yep|yup|ok|okay|sure|si|sí|sim|oui|vâng|please(?!\W+\w)|sounds good|looks good|go ahead|네|예|응)(?![a-z])")
_FOREIGN_NO = re.compile(r"\b(?:no|nope|not|don'?t)\b|아니")
_FOREIGN_ELSE = re.compile(r"\b(?:change|move|reschedule|another|other|different|earlier|later|but|if|wait|maybe)\b|변경|다른")


@dataclass(frozen=True)
class Heard:
    """確認への答え（取消のほか）が、何と言っているか。"""

    agrees: bool = False       # はっきりした承知。条件・迷い・ほかの頼みは付いていない
    says_yes: bool = False     # 承知の言葉はある（条件や迷いが付いていても）
    only_agrees: bool = False  # 文の全体が、承知とつなぎの言葉だけ
    refuses: bool = False      # 断りの言葉
    withdraws: bool = False    # 取り消したい・行けなくなった・取り消さないで（この確認への はい／いいえ ではない）
    another: bool = False      # 確認している内容とは違う値・「以外」「別の日」
    undecided: bool = False    # 迷い・相づち・質問だけ


@dataclass(frozen=True)
class _Part:
    text: str
    kinds: str | None   # 読めた言葉の種類を並べたもの。読めない言葉があれば None
    agrees: bool = False
    asks: bool = False  # 「？」で終わる


def _read_kinds(text: str, lexicon: tuple[tuple[str, re.Pattern[str]], ...]) -> str | None:
    kinds, at = "", 0
    while at < len(text):
        found = [(match.end(), name) for name, pattern in lexicon if (match := pattern.match(text, at)) and match.end() > at]
        if not found:
            return None
        at, name = max(found, key=lambda item: item[0])
        kinds += name
    return kinds


def _is_consent(text: str, kinds: str | None, asks: bool) -> bool:
    """全部の言葉が読めて、承知の言葉があるか。「はい？」「OK？」は聞き返し（正解 CD83）。「お願いできますか？」は頼んでいる。"""
    if not kinds or "X" in kinds or (asks and not text.endswith("か")):
        return False
    said = set(kinds)
    if "T" in said and not said & set("HP"):  # いつもの確認への「明日の10時でお願いします」は、日時の希望だけ
        return False
    return bool(said & set("HRDN") or (said & set("PS") and said & set("VW")) or (kinds[-1] == "P" and text.endswith("で")))


def _asks_for_more(text: str, lexicon: tuple[tuple[str, re.Pattern[str]], ...]) -> bool:
    """承知の言葉に並んだ、中身の読めない頼みか。「はい、メニューはそれで」「はい、予定どおりお願いします」は承知のうち。

    「はい」に続く「予約お願いします」は、どの確認でも、確認に出した予約を進める話として読む。"""
    if not _ASKS_FOR_MORE.search(text) or _WANTS_TO_KNOW.search(text) or _NEXT_TIMES_TOO.match(text):
        return False
    rest = _LEADS_IN.sub("", text)
    return not any(_is_consent(rest, _read_kinds(rest, words), False) for words in (lexicon, _LEXICONS[BOOKING]))


def _parts(text: str, asks: bool, lexicon: tuple[tuple[str, re.Pattern[str]], ...]) -> list[_Part]:
    """ひと区切りを読む。読めない言葉が混ざるときは、頭の「はい」と、理由・条件のあとの承知だけを分けて読む。"""
    kinds = _read_kinds(text, lexicon)
    if kinds is not None:
        return [_Part(text, kinds, _is_consent(text, kinds, asks), asks)]
    hai = re.match(r"はい|ハイ", text)
    if hai and _read_kinds(text[: hai.end()], lexicon) and lexicon[0][1].match(text) and OTHER not in text:
        return [_Part(hai.group(), "H", True), _Part(text[hai.end():], None, asks=asks)]  # 「はいお昼ごろ着きます」
    for joint in (*_REASON.finditer(text), *_IF.finditer(text)):
        rest = text[joint.end():]
        if _is_consent(rest, _read_kinds(rest, lexicon), asks):
            return [_Part(text[: joint.end()], None), _Part(rest, _read_kinds(rest, lexicon), True, asks)]
    return [_Part(text, None, asks=asks)]


def _ends_with(pattern: re.Pattern[str], text: str) -> bool:
    return any(match.end() == len(text) for match in pattern.finditer(text))


def hear(text: str | None, kind: str, *, is_question: bool = False) -> Heard:
    """取消のほかの確認への答えを読む。is_question は、AI が文の全体を質問と読んだとき。"""
    body = normalize_input_text(text).lower().replace("_", " ")
    joined = joined_text(body)
    cannot_come = SAYS_CANNOT_COME.search(joined) is not None
    asks_about_a_time = kind in (BOOKING, CHANGE)  # いま日時を確認している
    # 「その時間は行けません」は、時間を聞いている確認では断り。「行けなくなりました」は、予約そのものをやめる話（正解 Q05）
    withdraws = bool(CANCEL_WORDS.search(body) or CANNOT_COME_ANY_MORE.search(joined) or (cannot_come and not asks_about_a_time))
    if _FOREIGN.search(body) and not _KANA.search(body):
        return _hear_foreign(body, withdraws)

    body = re.sub(r"(?<=[ぁ-ん])[ー〜~]+", "", _THINKING_SOUND.sub(_THINKING, body))
    chunks = [(match.group(1), "?" in match.group(2)) for match in _CHUNK.finditer(body)]
    parts = [part for chunk, asks in chunks for part in _parts(chunk, asks, _LEXICONS[kind])]
    agreed = [index for index, part in enumerate(parts) if part.agrees]
    unread = [part.kinds is None for part in parts]
    asks_else = [
        unread[index] and bool(_ASKS_ELSE.search(part.text) or (part.asks and len(part.text) > 2))
        for index, part in enumerate(parts)
    ]
    refuses = any(
        _REFUSES_AT_HEAD.match(chunk)
        or (_REFUSES.search(chunk) and not (asks or _ASKS_ELSE.search(chunk)))
        or (asks_about_a_time and _ANOTHER_TIME.search(chunk))
        for chunk, asks in chunks
    ) or (cannot_come and asks_about_a_time and not any(asks_else))
    first, last = (agreed[0], agreed[-1]) if agreed else (0, 0)
    # 「はい、追加料金がかからないならお願いします」「はい、雨が降らなければ」。承知にかからない条件（「はい、お願いします。
    # 遅れそうなら電話します」）は数えない
    conditional = any(
        unread[index] and _ends_with(_IF, part.text)
        and (index + 1 == len(parts) or parts[index + 1].agrees)
        for index, part in enumerate(parts)
    )
    wavers = any(unread[index] and _WAVERS.search(parts[index].text) for index in range(last, len(parts)))
    # 頼みの中身が読めないときは、確定せずに同じ確認を出し直す（Claude Code が決めたこと）
    asks_for_more = any(unread[index] and _asks_for_more(part.text, _LEXICONS[kind]) for index, part in enumerate(parts))
    # 「はい」と言わずに、先にほかのことを尋ねている・頼んでいる（「駐車場を教えてください。よろしくお願いします」）
    asked_first = bool(agreed) and "H" not in (parts[first].kinds or "") and any(
        asks_else[index] or (is_question and unread[index] and not _ends_with(_REASON, parts[index].text))
        for index in range(first)
    )
    return Heard(
        agrees=bool(agreed) and not (conditional or wavers or asked_first or asks_for_more),
        says_yes=bool(agreed),
        only_agrees=bool(agreed) and not any(unread[index] or (part.asks and not part.agrees) for index, part in enumerate(parts)),
        refuses=refuses,
        withdraws=withdraws,
        another=OTHER in body or _SAYS_ANOTHER.search(body) is not None,
        undecided=all(
            not unread[index] or part.asks or asks_else[index] or _WAVERS.search(part.text) for index, part in enumerate(parts)
        ),
    )


def _hear_foreign(body: str, withdraws: bool) -> Heard:
    """かなの無い外国語の答え（正解 Q25・Q36）。単語で読む。"""
    fine = _FOREIGN_FINE.sub("ok", body)
    says_yes = _FOREIGN_YES.match(fine) is not None and not re.fullmatch(r"\W*[^\W\d_]+\W*\?\W*", fine)
    refuses = _FOREIGN_NO.search(fine) is not None
    another = OTHER in fine or _FOREIGN_ELSE.search(fine) is not None
    return Heard(
        agrees=says_yes and not (refuses or another),
        says_yes=says_yes,
        only_agrees=says_yes and not (refuses or another or "?" in fine) and len(fine.split()) <= 3,
        refuses=refuses,
        withdraws=withdraws,
        another=another,
        undecided="?" in fine and not says_yes,
    )


# ─── 取消・変更の言葉の打ち消し（「取り消さなくて大丈夫です」「キャンセルはやめて」「変更をキャンセルしたい」） ───
# 取消⇄変更の乗り換え・変更をやめる文・取消の確認への答え・遅刻の連絡の見分けは、どれもここの読み方を使う。

# 「キャンセル料はいくらですか」は料金の質問（B6）で、依頼ではない
CANCEL_WORDS = re.compile(r"キャンセル(?!料|代)|取り消|取消(?!料)|cancel|cancelar|취소", re.IGNORECASE)
_NECESSITY = re.compile(
    r"な(?:いと|ければ|くては|くちゃ|きゃ)(?:(?:いけ|なら|なり)(?:ない|なく|ません)|(?:だめ|ダメ|駄目|まずい)|(?=です|$|[。!.]))"
)
_DECLINED_TAIL = (
    r"(?:(?:の(?:ほう|方))?(?:には|に|は|を|も|とか)?"
    r"(?:し|させ?|せ|する|す|る)?(?:たい|たく|た|てい?|ておいて|といて)?"
    r"(?:の|こと|つもり|わけ|予定|気)?(?:では|じゃ|で|は|を|も)?"
    r"(?:な(?:[いくし]|かっ)|無し|(?:あり)?ません|ず(?![られ])|やめ|止め|ほしくな|欲しくな|いら(?:な|ん)|いりません|不要"
    r"|必要[はも]?(?:な[いくし]|ありません)|違|ちが|間違(?!い(?:な|あり|ござ))|(?<=[はをもの])キャンセル|取り?消)"
    r"|(?:の(?:ほう|方))?は(?:もう)?(?:結構|けっこう|大丈夫|だいじょうぶ|いい|良い|よい)(?!(?:です|でしょう|なの|なん)*か))"
)
DECLINED_CANCEL = re.compile(r"(?:キャンセル(?!料|代)|取り?消し?)" + _DECLINED_TAIL)
DECLINED_CHANGE = re.compile(
    r"(?:(?:施術時間|日時|日にち|日程|時間|予約|担当|先生|メニュー)[のを]?)?(?:変更|変え|ずら|リスケ)" + _DECLINED_TAIL
)
# 来られない、という言い方（正解 Q03・Q07）。「行けないことはない」「行けなくはない」は含めない。
# （本人確認の途中の _CANNOT_COME は、希望として覚えるだけの広い見方。こちらは取り消す・遅刻と分ける判定に使う）
SAYS_CANNOT_COME = re.compile(
    r"(?:行け|(?<!と)(?<!ば)(?<!ては)(?<!ちゃ)いけ|伺え|うかがえ|来られ|来れ|行かれ)"
    r"(?:な(?:い(?!こと|わけ)|く(?!は|もな|ても))|ませ|そうに?も?(?:な|ありません))|都合が(?:悪|つかな|合わな)"
)
# 予約した後に事情が変わって、行かないことにした言い方（正解 Q05・Q07・CD72）。「その時間は行けません」（断り）は含めない
CANNOT_COME_ANY_MORE = re.compile(
    r"(?:行け|いけ|伺え|うかがえ|来られ|来れ|行かれ)なくな(?:り|っ)|無理にな(?:り|っ)|都合[がも]?(?:悪く|つかなく|合わなく)な(?:り|っ)"
    r"|(?:行く|伺う|うかがう)の[をは]?(?:やめ|取り?やめ|見送)"
)


def joined_text(text: str | None) -> str:
    """字幅をそろえ、空白と読点を落とした文。「〜しないといけない」は「〜したい」に直す（打ち消しではないため）。"""
    body = re.sub(r"[\s、,]+", "", unicodedata.normalize("NFKC", text or ""))
    return _NECESSITY.sub("たい", body)


# ─── 取消の確認への文字の答え（正解 Q07・Q34・Q36・CD02・CD16・CD72・旅 J65・J66）。順番は confirmation._read_cancel_answer ───
_APOLOGY = re.compile(r"(?:申し訳|申しわけ|もうしわけ)(?:(?:ござい|あり)?ません(?:でした)?|ない(?:です)?)|(?:すみ|すい)ません(?:でした)?|ごめん(?:なさい|ね)?")
# 取り消してほしい、と言い切っている言い方。語だけの「キャンセル」は、メニューの押し直しがありうるので含めない
STATES_CANCEL = re.compile(
    r"(?:キャンセル(?!料|代|待ち)|取り?消し?)"
    r"(?:で(?:大丈夫|だいじょうぶ|いい|結構|構い|かまい|お願い|おねがい|頼|問題な|間違いな|ok|(?:す)?(?:$|[。!.]))"
    r"|[にを]?(?:し|させ)?(?:たい|たく|ます|て(?:もら|いただ|頂|くだ|下さ|ほし|欲し|おいて|大丈夫|いい|構|$|[。!.]))|する(?:$|[。!.])"
    r"|[をの]?(?:お願い|おねがい|希望|頼)(?!し(?:た|まし|て)))"
    r"|予約[をは]?(?:取り|とり)?(?:やめ|止め)(?:ます|たい|で(?:お願い|おねがい|$)|て(?:くだ|下さ|もら|いただ|$|[。!.]))",
    re.IGNORECASE,
)
# 行かないことにした、という言い方（取消の確認の中だけで、取り消す意思として読む・CD72）
STATES_NOT_COMING = re.compile(
    SAYS_CANNOT_COME.pattern + "|" + CANNOT_COME_ANY_MORE.pattern
    + r"|(?:行き|伺い|うかがい)ません|(?:行か|伺わ|うかがわ)ない(?:こと|です|ので|$|[。!.])|都合[がはも]?つ(?:きませ|かな)"
)
# 外国語で、取り消したいと言っている（正解 Q25・A78「I want to cancel my appointment」「OK, cancel it」）・取り消さないでと言っている
_FOREIGN_CANCEL = re.compile(
    r"(?:want|like|need|have|please)(?:to)?cancel|cancel(?:it|this|that|my|the|please|now)|[想要请請]取消|取消(?:预约|預約)|취소(?:하고싶|해주|할게|부탁)"
)
_FOREIGN_KEEP = re.compile(r"(?:don'?t|donot|not)(?:want|like|need)?(?:to)?cancel|[不别別](?:想|要|用|需要)?取消|취소하지")
# 何をやめるのか決まらない言い方。取消をやめるのか、行くのをやめるのか（正解 Q06・IN07）
_LEAVES_IT_OPEN = re.compile(r"(?<!変更は)(?<!変更を)やめ(?:ておき|とき)ます")
# 迷い・見込み・「〜と思っていましたが」・言いよどみ
HESITATES = re.compile(
    r"かも|^ちょっと\W*$|(?<!つ)かな(?!ら|い|り)|[うんえ][ー〜~]+[んとっ]?|(?:じゃ|では)なかった|たぶん|多分|迷|悩|考え|なりそう"
    r"|(?:思|言)(?:っ(?:て(?:い|まし)?)?|いまし)(?:た|まし)"
)
# 「キャンセルしてもらえますか」「お願いできますか」は、質問ではなくお願い
_POLITE_REQUEST = re.compile(r"(?:もらえ|いただけ|頂け|くれ|くださ|下さ|お願いでき|おねがいでき)(?:ます|ません|ないです|る|い)?(?:でしょう)?か[?]?")
_ASKS_OR_SUPPOSES = re.compile(r"[?]|ですか|ますか|でしょうか|ませんか|たら|なら(?!な)|場合|もし(?!わけ)|(?:時|とき)は")
# 残してほしい・行けるようになった・まちがいだった・待ってほしい
_KEEPS_RESERVATION = re.compile(
    r"そのまま(?!キャンセル|取り?消)|残し|残って|(?:予約|予定)(?:どおり|通り)|待って|待った|間違[えっ]|まちが[えっ]"
    r"|(?:行け|伺え|来れ|来られ)(?:ます|そう(?!に?も?(?:な|あり))|る(?:こと|ので|から|$|[。!.])|るように(?!な(?:ったら|れば)))"
    r"|やっぱり?行[くき]|行くことに|大丈夫(?:でした|だった|にな|そう)"
)
# また今度・後日。日を改める話で、取り消すとも残すとも決まらない（正解 Q06・CD72）
LATER = re.compile(r"また|改め|あらため|後日|今度|次回")
ASKS_TO_BOOK = re.compile(r"予約[をも]?(?:お願い|おねがい|取(?!り?(?:消|や|止))|とり(?!け|や)|とって|入れ)")
ANOTHER_DAY = re.compile(
    r"(?:別|他|ほか|違う)の(?:日|時間|曜日|先生|担当)|違う日"
    r"|(?:日|曜|時|分|半|あした|あさって|来週|今週)[にで](?:して|し(?:たい|ます)|お願い|おねがい|変)"
    r"|(?:時間|午前中?|午後|朝|昼|夕方|夜)に?は"
)
# 承知の返事だけでできている文か。はっきりした承知（1つ以上要る）と、それだけでは はい とも いいえ とも決まらない語
_AGREES_CLEARLY = (
    r"うん|ええ|は+い|ハイ|お願い(?:(?:いた|致)?します|できますか)?|おねがい(?:します)?|よろしく|宜しく|[そこ]れで|そうして|そうです(?!ね)"
    r"|オッケ|おっけ|おけ|ok|いい(?:です)?よ|構いません|かまいません|間違い(?:ない|ありません|ございません)|進めて|頼みます"
    r"|yes|yeah|yep|sure|please|네|예|응|好"
)
_AGREES_VAGUELY = (
    r"大丈夫|だいじょうぶ|いいです|いい|結構|けっこう|平気|了解|りょうかい|りょ|承知|わかりました|分かりました|問題(?:ない|ありません)"
    r"|(?:どうも)?ありがとう(?:ございま(?:す|した))?|お手数|ご迷惑|(?:を)?お?(?:かけ|掛け)(?:して|しますが?|しました|いたしますが?)?"
    r"|また(?:今度|次回|後で|あとで)|(?:いた)?しました|ください|下さい|です|ます|では|じゃあ|cancel|it|[あねよがで]"
)
_AGREEMENT = re.compile(f"(?:{_AGREES_CLEARLY}|{_AGREES_VAGUELY})+")
_ACKNOWLEDGEMENT = re.compile(f"(?:{_AGREES_VAGUELY})+")
# 「キャンセル料は払いますので、お願いします」「料金は分かっているのでお願いします」の前半。料金を承知した一言で、
# 質問でも条件でもない
_ACCEPTS_FEE = re.compile(
    r"(?:(?:キャンセル|取り?消し?)(?:料金?|代)?|料金|代金|費用|金額|値段|お金)(?:のこと|について|のほう|の方)?(?:は|も|を)?(?:もう)?"
    r"(?:お?(?:支払い|払い)(?:します|ます)|(?:(?:分か|わか|伺|知)っ|聞い|承知し|了解し|把握し|理解し)(?:て(?:い)?(?:ます|る|おります)|ました))"
    r"(?:ので|から|し)?[、,。\s]*"
)


# 「はい」に続けて、取り消す理由を言っている（「はい、急用が入ってしまいました」「はい、体調が悪いのでお願いします」）
_TELLS_WHY = re.compile(
    r"[てで]しま[いっ]|ちゃ[いっ]|(?:[のん]で|ため|(?:です|ます|[たいる])から|くて|まして)(?=$|\W|お?願|おねがい|よろしく|宜しく)"
    r"|(?:です|ます|した)(?:が|けど|けれど)(?=お?願|おねがい|よろしく|宜しく)"
)
_CANCELLING = re.compile(r"(?:予約[のを]?)?(?:キャンセル(?!料|代|待ち)|取り?消し?)(?:だけ)?")
# 来るつもりの言葉（予約の確認では承知のうちに入る）
_MEANS_TO_COME = re.compile(r"楽しみ|(?:い[きけ]|うかが[いえ])ます|空いて|都合")


def only_says_yes_to_cancelling(text: str | None) -> bool:
    """「はい」のある文の残りが、承知の言葉か取り消す言葉だけか（「はい、合ってます」「はい、予約のキャンセルで」）。"""
    if _MEANS_TO_COME.search(joined_text(text)):
        return False
    return hear(_CANCELLING.sub("それ", normalize_input_text(text)), KEEP).only_agrees


def tells_why_to_cancel(text: str | None) -> bool:
    """「はい」のある文の残りが、取り消す理由か後日の話か（「はい、体調が悪いので」「はい、また改めて予約します」）。

    「はい、違います」「はい、30分遅れます」「はい、もっと早い時間がいいです」は、取り消してよいのか決まらない
    （取消は元に戻せないので、読めない話が続く はい では取り消さない＝Claude Code が決めたこと）。
    """
    joined = joined_text(text)
    beside = _OTHER_ITEM.search(joined) or re.search(r"[0-9]|遅|早", joined)
    return not beside and bool(LATER.search(joined) or _TELLS_WHY.search(joined))


# 「上田先生にもよろしくお伝えください」：伝言で、担当や予約を選ぶ話ではない
_PASSES_ON = re.compile(r"[一-龥]{0,4}(?:先生|院長|さん)に(?:は|も)?(?:どうぞ)?(?:よろしく|宜しく)と?(?:お伝え|伝えて|言って)[ぁ-ん下]*")


def without_the_message_to_staff(text: str | None) -> str:
    """施術者への「よろしくお伝えください」を除いた文。それだけの文なら、そのまま返す。"""
    body = unicodedata.normalize("NFKC", text or "")
    rest = _PASSES_ON.sub("", body)
    return rest if re.search(r"\w", rest) else (text or "")


def without_the_accepted_fee(text: str | None) -> str:
    """「キャンセル料は払いますので」「料金は分かっているので」を除いた文。"""
    return _ACCEPTS_FEE.sub("", unicodedata.normalize("NFKC", text or "")).strip() or (text or "")


def answer_words(text: str | None) -> str:
    """お詫び・記号・絵文字・長音を落とした、返事の言葉だけ。"""
    return re.sub(r"[\W_ー]+", "", _APOLOGY.sub("", joined_text(text)).lower())


def only_acknowledges(text: str | None) -> bool:
    """「大丈夫です」「いいです」「結構です」「了解です」だけの文か（正解 Q07・Q34・Q36）。はい とも いいえ とも読まない。"""
    words = answer_words(text)
    return bool(_ACKNOWLEDGEMENT.fullmatch(words)) and not re.search(r"いい(?:です)?よ", words)


def only_agrees_to_cancel(text: str | None) -> bool:
    """取消の確認への、承知の返事だけの文か（「はい、お願いします」「はい、大丈夫です」）。"""
    return bool(_AGREEMENT.fullmatch(answer_words(text))) and not only_acknowledges(text)


def keeps_reservation(text: str | None) -> bool:
    """取り消さずに残してほしい、という文か（取消の語の打ち消しと、「そのままで」「行けそうです」）。"""
    joined = DECLINED_CHANGE.sub("", joined_text(text))
    return bool(
        DECLINED_CANCEL.search(joined)
        or _KEEPS_RESERVATION.search(joined)
        or _FOREIGN_KEEP.search(joined.lower())
        or (re.search(r"行きます|伺います", joined) and not LATER.search(joined))
    )


def asks_or_supposes(text: str | None) -> bool:
    """尋ねている・「もし〜なら」と言っている文か。「キャンセルしてもらえますか」はお願いなので含めない。"""
    return _ASKS_OR_SUPPOSES.search(_POLITE_REQUEST.sub("", joined_text(text))) is not None


def states_cancel(text: str | None) -> bool:
    """取り消したい・行かない、と言い切っている文か（正解 Q07・CD16・CD72）。"""
    joined = joined_text(text)
    return bool(
        STATES_CANCEL.search(DECLINED_CHANGE.sub("", joined))
        or STATES_NOT_COMING.search(joined)
        or _FOREIGN_CANCEL.search(joined.lower())
    )


def leaves_it_open(text: str | None) -> bool:
    """「やめておきます」だけで、何をやめるのか決まらない文か。"""
    return _LEAVES_IT_OPEN.search(joined_text(text)) is not None


# ─── 案内した日時を断る文が、日を断っているのか、時刻を断っているのか（正解 Q38・Q40・P34 A53） ───
_OTHER_ITEM = re.compile(
    r"担当|先生|メニュー|コース|[0-9]+分(?!から|に|は)|分数|長[いすめ]|短|料金|値段|金額|追加|施術"
)
_REFUSED_TAIL = r"(?:は|が|も|だと|では|じゃ|には|に)?(?:ちょっと|すこし|少し|もう|やっぱり?)?(?:無理|むり|難し|むずかし|厳し|きびし|だめ|ダメ|駄目|都合|行け|伺え|来られ|来れ|合わな|空いてな)"
_DAY_VALUE = r"(?:[0-9]+日|[0-9]+/[0-9]+|[月火水木金土日]曜日?|明日|あした|あす|明後日|あさって|来週|再来週|週末)"
_TIME_VALUE = r"(?:[0-9]+時(?:半|[0-9]+分)?|[0-9]+:[0-9]+|午前中?|午後|朝|お?昼|夕方|夜)"
_THE_DAY = re.compile(
    r"(?:その|この)(?:お?日(?![本時])|日付|曜日|日程)|(?:別|他|ほか|違う|ちがう)の?(?:お?日(?![本時])|曜日|日程|週)"
    r"|(?:日にち|日程|日付|曜日)(?:が|は|も|を)|(?:来週|再来週|来月|翌週)(?:に|へ|以降)"
)
_THE_TIME = re.compile(
    r"(?:その|この)(?:お?時間|時刻|枠|日時)|(?:どれ|どちら|どっち|どの(?:お?時間|枠))も|全部|ぜんぶ|すべて|全て"
    r"|(?:別|他|ほか|違う|ちがう)の?(?:お?時間|時刻|枠)|(?<!施術)(?:お?時間|時刻)(?:が|は|も)"
)


def rest_after_giving_up_the_visit(text: str | None) -> str | None:
    """「行けなくなりました」と言っていれば、その後ろの文。言っていない・迷っている・日時だけを断っているときは None。

    後ろの文に別の日や変更の話があるかは、日付の読み方を知っている側（line.py）が見る。
    """
    joined = joined_text(text)
    match = CANNOT_COME_ANY_MORE.search(joined)
    if match is None or HESITATES.search(joined) or asks_or_supposes(text) or turned_down(text):
        return None
    rest = joined[match.end():]
    return None if ANOTHER_DAY.search(rest) else rest


def turned_down(text: str | None) -> str | None:
    """案内した日時を断る文で、断られたのが日（"date"）か時刻（"time"）か。指すものが無い「いいえ」や、ほかの話は None。

    「29日は行けなくなりました」は予約をやめる話、「その日は行けなくなりました」は確認している日への断りと読む
    （Claude Code が決めたこと。日付だけでは、すでにある予約の話と見分けられないため）。
    """
    joined = joined_text(text)
    if CANCEL_WORDS.search(joined) or _OTHER_ITEM.search(joined):
        return None
    if _THE_DAY.search(joined):
        what = "date"
    elif _THE_TIME.search(joined):
        what = "time"
    elif CANNOT_COME_ANY_MORE.search(joined):
        return None
    elif re.search(_DAY_VALUE + _REFUSED_TAIL, joined):
        what = "date"
    elif re.search(_TIME_VALUE + _REFUSED_TAIL, joined):
        what = "time"
    else:
        return None
    answer = hear(text, BOOKING)
    refuses = answer.refuses or CANNOT_COME_ANY_MORE.search(joined) is not None
    return what if refuses and not answer.says_yes else None
