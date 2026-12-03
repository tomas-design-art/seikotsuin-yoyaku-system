# 開発エラー台帳

## 2026-09-04: ホストPowerShellでpytestを直接実行できない

- 症状: `pytest` がコマンドとして認識されない。
- 原因: Pythonテスト環境はホストではなくDockerバックエンド側にある。
- 手順: このリポジトリのbackendテストはCompose定義を確認し、`docker compose run --rm backend pytest ...` で実行する。
- 状態: L2（誤った復旧手順を追試で修正。以後、空のpackage importを全モデル登録とみなさない）

## 2026-09-04: backend全体テストの既知4失敗

- 症状: 全体テストは `4 failed / 401 passed`。失敗は `test_daily_report` 1件、`test_integration` 1件、`test_patients` 2件。
- 原因: SQLiteがPostgreSQL専用JSONBを生成できない既存のテスト分離問題と、既存AsyncMockのcoroutine取り扱い。
- 判定: 変更前の `main` と同じ4テストが同じ原因で失敗する。LINE対象テストは `137 passed`。
- 最新確認: LINE inbox段階導入後は `4 failed / 411 passed`、LINE対象は `145 passed`。失敗名は同一。
- 手順: LINE変更の回帰判定では、上記4件以外の失敗増加がないことを比較する。
- 状態: 既知ベースライン（今回の変更対象外）

## 2026-09-04: `python -c` で複数行async関数がSyntaxError

- 症状: PowerShellから`python -c`へセミコロン後の`async def`と文字列`\n`を渡すと構文エラーになる。
- 原因: compound statementはセミコロン後に置けず、PowerShell文字列内の`\n`もPythonコードの改行にならない。
- 手順: 複数行の実行確認はPowerShellのhere-stringを`docker compose run --rm -T backend python -`へ標準入力する。
- 状態: L1（初回記録）

## 2026-09-04: 部分importしたDBスニペットでSQLAlchemy mapper未登録

- 症状: `app.api.line`だけをimportしてORMクエリを実行すると、`ReservationColor`を解決できず`InvalidRequestError`になる。
- 原因: 通常のFastAPI起動時に行われる全モデルimportを通さず、SQLAlchemy mapper registryが不完全な状態でクエリをコンパイルした。
- 追試: `app.models.__init__`は空なので、`import app.models`だけでは登録されない。
- 手順: DBスニペットは参照する関連モデル（例: `patient`, `practitioner`, `reservation_color`, `reservation_series`）を明示importするか、全モデルを読み込む実API経路で検証する。
- 状態: L1（初回記録）

## 2026-09-04: 共有ターミナルのcwd変化で`git -C ..`がリポジトリ外を参照

- 症状: ターミナルが既にリポジトリルートへ移動していたため、`git -C .. diff`が親フォルダを参照して`Not a git repository`になった。
- 原因: 前回コマンドのcwdが維持される共有ターミナルで、`..`をbackend基準だと仮定した。
- 手順: Git操作前に`$repo = git rev-parse --show-toplevel`でルートを取得し、以後は`git -C $repo ...`を使う。
- 状態: L2（相対cwd前提の再発。以後ルートをコマンドで確定する）

## 2026-09-04: デプロイ前の`DATABASE_URL`がローカル接続だった

- 症状: URLは設定済みだが`IsLocal=True`で、本番のautopilot対象者件数確認に使用できなかった。
- 追加エラー: psqlは`ssl`クエリパラメータを受け付けず、`ssl=disable`が残ると`invalid URI query parameter`になる。
- 手順: DB操作前に接続先を値非表示でlocal/Render判定する。psqlではasyncpgスキームを変換し、`ssl=require|disable`も`sslmode=require|disable`へ変換する。
- 状態: push前で停止。本番影響なし。

## 2026-09-04: PowerShellの`foreach`直後のpipeでParserError

- 症状: 1行内の`foreach (...) { ... } | Format-Table`で`An empty pipe element is not allowed`になった。
- 原因: 文としての`foreach`出力をそのまま同一構文のpipelineへ接続した。
- 手順: 結果を`$rows = @(...foreach...)`へ格納してから`$rows | Format-Table`する。
- 状態: L1（初回記録）

## 2026-09-04: 確認待ち中の「はい」が「相槌」と判定され無言で捨てられた

- 症状: 予約確定→キャンセル対象をpostbackで選択→「はい」で、取消が実行されず返信も無し。イベントは `done/attempts=1/エラー無し`。会話状態は `autopilot_cancel_confirm` のまま残った。
- 原因: `api/line.py` の「予約確定直後の感謝・締めには返信しない」ショートカットが、**確認待ちモードでも発火**した。直前の確定で `recent_completed_booking` が残っており、Geminiが「はい」を `reply_action=no_reply / intent=other / has_reservation_intent=false` と判定 → `clear_recent_completed_booking()` して無言 `return`。取消分岐まで到達しなかった。
- 特定方法: 本番DBの `line_user_states.context_data` から `recent_completed_booking` が消えていた。このキーを消すコードは本番経路に1箇所（`clear_recent_completed_booking`）しかない。
- 手順: 会話の近道（no_reply・自動確定・自動スキップ）を足すときは、**確認待ちモードを必ず除外する**。`current_mode not in _AUTOPILOT_BOOKING_MODES` を条件に入れる。
- 状態: L3（回帰テスト `test_cancel_confirmation_survives_recent_booking_no_reply_shortcut` で固定）

## 2026-09-04: 8秒重複判定のプロセス内stateがテスト間で漏れる

