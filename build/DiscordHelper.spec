# -*- mode: python ; coding: utf-8 -*-

import os
import pydivert

_root = os.path.abspath(os.path.join(os.path.dirname(SPEC), '..'))
_src  = os.path.join(_root, 'src')
_wd_dir = os.path.join(os.path.dirname(pydivert.__file__), 'windivert_dll')

a = Analysis(
    [os.path.join(_src, 'discord.py')],
    pathex=[_src],
    binaries=[
        (os.path.join(_wd_dir, 'WinDivert64.dll'), os.path.join('pydivert', 'windivert_dll')),
        (os.path.join(_wd_dir, 'WinDivert64.sys'), os.path.join('pydivert', 'windivert_dll')),
    ],
    datas=[
        (os.path.join(_src, 'peb_mask.py'),     '.'),
        (os.path.join(_src, 'arduino_wrap.py'), '.'),
        (os.path.join(_src, 'hud.py'),          '.'),
        (os.path.join(_src, 'net_guard.py'),    '.'),
    ],
    hiddenimports=[
        'serial',
        'serial.tools',
        'serial.tools.list_ports',
        'serial.tools.list_ports_windows',
        'keyboard',
        'tkinter',
        'tkinter.ttk',
        'pydivert',
        'asyncio',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['cv2', 'PIL', 'numpy', 'mss', 'pyautogui'],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='Discord',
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
    icon=os.path.join(os.path.dirname(SPEC), 'discord.ico'),
    uac_admin=True,
)
