"""合言葉なしの入口：まだつながっていない人の1通の見分け（正解 A14・A15）。

予約の話（starts_reservation）＝予約したい・空きを知りたい・日にちと時刻を言っている・今ある予約の確認・変更・取消。
希望として覚え、本人確認のあとに受ける。それ以外の文（お知らせへの返事・お礼・質問）からも本人確認は始めるが、希望としては受けない。
遅れる・向かっている・着いた の連絡（only_tells_arrival）と、断り（declines）には何もしない（スタッフが手で返す）。
プログラムだけで見分け、まだつながっていない人の文は AI に送らない。DB も使わない。
"""
from __future__ import annotations

import re
import unicodedata

from app.services import setup_wish

_POLITE = r"(?:ござい(?:ます|ました)|ございま(?:す|した))?"
_END = r"(?=[\s、。,.!?]|$)"

# お礼と挨拶
_GREETINGS = tuple(re.compile(pattern) for pattern in (
    # お礼（「ご予約の確認ありがとうございました」）
    r"(?:ご?(?:予約|変更|キャンセル|確認|連絡|対応|返信|案内|お?知らせ)(?:の|を|も|は|と)?){0,3}(?:いただき|頂き|くださり|下さり)?(?:まして)?"
    r"(?:どうも|誠に|本当に)?\s*(?:ありがと|有難|有り難)う?" + _POLITE,
    r"(?i:thank\s*(?:you|s|u)(?:\s+(?:so|very)\s+much)?(?:\s+for\s+[^.!?\n]*)?)",
    # 挨拶
    r"お?世話に(?:なっ|なり)[ぁ-ん]*", r"(?:今後とも|これからも|本年も|今年も|来年も)?[、\s]*(?:どうぞ)?よろしくお?願い?(?:いた|致)?し(?:ます|たい)[ぁ-ん]*",
    r"(?:今後とも|これからも|本年も|今年も|来年も)?[、\s]*(?:どうぞ)?(?:よろしく|宜しく)(?:お願い|おねがい)(?:(?:いた|致)?し(?:ます|たします))?",
    r"良いお年を[ぁ-んァ-ヶ一-龥]*", r"(?:明けまして|あけまして)おめでとう" + _POLITE,
    r"(?:[^\s、。,.!?]{1,8}に(?:も)?)?\s*(?:よろしく|宜しく)と?お伝え(?:ください|下さい)(?:ませ)?",
))
# 予約の言葉や日にちが入っていても、頼んでいるのではない言い回し。先に取り除いてから読む
_COURTESIES = _GREETINGS + tuple(re.compile(pattern) for pattern in (
    # またの予定（「また来週お願いします」「また予約します」）。「また予約したい」「また予約をお願いします」は残す
    r"(?:来週|来月|次回|今度)も(?:また)?\s*(?:お願い|おねがい)(?:(?:いた|致)?し(?:ます|たします))",
    r"また(?:来週|来月|再来週|今度|次回|後日)?(?:も|に|は)?\s*(?:お願い|おねがい)(?:(?:いた|致)?し(?:ます|たします))",
    r"(?:また|後で|あとで|後ほど|のちほど|今度|改めて|あらためて)\s*(?:ご?予約(?:の)?)?(?:ご?連絡|お?電話)?(?:を)?(?:(?:いた|致)?します|させて(?:いただき|頂き)ます|入れます|取ります|とります)(?:ね|ので)?(?!か)",
    # もう予約したことの報告。「予約しましたよね？」「予約しましたっけ」は、予約の確認なので残す
    r"(?:ホットペッパー|HOT\s*PEPPER|電話|ネット|サイト|アプリ|受付|お?店|院)?(?:で|から|にて)?\s*予約(?:を|は|も)?\s*(?:しました|取りました|とりました|入れました|済み?です|済みました|して(?:あり|い)ます)(?!\s*(?:よね|っけ|か|でしょう))",
    r"(?:先日|昨日|先ほど|さきほど|今朝)?(?:に)?予約(?:を)?(?:した|している|していた|いただいた)者(?:です|なの)(?:が|けど|けれど)?",
    # 院ではない所へ行けない話・すでに終わった取消のお詫び・返事のお詫び
    r"(?:仕事|会社|学校|職場|病院|旅行|買い物|散歩)(?:に|へ|も|にも)?\s*(?:行け|いけ|行か|いか)(?:ません|ない|なく)[ぁ-ん]*",
    r"(?:昨日|先日|前回|この前|この間|先週|今日|本日|当日|急に|急な)[^。!?\n]{0,12}?(?:キャンセル|取り?消し?|変更)[^。!?\n]{0,14}?(?:すみません|すいません|申し訳|ごめん|失礼)[^。!?\n]*",
    r"(?:お?返信|お?返事|ご?連絡)が(?:遅|おそ)く?(?:な[ぁ-ん]*|れ[ぁ-ん]*)",
    # 物の受け取り・書類（「領収書を受け取りたい」）
    r"(?:忘れ物|落とし物|領収書|診断書|証明書|書類|荷物|保険証|明細)[^。!?\n]*", r"(?:受け取り|連絡を取り|連絡を?とり)たい[ぁ-ん]*",
    # 「空いて」が空き枠ではないもの
    r"駐車場[^。!?\n]*",
    r"(?:(?<!時)間|期間|お腹|おなか|穴)(?:が|も)?(?:空|あ)[いき][ぁ-ん]*",
))
_ACKNOWLEDGES = re.compile(
    r"(?:^|(?<=[\s、。,.!]))(?:(?:は+い|ええ|うん|了解|承知|かしこまり|(?:分|わ)かり|(?i:ok)|オッケー|オーケー|大丈夫)(?:いた|致)?(?:しま|まし|で)?(?:した|す)?" + _END + r"[\s、。,.!]*)+"
)

