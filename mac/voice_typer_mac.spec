# -*- mode: python ; coding: utf-8 -*-
# PyInstaller spec: 生成 dist/语音输入.app（Apple Silicon，跟随 runner 架构）

a = Analysis(
    ['voice_typer_mac.py'],
    pathex=[],
    binaries=[],
    datas=[('../assets/sounds/start.wav', '.')],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='voice_typer_mac',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    codesign_identity=None,
    entitlements_file=None,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='语音输入',
)
app = BUNDLE(
    coll,
    name='语音输入.app',
    icon=None,
    bundle_identifier='io.github.miloyiyangsun.voicetyper',
    info_plist={
        'CFBundleName': '语音输入',
        'CFBundleDisplayName': '语音输入',
        'LSUIElement': True,
        'NSMicrophoneUsageDescription': '用于把你的语音转成文字',
        'NSAppleEventsUsageDescription': '用于把识别出的文字粘贴到当前输入框',
    },
)
