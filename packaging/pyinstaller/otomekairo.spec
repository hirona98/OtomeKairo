# -*- mode: python ; coding: utf-8 -*-
from __future__ import annotations

import os
from importlib import metadata as importlib_metadata
from pathlib import Path

from PyInstaller.utils.hooks import (
    collect_all,
    collect_data_files,
    collect_dynamic_libs,
    collect_submodules,
    copy_metadata,
)


SPEC_DIR = Path(SPECPATH).resolve()
REPO_ROOT = SPEC_DIR.parents[1]
SRC_DIR = REPO_ROOT / "src"

datas = []
binaries = []
hiddenimports = []

# OtomeKairo 本体リソース（Web UI, ONNX モデル, 既定モーション, console docs）
datas += collect_data_files("otomekairo")
hiddenimports += collect_submodules("otomekairo")

# ネイティブ拡張を含む必須パッケージ
for package_name in ("sqlite_vec", "kaldi_native_fbank"):
    pkg_datas, pkg_binaries, pkg_hiddenimports = collect_all(package_name)
    datas += pkg_datas
    binaries += pkg_binaries
    hiddenimports += pkg_hiddenimports

# ONNX Runtime（推論ランタイムのみ収集し、不要な量子化・学習補助モジュールは除外）
datas += collect_data_files("onnxruntime")
binaries += collect_dynamic_libs("onnxruntime")
hiddenimports += collect_submodules(
    "onnxruntime",
    filter=lambda name: not name.startswith(
        (
            "onnxruntime.quantization",
            "onnxruntime.transformers",
            "onnxruntime.tools",
        )
    ),
)

# LiteLLM（モデルコスト表・トークナイザデータ・provider 群。completion 経路が proxy 配下の補助モジュールも参照するため全体収集する）
datas += collect_data_files("litellm")
hiddenimports += collect_submodules("litellm")
datas += collect_data_files("tiktoken")
hiddenimports += collect_submodules("tiktoken_ext")

# HTTPS 通信用のルート証明書バンドルおよび Windows 用タイムゾーンデータ
datas += collect_data_files("certifi")
datas += collect_data_files("tzdata")

# 実行時に参照するメタデータと、ライセンス・NOTICE を収録する。
for dist_name in (
    "otomekairo",
    "litellm",
    "openai",
    "httpx",
    "httpcore",
    "pydantic",
    "pydantic-core",
    "tiktoken",
    "tokenizers",
    "huggingface-hub",
    "jinja2",
    "cryptography",
    "PyYAML",
    "onnxruntime",
    "sqlite-vec",
    "boto3",
    "botocore",
    "s3transfer",
    "certifi",
    "tqdm",
    "setuptools",
):
    try:
        importlib_metadata.distribution(dist_name)
    except importlib_metadata.PackageNotFoundError:
        continue
    datas += copy_metadata(dist_name)

block_cipher = None

a = Analysis(
    [str(SPEC_DIR / "entrypoint.py")],
    pathex=[str(SRC_DIR)],
    binaries=binaries,
    datas=datas,
    hiddenimports=sorted(set(hiddenimports)),
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "pytest",
        "_pytest",
        "py",
        "tkinter",
        "_tkinter",
        "onnxruntime.quantization",
        "onnxruntime.transformers",
        "onnxruntime.tools",
    ],
    noarchive=False,
    optimize=0,
)

# インストール元を示す開発機の URL は配布物に含めない。
a.datas = [
    entry for entry in a.datas
    if not (
        Path(entry[0]).name == "direct_url.json"
        and Path(entry[0]).parent.name.endswith(".dist-info")
    )
]

if os.name == "nt":
    import pefile

    debug_dlls = {b"dbgcore.dll", b"dbghelp.dll"}
    import_directories = [
        pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_IMPORT"],
        pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_DELAY_IMPORT"],
    ]
    for dest_name, src_path, _ in a.binaries:
        dest_path = Path(dest_name)
        if dest_path.name.lower().encode() in debug_dlls:
            raise RuntimeError(f"配布できないデバッグ DLL を検出しました: {dest_name}")
        if dest_path.parts[0] != "onnxruntime":
            continue
        with pefile.PE(src_path, fast_load=True) as binary:
            binary.parse_data_directories(directories=import_directories)
            imports = getattr(binary, "DIRECTORY_ENTRY_IMPORT", [])
            imports += getattr(binary, "DIRECTORY_ENTRY_DELAY_IMPORT", [])
        if any(entry.dll.lower() in debug_dlls for entry in imports):
            raise RuntimeError(f"デバッグ DLL 依存を外した ONNX Runtime wheel が必要です: {dest_name}")

    # PATH 上の別ソフトから古い Visual C++ ランタイムが混入するとクラッシュするため、
    # 同梱対象は System32 の整合したランタイムへ正規化する。
    system32_dir = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
    msvc_runtime_dlls = {
        "msvcp140.dll",
        "msvcp140_1.dll",
        "msvcp140_2.dll",
        "vcruntime140.dll",
        "vcruntime140_1.dll",
        "concrt140.dll",
    }
    normalized_binaries = []
    for dest_name, src_path, kind in a.binaries:
        dest_path = Path(dest_name)
        dll_name = dest_path.name.lower()
        # Windows 10/11 が提供する Universal CRT と API Set を使用する。
        if dll_name == "ucrtbase.dll" or (
            dll_name.startswith(("api-ms-win-core-", "api-ms-win-crt-"))
            and dll_name.endswith(".dll")
        ):
            continue
        if dest_path.parent == Path(".") and dll_name in msvc_runtime_dlls:
            system_dll = system32_dir / dest_name
            if not system_dll.is_file():
                raise RuntimeError(f"Required MSVC runtime DLL not found in System32: {system_dll}")
            normalized_binaries.append((dest_name, str(system_dll), kind))
        else:
            normalized_binaries.append((dest_name, src_path, kind))
    a.binaries = normalized_binaries

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="OtomeKairo",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="OtomeKairo",
)
