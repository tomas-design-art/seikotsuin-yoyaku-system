"""新しい患者さんがほぼ同時に登録されても、患者番号が重ならず、どちらの登録・予約も失敗しない（本物の PostgreSQL）。

患者番号は「いちばん大きい番号＋1」。2つの処理が同じ番号を読むと、あとから書いた側が一意の決まりに当たって
落ちる（画面は登録に失敗し、ホットペッパーは予約が入らず、ホームページは予約ごと失敗する）。
「読んでから書くまでの間」を必ず重ねるため、採番の関数を包み、2人とも読み終わるまで待たせる。
"""
from __future__ import annotations

import asyncio
import io
import json
from contextlib import ExitStack, contextmanager
from importlib import import_module
from unittest.mock import patch

import pytest
from fastapi import UploadFile
from sqlalchemy import select

from app.api import patient_import, patients as patients_api
from app.models.patient import Patient
from app.schemas.patient import PatientCreate
from app.services import patient_match
from tests.test_hotpepper_line_overlap_real_db import _mail
from tests.test_line_change_cancel_real_db import _day, _set_state, clinic
from tests.test_line_confirm_and_buttons_real_db import _text, say
from tests.test_same_slot_at_once_real_db import _active, _another_patient, _chatbot, _homepage, _homepage_menu

# 採番の関数を呼ぶ名前のある所
NUMBERING = ("app.services.patient_match", "app.api.patients", "app.api.patient_import")
_PATIENCE = 1.0  # 相手が鍵で待っているとき、先へ進むまでの秒数


@contextmanager
def _both_read_the_largest_number():
    """いちばん大きい番号を読んだあと・書く前で、2人がそろうまで（来なければ _PATIENCE 秒）待たせる。

    1人目が読んだら、渡した合図（someone_read）が立つ。
    """
    someone_read, everyone_read = asyncio.Event(), asyncio.Event()
    waited: set[int] = set()

    def held(original):
        async def read(db):
            number = await original(db)
            someone_read.set()
            me = id(asyncio.current_task())
            if me not in waited and not everyone_read.is_set():
                waited.add(me)
                if len(waited) >= 2:
                    everyone_read.set()
                try:
                    await asyncio.wait_for(everyone_read.wait(), _PATIENCE)
                except TimeoutError:
                    everyone_read.set()
            return number

        return read

    with ExitStack() as stack:
        for module in NUMBERING:
            original = import_module(module)._generate_patient_number
            stack.enter_context(patch(f"{module}._generate_patient_number", new=held(original)))
        yield someone_read


# ─── 新しい患者さんが登録される入り口（どれも、登録済みに当たらない見本の人） ───


async def _screen(sessions, day):
    async with sessions() as db:
        await patients_api.create_patient(PatientCreate(last_name="見本", first_name="画面"), db=db, _auth={})


async def _screen_too(sessions, day):
    async with sessions() as db:
        await patients_api.create_patient(PatientCreate(last_name="見本", first_name="受付"), db=db, _auth={})


async def _line(sessions, day):
    uid = "U-number-at-once"
    await _set_state(
        sessions, uid, "autopilot_setup_confirm_new", {"setup_name": "見本 ライン", "setup_phone": "09000000011"}
    )
    sent, _ = await say(sessions, uid, "はい", {"intent": "other"})
    assert _text(sent).startswith("LINE連携が完了しました"), _text(sent)


async def _from_homepage(sessions, day):
    booked = await _homepage(sessions, "見本 ホーム", day, "15:00", "09000000012")
    assert booked.status == "success", booked


async def _from_chatbot(sessions, day):
    booked = await _chatbot(sessions, "見本 チャット", day, "15:00", "09000000013", await _homepage_menu(sessions))
    assert booked["success"], booked


async def _hotpepper(sessions, day):
    booked = await _mail(sessions, day, "15:00", name="見本 ホット")
    assert booked["status"] == "created", booked


async def _import(sessions, day, rows=("見本 取込一", "見本 取込二"), actions=()):
    content = "氏名,電話\n" + "\n".join(
        f"{row},0900000{index:04d}" if isinstance(row, str) else ",".join(row) for index, row in enumerate(rows, 100)
    )
    async with sessions() as db:
        return await patient_import.import_execute(
            file=UploadFile(io.BytesIO(content.encode()), filename="見本.csv"),
            mode="full_name",
            mapping_json=json.dumps({"full_name": 0, "phone": 1}),
            row_actions_json=json.dumps(list(actions)),
            db=db,
            _auth={},
        )


