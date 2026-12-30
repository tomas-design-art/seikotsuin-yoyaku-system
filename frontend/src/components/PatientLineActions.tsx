import { useState } from 'react';
import type { AxiosResponse } from 'axios';
import type { Patient } from '../types';
import { stopLineAutopilot, resumeLineAutopilot, setLineReminder, unlinkLine } from '../api/client';
import { extractErrorMessage } from '../utils/errorUtils';

/** LINE の操作を出す人。止めたまま連携を外した人にも［動かす］を出す（止めは患者さんに付き、外しても残るため） */
export const hasLineActions = (p: Patient) => p.line_linked || p.line_autopilot_stopped;

interface PatientLineActionsProps {
  patient: Patient;
  onChanged: (patient: Patient) => void;
}

/** 患者さんごとの LINE の操作：前日のリマインドを送るか、自動の返事を止める・動かす、連携を外す */
export default function PatientLineActions({ patient, onChanged }: PatientLineActionsProps) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const stopped = patient.line_autopilot_stopped;

  const run = async (action: (id: number) => Promise<AxiosResponse<Patient>>) => {
    setBusy(true);
    setError(null);
    try {
      onChanged((await action(patient.id)).data);
    } catch (err) {
      setError(extractErrorMessage(err, 'LINEの操作に失敗しました'));
    } finally {
      setBusy(false);
    }
  };

  const handleUnlink = () => {
    const next = stopped
      ? '新しいLINEで登録してもらうときは、「自動の返事を動かす」も押してください。'
      : '新しいLINEで登録できるようになります。';
    const message = `「${patient.name}」さんのLINEの連携を外しますか？\nいまのLINEからの自動の受付は止まります。\n${next}`;
    if (window.confirm(message)) run(unlinkLine);
  };

  const buttonClass = 'px-2 py-1.5 border rounded text-xs bg-white hover:bg-gray-100 disabled:opacity-50';

  return (
    <div className="flex flex-wrap items-center gap-2">
      <span className="text-xs text-gray-500">LINE</span>
      {stopped && (
        <span className="px-2 py-0.5 rounded bg-red-100 text-red-700 text-xs font-medium">自動の返事を停止中</span>
      )}
      {!stopped && (
        <label className="flex items-center gap-1.5 px-2 py-1.5 text-xs cursor-pointer">
          <input
            type="checkbox"
            className="w-4 h-4"
            checked={patient.line_reminder_enabled}
            disabled={busy}
            onChange={(e) => {
              const enabled = e.target.checked;
              run((id) => setLineReminder(id, enabled));
            }}
          />
          予約の前日にリマインドを送る
        </label>
      )}
      <button
        type="button"
        disabled={busy}
        onClick={() => run(stopped ? resumeLineAutopilot : stopLineAutopilot)}
        className={buttonClass}
      >
        {stopped ? '自動の返事を動かす' : '自動の返事を止める'}
      </button>
      {patient.line_linked && (
        <button type="button" disabled={busy} onClick={handleUnlink} className={buttonClass}>
          LINEの連携を外す
        </button>
      )}
      {error && <span className="text-xs text-red-700">{error}</span>}
    </div>
  );
}
