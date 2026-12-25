"""人数・同伴（「2人で」「家族と一緒に」）と、別の人の予約（「母の予約をお願いしたい」）の読み取り。AI には任せない。

正解は Q10・CD05・IN12・IN43（場面ごとの答えは A50・A85）：
  - 人数・同伴は予約の枠に入らない付帯情報。日時などだけ受けて今の手続きを進め、確認と確定の文に、この予約は1名分であることと、
    複数名分は電話で承ることを入れる。手続きは止めない
  - 別の人の予約は、作らない・消さない・変えない。医院への電話を案内し、本人の手続きはそのまま続ける

ここは「言われたか」だけを返す。読むのは、人を表す言葉と、その直後の言葉の組み合わせだけ（人数の数字や「家族」だけでは決めない）。
迷う文は当てない。当てなければ、今までどおりの読み取りが受ける。
"""
from __future__ import annotations

import re
import unicodedata

from app.services.clinic_faq import CALL_THE_CLINIC, CLINIC_PHONE

PARTY = "party"  # 本人の予約に、ほかの人も一緒に来たい
OTHER_PERSON = "other_person"  # 本人ではない人の予約の話
_SENTENCE = re.compile(r"[^。!?！？\n]+[。!?！？]*")

# 身内・知り合いを表す言葉。施術者（先生・スタッフ・担当）は入れない
_PERSON = (
    r"(?:お?(?:母|父|兄|姉|祖母|祖父|婆|爺)(?:さん|ちゃん|様)?|義(?:母|父|兄|姉|弟|妹)|(?:御|ご)?両親|親御さん|(?<![一-龥])親(?![一-龥])"
    r"|お?(?:ばあ|じい|かあ|とう|にい|ねえ)(?:さん|ちゃん)|(?:御|ご)?主人|旦那(?:さん|様)?|(?<![一-龥])夫(?![一-龥])|妻|嫁(?:さん)?|奥さん|家内"
    r"|パートナー|彼氏|彼女|息子(?:さん)?|娘(?:さん)?|お?(?:子ども|子供|こども|子さん)(?:たち|達)?|赤ちゃん|(?<![一-龥])孫|弟|妹|兄弟|姉妹|夫婦|親子"
    r"|(?:御|ご)?家族|友達|友だち|ともだち|友人|知人|知り合い|同僚|(?:ほか|他|別)の(?:人|方|者))(?:さん)?"
)
# 「2人」「三人」「2名」。1人・1名は、この人の予約そのもの
_COUNT = r"(?:(?<![\d.:])(?:[2-9]\d?|1\d)|[二三四五六])\s*(?:人|名)(?:様)?"
_ME = r"(?:私|わたし|自分|僕|俺)"
# 一緒に来る・受けることを表す続き方。「妻と行く旅行」「母と来週旅行」のように、行き先や時期を言っているだけのものは入れない
_TOGETHER = (
    r"(?:一緒|いっしょ|同時|同じ(?:日|時間|時刻)|並んで|2人|二人|ふたり|みんな|皆|予約"
    r"|行(?!(?:く|った)(?!予定|予約|時|日|場合|人|方)(?:[一-龥ァ-ヶ]|こと))|い[きけ]|伺|うかが|来(?![週月年])|受け|施術|お願い|おねがい)"
)
# 「友達と来週の土曜に行きたい」の間に入る、いつの話か
_WHEN = r"明後日|明日|今日|本日|当日|再来週|来週|今週|週末|[月火水木金土日]曜日?|午前中?|午後|\d+(?!\d)(?:時半?|日|/|月|:)?|[のにはも、\s]"
# 頼む話ではなく、2人で話し合うこと
_TALKS = r"(?:話|相談|決|考|検討|喧嘩|けんか)"

