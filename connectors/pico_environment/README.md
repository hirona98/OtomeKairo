# Pico環境センサー

Pico 2 Wへ接続したSHT41、VEML7700、SCD4xをUSBで読み、OtomeKairoへ現在の測定値を報告する。同じPC上で動かすproducerであり、capability bindingやhelloは持たない。
観測の鮮度・保存・LLMへの転送は[周辺環境](../../docs/design/runtime/周辺環境.md)、登録と送信のHTTP契約は[観測入力API](../../docs/design/api/観測入力.md)を正とする。

## 配線と測定

PicoのGP0をSDA、GP1をSCL、3V3(OUT)を電源、GNDを共通接地とし、I²C0を100 kHzで使う。VEML7700とSHT41の3Voは出力端子なので、電源入力にはVINを使う。配線を変更するときはUSBを抜く。

| 機器 | 7ビットアドレス | channel_id | 単位 |
| --- | --- | --- | --- |
| SHT41 | `0x44` | `temperature` / `humidity` | `degC` / `%` |
| VEML7700 | `0x10` | `illuminance` | `lux` |
| SCD4x | `0x62` | `co2` | `ppm` |

室温と湿度はSHT41から取得する。SHT41はヒーターなしの高精度単発測定、SCD4xは5秒周期の連続測定を使い、CRCを照合する。CO₂の開始には約6秒かかる。校正設定は変更しない。
VEML7700はgain 1/8・積分100 msとし、Vishayの換算係数0.5376 lux/countと1000 lux超の補正式を使う。飽和は取得失敗として報告する。

機器コマンドと数値換算の参照資料:

- [Sensirion SHT4xデータシート](https://sensirion.com/products/catalog/SHT41)
- [Sensirion SCD4xデータシート](https://sensirion.com/products/catalog/SCD41)
- [Vishay VEML7700アプリケーションノート](https://www.vishay.com/docs/84323/designingveml7700.pdf)

## 初回のPico書き込み

BOOTSELを押しながらUSB接続し、[Pico 2 W用MicroPython](https://micropython.org/download/RPI_PICO2_W/)の通常版UF2を、`RP2350`ドライブへコピーする。CLIでmountする場合は、`lsblk`でラベルと対象デバイスを確認する。書き込み後はUSBシリアル機器として再起動する。

以下はrepository rootから実行する。

```bash
python3 -m venv /tmp/otomekairo-pico-setup
/tmp/otomekairo-pico-setup/bin/pip install mpremote
/tmp/otomekairo-pico-setup/bin/mpremote connect list
```

`/dev/serial/by-id/`の対象を選び、以下の`<PICO_PORT>`に指定する。OSのアクセス権も必要になる。例として、確認した当該PicoのUSB serialを使い、`/etc/udev/rules.d/70-otomekairo-pico.rules`に次の1行を置ける。実行ユーザーはplugdev groupへ所属させ、udev ruleをreloadして対象ttyへ適用する。

```udev
SUBSYSTEM=="tty", ATTRS{idVendor}=="2e8a", ATTRS{idProduct}=="0005", ATTRS{serial}=="<PICO_USB_SERIAL>", GROUP="plugdev", MODE="0660"
```

認識確認:

```bash
/tmp/otomekairo-pico-setup/bin/mpremote connect <PICO_PORT> exec 'from machine import I2C, Pin; print([hex(a) for a in I2C(0, sda=Pin(0), scl=Pin(1), freq=100_000).scan()])'
```

3つのアドレスを確認したら、次の3ファイルをPicoのrootへコピーし、再起動する。更新時はUSBを使用しているproducerを先に停止する。

```bash
/tmp/otomekairo-pico-setup/bin/mpremote connect <PICO_PORT> cp connectors/pico_environment/src/otomekairo_pico_environment_connector/protocol.py connectors/pico_environment/firmware/sensors.py connectors/pico_environment/firmware/main.py : + reset
```

## OtomeKairoの登録と起動

新規設定DBはPico sourceと監視設定を既定で持つため、監視設定の手動作成は不要である。既定定義と数値は[観測入力API](../../docs/design/api/観測入力.md#環境センサーWatcher設定)を正とする。測定を始めるときはWeb UIの「接続」→「センサ」で「センサー全体を使用する」と、使う項目の「測定値を使用する」をONにする。設置場所や取得・分類の条件を変える場合は保存済み設定を編集する。

```bash
./scripts/ensure_editable_install.sh connectors/pico_environment/.venv connectors/pico_environment otomekairo_pico_environment_connector
cp connectors/pico_environment/config.example.json connectors/pico_environment/config.local.json
```

起動用JSONの形は[config.example.json](config.example.json)に揃える。

`config.local.json`の`serial_port`を確認済みの`/dev/serial/by-id/`へ変更する。ローカルJSONは接続・機器の起動設定だけを持ち、各fieldは必須。取得間隔・分類・通知設定は[Web UIのセンサタブ](../../docs/design/integration/WebUI設定フォーム規約.md#環境センサーの設定)で編集し、本体の設定DBから取得する。`config_db_path`は設定ファイルからの相対パス、または絶対パスで指定する。共有tokenはそのDBから読み取り専用で取得し、別ファイルへ複製しない。`tls_verify=false`の例は同一PCの自己署名HTTPS用である。

```bash
connectors/pico_environment/.venv/bin/python -m otomekairo_pico_environment_connector --config connectors/pico_environment/config.local.json --once
connectors/pico_environment/.venv/bin/python -m otomekairo_pico_environment_connector --config connectors/pico_environment/config.local.json
```

`--once`は1回分の報告を表示し、失敗channelがあれば終了コード2を返す。監視設定は本体の保存済み設定を使用する。[watcher.example.json](watcher.example.json)は定義の参照例である。通常起動は設定された取得間隔でPicoから一括取得し、有効なchannelだけを分類・報告する。sourceが無効、または有効なchannelが0件の間は取得を休止する。未登録・producerやchannelの不一致・設定不正は明示失敗とする。
USB切断や不正な応答は有効な全channelの失敗を報告する。機器単位の測定失敗は該当channelだけを失敗にし、同じ機器を次の周期で再試行する。HTTPの接続失敗・5xxは同じserverを再試行する。観測報告が設定変更で拒否された場合は次の周期に設定を再取得し、新しい測定から再開する。ほかの4xxは終了する。

`scripts/prepare_service_env.sh`はこのproducer用venvも準備する。`config.local.json`がある場合、`scripts/run_service_all.sh`が既存process群と同じlifecycleで起動する。現在値は`GET /api/inspection/current-state`の`surroundings`で確認できる。観測APIへの報告はruntimeだけを更新する。急変通知は次の条件でAPI起床を呼び出す。

## 変化分類と急変通知

PC側producerは各channelの比較時間に必要な短い測定履歴と、その直前の1点だけをprocess-localに保持する。履歴を永続保存せず、比較期間を過ぎた古い点は取り除く。分類と比較値のwireは[観測入力API](../../docs/design/api/観測入力.md)、LLMとの意味境界は[測定上の変化情報](../../docs/design/runtime/周辺環境.md#測定上の変化情報)を正とする。

分類と通知設定はsourceの`watcher`を正とする。field・初期値・runtime config取得の契約は[観測入力APIのWatcher設定](../../docs/design/api/観測入力.md#環境センサーWatcher設定)を参照する。

項目ごとの`comparison_interval_seconds`に従い、「現在から指定秒数前」に最も近い過去の測定を比較元にする。同じ距離なら古い側を選ぶ。例えば取得間隔10秒・比較時間300秒なら、原則5分前の値との差を毎回求める。指定期間分の測定履歴がそろうまでは`initial`とする。期間がそろった後は取得周期のずれを含め、指定時点の前後にある測定から最も近いものを選び、値の補間は行わない。比較時刻はmonotonic clockで測り、実際の比較元の値・差・経過秒数を`change`へ添える。

欠測の許容猶予は固定30秒とする。連続する測定の間隔が「取得間隔＋30秒」を超えた場合、時刻が進まない場合、取得失敗時は当該channelの比較履歴を破棄する。比較元と指定時点のずれが「取得間隔＋30秒」を超える場合も比較せず`initial`とする。比較条件の変更・有効化後は必要な比較期間がそろうまで待つ。

比較できる場合、比較元との差の絶対値が`steady_delta`以下なら`steady`、`rapid_delta`以上なら`rapid_change`、中間は`changing`とする。境界値には浮動小数点の比較許容差（相対・絶対とも`1e-9`）を使う。

測定値を使用するchannelを対象とし、項目ごとに`rapid_change`へ入ったとき、または急変の方向が反転したとき、観測の送信成功後に既存の`POST /api/wake`へ参照付き起床を送る。同じ方向の急変が連続する間は通知を増やさず、`initial / steady / changing`を挟むと次の急変を新しい通知機会にする。

通知有効化はchannelごとに判定する。新しい急変episodeは最小wake間隔を設けずに通知する。実行中の起床は最大1件とし、待機する通知には項目ごとに最新の急変根拠を保持する。実行中のHTTP応答待ちが終わり次第、待機中の全項目を1回のwakeにまとめる。新しい測定の取得待ち中も、設定再取得の周期で待機通知を確認する。

起床要求のHTTPタイムアウトは、単独の項目でも複数項目の一括通知でも45秒とする。`comparison_interval_seconds`は測定値の分類に使い、通常の設定取得と観測報告のHTTPタイムアウトは起動用JSONの`server.request_timeout_seconds`に従う。

待機中に値が元に戻っても、急変時の値・時刻・比較情報を保持する。sourceの無効化は全未送信通知と比較履歴を破棄する。channelの使用状態や比較条件の変更は当該項目の比較履歴と未送信通知を破棄し、通知条件の変更は当該項目の未送信通知と急変episodeを初期化する。取得間隔の変更は全項目を初期化する。設定は測定・観測報告の処理の合間に、10秒以下の待機を挟んで再取得する。送信済みの起床はそのまま完了を待つ。

起床のHTTP応答待ちは別threadで行い、通常の測定送信を続ける。起床時だけ測定報告を一時的なJSON参照ファイルへ固定し、その起床が終了すると削除する。`message`や対象人物を指定せず、自律判断の機会と測定根拠を渡す。発話・行動・見送りはOtomeKairoが決める。

起床の失敗はログに残し、処理済みの起床を重複させないよう同じ要求を自動再送しない。通常の測定・分類は継続する。`--once`は分類の初回報告だけを送り、起床を行わない。

## USBプロトコル

プロトコル名は`otomekairo.pico-environment.v1`。USBシリアル上の改行区切りJSONを使う。hostは`{"command":"measure","request_id":"<UUID>"}`を送り、Picoは`protocol / request_id / samples`を返す。`samples`は全4channelを持ち、各項目は観測入力APIの`channel_id / status / payload / error_code`と同じshapeである。`sample_id`と取得時刻はhostが付ける。

Picoは要求時だけ測定し、未送信の定期サンプルを蓄積しない。hostは応答のrequest ID、全channel、値型、単位を照合し、別要求の応答を現在値へ採用しない。改行を含め8192 bytes以下の応答を受理する。不正要求には`protocol / request_id=null / error=invalid_request`を返す。
