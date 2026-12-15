# -*- mode: python ; coding: utf-8 -*-


a = Analysis(
    ['voice_typer.py'],
    pathex=[],
    binaries=[],
    datas=[('assets/sounds/start.wav', 'assets/sounds')],
    hiddenimports=[
        'voice_cloud',
        'voice_punct',
        'voice_punct_client',
        'qwen_local_engine',
        'requests',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='语音输入',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