- 症状: 新テスト追加だけで、無関係な既存テスト `test_autopilot_cancel_failure_replies_and_keeps_confirmation_active` が落ちた。単体では通る。
- 原因: `line_debounce._RECENT_MESSAGES` はモジュールレベルのdictで、`(user_id, 本文)` を8秒保持する。同じ `U-autopilot` + `はい` を使うテストが8秒以内に走ると、後のテストが黙殺される。
- 手順: LINEのテストは **user_id をテストごとに変える**。同じIDと同じ本文を共有しない。
- 状態: L1（初回記録。dedup自体を撤去できたらこの項目は消す）

## 2026-09-08: 確認の「はい」判定が部分一致で、別の希望を述べた返事で実行していた

- 症状: 枠確認中に「15時でお願いします」と打つと、提示済みの **14:00 で予約が確定**した。「16時に変更でお願いします」も同じ。取消・変更の確認でも同型。
- 原因: `_is_affirmative` が bool で「わからない」を表現できず、マーカーの部分一致で判定していた（`"お願い"` が肯定語）。実測で `"ありがとうございます！よろしくお願いします"` も肯定。解析側の `_rule_polarity` にも `お願いします` が入っているため、**polarity を見るだけでは止まらない**。
- 手順: 確認の判定は `app/services/confirmation.py` の `read_answer`（YES/NO/UNCLEAR）を通す。**`looks_affirmative` を単独で使わない。** 判定順（ボタン→否定→別の希望→肯定→UNCLEAR）は仕様なので入れ替えない。マーカーから語を削るのは直し方として誤り。
- 状態: L3（`tests/test_confirmation.py` と `test_a_new_time_during_the_*_does_not_*` で固定）

## 2026-09-08: 予約直前の「検算」が自分自身を比べていた

- 症状: 事故 #2572 の再発防止として入れた `matches_slot` が、引数4つとも `picked` 由来で常に一致。防ぎたい食い違いを原理的に検出できなかった。単体テストは独立した引数を渡していたので緑だった。
- 手順: 検算は**必ず別の経路から取り直した値**と突き合わせる。同じ dict の別表現を比べない。選択には `offered_slots.picked_record` で出どころ（offer_id / index）を付け、`verify_pick` で提示を引き直して照合する。
- 補足: **関数が正しくても呼び方が誤っていることがある。** 単体テストが緑なことは、その呼び出し方を何も保証しない。
- 状態: L3（`test_booking_stops_when_the_offer_changed_between_choosing_and_confirming` で固定）

## 2026-09-08: 候補0件のとき覚え書きを [] で上書きし、再検索への逃げ道を塞いでいた

- 症状: 日付だけ受けて候補が0件だったとき、`merge_user_draft` が `if candidates:` の**外**にあり `autopilot_offered_slots: []` を書いていた。これが落ちると「候補提示済み」フラグが消え、枠確認中に「もっと早く」と言われても再検索へ逃がせない（唯一の道）。
- 手順: draft の `merge_user_draft` は「実際にその状態になったとき」だけ呼ぶ。`merge_user_draft` は `None`/`""` を無視するが **`[]` と `{}` は書き込む**。空で上書きするつもりが無いなら、呼ぶ位置を条件の内側へ。
- 状態: L1

## 2026-09-08（未修正）: 「1時間30分」が 30分 と解釈される

- 症状: `_extract_duration_minutes("1時間30分でお願いします")` が **30** を返す。`_STATED_DURATION` のルックビハインド `(?<![時:：\d])` が「間」を弾かないため。「1時間」単独は `None`（安全側）。
- 影響: `parsed["duration_minutes"]` が取れないとき（Gemini 障害時の正規表現フォールバック）だけ通る経路。希望より短い枠で候補が組まれる。
- 状態: **未修正。** 「N時間M分」「N時間半」を先に拾う分岐が要る。着手時は `_extract_duration_minutes("1時間半で") == 90` も併せて固定すること。

## 2026-09-08: 複数LINE workerが同じイベントと会話を並列処理した

- 症状: 患者への同一返信が2通ずつ届き、キャンセル確認へ「はい」と答えても同じ確認が繰り返された。Renderログでは受信直後に `LINE reply failed: 400 Invalid reply token`、続いて `LINE push fallback sent (reason=reply_api_failed)` が発生。APSchedulerの同一実行時刻にも重複したログがあった。
- 原因: `claim_pending_events()` がpending行をロックせずSELECTしてからprocessingへ更新していた。`_LINE_EVENT_WORKER_LOCK` とAPSchedulerの `max_instances=1` はプロセス内でしか効かず、複数プロセス・コンテナのschedulerが同じDB行を同時にclaimできた。片方がreply tokenを使った後、もう片方が同じtokenで400となり、同文をpushした。別イベントも並列処理されるため、同一患者の会話状態とキャンセル手順の順序保証も失われた。
- 修正: claim SELECTへ `FOR UPDATE SKIP LOCKED` を追加。同一患者の古いpending/processingイベントが残る間は後続をclaimしない `NOT EXISTS` 条件も追加した。異なる行を同時にclaimする競合は、claimトランザクション内だけの患者単位advisory lockで原子化する。長時間のworker lockは接続だけ切れた際に排他を失うため採用しない。上限到達のprocessing行はstaleになるまで障壁にし、その後failedへ終端化して後続を解放する。
- 検証: `tests/test_line_inbox.py` で同一行の競合、同一患者の通常順序、古いイベントの遅着、同値/NULL timestamp、5回目処理中の停止復旧を実PostgreSQLで確認済み（7件成功）。LINE関連340件成功。backend全体は619件成功・既知4件失敗で、新規失敗なし。
- 鉄則: **会話キューの直列性をプロセス内ロックだけで保証しない。** DB行claimを原子的にし、同一患者の先行イベントをDB条件で障壁にする。
- 状態: L3（行ロック・短時間の患者claim lock・先行イベント障壁・実DB回帰テストで固定）

## 2026-09-08: 実DBロックテストが全体実行時だけ別イベントループで失敗

