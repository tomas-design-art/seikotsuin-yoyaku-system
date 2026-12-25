"""院の案内（駐車場・服装・支払い方法など）の質問への、決まった答え（院長 2026-12-24）。

- 答えの文はここに書いたものだけ。AI には書かせない。AI が決めるのは「どの質問か」（下の一覧から選ぶ）と「文のどこか」だけ
- 一覧に無い質問には答えを作らず、医院への電話を案内する（phone の文。正解 Q27）
- 金額（clinic_context の料金の案内）・キャンセル料（open_price）・営業時間や先生の休み（予約ボードの事実）は、ここでは扱わない
"""
from __future__ import annotations

import re
import unicodedata
from typing import NamedTuple


# 医院の電話番号（ホームページの「アクセス」に載せている番号）。電話を案内する文には、いつもこの番号を添える（正解 B10）
CLINIC_PHONE = "03-6426-6974"
CALL_THE_CLINIC = f"お手数ですが、医院に直接お電話ください（{CLINIC_PHONE}）。"
# 電話の案内を AI が言い換えるときに、残っていなければならない言葉
CALL_THE_CLINIC_KEEP = ["医院に直接お電話ください", CLINIC_PHONE]


class ClinicAnswer(NamedTuple):
    asks: str  # AI に見せる、質問の説明
    answer: str


CLINIC_ANSWERS: dict[str, ClinicAnswer] = {
    "parking": ClinicAnswer(
        "車で行ける・駐車場があるか",
        "専用の駐車場はございません。お近くのコインパーキングをご利用ください。",
    ),
    "bicycle": ClinicAnswer(
        "自転車・バイクで行ける・停められるか",
        "自転車・バイクは、混雑の状況にもよりますが停めていただけます。",
    ),
    "access": ClinicAnswer(
        "院の場所・住所・最寄り駅・行き方",
        "品川区戸越4-5-9 1Fです。\n戸越公園駅（東急大井町線）・戸越駅（都営浅草線）から、どちらも徒歩5分です。",
    ),
    "clothes": ClinicAnswer(
        "どんな服装で行けばよいか・着替えを貸してもらえるか",
        "動きやすい服装でお越しください。お着替えの用意もございます。",
    ),
    "changing_room": ClinicAnswer(
        "着替える場所・更衣室があるか",
        "カーテンを引けますので、その中でお着替えいただけます。",
    ),
    "insurance": ClinicAnswer(
        "健康保険が使えるか",
        "各種健康保険をご利用いただけます。急性の痛みやケガの場合が対象です。\n詳しくはご来院時にご相談ください。",
    ),
    "insurance_card": ClinicAnswer(
        "保険証・マイナ保険証・資格確認書が要るか、忘れたらどうなるか",
        "保険をご利用の場合は、マイナ保険証または資格確認書をお持ちください。\nお忘れの場合は、保険をご利用いただけません。",
    ),
    "walk_in": ClinicAnswer(
        "予約なしで行ってもよいか・予約が必要か（予約を頼んでいる文は含めない）",
        "ご予約なしでもお越しいただけます。\n"
        "ご予約の方をお時間どおりにご案内しておりますので、ご予約の合間や、そのあとのご案内になることがございます。"
        "あらかじめご予約いただくと、スムーズにご案内できます。\n"
        f"当日お急ぎのときは、お電話（{CLINIC_PHONE}）か窓口で、お気軽にご相談ください。",
    ),
    "first_visit_time": ClinicAnswer(
        "初めて行くとき、全部で何分くらいかかるか",
        "初回は、カウンセリングと施術を含めて約60〜90分をお見込みください。",
    ),
    "pain": ClinicAnswer(
        "施術は痛いか",
        "ズンと響くような刺激が入りますので、痛みを伴うことがあります。\n強さは調節できますので、遠慮なくお申し付けください。",
    ),
    "children": ClinicAnswer(
        "子ども・学生が施術を受けられるか（予約を頼んでいる文は含めない）",
        "はい。お子さまも施術を受けていただけます。とくに、スポーツでのケガを得意としています。\n"
        "痛みがあるときだけでなく、パフォーマンス向上を目的としたご来院も可能です。",
    ),
    "with_children": ClinicAnswer(
        "子ども連れ・ベビーカーで行ってもよいか",
        "お子さま連れでもお越しいただけます。ベビーカーでいらしていただいても大丈夫です。\n"
        "おもちゃなどのご用意はございませんので、ご持参ください。",
    ),
    "pregnancy": ClinicAnswer(
        "妊娠中・産後に施術を受けられるか",
        "時期にもよりますが可能です。詳しくはお気軽にお尋ねください。\n"
        "ご心配な場合は、先にお医者さまにご相談いただけると確実です。",
    ),
    "other_clinics": ClinicAnswer(
        "ほかの整骨院・整形外科に通いながら受けられるか",
        "恐れ入りますが、ほかの整骨院・整形外科との併用はできません。",
    ),
    "coupon": ClinicAnswer(
        "回数券があるか",
        "回数券はございます。金額などの詳細は、スタッフにお尋ねください。",
    ),
    "payment": ClinicAnswer(
        "クレジットカードや、電子マネー（Suica・PASMO・iD・QUICPay など）が使えるか、支払い方法は何があるか（PayPay など QR コード決済を名指ししたものは含めない）",
        "クレジットカード・電子マネーをご利用いただけます。",
    ),
    "tax_deduction": ClinicAnswer(
        "医療費控除に使えるか・領収書をもらえるか",
        "治療のための施術は、医療費控除にお使いいただけます。\n領収書をご希望の場合は、受付にてお伝えください。",
    ),
    "traffic_accident": ClinicAnswer(
        "交通事故のケガ・自賠責でかかれるか",
        "交通事故のケガにも対応しています。自賠責保険の場合、窓口でのご負担はありません。\n"
        "保険会社とのやりとりもご相談ください。",
    ),
    "work_accident": ClinicAnswer(
        "労災が使えるか",
        "労災はご利用いただけますが、窓口でお支払いいただいたあと、ご自身で請求していただく形になります。\n"
        "詳しくはお気軽にご連絡ください。",
    ),
    "nomination": ClinicAnswer(
        "施術者を指名できるか（特定の先生の名前や、女性・男性の希望を言っている文は含めない）",
        "ご指名は可能です。",
    ),
    "wheelchair": ClinicAnswer(
        "車椅子で行けるか",
        "申し訳ございません。院内の広さの都合で、車椅子のままお入りいただくことが難しくなっております。\n"
        "入り口で停めていただき、スタッフが補助しながら、ベッドまで歩いていただく形になります。",
    ),
    "home_visit": ClinicAnswer(
        "往診・訪問をしてもらえるか",
        "申し訳ございません。往診には現在対応しておりません。",
    ),
    "last_reception": ClinicAnswer(
        "最終受付は何時か（「受付」と言っているときだけ。「何時まで」だけなら含めない）",
        "最終受付は、平日は20:00、土日祝は18:00です。",
    ),
    "phone_number": ClinicAnswer(
        "医院の電話番号は何番か・電話をかけたいので番号を知りたい（患者さん自身の番号の話は含めない）",
        f"お電話番号は {CLINIC_PHONE} です。",
    ),
    "phone": ClinicAnswer(
        "症状が診てもらえるものか・何の施術がよいかの判断、施術のあとの不調の相談、院への営業・売り込み・取材・求人の連絡（質問の形でなくても含める）",
        f"恐れ入りますが、お電話で承っております。{CALL_THE_CLINIC}",
    ),
}

