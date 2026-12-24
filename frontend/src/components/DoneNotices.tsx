import { useState } from 'react';
import { CheckCircle, Send, X } from 'lucide-react';
import type { DoneReservation } from '../utils/lineNotice';
import LineNoticeDialog from './LineNoticeDialog';

interface DoneNoticesProps {
  items: DoneReservation[];
  onDismiss: (item: DoneReservation) => void;
}

/** LINE とつながっている患者さんの予約を動かした・取り消したあとの「できました」の帯。押さなければ何も送らない */
export default function DoneNotices({ items, onDismiss }: DoneNoticesProps) {
  const [telling, setTelling] = useState<DoneReservation | null>(null);

  return (
    <>
      <div className="fixed bottom-4 inset-x-4 z-40 flex flex-col items-center gap-2 pointer-events-none">
        {items.map((item) => (
          <div
            key={item.reservation.id}
            className="pointer-events-auto bg-green-500 text-white pl-4 pr-2 py-2 rounded-lg shadow-2xl flex max-[430px]:flex-wrap items-center gap-x-3 gap-y-1 max-w-full"
          >
            <CheckCircle size={20} className="shrink-0" />
            <span className="text-sm font-medium max-[430px]:basis-3/4">{item.reservation.patient?.name}さん {item.message}</span>
            <button
              type="button"
              onClick={() => setTelling(item)}
              className="flex items-center gap-1 px-3 py-1.5 bg-white text-green-700 text-sm font-medium rounded hover:bg-green-50 whitespace-nowrap"
            >
              <Send size={14} /> LINEで知らせる
            </button>
            <button type="button" onClick={() => onDismiss(item)} className="p-1.5 rounded hover:bg-green-600" title="閉じる">
              <X size={18} />
            </button>
          </div>
        ))}
      </div>
      {telling && (
        <LineNoticeDialog
          reservation={telling.reservation}
          onClose={() => setTelling(null)}
          onSent={() => { setTelling(null); onDismiss(telling); }}
        />
      )}
    </>
  );
}