_MENU_BUTTON = re.compile(r"^\s*(?:ご?予約|変更|ご?予約\s*/\s*変更)[\s。!]*$")
_ONLY_NAMES_THE_TOPIC = re.compile(r"^[\s、。,.!]*ご?予約(?:の)?(?:件|確認|時間|日時)?(?:は|です|で)?[\s、。,.!]*$")
_BOOKING_WORD = re.compile(r"予約|よやく|ヨヤク")
_ASKS_WHEN = re.compile(r"何時[^。!?\n]{0,8}(?:でした|だった|でし)|(?:次回?|今度)[^。!?\n]{0,6}(?:いつ|何時|何日)")
_OPENINGS = re.compile(r"空[いきく]|あいて(?:る|い|ま)|あき(?:は|が|ある|あり|状況)|予約状況")
_WANTS_CARE = re.compile(r"診て?(?:もら|いただ|頂|ほし|欲し|くださ|下さ|くれ)|受診|(?:行|い)[きけ][^。!?\n]{0,4}(?:ますか|ませんか|たい)|伺っても|うかがっても")
_ASKS_IF_TREATED = re.compile(r"でも\s*(?:診|見|み)て")  # 「交通事故でも診てもらえますか？」は、扱っているかの質問
# 今ある予約を動かす・行けなくなった言い方のうち、変更・取消の言葉が入らないもの
_MOVES = re.compile(
    r"遅らせ|(?:別|他|ほか|違う)の?(?:日|時間|曜日)(?:に|で|へ)|日程|延期"
    r"|(?:行|い)けそう(?:に|も|には)?(?:な|あり(?:ません|ませ))|(?:行|い)くのが?(?:難し|厳し)"
    r"|(?:お休み|休み|休)(?:を)?(?:(?:いた|致)?します|(?:させて|さして)|ませて)"
)
_NO_GOOD = re.compile(r"無理|(?:難し|厳し)[いくそ]|都合が(?:悪|つか|合わ)|だめ(?:に|そう)|ダメ(?:に|そう)")
_LOOKED_AT = re.compile(r"(?:見|み)て\s*(?:もらえ|もらい|いただけ|いただき|ほし|欲し|くれ)")
_SYMPTOM = re.compile(r"腰|肩|首|膝|ひざ|足|腕|背中|手首|頭痛|痛|しび|ぎっくり|捻挫|ねんざ|だる|こり|凝")
_ASKS = re.compile(r"[?]|(?:です|ます|でしょう|ません)か|教えて(?!いただいた|頂いた|もらった|くれた|くださった)|知りたい|ですかね|かな(?:あ|ぁ)?\s*$")
_REQUESTS = re.compile(r"お?願い|おねがい|希望|(?:し|き|り|え|けて|み)たい|ください|下さい|もらえ|いただけ|ほしい|欲しい")
_IS_FINE = re.compile(r"(?:で|も|は)?(?:大丈夫|(?i:ok)|結構|問題(?:ない|ありません)|構いません|いい|良い)(?:です)?(?:よ|ね)?[\s。!]*$")
_ON_THE_WAY = re.compile(
    r"(?:今|いま|これ)から(?:そちらに)?\s*(?:行|い|向か|伺|うかが|参)[きいり]ます(?!か)|向かって(?:い?ます|る|おり)"
    r"|(?:着|つ)き(?:ます(?!か)|ました|そう)|到着|(?:着|つ)い(?:た|ちゃ|て(?:い|ま|る))"
)
_LATE = re.compile(r"遅れ|遅く|遅刻|間に合(?:わ|い)")
_ARRIVAL_ASIDE = re.compile(r"登録|連携|お?知らせ|お?返事|お?返信")  # 「遅くなりました。登録お願いします」は、来院の連絡ではない
# 本人確認のあとに答えるもの：困っている症状・質問・頼みごと。お知らせそのものへの質問や、登録を頼む言葉は含めない
_COMPLAINT = re.compile(r"痛|しび|痺|ぎっくり|捻挫|ねんざ|だる[いくさ]|(?:肩|首)こり|凝[っり]|腫れ|つら[いく]|辛[いく]|動か(?:ない|せない)|調子(?:が|も|は)?(?:悪|わる)")
_ABOUT_THE_NOTICE = re.compile(
    r"(?:これ|それ|こちら|このお?知らせ|このメッセージ|このLINE)(?:は|って)|(?:何|なん)(?:の(?:話|こと|件)|(?:です|でしょう)か)|どういう|どちら様|どなた|誰"
    r"|(?:どう|何を|なにを|どのように)[^。!?\n]{0,6}(?:すれ|したら|送|書|返信|登録)|迷惑メール|詐欺|本物|自動(?:返信|受付)|(?i:ai)(?:です|でしょう)か|ロボット"
    r"|(?:登録|連携|返信)(?:は|を)?し(?:ない|なく)|(?:^|(?<=[\s、。,.!?]))ご?(?:登録|連携)(?:は|が|の)?(?:でき|可能|必要|方法|やり方|仕方|しかた)"
)
# 登録を頼む・登録のしかたを尋ねる言葉。登録番号・保険証の登録などは、別の話
_REGISTRATION = re.compile(r"(?:登録|連携)(?!番号|証|(?:は|を|も)?し(?:ない|なく))")
_OTHER_REGISTRATION = re.compile(r"保険証|マイナ|領収書|インボイス|カード|住所")
_ASKS_WHAT_TO_SEND = re.compile(r"(?:名前|番号)[^。!?\n]{0,8}(?:送|書|入力|返信|教え|伝え|入れ)[^。!?\n]{0,4}(?:ば|たら)")
_ASKS_HOW = re.compile(r"(?:どう|何を|なにを|どのように)[^。!?\n]{0,6}(?:すれ|したら|やれ|やったら|送|書|返信|入力)")
_ASKS_TO_JOIN = re.compile(
    r"(?:^|(?<=[\s、。,.!?]))(?:(?:ご?登録|連携|手続き?|設定|利用|それ|これ|こちら|ぜひ|是非)(?:の(?:方|ほう))?(?:を|で|も)?\s*)?(?:どうぞ)?(?:よろしく|宜しく)?\s*"
    r"(?:お願い|おねがい)(?:(?:いた|致)?し(?:ます|たい(?:です)?))?" + _END
    + r"|(?:登録|連携|利用|参加)(?:を|も)?(?:(?:し|させて(?:もらい|いただき|頂き))たい|希望|して(?:ください|下さい|ほしい|欲しい|もらえ|いただけ))[ぁ-ん]*"
)
_DECLINES = re.compile(
    r"不要|(?:要|い)りません|(?:要|い)らない|必要(?:ない|あり?ません)|結構です|遠慮|(?:登録|連携|利用)(?:は|を)?(?:しません|しない|やめ)"
    r"|しなくて(?:も)?(?:いい|良い|大丈夫)|送らないで|配信停止|間違(?:えて|って)(?:送|返信|押)|間違(?:えました|いです|いでした)[\s。!]*$"
    r"|もう(?:通って(?:い)?|(?:行|い)き|(?:行|い)か|伺い)(?:ません|ない)|ブロック(?:します|する)|友だち(?:から|を)(?:削除|やめ)"
)
_LATER = re.compile(
    r"(?:後で|あとで|後ほど|のちほど|後日|今度|帰ったら|帰宅後|落ち着いたら|明日|今夜)[^。!?\n]{0,12}(?:送り|入力し|登録し|返信し|連絡し|書き|やり)ます(?!か)"
    r"|^\s*(?:また)?(?:後で|あとで|後ほど|のちほど)[\s。!]*$"
)
_CLINIC_FACTS = {"price", "business_hours", "menu_info"}
_FOREIGN = re.compile(r"(?i:\b(?:book|booking|reserv\w*|appointments?|cancel\w*|reschedul\w*|availab\w*)\b)|预约|預約|예약")