_PARTY = re.compile(
    # 2人で・2人分・2人とも・2人です・2人なんですが・2人の予約・2名お願いします
    _COUNT + r"(?:(?:分|ぶん)(?!の(?!予約|枠|施術|時間|料金|コース|メニュー|お願い))|とも|一緒|同時|連れ|ほど|くらい|ぐらい|まとめて|の?予約|お願い|おねがい"
    r"|で(?!" + _TALKS + r"|(?:診|やっ)て(?:い|る|ます))|なん(?:です|だ|で)|なので|だと|なら|に(?:なり|増|変更|し)|も?\s*$|[、。,!\s]"
    # 2人いけますか・2人空いてますか・2人同じ時間に
    r"|行(?:き|け)|い[きけ]|伺|大丈夫|空い|可能|ok|取れ|とれ|受けられ|入れ(?:ます|ませ)|同じ)"
    r"|ふたり(?:で(?!(?:話|相談|決|考))|分|とも|一緒)"
    # 大人1人と子ども1人
    r"|(?:大人|おとな)\s*\d?\s*(?:人|名)?(?:と|、|\+|,)\s*(?:子ども|子供|こども)"
    # 家族と一緒に・友達と行きたい・母と2人で
    r"|" + _PERSON + r"(?:\s*(?:\d|[一二三四五])\s*(?:人|名))?(?:と|も|とも)(?:" + _WHEN + r")*" + _TOGETHER
    + r"|" + _PERSON + r"も(?:連れ|つれ|見て|診て|みて|受け|受診)"
    r"|" + _PERSON + r"(?:を)?\s*(?:連れ|つれ)(?:て(?!(?!一緒)[^。、\n]{1,5}(?:に|へ)行)|で|の)"
    r"|(?:ペア|カップル)で(?!" + _TALKS + r")"
    r"|(?:夫婦|親子|家族|兄弟|姉妹)(?:で|みんな|全員|(?:二|2)人)(?!(?:話|相談|決|考|検討|旅行|出かけ))"
    r"|(?:子(?:ども|供)?|赤ちゃん)(?:連れ|づれ|同伴)"
    # 母と私の予約・私と妻でお願いします・自分と子どもの分・妻の分も・家族の分と
    r"|" + _PERSON + r"と" + _ME + r"(?:の|で(?!" + _TALKS + r")|と)"
    r"|" + _ME + r"と" + _PERSON + r"(?:の(?:分|ぶん)|で\s*(?:お願い|おねがい|予約|行|い[きけ]|受け|伺))"
    r"|" + _PERSON + r"の(?:(?:分|ぶん)(?:も|と)|も(?![のとう]))"
    # 人の種類を言わない言い方
    r"|(?:もう|あと|ほかに|他に)\s*(?:1|一|[2-9])\s*(?:人|名)(?:様)?(?!の先生|目)|もう(?:1|一)人(?:分)|複数(?:人|名)|大人数|団体(?:で|の予約)"
    r"|同伴(?:者|で|し|を|が)|付き?添い(?:の人|が|で|も)|連れ(?:が|も)(?:い|一緒)"
    # 英語（Q25：外国語でも同じ扱い）
    r"|\b(?:two|three|four|[2-9])\s+(?:people|persons|adults|of\s+us)\b"
    r"|\bwith\s+(?:my\s+)?(?:wife|husband|family|son|daughter|kids?|child(?:ren)?|mother|father|friends?)\b",
    re.IGNORECASE,
)
# 人数の言葉があっても、一緒に来る話ではないもの
_NOT_PARTY = re.compile(
    r"(?:先生|施術者|スタッフ|担当(?:者)?|院長)(?:は|が|も|って)?\s*(?:お)?" + _COUNT
    + r"|" + _COUNT + r"\s*(?:ほど|くらい|ぐらい)?\s*待"
    r"|" + _COUNT + r"(?:の|とも)?\s*(?:先生|施術者|スタッフ|担当)|" + _COUNT + r"\s*(?:目|め|部屋|用|前|待ち|いますか|体制)"
    r"|" + _PERSON + r"と(?:も)?(?:相談|話|決|予定|都合|喧嘩|けんか)"
)

