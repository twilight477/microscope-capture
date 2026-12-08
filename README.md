# 显微镜自动采集与换镜接扫

Windows 显微镜采集项目的源码整理版，包含自动扫描拍照、单视野 Z 栈采集、清晰度评估、换镜请求和 4× ROI 到 10× 接扫。

| 功能 | 入口 |
| --- | --- |
| 扫描拍照和换镜请求 | [自动扫描拍照_试接版](拍照与清晰度评估_完整包/自动扫描拍照_试接版/) |
| 清晰度评估与自动对焦 | [清晰度评估工具](拍照与清晰度评估_完整包/清晰度评估工具/) |
| 4× ROI 采集与 10× 接扫 | [实机_ROI接扫.py](换镜与ROI实机测试/实机_ROI接扫.py) 和 [yixing 模块](换镜与ROI实机测试/yixing/) |
| 标定字段说明 | [倍率标定模板.json](倍率标定模板.json) |

## 离线验证

以下命令用 Python 3.10 验证模拟相机、到位回调、停止与异常处理以及 PNG 保存。现场路线检查需要本仓库未收录的设备配置。

```powershell
Set-Location './拍照与清晰度评估_完整包/自动扫描拍照_试接版'
python -m pip install -r requirements.txt
python 工具/离线验证.py OfflineTests.test_physical_names_on_reverse_lane OfflineTests.test_success_ack_before_next_move OfflineTests.test_camera_failure_blocks_next_move OfflineTests.test_drift_blocks_next_move OfflineTests.test_stop_blocks_capture_and_next_move OfflineTests.test_png_color_stride_and_no_overwrite OfflineTests.test_camera_wait_timeout OfflineTests.test_camera_error_response
```

## 实机状态

ROI 接扫代码需要集成到原主工程，并配合显微镜通信后台。实机使用需要厂商驱动、SDK 和重新核准的相机及电机参数。显微镜故障时部分联动验证仍待完成。标定模板中的占位值需实测后填写。

## 贡献说明

拍照、对焦和 ROI 接扫由我开发。
电机辅助脚本由 [@lanlanyangyang222](https://github.com/lanlanyangyang222) 编写，经作者同意随本仓库发布。