# 女性・男性の施術者の希望（「女性スタッフの指名はできますか」）。「女性でも指名できますか」は含めない
_WOMAN_OR_MAN_WISHED = re.compile(r"(?:女性|男性|女|男)(?:の|を|に)?(?:スタッフ|先生|施術|担当|方|人|指名)")

# QR コード決済を名指しした言葉。使えるかは院長の答え待ちなので、「電子マネーをご利用いただけます」と答えない
_QR_PAYMENT = re.compile(
    r"pay\s*pay|ペイペイ|ぺいぺい|QR|キューアール|(?:コード|バーコード)\s*(?:決済|払い|支払い)|楽天\s*(?:ペイ|pay)|d\s*払い|メルペイ|ファミペイ"
    r"|(?:au|line|ali|wechat|we\s*chat)\s*pay|アリペイ|ウィーチャット|支付宝|微信",
    re.IGNORECASE,
)

# 医院の電話番号を尋ねる言葉（「電話番号は？」「電話番号教えて」「電話したいんですが何番ですか」）
_PHONE_NUMBER_ASKED = re.compile(
    r"[^。、,!?\n]*(?:電話番号(?:は|を|って|が|の方|[をは]?\s*(?:何番|なんばん|いくつ))?\s*"
    r"(?:[?]|$|教え|おしえ|知り|知ら|わか|分か|判|何番|なんばん|いくつ|ありま|どこ)|電話[^。!?\n]*(?:何番|なんばん))[^。!?\n]*[?]?"
)
# 患者さん自身の番号の話（「登録してある電話番号は何番ですか」）
_OWN_PHONE_NUMBER = re.compile(r"登録|私の|わたしの|自分の|僕の|俺の|妻の|夫の|変わ|変更|変え")

# 質問を除いたあとに残っても、用件ではない言葉
_NOT_A_MATTER = re.compile(
    r"すみません(?:が)?|すいません(?:が)?|恐れ入りますが?|ちなみに|それと|それから|あと(?:は)?|また|ところで|質問(?:です|なんですが|ですが)"
    r"|こんにち[はわ]|こんばん[はわ]|おはようございます|はじめまして|初めまして|お世話になっております|お世話になります"
    r"|よろしくお願い(?:いた)?します|教えてください|ありがとうございます|[\s。．、,!！?？・…〜~ー\-]"
)


def _nfkc(text: str | None) -> str:
    return unicodedata.normalize("NFKC", text or "")


