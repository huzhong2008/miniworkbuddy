# 任务书：帮用户把本地改动提交到 GitHub

> **读者是 AI 助手**（不是人类）。请按步骤执行，每步都有判定标准；拿不准时**先问用户，不要猜**。
> 目标：让用户的改动出现在远程仓库里，并带上他自己的 commit 记录。

---

## 一、背景事实（已确认，不需要再查）

- 远程仓库：`https://github.com/huzhong2008/miniworkbuddy.git`（私有）
- 用户**已被加为协作者**（若 push 报 403/404，说明邀请未接受，先让用户去邮箱点接受）
- 项目是纯 Python：网页界面用标准库 `http.server`，工具层为 `tools/*.py`，数据在 `data/*.csv`
- 依赖：`openai`、`matplotlib`、`python-docx`（列在 `requirements.txt`）
- 项目的启动入口是根目录的 `start.bat`
- **重要**：用户此前是从 zip 解压使用的，那个目录**没有 `.git`**，无法直接 push。这就是本任务要解决的核心问题。

---

## 二、需要你先向用户确认的三件事

1. **旧目录在哪**（他之前解压、改过代码的那个文件夹，可能在 `Downloads`、`Desktop` 或 `D:\code` 下）
2. **他新增/修改了哪些文件**（他应该知道；让他列一下，或你对比后给他确认）
3. **本机是否已装 Git**（`git --version`）

---

## 三、执行步骤

### 步骤 1：检查环境

```powershell
git --version
python --version
```

**判定**：

| 结果 | 处理 |
|---|---|
| 两者都出版本号 | 继续步骤 2 |
| Git 缺失 | 从国内镜像装：`https://registry.npmmirror.com/-/binary/git-for-windows/`，选最新版本目录下的 `Git-2.xx-64-bit.exe`，一路默认安装。**装完必须重开终端**再验证 |
| Python 缺失 | 装 Python 3.12，安装第一屏必须勾选 `Add python.exe to PATH` |

### 步骤 2：克隆到干净目录

```powershell
New-Item -ItemType Directory -Force -Path "D:\code" | Out-Null
cd D:\code
git clone https://github.com/huzhong2008/miniworkbuddy.git
```

**判定**：出现 `D:\code\miniworkbuddy\.git` 即成功。

**失败处理**：
- `Authentication failed` → 让用户接受协作者邀请后重试
- 网络超时 → 重试 2 次；仍失败则告知用户"网络到 GitHub 不稳定，稍后再试"

### 步骤 3：安装依赖并验证能跑

```powershell
cd D:\code\miniworkbuddy
python -m pip install -r requirements.txt
```

慢的话加国内镜像：

```powershell
python -m pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
```

**验证**（可选但推荐）：

```powershell
python app.py --mock
```

出现 `== 完成：...` 即说明环境正常。

### 步骤 4：找出旧目录里"真正需要提交"的文件

把旧目录（记为 `$OLD`）和克隆目录（`D:\code\miniworkbuddy`，记为 `$NEW`）做一次文件名对比：

```powershell
$OLD = "把旧目录路径填这里"
$NEW = "D:\code\miniworkbuddy"

$oldFiles = Get-ChildItem $OLD -Recurse -File |
  Where-Object { $_.FullName -notmatch '\\(\.git|\.venv|venv|vendor|output|__pycache__|\.idea)\\' } |
  ForEach-Object { $_.FullName.Substring($OLD.Length).TrimStart('\') }

$newFiles = Get-ChildItem $NEW -Recurse -File |
  Where-Object { $_.FullName -notmatch '\\(\.git|\.venv|venv|vendor|output|__pycache__|\.idea)\\' } |
  ForEach-Object { $_.FullName.Substring($NEW.Length).TrimStart('\') }

Write-Output "== 只在旧目录里有的文件（新增）=="
Compare-Object $newFiles $oldFiles | Where-Object SideIndicator -eq '=>' | ForEach-Object { $_.InputObject }

Write-Output "== 内容不同但两边都有的文件（修改）=="
foreach ($rel in ($oldFiles | Where-Object { $newFiles -contains $_ })) {
  $a = Join-Path $OLD $rel; $b = Join-Path $NEW $rel
  if ((Get-FileHash $a).Hash -ne (Get-FileHash $b).Hash) { Write-Output $rel }
}
```

**把这两份列表给用户看，让他确认**：这些就是他这次要提交的改动吗？

### 步骤 5：把这些文件拷进克隆目录

**只拷步骤 4 确认过的文件**。逐个复制，保留相对路径。

**绝对不要拷**（即使出现在列表里）：

| 禁止 | 原因 |
|---|---|
| `.env` | 含 API key，会泄露 |
| `vendor\`、`.venv\` | 依赖目录，会把仓库撑爆 |
| `output\` 下的文件 | 生成的成品，不该入库 |
| `__pycache__\` | Python 缓存 |
| 任何 `.exe` / `.dll` | 二进制依赖 |

如果用户坚持要提交某个"看起来像依赖"的目录，**先劝阻并解释原因**。

### 步骤 6：检查暂存区（关键）

```powershell
cd D:\code\miniworkbuddy
git status
```

**判定标准**：列表里**不能**出现 `.env`、`vendor/`、`output/`、`__pycache__/`。

出现了就：

```powershell
git restore --staged <那个文件>   # 从暂存区移除
```

必要时补 `.gitignore`：

```powershell
Add-Content .gitignore "`nvendor/`n*.log`n"
```

### 步骤 7：提交（用分支，不要直接推 main）

```powershell
git switch -c feat/partner
git add .
git commit -m "feat: 搭档补充的实现"
```

**push 前先配置身份**（如果没配过，会报 `Please tell me who you are`）：

```powershell
git config --global user.name "他的名字"
git config --global user.email "他的邮箱"
```

### 步骤 8：推送

```powershell
git push -u origin feat/partner
```

**第一次会弹授权窗口**：选 `Sign in with your browser` → 浏览器里点 `Authorize` → 回来自动完成。

**成功标志**：

```
 * [new branch]      feat/partner -> feat/partner
```

**失败处理**：
- `failed to push some refs` → `git pull --rebase origin main` 后重试
- **禁止使用 `git push --force`**

### 步骤 9：告诉用户后续两步

1. 打开仓库网页 → 会出现 `Compare & pull request` 黄色按钮 → 点它 → 创建 PR
2. 让仓库所有者（huzhong2008）点 `Merge pull request`

---

## 四、完成后必须回报给用户的内容

1. 克隆到了哪个目录
2. 提交了哪些文件（列表）
3. 分支名是什么
4. push 是否成功（贴出最后两行输出）
5. 是否还有失败/待确认的事项

---

## 五、禁止事项（重要）

| 禁止 | 为什么 |
|---|---|
| `git push --force` | 会覆盖别人的提交，历史丢失 |
| 把 `.env` 提交上去 | API key 会公开 |
| 把 `vendor/`、`.venv/` 提交 | 仓库膨胀到几十万文件，无法使用 |
| 删掉 `.git` 后重新 init 再强推 | 会与远程历史冲突 |
| 不确认文件列表就直接 `git add .` | 容易误提交垃圾文件 |

---

## 六、如果网络一直推不上去

按顺序尝试，并在每次失败后向用户报告具体错误：

1. 重试 3 次，间隔 30 秒
2. 让用户开手机热点再试
3. 仍然失败 → 告诉用户"先本地提交（`git commit` 已完成），等网络恢复再 `git push`，代码不会丢"

**切记**：本地 commit 成功后，工作已经保存了，push 只是同步。不要因为推送失败就重做一遍。
