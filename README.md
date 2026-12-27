# OtomeKairo

OtomeKairo は、LLM を用いて人間を模した自立可能な個を作るためのプロジェクトである。
会話 AI ではなく、継続的に存在し、観測し、理解し、判断する個を目指す。

現行実装は HTTPS API サーバとして動作する。
bootstrap、対話入力、API起床、観測能力、設定、inspection、event stream、log stream を扱う。

CocoroAIのコアとして動作する。

## 文書

設計、API 仕様、記憶設計、用語表は [docs/README.md](docs/README.md) から読む。
設計判断は `docs/` を正とする。
現行実装の状態は `src/` と smoke 結果を正とする。

## 開発用セットアップと実行

```bash
./scripts/setup_venv.sh
```

このスクリプトは `.venv` を作成し、`pyproject.toml` に定義した依存関係をインストールする。
開発環境で `./scripts/run_dev_server.sh` を使う場合は、このセットアップを先に実行する。
VSCode の F5 も起動前に同じ系統の準備を行うが、既に入っている editable パッケージは再 install しない。
依存定義を変えた直後に確実に入れ直す場合は `OTOMEKAIRO_FORCE_PIP_INSTALL=1` を付けて prepare / setup を再実行する。

```bash
./scripts/run_dev_server.sh
```

このスクリプトは次を行う。

- `.venv` が無ければ停止する
- `var/dev-tls/` にローカル開発用の自己署名証明書を作る
- `var/otomekairo/` をデータ保存先にして HTTPS サーバを起動する
- `PYTHONPATH=src` を付けて `.venv` の Python からサーバを起動する
- 既定ポート `55601` を使う
- `0.0.0.0:55601` で listen する
- 起動前に前回の `otomekairo.run` が残っていれば `scripts/free_server_port.sh` で解放する
- `Address already in use` が続くとき（特に WSL2）は次を順に試す
  1. `./scripts/free_server_port.sh 55601`
  2. `./scripts/free_server_port.sh 55601 --force`
  3. Windows 側で `wsl --shutdown`（PC 再起動より軽い）

データはデフォルトで `var/otomekairo/` に保存する。
同時に複数のサーバーを動かす場合は、ポートと `OTOMEKAIRO_DATA_DIR` の両方を分ける。稼働中に `server.lock` を削除すると排他が効かなくなるため、ファイルは終了後もそのまま残す。
デバッグログは `var/otomekairo/server.log` に保存する。
標準出力（journalctl）の最小レベルは既定で `WARNING`（`OTOMEKAIRO_DEBUG_LOG_MIN_LEVEL` で変更）。`server.log` と `logs/stream` は全レベルを残す。
ログは既定で 5MiB を超えるとローテーションし、`server.log` 本体と 3 世代を合わせて最大約 20MiB 保持する。

ブラウザ UI は同じ HTTPS サーバから配信する。
同じ PC の開発環境では次へアクセスする。
ブラウザ UI は token 入力なしで同じサーバのチャット API と設定 API を呼び出す。
設定画面では、アバターごとの STT / TTS、保存する音声入力元と入力デバイス、話者識別を編集できる。
会話欄で音声入力を開始すると、設定画面から話者登録を実行できる。

```text
https://127.0.0.1:55601/ui/
```

LAN 内の別 PC からは次へアクセスする。

```text
https://<このPCのIPアドレス>:55601/ui/
```

## Windows での実行と PyInstaller ビルド

Windows x64（Python 3.12+）では、OtomeKairo 本体（VAD・話者識別・STT を含むフル機能）を単体または PyInstaller（`--onedir`）のポータブル `.exe` として実行できる。
外部 connector / watcher（`connectors/*`, `watchers/*`）は Windows 配布物の対象外とする。音声入出力は `CocoroConsole` またはブラウザ UI から出力先（`cocoro_console` / `browser`）と入力元（`console_microphone` / `web_microphone`）を選択して利用する。

### 開発実行（Windows）

WSL2 側の `.venv` と衝突しないよう、Windows 用スクリプトは `.venv-win` を使用する。

```powershell
.\scripts\setup_windows_venv.ps1
.\scripts\run_dev_server.ps1
```

### PyInstaller ビルドと配布出力

