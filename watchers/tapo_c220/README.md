# Tapo C220 watcher

この watcher は Tapo C220 の RTSP 映像を軽量に監視し、画像差分が閾値を超えたときだけ OtomeKairo の `/api/wake` へ参照付き wake を送る。
`vision.capture` や `camera.ptz` を実行する connector ではない。

## 責務

- OtomeKairo から watcher runtime config を取得する
- RTSP からフレームを取得する
- resize + grayscale + absdiff で画像差分を判定する
- 変化時に snapshot JPEG を保存する
- `/api/wake` へ `reference.uri` として snapshot のローカルパスを渡す

## 設定

OtomeKairo 側の `camera_source.watcher` を正本にし、Web UIの「接続」→「カメラ」で対象を選び、「カメラモーション」を編集する。
watcher は `config.db` から `console_access_token` と登録済みの `watcher_id` を読む。
watcher 用の `config.local.json` は作成しない。

```bash
cd watchers/tapo_c220
python3 -m venv .venv
.venv/bin/pip install -e .
```

明示 token が必要な場合は、`OTOMEKAIRO_ACCESS_TOKEN` に現行 API の `console_access_token` を設定する。
明示 watcher ID が必要な場合は、`OTOMEKAIRO_WATCHER_ID` を設定する。
通常は同一 PC 内の `config.db` から `console_access_token` を読み取る。
登録済み watcher が 1 件だけの場合、watcher はその `watcher_id` を `config.db` から採用する（`enabled` は問わない）。
`watcher.enabled=false` のときも process は idle で残り、runtime config を再取得して有効化や閾値変更を service 再起動なしで反映する。
`console_access_token` が未発行の場合は bootstrap API で初回発行する。

FFmpeg 警告ログは watcher 内で `error` まで抑制する。
journal 向け運用ログの最小レベルは `OTOMEKAIRO_DEBUG_LOG_MIN_LEVEL`（既定 `WARNING`）に従う。
毎ポーリングの `diff result` は `DEBUG` なので、既定では journalctl に出ない。

## 実行

```bash
.venv/bin/python -m otomekairo_tapo_c220_watcher
```

`host`、camera account、OtomeKairo access token、RTSP URL は repository、sample、通常ログ、wake payload に保存しない。