def without_courtesies(text: str | None) -> str:
    """お礼・挨拶・もう済んだ話など、頼んでいるのではない言い回しを除いた残り（NFKC）。"""
    rest = unicodedata.normalize("NFKC", text or "")
    for pattern in _COURTESIES:
        rest = pattern.sub(" ", rest)
    rest = _ACKNOWLEDGES.sub(" ", rest)
    return re.sub(r"[ \t\u3000]+", " ", rest).strip(" 、。,.!")


def needs_no_answer(text: str | None) -> bool:
    """お礼・了解・絵文字・断り・「あとで送ります」だけの文か。名前と番号を聞いた直後のこの1通に、同じ質問を繰り返さない（A15）。"""
    plain = re.sub(r"[^\w\s、。,.!?ー]", " ", unicodedata.normalize("NFKC", text or ""))
    if wants_answer_later(plain):
        return False  # 「領収書ください」は、院への頼みごと
    return not without_courtesies(plain) or declines(text) or bool(_LATER.search(plain))


def declines(text: str | None) -> bool:
    """「不要です」「登録しません」「間違えて送りました」。尋ねている文（「予約は不要ですか？」）は含めない。"""
    plain = unicodedata.normalize("NFKC", text or "")
    return bool(_DECLINES.search(plain)) and not _ASKS.search(plain)


