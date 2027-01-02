"""LINE自動予約の本人確認：患者さんが書いた名前を読み、登録の名前と照らす（正解 A9・A13・CD66）。

結果は3つ。
  - 同じ人（SAME）      … 電話番号と合わせて、その人につなぐ
  - 別の人（DIFFERENT） … 家族の番号など。つながない。新しい登録はできる
  - 言い切れない（UNSURE） … つながず、新しい行も作らない（2段目の質問か、医院への電話）

Claude Code が決めたこと（根拠：A9 は名前と電話番号の両方・CD66 は「迷うときはつながない」）：
  - 漢字・読み仮名・空白・全角半角・敬称・旧字・姓だけの登録・英字の姓名の順の違いでは、本人を落とさない
  - 登録の名前が空・「不明」「LINE患者」のような仮の名前は、言い切れない
  - 書いた名前が姓だけ・仮名だけで登録に読みが無い・生年月日が食い違う・「花子の母です」は、言い切れない
  - 名前を書かずに電話番号だけを送った人は、今までどおり LINE の表示名を名前として照らす
"""
from __future__ import annotations

import re
import unicodedata
from datetime import date
from enum import Enum

from app.agents.line_parser import extract_full_name
from app.models.patient import Patient
from app.utils.normalize import normalize_search_text


class NameMatch(Enum):
    SAME = "same"
    DIFFERENT = "different"
    UNSURE = "unsure"


_PLACEHOLDERS = {"", "不明", "名前不明", "氏名不明", "line患者", "ライン患者", "患者", "未登録", "名無し"}
_OLD_TO_NEW = str.maketrans("髙﨑邊邉齋齊斎澤濱廣櫻嶋嶌國德眞惠瀨榮壽藪槇", "高崎辺辺斉斉斉沢浜広桜島島国徳真恵瀬栄寿薮槙")
_HONORIFIC = re.compile(r"(?:様|さま|サマ|さん|サン|殿|氏)$")
_KANJI = re.compile(r"[一-龥々\uF900-\uFAFF]")
_RELATION = r"(?:母|父|妻|夫|娘|息子|姉|妹|兄|弟|祖母|祖父|孫|嫁|旦那|主人|家内|家族|子供?|子ども|代理|友人|知人)"
_FAMILY_OF = re.compile(rf"の{_RELATION}$")

_NAME_CHARS = r"一-龥々\uF900-\uFAFFぁ-んァ-ヶーA-Za-z"
_NAME_ONLY = re.compile(rf"[{_NAME_CHARS}]{{1,16}}(?:[ ・][{_NAME_CHARS}]{{1,16}}){{0,3}}")
_LEAD = re.compile(r"^(?:お?名前|氏名|フルネーム|患者名?|私|わたし)\s*(?:は|が|[:：])?\s*")
_TAIL = re.compile(r"\s*(?:です|でございます|と申します|ともうします|といいます|と言います|になります)(?:が|けど|けれど)?$")
_ASIDE = re.compile(r"\([^)]*\)|（[^）]*）")
_SETUP_WORDS = re.compile(
    r"新規(?:登録|利用)(?:を|で|は)?(?:お願い(?:し|いたし)ます|したい(?:です)?|希望(?:です)?)?"
    r"|初めての?利用(?:です|で)?|初診(?:です|で)?"
    r"|(?:携帯|お)?電話(?:番号)?(?:は|が|[:：])?(?:です)?|番号(?:は|が|[:：])?(?:です)?|(?:tel|TEL|Tel)[:：.]?"
)
# お知らせなどへの、ふだんの返事に出てくる言葉（「楽しみです」「便利です」を「楽しみさんですね」と返さない）
EVERYDAY_WORDS = (
    r"了解|りょうかい|承知|かしこまり|オッケー|オーケー|大丈夫|だいじょうぶ|結構|けっこう|楽しみ|たのしみ|便利|お疲れ|おつかれ|助かり|たすかり|嬉し|うれし(?!の)"
    r"|感謝|感激|なるほど|満足|心配|不安|残念|大変|無事|無理|不要|必要|素敵|すてき|安心(?!院)|理解|完了|送信|返信|痛|しびれ|肩こり|謹賀|迎春|新年|^(?:最高|賀正|年末|年始)$"
)
# 名前ではない言葉。1つでも入っている区切りは、名前と読まない
_NOT_NAME = re.compile(
    r"いつも|前回|予約|お願い|ねがい|ください|下さい|ます|ません|です|でし|したい|きたい|たいで|希望|変更|取消|取り消|キャンセル"
    r"|こんにち|こんばん|おはよう|はじめ|初めて|よろしく|宜しく|ありがと|すみません|わから|分から|わかり|分かり|登録|連携|電話|番号|本人"
    r"|明日(?![香美奈花華子菜加佳架翔斗])|今日|明後日|来週|今週|午前|午後|時間|先生|施術|保険|確認|違い|違う|ちがう|^(?:はい|いいえ|うん|ok|OK|でも?|は|と|の|が|を)$"
    rf"|{EVERYDAY_WORDS}"
)


