"""テスト全体の前提。

開発者の .env には本物の Gemini API キーが入っている。そのままだと単体テストが
ネットワークへ出てしまい、遅く・不安定になり、費用もかかる。返信の文面が
実行のたびに変わるため、テストの判定も揺れる。

既定では鍵を空にして、LLMを呼ばない状態で回す。
LLMの動きそのものを見たいテストは、テスト内で鍵を差し替えて httpx を模擬すること
（既存のテストはその形になっている）。
"""
from __future__ import annotations

import zlib
from datetime import date, datetime, timedelta

import pytest

from app.utils import holidays as jp_holidays
from app.utils.datetime_jst import JST


def pytest_addoption(parser):
    parser.addoption("--part", metavar="K/N", help="全部のテストを N 組に分けた K 組目だけを流す（GitHub の自動チェックが使う）")


def pytest_collection_modifyitems(config, items):
    """テストの名前から組を決める。どのテストも、1〜N のちょうど1つの組に入る（落ちこぼれも重なりも無い）。"""
    if not config.getoption("--part"):
        return
    part, parts = map(int, config.getoption("--part").split("/"))
    if not 1 <= part <= parts:
        raise pytest.UsageError("--part は 1/8 のように、1 から組の数までで書く")
    mine = [item for item in items if zlib.crc32(item.nodeid.encode("utf-8")) % parts == part - 1]
    config.hook.pytest_deselected(items=list(set(items) - set(mine)))
    items[:] = mine


# いま流しているテストの間だけ、祝日でもふだんの日として扱う日
_ORDINARY_DAYS: set[date] = set()


def days_from_today(offset: int) -> date:
    """今日から offset 日あと。呼んだテストの間は、昨日から60日先までの祝日をふだんの日として扱う。

    祝日は休診なので、「6日後に予約する」のような今日から数えるテストが、流す日によって落ちる（2026-12-26 に、6日後が
    元日に当たって8件が落ちた）。これを呼ばないテスト（固定の日付のテスト・祝日のテスト）は、本物の祝日のまま。
    """
    today = datetime.now(JST).date()
    _ORDINARY_DAYS.update(today + timedelta(days=n) for n in range(-1, 61))
    return today + timedelta(days=offset)


@pytest.fixture(autouse=True)
def _ordinary_days_are_not_holidays(monkeypatch):
    real = jp_holidays._jp_holidays
    monkeypatch.setattr(
        jp_holidays,
        "_jp_holidays",
        lambda year: {day: name for day, name in real(year).items() if day not in _ORDINARY_DAYS},
    )
    yield
    _ORDINARY_DAYS.clear()


@pytest.fixture(autouse=True)
def _no_outbound_llm_calls(monkeypatch):
    monkeypatch.setattr("app.config.settings.gemini_api_key", "", raising=False)


@pytest.fixture(autouse=True)
def _no_outbound_line_messages(monkeypatch):
    """開発者の .env には本物の LINE のトークンと管理者の LINE ID が入っている。

    そのままだと、送信を模擬していないテストが本物の LINE へ送る（AIの返信が定型文に
    落ちたときの「[LINE AI返信異常]」通知が管理者の LINE に届く、など）。2026-10-07 に気づいた。
    既定ではトークンを空にして送らない（line_reply は「未設定」として送信を飛ばす）。
    送る中身を確かめたいテストは、テスト内でトークンを差し替えて httpx を模擬すること。
    """
    monkeypatch.setattr("app.config.settings.line_channel_access_token", "", raising=False)
    # 開発者向けの通知（SOS）は別のトークンで送るので、こちらも空にする
    monkeypatch.setattr("app.config.settings.line_channel_developer_access_token", "", raising=False)


@pytest.fixture(autouse=True)
def _no_autopilot_log_writes(monkeypatch):
    """LINE自動予約の記録は、開発者の DATABASE_URL へ書きに行かないよう止めておく。

    記録そのものの検証は tests/test_autopilot_log.py が使い捨ての schema に向けて有効にする。
    """
    monkeypatch.setattr("app.services.autopilot_log.ENABLED", False)