def asks_to_register(text: str | None, *, just_asked: bool) -> bool:
    """登録したい・登録のしかたを知りたい、という文か。お名前と電話番号を聞いた人に続けて聞かない間（A15）も、これには答える。

    just_asked は、最後のやり取りがお名前と電話番号の質問のままか。そのときの「どうすればいいですか？」は、登録のしかたの質問と読む。
    """
    plain = unicodedata.normalize("NFKC", text or "")
    if declines(plain) or not (_ASKS.search(plain) or _REQUESTS.search(plain)) or _OTHER_REGISTRATION.search(plain):
        return False
    return bool(
        _REGISTRATION.search(plain) or _ASKS_WHAT_TO_SEND.search(plain) or (just_asked and _ASKS_HOW.search(plain))
    )


def wants_answer_later(text: str | None) -> bool:
    """予約の話ではない1通に、本人確認のあとで答えるもの（症状・質問・頼みごと）があるか（A15）。

    「10時で大丈夫です」のような返事は、スタッフが手で送った問いへの答えなので含めない。
    """
    rest = unicodedata.normalize("NFKC", text or "")
    for pattern in (*_GREETINGS, _ACKNOWLEDGES, _ASKS_TO_JOIN):
        rest = pattern.sub(" ", rest)
    if len(re.findall(r"\w", rest)) < 2:
        return False  # 「？」「え？」
    if _COMPLAINT.search(rest):
        return True
    about_the_notice = _ABOUT_THE_NOTICE.search(rest) or _ASKS_WHAT_TO_SEND.search(rest)
    return bool(_ASKS.search(rest) or _REQUESTS.search(rest)) and not about_the_notice


