# dist / 免安装体验包

下载 `TripCraft-体验版.zip` 解压即用，适合不想碰 Git 的人。

## 三步跑起来

1. 装 Python 3.12（安装第一屏勾选 **Add python.exe to PATH**）
2. 解压到 `D:\code\tripcraft`
3. 进目录打开 PowerShell：

```powershell
python -m pip install -r requirements.txt
```

然后双击 `start.bat`。

## 不需要 API Key

默认是「离线模拟模式」，不花钱、不联网（除天气）也能跑完整流程，能出图和 Word。

想用真模型：界面右上角「⚙ 选择大模型」里粘贴自己的 key，取消勾选离线模式即可。

## 版本

本包随源码一同更新。想拿最新版，直接 `git pull` 即可，不需要重新下载。