- 症状: `test_only_one_process_can_hold_the_line_worker_lease` は単独成功したが、全体スイートでは `Future attached to a different loop` で失敗した。
- 原因: モジュール共有のAsyncEngineが、先に実行された別イベントループのasyncpg接続をpoolに保持していた。テストがそのEngineを直接再利用したため、pytestの現在ループと接続のループが食い違った。
- 修正: `app.database.engine.url` から実DBテスト専用のAsyncEngineを `NullPool` で作る。ランダム名の専用schema内にキューテーブルを作り、テスト終了時にschemaごと削除する。アプリ共有Engineのpoolと開発DBの既存LINEイベントは使わない。
- 手順: 複数イベントループを作る全体スイートでasyncpgを実測するテストは、アプリ共有Engineのpoolを再利用しない。
- 状態: L1

## 2026-09-08: キューテストが削除済みのEngine参照で失敗

- 症状: `test_line_inbox.py` の実DBテスト2件が `module 'app.services.line_inbox' has no attribute 'engine'` で失敗した。
- 原因: advisory lock撤去で `line_inbox` からEngine importも削除したが、テストの接続URL取得元を直していなかった。
- 修正: Engineの所有元 `app.database.engine` をテストから明示参照する。
- 状態: L1

## 2026-09-08: 遅着した古いLINEイベントがprocessing障壁をすり抜けた

- 症状: 未commit中の患者単位claim lockでは競合を止められたが、先にclaimした新しいイベントをcommitした後、遅着した古いイベントがclaimされた。
- 原因: 先行障壁が「候補より古いpending/processing」だけを見ており、候補より新しいtimestampのprocessing行を見ていなかった。
- 修正: 同一患者の別processing行はtimestamp順に関係なく後続claimの障壁にする。短時間claim lockは未commit同士の競合防止として併用する。
- 併発: 復旧テストに `sqlalchemy.select` のimport漏れがあり `NameError`。テスト側へ明示importした。
- 状態: L3（遅着イベント実DBテストで固定）

## 2026-09-16: 会話状態の入れ子の更新が DB に保存されていなかった（2026-08-15 から）

- 症状: 「いつも当院をご利用いただきありがとうございます。」が毎回付く。プロンプトの「挨拶は繰り返さない」も、9/8 に入れた「2通目以降は挨拶を削る」も効かない。
- 原因: `line_state._normalize_context` が `dict(context_data)` の浅いコピーだった。`context_data` は素の JSONB 列なので、SQLAlchemy は「代入された値が前の値と == で等しいか」で変更を判定する。入れ子のリスト/dict は読み込んだ値と共有されたままなので、`append_conversation_history` の append や `update_request` の update が読み込んだ値そのものを書き換え、代入しても新旧が等しくなり UPDATE が出ない。本物の PostgreSQL（asyncpg・JSONB）で確認: 会話履歴に assistant が1件も残らない／依頼の status・alternatives が残らない。直後に別の書き込みが続いても残らない。
- なぜ気づけなかったか: 既存テストは DB を `AsyncMock`、状態を `SimpleNamespace` で代用しており、SQLAlchemy の変更検出を通らない。
- 修正: `_normalize_context` を `copy.deepcopy` にした。
- 手順: **JSONB 列の入れ子を書き換える処理のテストは、本物の DB で「別セッションで読み直して残っているか」を見る。**モックでは緑になる。
- 状態: L3（`tests/test_line_state_persistence.py`。浅いコピーへ戻すと本命4件が落ちることを確認済み）

## 2026-09-16: 履歴が保存されるようになったことで表に出た3件

- **確定文の書き戻し**: 確定の分岐は `clear_user_draft` → `_compose_autopilot_reply("confirmed")` の順。返信が保存されるようになると、消した直後の履歴へ「ご予約を確定しました 9/10 14:00」が入り、次の会話の解析へ持ち込まれる。会話を終える5場面（confirmed / cancel_done / change_done / cancel_aborted / change_aborted）は履歴に書かない。L3。
- **挨拶の削りすぎ**: 旧正規表現は「いつも」から最初の「ありがとうございます」までを何でも削っていたので、「いつもの 全身・60分・時田でよろしいですか？ご連絡ありがとうございます。\nはい / いいえ」が「はい / いいえ」だけになった。挨拶の語（当院・ご利用・ご来院・お世話）必須・文の区切りをまたがない・20文字上限にした。骨格経路では削った後に `rejects()` をもう一度かけ、欠けたら削らずに送る。L3。
- **繰り返し検出の誤爆**: `_has_repeated_reply_opening`（先頭24文字が前回と同じなら作り直し→定型文＋院長通知）は履歴が無く一度も動いていなかった。挨拶は正規化後23文字なので、挨拶付き同士が「繰り返し」扱いになる。比較前に両方から挨拶を外す。L3。
- 鉄則: **壊れていた保存を直すと、「保存されないこと」を前提に動いていた箇所が一斉に動き出す。**直す前に、その値を読む箇所を全部洗う。

## 2026-09-16: 手元の PostgreSQL（Windows サービス）が接続を切り、実DBテストが落ちる

- 症状: `tests/test_line_inbox.py` と `tests/test_line_state_persistence.py` が `ConnectionResetError: [WinError 64]` で落ちる（手元の `DATABASE_URL` は localhost:5432）。
- 手順: 使い捨てのコンテナに向けて回す。
  `docker run -d --rm --name yoyaku-test-pg -e POSTGRES_PASSWORD=probe -e POSTGRES_DB=probe -p 127.0.0.1:55432:5432 postgres:15`
  `DATABASE_URL="postgresql+asyncpg://postgres:probe@127.0.0.1:55432/probe?ssl=disable" pytest -q tests`
  起動直後は初期化で一度再起動するので、`select 1` が安定して通るまで待つ。この条件で 636 passed / 既知4 failed。