Windows の配布版は `dbghelp.dll` と `dbgcore.dll` に依存しない ONNX Runtime wheel を使う。配布ビルドは PyInstaller の収録結果と ONNX Runtime バイナリのインポートを検査する。
Universal CRT と Windows API Set は Windows 10/11 が提供するものを使用する。配布ビルドは `ucrtbase.dll`、`api-ms-win-crt-*.dll`、`api-ms-win-core-*.dll` を除外する。
リポジトリには Python 3.12・Windows x64 用の検証済み wheel を同梱する。バッチは `.venv-win` を作り直した場合もこの wheel を自動でインストールし、PyInstaller でビルドして既定の出力先 `..\..\Pulish\CocoroAI\OtomeKairo` に出力する。

```powershell
.\scripts\build_windows_exe.bat
```

任意の出力先へ出す場合や出力先の既存 `var\` も含めて初期化する場合は PowerShell スクリプトにパラメータを渡す。

```powershell
.\scripts\build_windows_exe.ps1 -OutputDir "C:\path\to\OtomeKairo" -CleanData
```

出力された `OtomeKairo.exe` をそのまま起動すると、実行ファイルと同じディレクトリ配下の `var\dev-tls\` に自己署名 TLS 証明書を初回自動生成し、`var\otomekairo\` をデータ保存先として `https://0.0.0.0:55601` で待ち受ける（`OTOMEKAIRO_HOST` / `OTOMEKAIRO_PORT` / `OTOMEKAIRO_DATA_DIR` / `OTOMEKAIRO_TLS_CERT_FILE` / `OTOMEKAIRO_TLS_KEY_FILE` で上書き可能）。
また、`CocoroConsole` 等の親プロセスからコンソール非表示で起動・終了管理する場合は、`OTOMEKAIRO_SHUTDOWN_ON_STDIN_EOF=1` を指定して `stdin` パイプを接続すると、親プロセスが `stdin` を閉じた時点（または親プロセス終了時）にグレースフルシャットダウンする。

ビルド済みポータブル `.exe` の隔離スモーク検証は次で実行する。

```powershell
.\.venv-win\Scripts\python.exe scripts\smoke_windows_exe.py
```

#### ONNX Runtime wheel を更新する場合

ONNX Runtime 1.32.0 のコミット `fab30a46491a40f5e4c968b80e8a59acbbb91b53` に [配布用パッチ](packaging/pyinstaller/onnxruntime-v1.32.0-no-dbghelp.patch) を適用する。ソースとサブモジュールを取得した状態で、Visual Studio 2022、CMake、Windows SDK と配布ビルドに使う Python を用いて wheel をビルドする。ビルド用 Python には ONNX Runtime の `requirements.txt`、`setuptools`、`wheel` をインストールする。

```powershell
python tools/ci_build/build.py --build_dir build/Windows --config Release --cmake_generator 'Visual Studio 17 2022' --skip_submodule_sync --skip_tests --skip_pip_install --disable_memleak_checker --build_wheel --build_shared_lib --parallel 6 --cmake_extra_defines onnxruntime_BUILD_UNIT_TESTS=OFF
```

生成された wheel は `build/Windows/Release/Release/dist` に置かれる。更新版を検証する場合や Python 3.12 以外を使用する場合は、対応する wheel を `-OnnxRuntimeWheel` で指定する。同梱版を更新する場合は `packaging/pyinstaller/` の wheel と `scripts/build_windows_exe.ps1` の既定ファイル名を更新する。

```powershell
.\scripts\build_windows_exe.bat -OnnxRuntimeWheel 'C:\path\to\onnxruntime-1.32.0-cp312-cp312-win_amd64.whl'
```

## daemon 実行

専用 PC で常時起動する場合は、repository を `/opt/OtomeKairo` に置き、単一の systemd service として起動する。
この構成では OtomeKairo server、microphone connector、Tapo C220 connector、Tapo C220 watcher、MCP client connector を 1 つの service lifecycle でまとめて扱う。
USB接続のPico環境センサーも利用できる。初回の書き込みと登録・常駐手順は [Pico環境センサー](connectors/pico_environment/README.md) を参照する。
daemon 用の初回セットアップでは `./scripts/setup_venv.sh` を別途実行しない。
`./scripts/prepare_service_env.sh` が server 用 `./scripts/setup_venv.sh` を内部で実行し、そのうえで connector 用 `.venv`、watcher 用 `.venv`、`var/otomekairo/`、TLS 証明書まで準備する。