# 来られない・やめる話（「2人で行けなくなりました」）。取消の側で受ける
_NOT_COMING = re.compile(
    r"(?:行け|いけ|来れ|来られ|伺え|うかがえ|行かれ)(?:な(?!い(?:こと|わけ))|ませ)|やめ(?:ます|る|たい|て)|見送|無理(?:です|に|そう)"
)

_WORK = r"(?:予約|キャンセル|きゃんせる|変更|取り?消し?|施術|診療|受診)"
# 「予約はそのままで」「分は残して」。どちらの予約の話かを分けるために、残すと言った側は読む前に除く
_KEPT = r"の(?:ご)?(?:予約|分|ぶん)は[^。、\n]{0,6}(?:そのまま|残|変え(?:ない|ず)|(?:キャンセル|変更)(?:しない|せず))[^。、\n]{0,6}(?:[。、\n]|$)"
_KEPT_RESERVATION = re.compile(r"(?:" + _ME + r"|本人|" + _PERSON + r")" + _KEPT)
_OTHER = re.compile(
    # 母の予約・妻の予約時間・息子の分をお願いしたい（「母の予約と重なった」「母の予約の後で」は、本人の用件）
    _PERSON + r"(?:の者)?の\s*(?:分の)?\s*(?:ご)?" + _WORK
    + r"(?!が(?:あ|入)|で(?:行け|いけ|来れ|来られ|都合)|の付き?添い|(?:の時間|の日)?(?:(?:と|に)(?:重な|かさな|かぶ|被|ぶつか|同じ)|の(?:あと|[後次前隣])))"
    # 父の明日の予約・母の12/29の15時からの予約をキャンセルしたい
    r"|" + _PERSON + r"の(?:" + _WHEN + r"|から)+(?:ご)?" + _WORK + r"(?!が(?:あ|入)|の付き?添い|(?:と|に)(?:重な|かさな|かぶ|被|ぶつか|同じ)|の(?:あと|[後次前隣]))"
    r"|" + _PERSON + r"の(?:分|ぶん)(?:を|で|だけ|の|です)"
    r"|" + _PERSON + r"の(?:名前|名義)で(?:予約|取|と[りっ])"
    # 母の件です・母のなんですが・母が予約している明日の15時をキャンセルしたい
    r"|" + _PERSON + r"の(?:件)?(?:なん)?(?:です|だ(?:けど|が))"
    r"|" + _PERSON + r"(?:が|は)予約(?:し|を?取っ)て(?:い)?(?:る|た)[^。、\n]{0,12}(?:を|は|の予約)[^。、\n]{0,4}(?:キャンセル|変更|取り?消)"
    # 夫の代わりに・代理で（「水曜の代わりに」は当てない）
    r"|" + _PERSON + r"の\s*(?:代わり|かわり|代理)|(?:本人の)?代理(?:で|の)(?:予約|キャンセル|変更|連絡|お願い)"
    r"|" + _PERSON + r"(?:のため)?に(?:予約|キャンセル)"
    # 主人が明日行けなくなった・母が15時に行けません（「子どもが熱で行けなくなった」は、来られないのが本人）
    r"|" + _PERSON + r"(?:が|は)(?:急に|急きょ|急遽|やっぱり|やはり|" + _WHEN + r")*(?:行け|いけ|来れ|来られ|伺え|うかがえ)(?:な(?:く|い)|ませ)"
    # 父の腰を診てほしい・子どもを受けさせたい
    r"|" + _PERSON + r"の[^。\n]{1,8}を診て(?:もら|いただ|ほし|欲し|くださ)|" + _PERSON + r"(?:を|に)受けさせ"
    # 母が受けたい・息子を診てほしい・息子が腰を痛めたので予約したい（「母が通っていたので」「妻が通っている先生に」は本人の予約）
    r"|" + _PERSON + r"が[^。\n]{0,10}(?:痛|怪我|けが|ケガ|捻挫|骨折|ぎっくり)[^。\n]{0,10}(?:予約したい|予約を?お願い|(?:診|見|み)て)"
    r"|" + _PERSON + r"(?:が|を)(?:(?!ので|から|のに|けど|ため|(?:た|て(?:い)?る)[一-龥])[^。\n]){0,15}?(?:予約したい|予約を?(?:取|と)りたい|受けたい|通いたい|(?:診|見|み)て(?:もら|いただ|ほし|欲し|くださ))"
    r"|(?:予約|受け|行|来)[^。\n]{0,8}のは\s*" + _PERSON
    + r"|(?:私|自分|本人)(?:では|じゃ)(?:なく|ない|ありません)"
    r"|\bfor\s+my\s+(?:wife|husband|son|daughter|kids?|child|mother|father|friend)\b"
    r"|\bmy\s+(?:wife|husband|son|daughter|kid|child|mother|father|friend)'s\s+(?:appointment|booking|reservation)\b",
    re.IGNORECASE,
)
# 本人も一緒（「母と私の予約」「私の分と妻の分」「私も」「夫婦の予約」）なら、本人の予約に同伴が付く話
_MYSELF_TOO = re.compile(
    _ME + r"(?:も|と|たち|達|の予約|の(?:分|ぶん)(?!では|じゃ))|(?:と|も)" + _ME + r"(?!の(?:名前|LINE|代わり|番号))|(?:夫婦|親子)の"
)