- 状態: L1（手元の PostgreSQL サービスの原因は未調査）

## 2026-09-16: 確認の「はい」が直前のメッセージと合成され、3回押しても効かなかった

- 症状: 「やっぱりキャンセルしたい」→[はい] で、同じキャンセル確認が3回返り、4回目でようやく実行された（実機 1:05〜1:06）。
- 原因: `line_debounce.merge_debounced_message` が10秒以内の連続メッセージを1本に繋げる。`_should_merge` は「直前に予約の意図があれば繋げる」判定なので、確認への「はい」も直前の「やっぱりキャンセルしたい」に繋がり、本文が `やっぱりキャンセルしたい\nはい` になっていた。確認の答えは `confirmation.read_answer` の判定順1「本文がちょうど はい／いいえ」で読むので、合成された本文はボタンの答えとして読めない。さらに会話履歴が保存されるようになったことで解析が文脈から日時を拾うようになり、判定順3「別の希望を述べている」に当たって UNCLEAR になった（だから毎回ではなく、拾った回だけ失敗する）。10秒の合成が切れた回だけ「はい」単独になり実行された。
- 修正: (1) はい/いいえ だけの返事は合成しない（`_BARE_YES_NO`）。(2) 確認待ちのモード（`_CONFIRM_FORM_MODES` の5つ）では合成そのものを行わず、バッファを捨てる。分割送信の合成は従来どおり残す。
- 手順: **本文の見た目で判定する処理を足すときは、その本文が途中で作り変えられていないかを先に確認する。**この合成は `_handle_text_message` の入口で本文を差し替えている。
- 状態: L3（`test_a_bare_yes_or_no_is_never_merged_into_the_previous_message` ほか3件。両方の層を無効化すると落ちることを確認済み）

## 2026-09-16: 会話の記録を直したら、AIが自分の過去の返事を読んで会話の進行を決め始めた

- 症状（実機 9:35〜9:37）: 「時田先生の空いているお時間は？」→「時田はあいにく予約がいっぱい」、「午後も？」→「午後も含め時田の枠はすべて埋まって」、「時田先生で、今日の午後2時頃！」→「本日午後の時田の枠は満席」。予約ボード上は時田の午後は空いていた。「今日できますか？」には候補を出さず「2026/09/16ですね…お時間は？」と聞き返した。
- 原因（構造）: 「解析AIに会話履歴を渡す」（8/18）と「AIが決めた返信目的 conversation_goal を状況より優先」（8/24）は、会話の記録が壊れていた期間（8/15〜9/16）に入っており、**本番では一度も本物の履歴を受け取らないまま調整されていた**。9/16 の `8f9ac3a` で記録を直した途端、AIが自分の誤った返事を読み、それに合わせて以後の返事を決めた。Claude Code は「日付を引きずるか」しか確認せず、AIが会話の進行を決める側に回ることを見落とした。
- 原因（事実集め・8/18 からの既存バグ）: 空きの質問は名指しの担当を渡さず、全員から朝の早い順に3件だけ取っていたので、時田の枠がAIに渡らなかった。解析AIの date が非ISOだと候補探しを黙って飛ばしていた。
- 修正: 返信AIにも解析AIにも会話履歴を渡さず、記録もしない（9/16 以前に本番で動いていた条件に戻す）。挨拶の1日1回はコードの `last_greeted_on` で判定するので履歴は不要。空きの質問で名指しの担当の枠を探し、その担当が出勤か・空きがあるかをコードが数えて渡す。新規予約の候補と空きの質問は、いつもの担当の枠を先頭に（変更の交渉は時刻順のまま）。date は読める形なら YYYY-MM-DD に揃え、**読めない値は捨てない**（捨てると確認の「はい、20日の方で」がはいと読まれ、取消まで進む。レビューで検出）。
- 鉄則: **壊れていた入力を直すときは、その入力を「受け取るはずだった側」が、壊れていた間に何を前提に作られたかを先に洗う。**AIへの入力が増える変更は、AIに判断を任せる経路を増やす変更として扱う。
- 状態: L3（`test_the_parser_is_not_given_the_conversation_history`、`test_the_reply_ai_is_not_given_the_conversation_history`、`test_an_availability_question_searches_the_named_practitioners_slots`、`test_an_unreadable_date_in_a_confirmation_reply_is_still_a_different_wish` ほか。変更前のコードで新しいテストが落ちることを確認済み）

## 2026-09-17: RPA 用の一覧が「メニューなし・色つき」の予約1件で 500 になり、サロンボードへの転記が止まった

- 症状: `GET /api/hotpepper/pending-sync`・`reconcile-queue` が 500。院の RPA は「転記元 pending-sync 取得失敗: HTTP 500」で毎分失敗し、ブラウザも開かない。9/17 12:01 以降の予約（当日 18:30 を含む）が未転記。9/10 16:29〜19:57・9/14 09:54〜13:15 も同じ途切れ方。
- 原因: 3つの一覧（pending-sync / reservations-by-date / reconcile-queue）が `Reservation.color` を先読みしていなかった。`build_reservation_response` が色を読むと、非同期セッションでは遅延読み込み → `MissingGreenlet`。一覧に同じ色を持つメニューの予約があると `Menu.color`（lazy="joined"）で色がセッションに載って落ちないため、落ちたり直ったりした。引き金は 9/16 登録の「メニューなし・色1」の電話予約（2679）。コード自体は 2026-04 から。
- 見落とした理由: 既存テスト（test_hotpepper_api_endpoints.py）は DB を AsyncMock にしていて遅延読み込みを通らない。**`rpa_call_logs` は、エンドポイントが例外で落ちた 500 を記録しない**（BaseHTTPMiddleware で call_next が例外を投げ、記録の前に抜ける）。そのため「RPA が来ていない」と誤読した。
- 手順: 3つの一覧は `_response_load_options()` で色まで先読みする。`build_reservation_response` に渡す予約は、読む関連（patient / practitioner / menu / color）を全部先読みする。RPA の不調調査で `rpa_call_logs` に行が無いときは「来ていない」と「落ちて記録されなかった」の両方を疑い、エンドポイントを直接叩いてステータスを見る。
- 状態: L3（本物の PostgreSQL で「色つき・メニューなし」を再現する tests/test_hotpepper_rpa_queues_real_db.py。修正前に3件とも MissingGreenlet で落ちることを確認）。再発に備え、一覧は1件ずつ作り、作れない予約だけ飛ばして残りは渡す（飛ばした予約は /health の unlistable_pending に出る）。例外で落ちた回も rpa_call_logs に status 500・`_error` 付きで残す。どちらも修正前のコードで落ちるテストで固定。