async def _numbers(sessions) -> dict[str, str]:
    async with sessions() as db:
        return {p.name: p.patient_number for p in (await db.execute(select(Patient))).scalars()}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("one", "other"),
    [
        (_screen, _screen_too),
        (_line, _screen),
        (_hotpepper, _screen),
        (_from_homepage, _screen),
        (_from_chatbot, _screen),
        (_from_homepage, _line),
        (_hotpepper, _line),
        (_import, _screen),
    ],
    ids=lambda door: door.__name__.strip("_"),
)
async def test_two_new_patients_at_once_both_get_their_own_number(one, other):
    async with clinic() as (sessions, _ids):
        day = _day(9)
        if _from_homepage in (one, other):
            await _homepage_menu(sessions)
        with _both_read_the_largest_number():
            await asyncio.gather(one(sessions, day), other(sessions, day))
        numbers = await _numbers(sessions)

    people = 3 if _import in (one, other) else 2
    assert sorted(numbers.values()) == [f"P{n:06d}" for n in range(1, people + 1)], numbers


@pytest.mark.asyncio
async def test_five_new_patients_at_once_from_the_screen_get_five_numbers():
    """待たせる仕掛けなしで、画面から5人を同時に登録する。"""
    async with clinic() as (sessions, _ids):
        async def register(n):
            async with sessions() as db:
                await patients_api.create_patient(PatientCreate(last_name="見本", first_name=str(n)), db=db, _auth={})

        await asyncio.gather(*(register(n) for n in range(5)))
        numbers = await _numbers(sessions)

    assert sorted(numbers.values()) == [f"P{n:06d}" for n in range(1, 6)], numbers


@pytest.mark.asyncio
async def test_a_booking_waits_for_the_registration_being_written_and_is_kept():
    """画面の登録が書き終わる前に来たホットペッパーの予約も、落ちずに次の番号で入る。"""
    async with clinic() as (sessions, _ids):
        async with sessions() as db:
            number = await patient_match._generate_patient_number(db)
            db.add(Patient(name="見本 画面", patient_number=number))
            await db.flush()
            mail = asyncio.create_task(_hotpepper(sessions, _day(9)))
            await asyncio.sleep(0.5)
            await db.commit()
        await asyncio.wait_for(mail, 10)
        numbers = await _numbers(sessions)
        booked = await _active(sessions)

    assert numbers == {"見本 画面": "P000001", "見本 ホット": "P000002"}
    assert len(booked) == 1


@pytest.mark.asyncio
async def test_a_registration_that_was_given_up_does_not_block_the_next_one():
    """途中で取り消された登録の番号は、次の人がそのまま使う（鍵も残らない）。"""
    async with clinic() as (sessions, _ids):
        async with sessions() as db:
            db.add(Patient(name="見本 やめた", patient_number=await patient_match._generate_patient_number(db)))
            await db.flush()
            await db.rollback()
        await asyncio.wait_for(_screen(sessions, None), 5)
        numbers = await _numbers(sessions)

    assert numbers == {"見本 画面": "P000001"}


@pytest.mark.asyncio
async def test_an_import_of_the_person_being_booked_waits_instead_of_blocking_the_booking():
    """番号の無い登録済みの人の予約（番号と電話を足す）の途中に、同じ人の更新と新しい人を含む一括の取り込みが来る。

    取り込みが「患者さんの行 → 採番」の順に触ると、予約と互いに待ち合って片方が落ちる。
    """
    async with clinic() as (sessions, _ids):
        day = _day(9)
        await _homepage_menu(sessions)
        patient_id = await _another_patient(sessions, "見本 花子")
        with _both_read_the_largest_number() as someone_read:
            async def import_during_the_booking():
                await someone_read.wait()
                return await _import(
                    sessions, day,
                    rows=(("見本 花子", "09000000022"), "見本 取込"),
                    actions=[{"row": 1, "action": "update_existing", "patient_id": patient_id}],
                )

            booked, imported = await asyncio.wait_for(asyncio.gather(
                _homepage(sessions, "見本 花子", day, "15:00", "09000000021"), import_during_the_booking(),
            ), 20)
        numbers = await _numbers(sessions)

    assert booked.status == "success", booked
    assert (imported["updated_count"], imported["created_count"], imported["error_count"]) == (1, 1, 0), imported
    assert sorted(numbers.values()) == ["P000001", "P000002"], numbers


@pytest.mark.asyncio
async def test_a_booking_asks_for_the_number_before_it_writes_the_registered_person():
    """番号を取り終えた処理が、これから同じ人の行を書くとき。予約の側が先に行を書いてから番号を待つと、互いに待ち合う。"""
    async with clinic() as (sessions, _ids):
        day = _day(9)
        await _homepage_menu(sessions)
        patient_id = await _another_patient(sessions, "見本 花子")
        async with sessions() as db:
            number = await patient_match._generate_patient_number(db)
            booking = asyncio.create_task(_homepage(sessions, "見本 花子", day, "15:00", "09000000021"))
            await asyncio.sleep(0.7)
            (await db.get(Patient, patient_id)).email = "mihon@example.com"
            db.add(Patient(name="見本 画面", patient_number=number))
            await db.commit()
        booked = await asyncio.wait_for(booking, 20)
        numbers = await _numbers(sessions)

    assert booked.status == "success", booked
    assert numbers == {"見本 画面": "P000001", "見本 花子": "P000002"}
