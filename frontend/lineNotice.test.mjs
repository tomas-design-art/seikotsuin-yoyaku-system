// ［LINEで知らせる］を出す・出さないの決まりの確かめ（node --test。正解 N2・CD69・CD70）
import { test } from 'node:test';
import assert from 'node:assert/strict';

import { canTellByLine, slotChanged, withNewDone } from './src/utils/lineNotice.ts';
// 担当の振替の窓（この窓にも［LINEで知らせる］がある）の確かめも、npm test で一緒に流す
import './src/components/Settings/PractitionerScheduleManager.test.mjs';

const NOW = new Date('2027-01-08T12:00:00+09:00');

const reservation = (over = {}) => ({
    id: 1,
    patient: { id: 10, name: '見本 太郎', patient_number: null, line_linked: true },
    practitioner_id: 1,
    start_time: '2027-01-08T15:00:00+09:00',
    end_time: '2027-01-08T16:00:00+09:00',
    status: 'CONFIRMED',
    ...over,
});

test('LINE とつながっている患者さんの、これからの確定・取消の予約にだけ出す', () => {
    assert.equal(canTellByLine(reservation(), NOW), true);
    assert.equal(canTellByLine(reservation({ status: 'CANCELLED' }), NOW), true);
});

test('LINE とつながっていない患者さん・飛び込みには出さない', () => {
    const patient = { ...reservation().patient, line_linked: false };
    assert.equal(canTellByLine(reservation({ patient }), NOW), false);
    assert.equal(canTellByLine(reservation({ patient: null }), NOW), false);
});

test('決まっていない予約・却下・期限切れには出さない', () => {
    for (const status of ['PENDING', 'HOLD', 'CHANGE_REQUESTED', 'CANCEL_REQUESTED', 'REJECTED', 'EXPIRED']) {
        assert.equal(canTellByLine(reservation({ status }), NOW), false, status);
    }
});

test('時刻を過ぎた予約には出さない', () => {
    assert.equal(canTellByLine(reservation({ start_time: '2027-01-08T12:00:00+09:00' }), NOW), false);
    assert.equal(canTellByLine(reservation({ start_time: '2027-01-08T12:01:00+09:00' }), NOW), true);
});

test('編集の保存では、日時・分数・担当が変わったときだけ', () => {
    const before = reservation();
    assert.equal(slotChanged(before, reservation({ notes: '備考だけ' })), false);
    // 同じ時刻の書き方の違い（UTC と日本時間）は、変わったと数えない
    assert.equal(slotChanged(before, reservation({ start_time: '2027-01-08T06:00:00Z' })), false);
    assert.equal(slotChanged(before, reservation({ start_time: '2027-01-08T14:30:00+09:00' })), true);
    assert.equal(slotChanged(before, reservation({ end_time: '2027-01-08T15:30:00+09:00' })), true);
    assert.equal(slotChanged(before, reservation({ practitioner_id: 2 })), true);
});

test('変えた予約の帯は次の操作で入れ替え、取り消した予約の帯は残す', () => {
    const moved = { message: '予約を変更しました', reservation: reservation({ id: 1 }) };
    const cancelled = { message: 'キャンセルを承認しました', reservation: reservation({ id: 2, status: 'CANCELLED' }) };
    const movedNext = { message: '予約を変更しました', reservation: reservation({ id: 3 }) };
    assert.deepEqual(withNewDone([moved], cancelled), [cancelled]);
    assert.deepEqual(withNewDone([cancelled], movedNext), [cancelled, movedNext]);
    // 同じ予約の帯は1つだけ
    assert.deepEqual(withNewDone([cancelled], cancelled), [cancelled]);
});