## 2026-09-17: 先読みの設定をモジュールの読み込み時に作り、アプリの起動で mapper 初期化が落ちた（2回目）

- 症状: `selectinload(Reservation.color)` を hotpepper.py のモジュール定数にしたら、テスト収集で `ReservationColor failed to locate a name`。本番なら起動しない。
- 原因: 2026-09-04 の「部分 import で mapper 未登録」と同じ型。`selectinload(関連)` は作った時点で mapper の初期化を走らせる。ルーターの import 時点では ReservationColor がまだ登録されていない。
- 手順: `selectinload` などの関連を参照するオプションは、モジュール定数にせず関数の中で作る（クエリ実行時に作る）。
- 状態: L3（`import app.main` するテストの収集で必ず落ちる。今回もそれで検出）。2回目のため記録を残す。

## 2026-09-17: Alembic のリビジョン ID が 32 文字を超えかけた

- 症状: `029_reservation_hotpepper_sync_round`（36文字）で migration を作った。`alembic_version.version_num` は VARCHAR(32) なので、本番の起動時 `alembic upgrade head` で書き込みに失敗するところだった（push 前に気づいた）。
- 手順: revision は 32 文字以内にする（既存の最長は 32 文字の `009_add_middle_name_reading_mode`）。新しい migration は空の DB で `alembic upgrade head` を通してから push する。
- 状態: L1（初回記録）

## 2026-10-06: requirements の版を固定したときに踏んだもの

- **日本語コメントで pip が落ちる**: pip 24.0（手元・本番と同じ版）は requirements を、先頭2行に文字コードの宣言が無いと OS の既定（日本語 Windows では cp932）で読む。UTF-8 の日本語コメントで `UnicodeDecodeError` になった（pip の `auto_decode` で再現）。手順: `requirements*.txt` の1行目の `# -*- coding: utf-8 -*-` を消さない。L1。
- **uvloop が Windows に入らない**: 本番（Linux）の `pip freeze` をそのまま写すと、手元で `uvloop does not support Windows at the moment` で止まる。手順: 本番の freeze から写すときは、OS で入る・入らないが分かれるもの（uvloop・tzdata・colorama）に、その依存元（uvicorn・tzlocal・pytest）と同じ条件（marker）を付け、Windows の新しい venv でも入れて確かめる。L1。
- **手元の backend/.venv が requirements と食い違っていた**: bcrypt が 5.0.0（固定は 4.0.1）で、passlib 1.7.4 のハッシュ作成が `ValueError: password cannot be longer than 72 bytes` で落ちる。手順: 手元の venv は `pip install -r requirements-dev.txt` で作り直す。状態: 対応済み（2026-10-06 に手元の venv を requirements-dev.txt で入れ直し、bcrypt 4.0.1・pip check 問題なし・テスト全件通過）。
- **使い捨ての PostgreSQL の 55432 番が別の作業で使用中だった**: 動いている `yoyaku-test-pg` は止めずに、別の名前・ポート（例: `yoyaku-pin-pg`・55433）で立てる。
- 版の固定漏れ（`>=` などで書く）と依存の書き漏れは CI で止める（固定の検査・`pip install --no-deps` → `pip check`）。わざと壊して落ちることを確認済み。L3。

## 2026-10-07: ボタンを押したときに、前の1通の閉じたセッションで会話状態を書いて止まった（デッドロック）

- 症状: 本物の PostgreSQL で「メッセージ → ボタン」を同じタスクで続けて流すと、ボタンの処理が永久に止まった（テストが5分でも終わらない）。
- 原因: 返信を作る処理（`_compose_autopilot_reply`・挨拶の判定 `_apply_daily_greeting`）は、セッションと相手を contextvar（`_AUTOPILOT_DB_CONTEXT` / `_AUTOPILOT_USER_CONTEXT`）から読む。これは `_handle_text_message` が入れるだけで、**戻していなかった**。ボタン（postback）の処理はこれを入れないので、前の1通の閉じたセッションが残る。そのセッションで `get_user_state` が会話状態（最終活動時刻）を書くと、いまのセッションが握っている同じ行の鍵を待ち、いまのセッションはその待ちが終わるまで commit できない＝互いに待って止まる。
- 本番への影響: Webhook の旧経路は1リクエスト＝1タスクなので起きにくいが、**受信キュー（`process_pending_line_events`）は1つのタスクで続けて処理する**ので、同じ患者の「メッセージ → ボタン」が同じ回に入ると、ワーカーが止まり以後のLINEが処理されなくなる。
- 見落とした理由: 既存のテストは1通ごとに偽のDBで流していて、2通を同じタスクで続けて流すテストが無かった。
- 手順: `_dispatch_line_event` で1通ごとに contextvar を入れ直し、最後に戻す。contextvar で何かを渡すときは、入れる場所と戻す場所を同じ関数に置く。
- 状態: L3（tests/test_line_change_cancel_real_db.py のボタンを押す2件。修正前は止まることを確認）。

