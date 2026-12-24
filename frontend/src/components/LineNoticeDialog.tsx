import { useCallback, useEffect, useState } from 'react';
import type { AxiosError } from 'axios';
import { CheckCircle, Send } from 'lucide-react';
import type { LineNoticeDraft, Reservation } from '../types';
import { getLineNotice, sendLineNotice } from '../api/client';
import { extractErrorMessage } from '../utils/errorUtils';

interface LineNoticeDialogProps {
  reservation: Reservation;
  onClose: () => void;
  onSent?: () => void;
}

/** 送る文を見せ、［送る］を押したときだけ患者さんの LINE に送る。文はサーバーが今の予約から作る */
export default function LineNoticeDialog({ reservation, onClose, onSent }: LineNoticeDialogProps) {
  const [draft, setDraft] = useState<LineNoticeDraft | null>(null);
  const [sending, setSending] = useState(false);
  const [sent, setSent] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const loadDraft = useCallback(async () => {
    try {
      setDraft((await getLineNotice(reservation.id)).data);
    } catch (err) {
      setDraft(null);
      setError(extractErrorMessage(err, '送る文を作れませんでした'));
    }
  }, [reservation.id]);

  useEffect(() => { void loadDraft(); }, [loadDraft]);

  const handleSend = async () => {
    if (!draft) return;
    setSending(true);
    setError(null);
    try {
      await sendLineNotice(reservation.id, { text: draft.text, patient_id: draft.patient_id });
      setSent(true);
      setTimeout(() => (onSent ?? onClose)(), 1500);
    } catch (err) {
      const status = (err as AxiosError).response?.status;
      // 返事が届かなかったときは、送れたか分からない。もう一度押しても、同じ文が2通届くことはない
      setError(status ? extractErrorMessage(err) : '通信が切れました。もう一度「送る」を押してください');
      if (status === 409) await loadDraft(); // 予約や患者さんが変わった・ほかの端末から送った
    } finally {
      setSending(false);
    }
  };

  const canSend = draft && !draft.already_sent_at;

  return (
    <div className="fixed inset-0 bg-black bg-opacity-40 flex items-center justify-center z-[75]">
      <div className="bg-white rounded-lg shadow-2xl p-5 w-full max-w-sm mx-4 text-gray-900">
        <p className="text-sm font-medium mb-3">{draft?.patient_name ?? reservation.patient?.name}さんのLINEに送る文</p>
        {!draft && !error && <p className="text-sm text-gray-500">読み込み中...</p>}
        {draft && <p className="p-3 bg-gray-50 border rounded text-sm whitespace-pre-wrap">{draft.text}</p>}
        {draft?.already_sent_at && !error && (
          <p className="mt-3 text-sm text-gray-600">
            この内容は、{new Date(draft.already_sent_at).toLocaleString('ja-JP', { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' })} に知らせてあります
          </p>
        )}
        {error && <div className="mt-3 p-3 bg-red-50 border border-red-200 rounded text-red-700 text-sm">{error}</div>}
        {sent ? (
          <p className="mt-4 flex items-center justify-end gap-1 text-sm font-medium text-green-700">
            <CheckCircle size={16} /> LINEで知らせました
          </p>
        ) : (
          <div className="flex gap-2 justify-end mt-4">
            <button
              type="button"
              onClick={onClose}
              disabled={sending}
              className="px-4 py-2 bg-gray-200 text-gray-700 text-sm rounded hover:bg-gray-300 disabled:opacity-50"
            >
              {canSend ? 'やめる' : '閉じる'}
            </button>
            {canSend && (
              <button
                type="button"
                onClick={handleSend}
                disabled={sending}
                className="flex items-center gap-1 px-4 py-2 bg-green-500 text-white text-sm rounded hover:bg-green-600 disabled:opacity-50"
              >
                <Send size={14} /> {sending ? '送っています...' : '送る'}
              </button>
            )}
          </div>
        )}
      </div>
    </div>
  );
}
