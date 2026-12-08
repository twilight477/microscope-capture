"""在导入Qt/模型前将本程序的所有可写缓存指向新工程。"""
import os
import sys
from pathlib import Path

ROOT = Path(sys.executable).resolve().parent if getattr(sys, 'frozen', False) else Path(__file__).resolve().parents[1]
ORIGINAL_ENV = os.environ.copy()


def external_environment():
    """Independent desktop programs use the user's environment, never this app's cache sandbox."""
    environment=ORIGINAL_ENV.copy()
    for key in ('QT_PLUGIN_PATH','QT_QPA_PLATFORM_PLUGIN_PATH','QT_QPA_PLATFORM','PYTHONHOME','PYTHONPATH'):
        environment.pop(key,None)
    environment['CUDA_VISIBLE_DEVICES']='-1'
    return environment


def isolate(root=None):
    root = Path(root or ROOT / '.runtime').resolve()
    sys.dont_write_bytecode = True
    locations = {
        'HOME': root / 'home', 'USERPROFILE': root / 'home',
        'APPDATA': root / 'appdata', 'LOCALAPPDATA': root / 'localappdata',
        'TEMP': root / 'temp', 'TMP': root / 'temp',
        'NUMBA_CACHE_DIR': root / 'numba', 'MPLCONFIGDIR': root / 'matplotlib',
        'TORCH_HOME': root / 'torch', 'XDG_CACHE_HOME': root / 'cache',
        'CUDA_CACHE_PATH': root / 'cuda', 'TORCH_EXTENSIONS_DIR': root / 'torch_extensions',
        'XDG_CONFIG_HOME': root / 'config',
        'CELLPOSE_LOCAL_MODELS_PATH': ROOT / 'resources' / 'cellpose',
    }
    for name, path in locations.items():
        path.mkdir(parents=True, exist_ok=True)
        os.environ[name] = str(path)
    os.environ['PYTHONDONTWRITEBYTECODE'] = '1'
    os.environ['PIP_DISABLE_PIP_VERSION_CHECK'] = '1'
    # 隔离用户目录不是Windows真实桌面；统一用Qt文件框，避免系统壳报位置不可用。
    from PyQt6.QtCore import QCoreApplication, Qt
    QCoreApplication.setAttribute(Qt.ApplicationAttribute.AA_DontUseNativeDialogs, True)
    return root
