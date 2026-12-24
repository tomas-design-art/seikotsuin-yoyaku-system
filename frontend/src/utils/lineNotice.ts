import type { Reservation } from '../types';

/** 動かした・取り消した予約と、画面に出す「できました」の文 */
export interface DoneReservation {
  message: string;
  reservation: Reservation;
}

/** ［LINEで知らせる］を出す予約：LINE とつながっている患者さんの、これからの、確定か取消の予約（決め手はサーバー） */
export const canTellByLine = (r: Reservation, now: Date = new Date()): boolean =>
  !!r.patient?.line_linked && ['CONFIRMED', 'CANCELLED'].includes(r.status) && new Date(r.start_time) > now;

/** 患者さんに知らせる変更（日時・分数・担当）があったか。備考・色・メニューだけの直しでは知らせない */
export const slotChanged = (before: Reservation, after: Reservation): boolean =>
  new Date(before.start_time).getTime() !== new Date(after.start_time).getTime() ||
  new Date(before.end_time).getTime() !== new Date(after.end_time).getTime() ||
  before.practitioner_id !== after.practitioner_id;

/**
 * 次の「できました」を足す。変えた予約の帯は入れ替える（あとから予約詳細で送れる）。
 * 取り消した予約は予約表から開き直せないので、送るか × を押すまで残す
 */
export const withNewDone = (list: DoneReservation[], next: DoneReservation): DoneReservation[] => [
  ...list.filter((d) => d.reservation.status === 'CANCELLED' && d.reservation.id !== next.reservation.id),
  next,
];