## 2026-10-07: テストの日付が祝日（スポーツの日）で、院が休診扱いになり候補が出なかった

- 症状: 「今日から5日後」で作ったテストが、空いているはずの枠を「空きなし」と判定した。
- 原因: 2026-10-12 がスポーツの日。祝日は営業時間の判定で休診になる（平日祝の行が無い限り）。
- 手順: 本物の DB で日付を使うテストは、祝日を避けた日を使う（tests/test_line_change_cancel_real_db.py の `_day()` は `holidays.Japan()` で祝日を飛ばす）。
- 状態: L1（初回）。

## 2026-10-07: 時間を選べるメニューの登録値（刻み・最小値）を施術時間に入れていた

- 症状: マッスルセラピー（本番の登録値10分）を名前で選ぶと、10分刻みの候補が出て、「はい」で確定直前の検算（下限20分）に落ち「候補枠が直前に埋まりました」と返した。日時まで言われた即時確定の経路では、検算の `ValueError` を `except HTTPException` が受けず、処理ごと止まった。
- 原因: `menus.duration_minutes` は固定メニューでは施術時間、可変メニューでは刻み・最小値と、意味が2つある。`_merge_autopilot_slots` はどちらも施術時間として使っていた（2026-08-18 に「可変では刻み」と記録していたのに、メニュー名を読む経路が増えた 10/7 まで当たる人が少なかった）。
- 手順: `menu.duration_minutes` を施術時間として使う前に、`is_duration_variable` を見る。可変なら施術時間の出どころ（本人・初回・同じメニューのいつもの／前回）を探し、無ければ聞く（正解 C8）。
- 状態: L3（tests/test_line_menu_real_db.py の C8 の12件。修正前はすべて失敗）。

## 2026-10-07: 偽の merge_user_draft（引数を決め打ちした lambda）が、新しいキーワード引数で TypeError

- 症状: `merge_user_draft` に `drop=` を足したら、test_line_ai_secretary.py の7件が `<lambda>() got an unexpected keyword argument 'drop'` で落ちた。
- 原因: 偽の部品が `lambda db, uid, update: update` と引数を決め打ちしていた（本物の仕様の食い違いではなく、検証台の不備）。
- 手順: 偽の部品は `**_k` を受ける形で書く。検証台の不備は検証台で直し、本体の設計（引数を渡さない等）を変えない。
- 状態: L1（初回）。

## 2026-10-07: メニューのボタンの答えが、AIの読み方で質問・人への引き継ぎへ回った

- 症状: 本番の実機で［相談したい］を押すと、予約の処理に入らずに引き継ぎになった（やり直しの案内／お電話の案内）。
- 原因: ボタンの答えを文字（「相談したい」）にして通常の処理へ渡しており、AIの読み取り（`intent: question`・`needs_human: true`）で行き先が決まっていた。はい／いいえ のボタンは AI の「やめるか」の判定からは外していたが、意図の読み取りからは外していなかった。
- 手順: ボタンの答えを文字にして通常の処理へ渡すときは、行き先を決める読み取り（intent・needs_human）をボタンの意味で上書きする。
- 状態: L3（tests/test_line_change_buttons_real_db.py の `test_a_menu_button_is_a_booking_answer_even_if_the_ai_reads_it_as_a_question`）。

## 2026-10-07: 文面を整えるAIが、骨格に無い予約の作り話を書き足して送った

- 症状: 「理解できなかった場合、お手数ですが最初からやり直してください。」の前に「ご予約内容の確認です。日付：2024年5月20日／時刻：10:00／担当者：佐藤／メニュー：全身調整コース／施術時間：60分」と書いて送った（院に無い担当・メニュー・過去の日付）。
- 原因: 骨格の検査（ReplyPlan.rejects）は「決まった語が残っているか」「完了・別日などの言い方」しか見ておらず、事実の書き足しを止められなかった。
- 手順: 整えた文に骨格に無い数字があれば捨てて骨格を送る（ReplyPlan.rejects）。数字の無い作り話（名前だけ等）はこの検査では止まらないので、残る穴として扱う。
- 状態: L3（tests/test_reply_plan.py）。

## 2026-10-07: テスト用DBを止めたまま流し、接続エラーを「直す前に失敗した」と読んだ

- 症状: 直す前のテストが「3 failed」になったのを、失敗を確かめたつもりでいた。実際は使い捨ての PostgreSQL を前の作業の終わりに止めていて、`ConnectionRefusedError` で落ちていた。直した後に同じエラーが出て気づいた。
- 手順: 「直す前に失敗する」を確かめるときは、件数だけでなく**失敗の理由（AssertionError の中身）**まで見る。DB を使うテストの前に `docker start yoyaku-test-pg` と `pg_isready` を必ず通す。
- 状態: L1（初回）。

## 2026-10-08: 施術時間だけの変更（F6）を入れたとき、「30分遅らせたい」の30分を施術時間と読む作りにした

- 症状: 「30分遅らせたい」（I4 では開始を30分ずらす）が、施術時間を30分にする変更として確認に進む作りだった（16:30〜17:30 → 16:30〜17:00）。PR #4 で本番に入った後、10/8 に「半分に」を直す前に気づいた（実機で起きる前）。
- 原因: 本文の「N分」を施術時間として読む関数（`_extract_duration_minutes`）を、変更の文にもそのまま使った。この関数は「N分前・N分後」しか除いておらず、「遅らせ・早め」を見ていなかった。既にある決めごと（I4）と突き合わせずに新しい読み方を足した。
- 手順: 新しく文から値を読む処理を足したら、正解の一覧の**同じ言葉が出てくる行**（「30分」なら I4 の遅刻・ずらす話）を検索して、別の意味で読まれないかを確かめる。ずらす量はコード（`_shift_request_minutes`）で先に取り、施術時間として読まない。
- 状態: L3（tests/test_line_change_buttons_real_db.py の `test_shifting_by_minutes_moves_the_start_and_keeps_the_length`）。