```bash
sudo mkdir -p /opt
sudo chown "$(id -u):$(id -g)" /opt
mv "$HOME/app/OtomeKairo" /opt/OtomeKairo
cd /opt/OtomeKairo
./scripts/prepare_service_env.sh
sudo ./scripts/install_simple_system_service.sh
sudo systemctl enable --now otomekairo
```

本体は daemon 実行時に `0.0.0.0:55601` で listen する。
外部端末からは次で接続する。

```text
https://<このPCのIPアドレス>:55601
```

ブラウザ UI は次で開く。
ブラウザ UI は token 入力なしで同じサーバのチャット API と設定 API を呼び出す。

```text
https://<このPCのIPアドレス>:55601/ui/
```

操作は通常の systemd コマンドを使う。

```bash
sudo systemctl status otomekairo
sudo systemctl restart otomekairo
sudo journalctl -u otomekairo -f
```

コードを更新した場合は、同じ場所の checkout を更新して service を再起動する。
依存関係が変わった場合は、再起動前に `./scripts/prepare_service_env.sh` を再実行する。

```bash
cd /opt/OtomeKairo
git pull
./scripts/prepare_service_env.sh
sudo systemctl restart otomekairo
```

microphone connector、Tapo C220 connector、Tapo C220 watcher、MCP client connector は起動時に OtomeKairo server から runtime config を取得する。
camera source または MCP server が未登録の場合、該当 process は起動しない。
Tapo C220 watcher は `camera_source.watcher` が登録されている場合に起動し、`enabled=false` の間は idle 常駐する。
connector と watcher を有効にする前に、ブラウザ UI、CocoroConsole、設定 API のいずれかで camera source と MCP server を登録する。
初回登録がまだの場合は、daemon 有効化前に `./scripts/run_dev_server.sh` で server だけを起動して設定する。

## LLM 接続

生成系モデルは選択中の `model_preset` 1 件、埋め込みモデルは `memory_sets.embedding` で管理する。
通常はブラウザ UI または `CocoroConsole` の設定画面から編集する。

`model` が `mock` で始まるときは、内蔵の開発用モック経路を使う。
それ以外の生成処理は LiteLLM を通して呼び出す。
埋め込みは通常も LiteLLM を使い、provider が `openrouter` のときだけ OpenRouter embeddings API を直接呼ぶ。

設定定義の意味は `docs/` を正とする。
API key は設定値として扱い、コード、ログ、サンプルへ書かない。

## データベースの更新

更新時は旧サーバーを終了してから新しいサーバーを起動する。記憶DBの対応バージョンと起動時の自動移行条件は [記憶データモデル](docs/design/memory/データモデル.md#起動と記憶dbのバージョン) を参照する。
未対応の旧形式で起動を拒否された場合は旧DBを別名で保管し、新しいDBを初期化する。記憶DBだけを切り替える場合は現行の `config.db` を維持する。設定DBが旧形式の場合は新しい `config.db` へ設定し直す。

## 検証

通常検証は 1 分以内で終わる fast test を標準にする。

```bash
.venv/bin/python -m pytest tests
```

fast test は契約、validation、境界処理を確認する。
サーバ起動、scheduler、memory worker、実 LLM 呼び出しを含む検証は通常検証へ入れない。

## 重い検証

mock 経路の smoke は次で実行する。

```bash
.venv/bin/python scripts/run_long_smoke.py --profile smoke
```

この profile は隔離データディレクトリでサーバを起動し、通常会話、定期思考、capability request / result follow-up、memory worker、vision capture、記憶と想起の代表ケースを確認する。
大きな変更前後に手動で実行する。

実 LLM 用の API key を `var/otomekairo/config.db` に設定している場合、隔離データディレクトリへ model / memory 設定だけをコピーして短い実 LLM smoke を実行する。

```bash
.venv/bin/python scripts/run_long_smoke.py --profile real-llm-smoke --keep-artifacts
```

詳細な検証層と合否基準は [docs/design/verification/検証基盤.md](docs/design/verification/検証基盤.md) を正とする。
