"""在现场电脑运行：只读取Windows设备/驱动和原拍照软件模块，不采图、不控制电机。

本脚本不需要pip依赖。请保持原拍照软件打开并显示实时画面。
输出中包含硬件标识和安装路径；只需将控制台结果发回排查接口。
"""
import base64
import json
import os
import re
import subprocess
import sys


SCRIPT = r'''
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$warnings = @()
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
try {
$devices = @(Get-CimInstance Win32_PnPEntity | Where-Object {
    $_.PNPClass -match '^(Camera|Image)$' -or
    $_.Service -match '(?i)usbvideo|toupcam|mzcam|uvcsam' -or
    $_.Name -match '(?i)HY.?500|Murzider|ToupCam|USB.*Camera|USB.*Video|摄像|相机'
} | Select-Object Name, PNPClass, Service, PNPDeviceID, HardwareID, Status, ConfigManagerErrorCode)
} catch { $devices = @(); $warnings += $_.Exception.Message }
$ids = @($devices | ForEach-Object { $_.PNPDeviceID })
try {
$drivers = @(Get-CimInstance Win32_PnPSignedDriver | Where-Object {
    $_.DeviceID -in $ids
} | Select-Object DeviceName, DeviceID, DriverProviderName, DriverVersion, InfName)
} catch { $drivers = @(); $warnings += $_.Exception.Message }
$apps = @(Get-Process | Where-Object { $_.ProcessName -match '(?i)murzider|toupview|touplite' } | ForEach-Object {
    $app = $_
    try {
        $components = @($app.Modules | Where-Object {
            $_.ModuleName -match '(?i)mzcam|mznam|dscap|uvcsam|toupcam|ksproxy|ksuser|quartz'
        } | Select-Object ModuleName, FileName)
        [PSCustomObject]@{ Name=$app.ProcessName; PID=$app.Id; Components=$components }
    } catch {
        [PSCustomObject]@{ Name=$app.ProcessName; PID=$app.Id; Error=$_.Exception.Message }
    }
})
[PSCustomObject]@{ Devices=$devices; Drivers=$drivers; CameraApps=$apps; Warnings=$warnings } | ConvertTo-Json -Depth 7
'''


def registry_devices():
    import winreg as W
    rows = []
    def children(path):
        try:
            with W.OpenKey(W.HKEY_LOCAL_MACHINE, path) as key:
                names = []
                for i in range(W.QueryInfoKey(key)[0]):
                    names.append(W.EnumKey(key, i))
                return names
        except OSError:
            return []
    root = r'SYSTEM\CurrentControlSet\Enum\USB'
    for model in children(root):
        for instance in children(root + '\\' + model):
            try:
                with W.OpenKey(W.HKEY_LOCAL_MACHINE, root + '\\' + model + '\\' + instance) as key:
                    row = {'PNPDeviceID': 'USB\\' + model + '\\' + instance}
                    for name in ['DeviceDesc', 'FriendlyName', 'Service', 'Class', 'HardwareID', 'Mfg', 'Driver']:
                        try:
                            row[name] = W.QueryValueEx(key, name)[0]
                        except OSError:
                            pass
                if not re.search(r'usbvideo|toupcam|mzcam|uvcsam|HY.?500|murzider|camera|摄像|相机|\bimage\b',
                                 str(row), re.I):
                    continue
                if row.get('Driver'):
                    with W.OpenKey(W.HKEY_LOCAL_MACHINE, 'SYSTEM\\CurrentControlSet\\Control\\Class\\' + row['Driver']) as key:
                        for name in ['DriverDesc', 'ProviderName', 'DriverVersion', 'InfPath']:
                            try:
                                row[name] = W.QueryValueEx(key, name)[0]
                            except OSError:
                                pass
                rows.append(row)
            except OSError:
                pass
    return rows


def main():
    if sys.platform != 'win32':
        raise RuntimeError('此诊断仅用于现场Windows电脑')
    print('正在读取Windows相机设备、驱动与原软件组件；不打开相机、不连接电机。', flush=True)
    command = base64.b64encode(SCRIPT.encode('utf-16-le')).decode('ascii')
    shell = os.path.join(os.environ.get('SystemRoot', r'C:\Windows'),
                         'System32', 'WindowsPowerShell', 'v1.0', 'powershell.exe')
    result = subprocess.run([shell, '-NoProfile', '-NonInteractive', '-EncodedCommand', command],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            timeout=45, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    if result.returncode:
        error = result.stderr.decode('utf-8', errors='replace')
        raise RuntimeError('Windows设备查询失败：' + error)
    data = json.loads(result.stdout.decode('utf-8-sig'))
    if not data.get('Devices'):
        data['RegistryDevices'] = registry_devices()
        data['RegistryNote'] = '注册表备用结果可能包含曾经连接、当前已断开的设备，需结合HY-500B核对。'
    print(json.dumps(data, ensure_ascii=False, indent=2))
    print('\n请将上面的输出发回。空设备列表不等于相机损坏，需要结合原软件与设备管理器核对。')


if __name__ == '__main__':
    try:
        main()
    except Exception as e:
        print('诊断失败：' + str(e), file=sys.stderr)
        raise SystemExit(1)
