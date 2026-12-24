"""「空いたら教えて」「キャンセルが出たら連絡ください」「キャンセル待ちできますか」の読み取り（正解 CD59・I3・A10・D10）。

空き待ちは受けていない。受けていないことを伝え、日が分かっていればその日の近い空きを出し、分からなければ日時を聞く。
ほかの人のキャンセルを待つ話なので、その人の予約の取消（「キャンセル」の語）として扱わない。

判定は、言い回しの形だけで決める：
- 「キャンセル待ち」「空き待ち」という名前
- 「キャンセルが出たら」「空きが出次第」＝これから出る空きを条件にしている
- 「空いたら」＋こちらへの頼み（教えて・連絡ください）。頼みが無い「（用事が）空いたら予約します」は含めない
「空いてたら教えて」「空きがあれば教えて」は、今の空きの質問なので含めない。
残りの文（「明日の15時」）が何を望んでいるかは、いつもの読み取り（Gemini）に任せる。
"""
from __future__ import annotations

import re
import unicodedata

# 返事に必ず入れる事実。「空いたらご連絡します」と読める語は入れない
OPENING_NOTICE_NOT_ACCEPTED = "恐れ入ります、空き待ちの受付はしておりません。"

_WHEN = r"(?:まし)?(?:たら|た(?:場合|時|とき|際))"
_IF_SO = r"る(?:まで|よう(?:なら|でしたら|だったら|であれば))"
_CANCELLATION = r"(?:ドタキャン|キャンセル|取り?消し?)"
_OPENING = r"(?:空き|アキ|空席|枠)"
_COMES_OUT = r"(?:出|で)"  # 「キャンセルでたら」。「キャンセルできたら」は自分の取消のことなので当てない
_WAITING_LIST = (
    rf"(?:{_CANCELLATION}|空き?|アキ)\s*待ち(?!(?:では|じゃ|で)な|は?し(?:な|ませ)|は?(?:もう)?(?:いい|結構|不要|大丈夫))"
)
_CANCELLATION_APPEARS = (
    rf"{_CANCELLATION}\s*(?:(?:する|した|され[るた]|に?なった|の)?(?:方|人|枠)?\s*[がもは])?\s*"
    rf"(?:{_COMES_OUT}(?:次第|れば|{_WHEN}|{_IF_SO})"
    rf"|入(?:り次第|れば|っ{_WHEN}|り{_WHEN}|{_IF_SO})"
    rf"|[あ有](?:れば|っ{_WHEN}|り{_WHEN}|{_IF_SO})"
    rf"|い(?:れば|{_WHEN}|{_IF_SO})"
    rf"|発生(?:次第|すれば|し(?:次第|{_WHEN})))"
)
# 「誰かキャンセルしたら」「ほかの方がキャンセルになったら」。自分の予約の取消（「キャンセルしたら」だけ）は含めない
_SOMEONE_ELSE = r"(?:誰か|だれか|どなたか|(?:他|ほか)の(?:人|方|かた))"
_SOMEONE_CANCELS = (
    rf"{_SOMEONE_ELSE}\s*[がの]?\s*{_CANCELLATION}\s*(?:(?:し|に?な[っり]|され){_WHEN}|すれば|す{_IF_SO})"
)
_OPENING_APPEARS = (
    rf"{_OPENING}\s*[がもは]?\s*(?:{_COMES_OUT}(?:次第|れば|{_WHEN}|{_IF_SO})|(?:でき|出来)(?:次第|{_WHEN})|発生(?:次第|し{_WHEN}))"
)
# 「手が空いたら」「期間が空いたら」は、枠の話ではない
_BECOMES_OPEN = (
    r"(?<!手)(?<!手が)(?<!期間)(?<!期間が)"
    rf"(?:(?:空|あ)(?:い{_WHEN}|き(?:次第|{_WHEN})|けば|くよう(?:なら|でしたら|だったら|であれば))|空くまで)"
)
_ASKS_US = (
    r"(?:教えて|おしえて|(?:お|ご)?(?:知らせ|しらせ|連絡|電話|案内|通知|LINE|ライン|声)"
    r"(?!\s*(?:を|も)?\s*(?:(?:いた|致)?し(?:ます|よう|た(?:方|ほう))|す(?:る|れば)|させ|入れます)))"
)
_TELLS_US = re.compile(
    r"^[^。.!?\n]*?(?:連絡|電話|LINE|ライン|お?伝え|お?知らせ)(?:を|も)?(?:(?:いた|致)?し(?:ます|た(?:方|ほう))|すれば|ます)"
)
# 「当日キャンセルがあった場合、料金は？」は料金の質問（正解 B6）
_ASKS_PRICE = re.compile(r"料金|費用|いくら|お金|キャンセル(?:料|代)")

_WAITS_FOR_CANCELLATION = re.compile(f"{_WAITING_LIST}|{_SOMEONE_CANCELS}|{_CANCELLATION_APPEARS}|{_OPENING_APPEARS}")
_WAITS_UNTIL_OPEN = re.compile(rf"(?:{_BECOMES_OPEN})(?=[^。.!?\n]{{0,20}}?{_ASKS_US})")
# 言い回しのうしろに続く頼み（「連絡してください」「できますか」）
_REQUEST_TAIL = re.compile(
    r"^(?:[にはをでもと、,\s]|って|すぐに?|ぜひ|是非|こちら[にへ]|お手数ですが)*"
    r"(?:教えて|おしえて|(?:お|ご)?(?:知らせ|しらせ|連絡|電話|案内|通知|LINE|ライン|声)|でき|出来|可能|お願い|おねがい"
    r"|し(?:た|て|ま)|あり|受け|やって|待ち|入れて|取って|とって)[^。.!?\n]*"
)
_LEFTOVER_HEAD = re.compile(r"^(?:[\s、。,.!?]|もしも?|または)+")
_LEFTOVER_TAIL = re.compile(r"(?:[\s、。,.!?]|どなたか|誰か|だれか|(?:他|ほか)の(?:人|方|かた)|もしも?|枠|席|(?<![いお])時間|(?<!い)お時間|(?<=[^\s、。,.!?])[がにはもでの])+$")


def read_opening_notice_request(text: str | None) -> str | None:
    """空き待ちの依頼なら、その言い方を除いた残りの文（無ければ空文字）。依頼でなければ None。

    残りの文だけを読み取りに渡すので、「キャンセル」の語が取消に、「連絡ください」が相談に化けない。
    """
    said = unicodedata.normalize("NFKC", text or "")
    found = _WAITS_FOR_CANCELLATION.search(said) or _WAITS_UNTIL_OPEN.search(said)
    if found is None:
        return None
    after = said[found.end() :]
    if _TELLS_US.search(after):
        return None  # 「キャンセルがあれば前日までに連絡します」は、こちらへの頼みではない
    if _ASKS_PRICE.search(re.split(r"[。!?\n]", said[: found.end()])[-1] + re.split(r"[。!?\n]", after)[0]):
        return None
    rest = said[: found.start()].rstrip() + " " + _REQUEST_TAIL.sub("", after, count=1).lstrip()
    lines = (_LEFTOVER_TAIL.sub("", _LEFTOVER_HEAD.sub("", line)) for line in rest.splitlines())
    return "\n".join(line for line in lines if line)