# 取り消し・変更の話。どちらの予約かを取り違えると、ご本人の予約が動く
_TOUCHES = re.compile(r"キャンセル|きゃんせる|取り?消|変更|変え|ずら|行け|来れ|来られ")
# 「母の予約も」「あと、母の予約を」。前に言ったご本人の用件に、別の人の分を足している
_OTHER_TOO = re.compile(_PERSON + r"(?:の者)?の\s*(?:分の)?\s*(?:ご)?(?:" + _WORK + r"|分|ぶん)も")
_ADDS_OTHER = re.compile(r"^\s*(?:あと|それと|それから|ついでに|加えて|別件)|" + _OTHER_TOO.pattern)
# 「明日の15時に予約したいのですが、母の予約も」の前半
_OWN_CLAUSE = re.compile(r"^.*(?:たい|お願い|ください|下さい)[^。、\n]{0,6}(?:が|けど|けれども?|ので|し)(?=[、,\s]*(?:あと|それと|ついでに)?[、,\s]*$)")
# 「私は」「私の予約は」「私のは」。ご本人の用件だと言っている（「私の母は」は入らない）
_AS_FOR_ME = re.compile(
    r"(?:" + _ME + r"|本人)(?:は|も|の(?:は|も|を|が)|の\s*(?:ご)?(?:" + _WORK + r"|分|ぶん|ほう|方|希望))"
)
# 「妻の予約をキャンセルして、」「私の予約は16時に変えて、」。読点の前だけで、頼みごとが言い切れている
_ASKS = re.compile(r"(?:して|変えて|ずらして|(?:キャンセル|取り?消し|変更)(?:で|し)|たい(?:です|の?です)?(?:が|けど|けれども?|し|ので)?|お願い(?:し(?:て|ます)(?:が|し)?)?|ください|に)[、,]$")
_OTHER_STARTS = re.compile(r"\s*" + _PERSON + r"の")
# 「明日の15時に予約しています」。もう取ってある予約に触れただけで、頼みごとではない
_ALREADY_BOOKED = re.compile(r"予約(?:し|を?取っ|が?入っ)て(?:い)?(?:る|ます|まし)")

# 「前回は2人でしたが今回は1人です」。人数の言葉のあとで、1人だと言っている
_BUT_ALONE = re.compile(r"(?:は|が|なく|けど|から|やっぱり|やはり)[、\s]*(?:1|一|ひと)\s*(?:人|名|り)(?:で(?!も)|に|だけ|のみ)")

#: 確認と確定の文に入れる一文（A50・Q10）
ONE_PERSON_NOTE = f"このご予約は1名分です。複数名分は、医院へのお電話で承ります（{CLINIC_PHONE}）。"
#: 確定した直後の「2人分お願いします」への答え（CD05）
ONE_PERSON_BOOKED_NOTE = f"確定したご予約は1名分です。複数名分は、{CALL_THE_CLINIC}"
#: 別の人の予約の話への答え（A85・IN43）
OTHER_PERSON_NOTE = f"ご本人以外の方のご予約は、LINEでは承っておりません。{CALL_THE_CLINIC}"


