# local-meeting-notes

Mac で行う会議（Zoom / Meet / Teams 等）のシステム音声とマイクを録音し、文字起こし → 要約・タスク抽出 → Markdown の会議ノート生成までをローカルで行うツール。
STT と LLM は従量課金の API（OpenAI / Claude）を使い、月額固定費のかかる文字起こし SaaS を置き換える。

```
録音 (recording.wav) → 圧縮・分割 → 文字起こし (OpenAI) → 要約・タスク抽出 (Claude) → notes/summaries/YYYY-MM/*.md
```

## 準備

macOS 15 以降。録音ヘルパーを `swiftc` でビルドするため、Xcode Command Line Tools が必要。

```sh
cd backend
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp ../.env.example ../.env
```

`.env` に `OPENAI_API_KEY`・`ANTHROPIC_API_KEY`・`CLAUDE_MODEL` を設定する（Identity-linked key なら `ANTHROPIC_WORKSPACE_ID` も）。
初回の録音開始時に、ターミナルへマイクと画面収録の許可を求められる。

## 使い方

### 録音して会議ノートを作る

```sh
python -m app record --title "定例MTG" --participant "田中" --tag project-a
```

`Ctrl+C` で停止すると文字起こしと要約を行い、`notes/summaries/YYYY-MM/`（`notes/` は `.env` の `NOTES_DIR`）へ Markdown を保存する。保存先の決まり方は「[保存先](#保存先)」を参照。
録音データは `data/recordings_YYYYMMDDHHMMSS/` に残る（git 管理外）。やり直しに使うため自動では削除しないので、不要になったら手で消す。

| オプション | 内容 |
|---|---|
| `--title` | 会議名。未指定なら実行時に尋ねる（下記） |
| `--participant` | 参加者。複数指定可。未指定なら実行時に尋ねる（下記） |
| `--tag` | タグ。複数指定可 |
| `--keep-transcript` | 文字起こしだけの `.transcript.txt` も `notes/transcripts/YYYY-MM/` に保存する（会議ノートには文字起こしを載せない） |
| `--date` | 会議の日付（`YYYY-MM-DD`）。未指定なら録音の日時から判断する |
| `--transcribe-only` | 文字起こしで止め、要約（Claude API）を呼ばない。文字起こしは `notes/transcripts/YYYY-MM/` に `.transcript.txt` として保存され、あとから `python -m app note` で会議ノートにできる |

#### 会議名と参加者

オプションを覚えていなくてもよい。`--title` や `--participant` を付けずに実行すると、処理を始める前に尋ねる。

```text
会議名（Enterで省略すると内容から推定）: 週次定例
参加者（「、」区切り。Enterで省略すると内容から推定）:
```

どちらも任意で、Enter だけで飛ばせる。飛ばした項目は、要約のときに Claude が文字起こしの内容から推定する。

- 会議名: 何の会議か分かる短い名前を付ける。推定できなければ `meeting-YYYYMMDD-HHMMSS` の形にする
- 参加者: 名乗る・呼びかけられるなど、発言の中に名前が出てきた人だけを入れる。分からなければ空のまま

推定した値は画面に表示し、確認を求めずにそのまま使う。違っていたらノートを直接直す。指定した値は推定より優先する。端末から実行していない場合（標準入力が TTY でない場合）は尋ねずに推定へ進む。`--transcribe-only` は要約をしないので推定もせず、会議名を飛ばすと日時の名前になる。

### 音声ファイルから作る

```sh
python -m app.cli ../data/meeting.m4a --title "定例MTG"
```

`--transcribe-only` は、こちらでも使える。

### 途中で失敗したときに作り直す

文字起こしは、断片が確定するたびに録音ディレクトリの `transcript.txt` へ書き足される。
要約で失敗した場合や、分割の途中で文字起こしが失敗した場合は、そこから作り直せる（STT の再実行なし）。

```sh
python -m app note ../data/recordings_YYYYMMDDHHMMSS/transcript.txt --title "定例MTG"
```

文字起こしからやり直すなら、録音ファイルをそのまま渡す。

```sh
python -m app.cli ../data/recordings_YYYYMMDDHHMMSS/recording.wav --title "定例MTG"
```

## 保存先

素の文字起こしと Claude の要約（会議ノート）は別のディレクトリに分け、それぞれを会議の月ごとのディレクトリに置く。

```
notes/
├── summaries/                         # Claude の要約（会議ノート）
│   ├── 2026-09/
│   │   └── 2026-09-12-定例MTG.md
│   └── 2026-12/
└── transcripts/                       # 素の文字起こし（--keep-transcript / --transcribe-only のとき）
    └── 2026-09/
        └── 2026-09-12-定例MTG.transcript.txt
```

月のディレクトリ名とファイル名の日付は、要約を実行した日ではなく**会議の日付**にする。3 日前の録音を今日要約しても、3 日前の日付で保存される。会議の日付は次の順に調べ、最初に分かったものを使う。

1. `--date YYYY-MM-DD` の指定
2. 録音ディレクトリ名 `recordings_YYYYMMDDHHMMSS`（録音を始めた日時。日をまたぐ会議も開始日になる）
3. `YYYY-MM-DD` で始まるファイル名（`--transcribe-only` で保存した文字起こし）
4. ファイルの更新日時
5. いずれも無ければ今日

4 と 5 は推測なので、決めた日付を処理の前に表示する。違う場合は `--date` で指定し直す。

既存のノートは移動しない。以前の版で `notes/` 直下に保存したファイルは、必要なら手で置き直す。

## 仕組みと制限

**録音** — macOS 標準の ScreenCaptureKit でシステム音声と既定マイクをミックスし、会議全体を 1 本の `recording.wav` に保存する。途中で分割しないので文章が切れず、文字起こしの精度が落ちにくい。録音中は画面の自動スリープを抑止する（画面が寝るとキャプチャが止まるため）。手動の画面ロックやディスプレイの切断で中断した場合は、取得できたぶんで会議ノートを作る。`.env` の `RECORDING_BLOCK_SECONDS` は録音ファイルへ書き出す単位（既定 15 秒）で、文字起こしの分割とは無関係。

**文字起こし** — OpenAI `gpt-4o-transcribe-diarize`（話者分離あり）。API の制限に合わせて次を自動で行う。

- 25MB を超える録音は `afconvert` でモノラル AAC へ圧縮する（長さに応じて、25MB に収まる最も高いビットレートを選ぶ。32kbps で約 100 分ぶんが収まる）
- 1 回あたり 1400 秒の上限を超える録音は、20 分を目安に**前後 15 秒で最も静かな位置**で分割し、断片を並行して送る。分割した場合、話者ラベルは断片ごとに振り直される
- 結果はストリームで受け取り、区間が確定するたびの位置から進み具合を % で表示する（10% ごと、または 30 秒ごと）
- 発話の無い音声は送らない。録音の経路では録音データごと破棄し、ファイル入力の経路（WAV のとき）はファイルを残したまま止める

**要約・タスク抽出** — Claude。プロンプトは `backend/app/prompts/meeting_analysis.md` で変更できる。

**失敗への備え** — キーやモデルの設定漏れは、録音前・ファイル入力時のどちらでも処理を始める前に検査して止める。クレジット残高の不足・キーの拒否は、一時的な失敗と区別して理由を表示する。

**スリープへの備え** — 文字起こしと要約の間は `caffeinate` で放置によるスリープを抑止する。ふたを閉じたときのスリープは防げないため、通信が切れた断片は、間隔を延ばしながら合計約 14 分ぶん送り直す。スリープ中は処理も止まるので、PC を開いてネットワークが戻れば続きから完了する。再起動などでプロセスが終わった場合は、録音ファイルから再実行する。

## 出力フォーマット

```markdown
---
title: "定例MTG"
date: 2026-08-17
participants: [..., ...]
tags: [meeting, project-...]
---

## 要約

- ...

### 決定事項

- ...

### 未決事項

- ...

## タスク

- [ ] タスク1（担当: ..., 期限: ...）
- [ ] タスク2
```

## ディレクトリ構成

```
local-meeting-notes/
├── backend/
│   ├── app/
│   │   ├── __main__.py   # `python -m app record` / `python -m app note`
│   │   ├── cli.py        # 録音・文字起こし・要約の一気通貫処理
│   │   ├── settings.py   # .env の読み込み
│   │   ├── audio/        # 音声キャプチャ・圧縮・分割・音量判定
│   │   ├── stt/          # STTプロバイダ抽象化層
│   │   ├── llm/          # 要約・タスク抽出
│   │   ├── prompts/      # LLMプロンプト
│   │   └── output/       # Markdown生成
│   ├── tests/
│   └── requirements.txt
├── data/                  # 録音データ（git管理外）
├── notes/                 # 出力先（git管理外）。summaries/ と transcripts/ を月ごとに分ける
├── .env.example
└── README.md
```