## 2026-10-08: 挨拶を1日1回にする処理が「お疲れ様です。」で始まる返信を挨拶と数えなかった

- 症状: 返信のたびに「お疲れ様です。」（と、その後ろの「いつも当院を…」）が付いた（10/7 23:21 の実機）。
- 原因: 挨拶の判定（`_OPENING_GREETING`）は、文の頭が「いつも当院を…」「お世話になって…」「平素より…」のときだけ一致していた。頭に「お疲れ様です。」が付くと、後ろの「いつも当院を…」も含めて挨拶と見なかった。
- 手順: 挨拶の種類を足すときは、頭に挨拶が2つ以上並んだ形もテストに入れる。
- 状態: L3（tests/test_line_composer.py）。

## 2026-10-08: ボタンで選んだメニュー（相談したい）が、AIの読み取りの いつもの で上書きされた

- 症状: ［相談したい］のあと「今日の夕方以降で」と送ると、箱のメニューがマッスルセラピー（登録の いつもの）になり、相談したい が消えた（10/8 1:13 の実機）。
- 原因: AIが本文に無いメニュー（いつもの）を読み取りに入れ、`_merge_autopilot_slots` はそれを「本人がメニューを言った」として扱っていた。C13 の守り（いつもの と同じなら使わない）は「いつものでよろしいですか」の場面だけにあった。
- 手順: ボタンで選んだ値は、本文にその値の言葉がそのまま書かれたときだけ上書きする。AIの読み取りは、本人の言葉ではなく文脈から補われることがある前提で扱う。
- 状態: L3（tests/test_line_change_buttons_real_db.py の `test_a_menu_the_ai_reads_from_the_context_does_not_replace_the_chosen_button`）。

## 2026-10-13: 「変更」とだけ送ると、新しい予約のメニューを聞いた

- 症状: 10/8 8:50 の実機で「変更」→ ご希望のメニューを教えて（新しい予約）。
- 原因: `_is_booking_or_change_menu_trigger` が「予約」「変更」「予約/変更」を全部リッチメニューの合図として新しい予約の入口へ回していた（F3 に反する）。リッチメニューの「予約/変更」も、予約がある人に変更の道が無かった。
- 手順: 入口の合図を足すときは、正解の一覧の同じ言葉の行（「変更」なら F3）と突き合わせる。
- 状態: L3（tests/test_line_change_buttons_real_db.py の `test_the_word_henkou_alone_starts_a_change` ほか）。

## 2026-10-13: コードの説明文の「（正解 D8）」を、正解の一覧の D8 の中身と取り違えて説明した

- 症状: オーナーに「変更の候補は新しい予約と同じ形で出す、という決めごと（D8）がある」と書いたが、正解の一覧の D8 は「案内した枠と予約が一致する」だった。すぐ訂正した。
- 原因: コードの説明文（「変更先の候補を、新しい予約と同じ形で出す（正解 D8）」）を読んで、正解の一覧の原文に当たらなかった。
- 手順: 決めごとの番号を人に伝えるときは、必ず `docs/line-autopilot/01_正解の一覧.md` の行を開いて原文で確かめる。説明文はその場で直した。
- 状態: L1（初回）。

## 2026-10-17: `docker start yoyaku-test-pg` が「No such container」

- 症状: テストの前に `docker start yoyaku-test-pg` を打つと、コンテナが無いと言われる。
- 原因: このコンテナは `docker run --rm` で立てている。止めた時点で消えるので、`start` では戻らない。
- 手順: 無ければ `docker run -d --rm --name yoyaku-test-pg -e POSTGRES_PASSWORD=probe -e POSTGRES_DB=probe -p 127.0.0.1:55432:5432 postgres:15` で立て直し、`pg_isready` が通るまで待つ。
- 状態: L1（初回）。

## 2026-10-17: Bash のヒアドキュメントの中の Python で、行末の `\` が化けて置き換えが当たらなかった