def _split_whose_requests(sentence: str) -> list[str]:
    """「妻の予約をキャンセルして、私の予約を16時に」を、誰の用件かで2つに分ける。分けないと、妻の取り消しを本人の予約に当てる（A85）。"""
    for comma in re.finditer(r"[、,]", sentence):
        before, after = sentence[: comma.end()], sentence[comma.end():]
        if not _TOUCHES.search(before) and not _TOUCHES.search(after):
            continue
        other_first = _OTHER.search(before) and not _MYSELF_TOO.search(before) and re.match(r"\s*" + _AS_FOR_ME.pattern, after)
        own_first = _AS_FOR_ME.search(before) and not _OTHER.search(before) and _OTHER_STARTS.match(after)
        if (other_first or own_first) and _ASKS.search(before):
            return [before, after]
    return [sentence]


def sentences(text: str | None) -> list[str]:
    """句点・感嘆符・疑問符・改行で分けた文。1つの文に別の人の用件とご本人の用件が並んでいれば、そこでも分ける。"""
    return [
        piece.strip() for part in _SENTENCE.findall(text or "") for piece in _split_whose_requests(part) if piece.strip()
    ]


def without_other_person(text: str | None) -> str:
    """別の人の予約の話をしている文を除いた残り。誰の話か分からない文も入る（氏名など、入力の答えを読むときに使う）。"""
    return "\n".join(part for part in sentences(text) if read_party_request(part) != OTHER_PERSON)


def own_request_beside_other_person(text: str | None) -> str:
    """別の人の予約の話と一緒に言われた、ご本人の用件だと分かる文だけ（「明日の15時に予約したいです。母の予約もお願いします」の前半）。

    「母の予約をお願いしたいです。明日の15時で」「予約をキャンセルしたいです。夫の分です」の、日時や取り消しだけの文は、
    その人の予約の話。ご本人の用件とするのは、「母の予約も」と足した言い方の前にある文と、「私は」と言っている文だけ（A85）。
    """
    parts = sentences(unicodedata.normalize("NFKC", text or ""))
    others = [index for index, part in enumerate(parts) if read_party_request(part) == OTHER_PERSON]
    if not others:
        return "\n".join(parts)
    first = parts[others[0]]
    own = [
        part
        for index, part in enumerate(parts)
        if index not in others and (_AS_FOR_ME.search(part) or (index < others[0] and _ADDS_OTHER.search(first)))
    ]
    too = _OTHER_TOO.search(first)
    clause = _OWN_CLAUSE.search(first[: too.start()]) if too else None
    if clause and read_party_request(clause.group()) != OTHER_PERSON:
        own.append(clause.group())
    return "\n".join(part for part in own if _TOUCHES.search(part) or not _ALREADY_BOOKED.search(part))


def read_party_request(text: str | None) -> str | None:
    """この文が、人数・同伴の話か（PARTY）、別の人の予約の話か（OTHER_PERSON）。どちらでもなければ None。"""
    body = _KEPT_RESERVATION.sub("", unicodedata.normalize("NFKC", text or "").strip())
    if not body:
        return None
    if _OTHER.search(body):
        if not _MYSELF_TOO.search(body):
            return OTHER_PERSON
        # 「母の予約をキャンセルしたいです。私も腰が痛いです」。取り消し・変更は、その文だけで誰の予約かを見る
        about_other = any(
            _TOUCHES.search(part) and _OTHER.search(part) and not _MYSELF_TOO.search(part) for part in sentences(body)
        )
        return OTHER_PERSON if about_other else PARTY
    body = _NOT_PARTY.sub(" ／ ", body)
    party = _PARTY.search(body)
    if party and not _NOT_COMING.search(body) and not _BUT_ALONE.search(body, party.end()):
        return PARTY
    return None