# いま出している確認・質問についての言葉。これがある文は、院についての別の質問とは数えない
_ABOUT_THIS_BOOKING = re.compile(
    r"これ|この|それ|その|あれ|内容|予約|確認|確定|変更|変え|取消|取り消|キャンセル|どういう|意味|本当|ほんと|合って|間違|ボタン|押|返事|返信"
    r"|どれ|どっち|どちら|どうすれ|どうやって|もう一度|もう1|わから|分から|お願い|(?:ほか|他|別)(?:に|は|の(?:日|時|候補|枠|人))|次[のは]"
    r"|先生|担当|院長|メニュー|いつも|前回|空き|空いて|埋ま|取れ|とれ|時間|時刻|日程|日にち|曜日|\d\s*分|早[いくめ]|遅[いくめ]|ずら|以降|以前"
)
# 除いたあとに何も残らなければ、院について何かを尋ねてはいない（「え？」「大丈夫ですか？」「何ですか？」）
_NO_TOPIC = re.compile(
    r"はい|いいえ|ええ|うん|大丈夫|平気|よろし|オーケー|ok|マジ|ホント|ウソ|なぜ|なに|なん|何|どう|どこ|いつ|誰"
    r"|でしょう?|です|ます|ません|ありま?|けど|って|[かねよのがをもにとではえあんっ]",
    re.IGNORECASE,
)


def asks_beyond_the_booking(text: str | None) -> bool:
    """手続きの途中の質問が、いまの確認のことではなく、院についての別の質問か（「院内にWi-Fiはありますか？」）。

    かなの無い文（英語・中国語など）は、確認への問い返しと見分けられないので数えない。
    """
    body = _nfkc(text)
    if _ABOUT_THIS_BOOKING.search(body) or not re.search(r"[ぁ-んァ-ヶ]", body):
        return False
    rest = _NO_TOPIC.sub("", _NOT_A_MATTER.sub("", body))
    return bool(re.search(r"[^\W\d_ぁ-ん]", rest)) or len(rest) >= 3


def _phone_number_question(text: str | None) -> str | None:
    """医院の電話番号を尋ねている部分。無ければ None。"""
    said = _nfkc(text)
    asked = None if _OWN_PHONE_NUMBER.search(said) else _PHONE_NUMBER_ASKED.search(said)
    return asked.group().strip() if asked else None


def asks_the_phone_number(text: str | None) -> bool:
    return _phone_number_question(text) is not None


def topics_for_prompt() -> str:
    return "\n".join(f"  - {topic}: {item.asks}" for topic, item in CLINIC_ANSWERS.items())


def read_topics(value: object) -> list[dict]:
    """AI の答えのうち、一覧にある質問だけを残す（同じ質問は1回）。"""
    kept: dict[str, dict] = {}
    for item in value if isinstance(value, list) else []:
        topic = item.get("topic") if isinstance(item, dict) else None
        if isinstance(topic, str) and topic in CLINIC_ANSWERS and topic not in kept:
            kept[topic] = {"topic": topic, "quote": str(item.get("quote") or "")}
    return list(kept.values())


def topics_asked(text: str | None, parsed: dict | None) -> list[dict]:
    """この文で聞かれている、院の案内の質問。

    「何時までやっていますか」は営業時間の質問で、予約ボードの事実から答える。AI は最終受付と読むことがあるので、
    最終受付は、文に「受付」とあるときだけにする。
    PayPay などの QR コード決済は、一覧から外してあっても AI が支払い方法と読むことがあるので、医院への電話の案内にする。
    女性・男性の施術者がいるかは答えの一覧に無い。「ご指名は可能です」と答えず、医院への電話の案内にする。
    医院の電話番号を尋ねる文は、AI が電話で承る用件と読んでも、どの質問とも読まなくても、番号を答える（正解 B10）。
    """
    said = _nfkc(text)
    number_asked = _phone_number_question(text)
    kept: dict[str, dict] = {}
    if number_asked:
        kept["phone_number"] = {"topic": "phone_number", "quote": number_asked}
    for item in (parsed or {}).get("faq") or []:
        topic = item["topic"]
        if topic == "phone" and number_asked:
            continue
        if topic == "last_reception" and "受付" not in said:
            continue
        if topic == "payment" and _QR_PAYMENT.search(said):
            topic = "phone"
        if topic == "nomination" and _WOMAN_OR_MAN_WISHED.search(said):
            topic = "phone"
        kept.setdefault(topic, {**item, "topic": topic})
    return list(kept.values())


def answer_for(topics: list[dict]) -> str:
    return "\n\n".join(CLINIC_ANSWERS[item["topic"]].answer for item in topics)


def beside_the_question(text: str | None, topics: list[dict]) -> str:
    """院の案内の質問を除いた、残りの文。あいさつやつなぎの言葉しか残らなければ空。

    AI の抜き出しが元の文に無いとき（言い換えたとき）は、除かずにそのまま残す。
    """
    rest = _nfkc(text)
    for item in topics:
        quote = _nfkc(item["quote"]).strip()
        if quote:
            rest = rest.replace(quote, "", 1)
    return rest.strip().lstrip("。．、,?？!！ ") if _NOT_A_MATTER.sub("", rest) else ""
