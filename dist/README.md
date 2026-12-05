# dist / 免安装体验包

`TripCraft-体验版.zip` 是当前代码的打包快照，解压即可跑，适合不想碰 Git 的人。

**这个包会随代码更新重新生成。** 拿到旧包的话，直接重新下载覆盖即可（建议先删旧目录）。

## 三步跑起来

1. 装 Python 3.12（安装第一屏勾选 **Add python.exe to PATH**）
2. 解压到 `D:\code\tripcraft`
3. 进目录打开 PowerShell：

```powershell
python -m pip install -r requirements.txt
```

然后双击 `start.bat`（或 `更新并启动.bat`，后者会先拉取最新代码）。

## 不需要 API Key

默认是「离线模拟模式」，不花钱、不联网（除天气）也能跑完整流程，能出图和 Word。

想用真模型：界面右上角「⚙ 选择大模型」里粘贴自己的 key，取消勾选离线模式即可。

## 版本

界面右上角显示 **14 个工具** 即为最新版。数量不对说明在跑旧代码，重启服务试试。