def written_name(text: str | None, *, with_phone: bool) -> str | None:
    """本人確認への1通（電話番号を除いた残り）から、書かれた名前を、姓と名の間の空白を残して読む。無ければ None。

    仮名だけ・英字だけの名前も読む。以前は漢字しか読めず、仮名で書いた人の名前が LINE の表示名に置き換わっていた。
    with_phone は、同じ1通に電話番号もあったか。無いときは、ひと続きの仮名（「わかりました」など）を名前と読まない。
    """
    body = _SETUP_WORDS.sub(" ", _ASIDE.sub(" ", unicodedata.normalize("NFKC", text or "")))
    for part in re.split(r"[。、,.!?！？\n/]+", body):
        part = re.sub(r"\s+", " ", part).strip()
        lead = _LEAD.match(part)
        bare = _TAIL.sub("", part[lead.end():] if lead else part).strip()
        bare = re.sub(rf"^.*の{_RELATION}の", "", bare).strip()  # 「見本花子の夫の見本太郎」は、うしろの人
        bare = re.sub(r"\s*(?:様|さん)$", "", bare)
        if not bare or _NOT_NAME.search(bare) or not _NAME_ONLY.fullmatch(bare):
            continue
        if _FAMILY_OF.search(bare):
            return bare
        if "の" in bare and _KANJI.search(bare) and " " not in bare:
            continue
        if with_phone or lead or " " in bare or bare != part:
            return bare
    found = extract_full_name(body, profile_name=None)
    return found if found and not _NOT_NAME.search(found) else None


def _key(value: str | None) -> str:
    text = _HONORIFIC.sub("", unicodedata.normalize("NFKC", value or "").strip()).strip()
    return re.sub(r"[ ・]", "", normalize_search_text(text)).translate(_OLD_TO_NEW)


def _latin_words(value: str | None) -> list[str]:
    text = normalize_search_text(value)
    return sorted(text.split()) if re.fullmatch(r"[a-z ]+", text) else []


def _readings(patient: Patient) -> set[str]:
    both = f"{patient.last_name_kana or ''}{patient.first_name_kana or ''}" if patient.first_name_kana else ""
    names = [patient.name, f"{patient.last_name or ''}{patient.first_name or ''}"]
    kana_names = [name for name in names if name and not _KANJI.search(name)]
    return {key for key in map(_key, [patient.reading, both, *kana_names]) if key}


def compare_name(
    patient: Patient, written: str | None, *, reading: str | None = None, birth_date: date | None = None
) -> NameMatch:
    """書かれた名前（あれば読み仮名・生年月日も）が、この患者さんのものか。"""
    said, said_reading = _key(written), _key(reading)
    names = {_key(patient.name), _key(f"{patient.last_name or ''}{patient.first_name or ''}")} - _PLACEHOLDERS
    if not said or not names or _FAMILY_OF.search(unicodedata.normalize("NFKC", written or "").strip()):
        return NameMatch.UNSURE
    if not _KANJI.search(said):
        said_reading = said_reading or said
    readings = _readings(patient)

    if (
        said in names
        or said in readings
        or (_latin_words(written) and _latin_words(written) == _latin_words(patient.name))
        or _is_registered_by_surname_only(patient, written, said)
    ):
        both_births = birth_date and patient.birth_date
        return NameMatch.UNSURE if both_births and birth_date != patient.birth_date else NameMatch.SAME
    if said_reading and said_reading in readings:
        return NameMatch.UNSURE  # 読みは同じで字が違う。書きまちがいか別の人かは決められない
    return NameMatch.DIFFERENT if _clearly_different(names, readings, said, said_reading) else NameMatch.UNSURE


def _is_registered_by_surname_only(patient: Patient, written: str | None, said: str) -> bool:
    surname = _key(patient.last_name)
    if not surname or patient.first_name or _key(patient.name) != surname:
        return False
    if _key((written or "").split(" ")[0]) == surname:
        return True
    return len(surname) >= 2 and said.startswith(surname)  # 「林」の登録と「林田花子」を取り違えない


def _clearly_different(names: set[str], readings: set[str], said: str, said_reading: str) -> bool:
    if any(name.startswith(said) or said.startswith(name) for name in names | readings):
        return False  # 姓だけ書いた・片方が途中まで
    if said_reading and readings:
        return True  # 読みどうしを比べて違った
    if not _KANJI.search(said):
        return False  # 仮名で書いたが、登録に読みが無い
    for name in names:
        if not _KANJI.search(name):
            if not said_reading:
                return False  # 登録は仮名の名前だけで、書いた名前の読みが分からない
            continue
        ours, theirs = _kana_tail(said), _kana_tail(name)
        if bool(ours) == bool(theirs):
            continue
        # 「見本 さくら」と「見本 桜」：名だけ仮名のときは、読みで確かめられなければ言い切らない
        if ours and not any(reading.endswith(ours) for reading in readings) and readings:
            continue
        if theirs and said_reading and not said_reading.endswith(theirs):
            continue
        return False
    return True


def _kana_tail(name: str) -> str:
    return re.search(r"[ァ-ヶー]*$", name).group(0)