def only_tells_arrival(rest: str, *, tells_arrival: bool) -> bool:
    """遅れる・向かっている・着いた の連絡だけか。何かを尋ねている・予約を頼んでいる文は含めない。"""
    if not (tells_arrival or _ON_THE_WAY.search(rest) or _LATE.search(rest)) or _ARRIVAL_ASIDE.search(rest):
        return False
    return not (_ASKS.search(rest) or _OPENINGS.search(rest) or _BOOKING_WORD.search(rest) and _REQUESTS.search(rest))


def starts_reservation(
    text: str | None,
    rest: str,
    *,
    said: setup_wish.SetupMessage,
    about_reservation: bool,
    tells_arrival: bool,
) -> bool:
    """予約の話か。迷う文は、日にちと時刻がそろうか、頼む・尋ねる言葉があるときだけ予約の話とする。

    rest は without_courtesies のあとの文、said はそれを setup_wish で読んだもの、about_reservation は今ある予約の
    変更・取消の話か、tells_arrival は遅れる・早く着く・着く見込みの連絡か。
    """
    if _MENU_BUTTON.match(unicodedata.normalize("NFKC", text or "")):
        return True
    if not rest:
        return False
    if about_reservation or _MOVES.search(rest):
        return True
    if _ONLY_NAMES_THE_TOPIC.match(rest):
        # 「予約の件、承知しました」は了解だけ。「予約の確認をお願いします」は、挨拶を除く前の文に頼む言葉がある
        return bool(_REQUESTS.search(unicodedata.normalize("NFKC", text or "")))
    kinds, asks, requests = said.kinds, bool(_ASKS.search(rest)), bool(_REQUESTS.search(rest))
    if only_tells_arrival(rest, tells_arrival=tells_arrival):
        return False
    if _BOOKING_WORD.search(rest) or _ASKS_WHEN.search(rest) or _FOREIGN.search(rest):
        return True
    if setup_wish.BOOKING in kinds or (setup_wish.USUAL in kinds and requests):
        return True
    if _OPENINGS.search(rest) or said.question_category in {"availability", "practitioner_schedule", "reservation_status"}:
        return True
    when = bool(kinds & {setup_wish.DATE, setup_wish.TIME})
    if _ASKS_IF_TREATED.search(rest) and not when:
        return False
    if when and _NO_GOOD.search(rest):
        return True
    if _WANTS_CARE.search(rest) or (_LOOKED_AT.search(rest) and (when or _SYMPTOM.search(rest))):
        return True
    both = {setup_wish.DATE, setup_wish.TIME} <= kinds
    if said.question_category in _CLINIC_FACTS and not both:
        return False
    if not asks and _IS_FINE.search(rest):
        return False  # 「10時で大丈夫です」は、スタッフが手で送った問いへの答え
    if _SYMPTOM.search(rest) and not (asks or requests):
        return False
    if both:
        return True
    specific = kinds & {setup_wish.DATE, setup_wish.TIME, setup_wish.PRACTITIONER, setup_wish.MENU, setup_wish.MINUTES}
    return bool(specific) and (asks or requests)