- 症状: `py - <<'EOF'` の中に書いた置き換え前の文字列（行末に `\` がある Python の行）が、ファイルの中身と一致せず assert で止まった（ファイルは書き換わっていない）。
- 原因: このPCの Bash では、ヒアドキュメントの中の `\` が `\` に化ける（記録済みの癖。2回目）。
- 手順: バックスラッシュを含むスクリプトは Write でファイルに書いてから `py <ファイル>` で実行する。置き換えは「1回だけ当たる」ことを assert してから書く（今回はこれで無傷だった）。
- 状態: L2（メモリ dev_error_ledger_and_hooks の注意書き）。2回目なので、hook に降ろすかは要検討。

## 2026-10-30: server.js で API を中継したら、SSE の応答の頭が最初のお知らせまで届かなかった

- 症状: 画面のサーバー経由で `/api/sse/events` を開くと、3秒たっても応答の頭（200・text/event-stream）が返らない。API に直接つなぐとすぐ返る。
- 原因: Node の `res.writeHead()` は頭を貯めておき、本文の最初のかたまりと一緒に送る。SSE は最初のお知らせ（またはおよそ30秒ごとの ping）まで本文が無い。
- 手順: 中継では `res.writeHead()` の直後に `res.flushHeaders()` を呼ぶ。`frontend/server.test.mjs` の「SSE は、最初のお知らせを待たずに応答の頭をすぐ返す」で固定した（直す前に失敗を確認）。
- 状態: L3（テスト）。

## 2026-10-30: 「1日空いてない？」のテストが、回した日によって落ちた（main と PR の CI が赤）

- 症状: `test_an_ambiguous_1st_is_confirmed_before_offering` が 10/30 の CI で落ちた。アプリは「11/1(日)のことでしょうか？」と聞き、テストは「12月1日」を待っていた。Render は CI が通ってから反映する設定なので、CI が赤のあいだは main の変更が本番に出ない。
- 原因: テストは「回した日から3日以上先の1日（祝日の1日は飛ばす）」を正解に選び、アプリは「受け取った日から次の1日」を聞き返す（正解 E1・E2）。月末の2日・毎月1日・12月（元日を飛ばす）に答えがずれる。作った 10/7 には両方の答えが一致していたので気づかなかった。
- 原因（もう1つ）: 落ちたテストは「話している日が1日でなければ、次の1日を聞き返す」を正解にしていたが、E2 には「1日＝ついたち／いちにち」の2通りが書いてあり、「いちにち」の読み方がアプリにもテストにも無かった。直すときも Claude Code は「アプリは決めごとどおり」と判断し、10/30 に 11/29 の話をしている例を「11/1 か 12/1 か」としてオーナーに聞いた。オーナーの答え（2026-10-31・E5）：その日の話の途中なら、その日が一日じゅう埋まっているかという質問。
- 手順: 「今日」から数える決めごと（E1 など）を確かめるテストは、受け取った日時を固定する（`tests/test_line_time_date_real_db.py` の `_received_at`）。正解の日付は決めごとの例の日付をそのまま書き、テストの中でアプリと別の計算をして正解を作らない。決めごとに読み方が2通り書いてあるときは、両方の読み方で例を当ててから「決めごとどおり」と判断する。
- 状態: L3（同じファイルの「1日」のテスト。時計を 10/30 に固定すると元の作りが毎回落ちること、E5 のテストが直す前に落ちることを確認）。テストが日付で落ちたのは 10/7（祝日）に続き2回目。

## 2026-11-05: LINE の変更・キャンセルが、スタッフの画面の予約表にその場で出なかった

- 症状: LINE で予約を入れると予約表にすぐ出るのに、変更とキャンセルでは予約表が動かず、再読み込みするまでキャンセル済みの予約が残って見えた。残った予約をつまむと「終了した予約」として操作を断られた（11/5 22:51 の実機）。
- 原因: API は変更で `reservation_changed`、キャンセルで `reservation_cancelled` のお知らせ（SSE）を送っていたが、画面（`frontend/src/hooks/useSSE.ts`）は受け取る名前を一覧で持っていて、この2つが無かった。一覧に無い名前は届いても捨てる。HotPepper のメールの変更・取り消しも同じ名前で、同じく動いていなかった。ほかに7つの名前（`line_manual_mode`・`series_expiring` など）も画面に届いていない。
- 手順: API でお知らせの名前を足したら、画面の一覧に足すか、`backend/tests/test_sse_event_names.py` の「画面に出さない」に理由つきで足す。
- 状態: L3（`test_sse_event_names.py`。API が送る名前をコードから読み、画面の一覧と突き合わせる。直す前に変更・キャンセルの2つで落ちることを確認）。

## 2026-11-05: 「明日の午後」と言われたのに、いつもの確認のあと14:00の1枠だけを確認した

- 症状: 「明日の午後予約したい」→「いつものでよろしいですか」→［はい］で、候補を出さずに「14:00〜でよろしいですか」と1つだけ確認した（11/5 22:06 の実機）。日時を聞いた後の「明日の午後で」では14時・15時・16時の候補が出ていた。
- 原因: AIの読み取りが、時刻を言っていない文に「午後」から14:00を補った。候補で出すかどうかは今の1通に「午後」などの言葉があるかだけで決めていて、いつもの確認への「はい」の1通には無いので、補われた14:00を本人が言った時刻として扱った。AIが本人の言っていない値を補い、コードがそれを本人の言葉として扱う、の同じ根っこ。
- 手順: 本人が言ったかどうかで動きを変える値は、言った1通で印を残し（ここでは会話の箱の `vague_time_period`）、確認を挟んだ次の1通でもその印で判断する。時刻を言われたとき・候補の枠を選ばれたときは印を消す（直す途中、枠を選んだ後の「施術時間は40分にして」で、残った「午前」の印から候補を出し直し、既存のテストが落ちた）。
- 状態: L3（`tests/test_line_time_date_real_db.py` の「午後」の2件（ボタン・文字）と、時刻を言ったときの1件。直す前に「午後」の2件が落ちることを確認。枠を選んだ後は `tests/test_line_stated_minutes_real_db.py` の既存のテスト）。

## 2026-12-03: ログインの失敗を数える「接続元」を、Render の手前が渡す本当の接続元に直した

- 症状: 本番DBの失敗の記録で、同じ端末からの続けての失敗が、別々の接続元として残っていた。
- 原因: 画面のサーバーが API へ渡す接続元を `req.ip`（`X-Forwarded-For` の最後＝Render・Cloudflare の手前の住所）にしていた。本当の接続元は、Render の手前の Cloudflare が `CF-Connecting-IP` に入れる（送り手が自分で付けると Cloudflare が断る）。10/30 のテストは `X-Forwarded-For` だけで確かめていて、本番の通り道と違った。
- 手順: 接続元は `CF-Connecting-IP` を使う（無いときだけ `req.ip`）。入口のログインにも同じ接続元ごとのロックを足した。失敗は「ロックの長さより新しいもの」だけ数える。`frontend/server.test.mjs`・`backend/tests/test_auth_hardening_real_db.py` で固定（直す前に失敗を確認）。
- 状態: L3（テスト）。本番の通り道（Cloudflare の欄）が手元のテストに無かったのが根っこ。本番に出たら、同じ端末の失敗が1つの接続元にまとまるかを本番DBで確かめる。
