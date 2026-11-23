# 给搭档的 GitHub 操作指南

> 从零到把自己的改动推上去，全程约 15 分钟。
> 仓库地址：`https://github.com/huzhong2008/miniworkbuddy`

---

## 0. 先确认三件事

| 检查 | 怎么做 | 期望结果 |
|---|---|---|
| 有没有被加为协作者 | 打开仓库网址能看见代码 | 能看见，说明已通过邀请 |
| 有没有 Git | PowerShell 里敲 `git --version` | 出 `git version 2.x` |
| 有没有 Python | 敲 `python --version` | 出 `Python 3.12.x` |

**没有 Git** → 装这个（国内镜像）：

```
https://registry.npmmirror.com/-/binary/git-for-windows/
```

选最新版本文件夹 → 下载 `Git-2.xx-64-bit.exe` → 一路 Next（**不要改任何选项**）。

装完**关掉所有终端窗口重开**，再敲 `git --version` 验证。

---

## 1. 克隆仓库（拿到带 Git 历史的项目）

```powershell
mkdir D:\code -Force
cd D:\code
git clone https://github.com/huzhong2008/miniworkbuddy.git
```

成功标志：

```
Cloning into 'miniworkbuddy'...
remote: Enumerating objects: ...
```

> ⚠️ 如果报 `Authentication failed`，说明协作者邀请还没接受，去邮箱点一下。

**clone 完的目录是 `D:\code\miniworkbuddy`，里面有个隐藏的 `.git` 文件夹——这就是能 push 的关键。**
你之前那个 zip 解压出来的目录没有它，所以推不上去。

---

## 2. 先确认能跑（别急着改代码）

```powershell
cd D:\code\miniworkbuddy
python -m pip install -r requirements.txt
```

国内慢就加镜像：

```powershell
python -m pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
```

然后双击 `start.bat`，浏览器打开后**右上角应显示「11 个工具已就绪」**。

---

## 3. 把你之前做的改动搬过来

你现在应该有两个目录：

```
D:\code\miniworkbuddy-zip      ← 你之前解压、改过的（旧）
D:\code\miniworkbuddy          ← 刚 clone 的（新，要往这里提交）
```

**只搬你"新加或改过"的文件**，常见的是：

| 类型 | 要不要搬 |
|---|---|
| 你写的 `.py`、`.md`、`.csv` | ✅ 要 |
| `.env`（含 API key） | ❌ **绝对不要** |
| `vendor\`（如果那个 AI 给你建的依赖目录） | ❌ 不要 |
| `output\`（生成的成品） | ❌ 不要 |
| `.venv\`、`__pycache__` | ❌ 不要 |

**最稳的办法**：在资源管理器里把两个文件夹并排，手动挑文件复制过去。

拷完检查一下有没有误带：

```powershell
git status
```

**列表里绝对不能出现**：`.env`、`vendor/`、`output/`、`__pycache__/`。
出现了就先删掉，或者加进 `.gitignore`。

---

## 4. 建分支（养成习惯，别直接改 main）

```powershell
cd D:\code\miniworkbuddy
git switch -c feat/你的名字
```

分支名随便起，含义清楚就行，比如 `feat/partner-ui`。

---

## 5. 提交并推送

```powershell
git add .
git commit -m "feat: 补充 XXX"
git push -u origin feat/你的名字
```

**第一次 push 会弹授权窗口**：

```
点 "Sign in with your browser"
→ 浏览器里点 "Authorize git-ecosystem"
→ 回到命令行，自动推完
```

推成功后终端会显示：

```
 * [new branch]      feat/你的名字 -> feat/你的名字
```

---

## 6. 提 PR，让对方合并（推荐）

推送后打开仓库网页，会出现黄色按钮 **`Compare & pull request`**：

```
点它 → 写一句说明 → Create pull request
→ 对方点 Merge pull request
```

合并后你本地切回 main 并拉取：

```powershell
git switch main
git pull
```

---

## 7. 之后的日常（三条命令）

```powershell
git pull                          # 开工先拉
git add . && git commit -m "说明"  # 改完提交
git push                          # 推到云端
```

---

## 8. 常见错误对照

| 报错 | 原因 | 解决 |
|---|---|---|
| `not a git repository` | 目录不对 | `cd` 到有 `.git` 的目录 |
| `Authentication failed` | 邀请没接受 / 未授权 | 邮箱接受邀请，重新 push 并授权 |
| `failed to push some refs` | 远程有你没有的提交 | `git pull --rebase` 再 push |
| `Please tell me who you are` | 没配身份 | `git config --global user.name "名字"` 和 `user.email "邮箱"` 各跑一次 |
| `fatal: pathspec 'xxx' did not match` | 文件名不对 | `git status` 看实际文件名 |
| push 卡住/超时 | 网络问题 | 重试，或换时间再推 |

---

## 9. 绝对不要做的事

| ❌ 不要 | 原因 |
|---|---|
| `git push --force` | 会覆盖别人的提交，历史丢失 |
| 提交 `.env` | 你的 API key 就公开了 |
| 提交 `vendor/`、`.venv/` | 仓库瞬间膨胀几十万文件 |
| 直接改 `main` 分支 | 容易冲突，走分支 + PR |
| 删 `.git` 文件夹 | 就变成没历史的文件夹了 |

---

## 10. 验收：确认你真的推上去了

```powershell
git log --oneline -3
```

应该能看到**你自己的提交**（作者是你的名字）。

再去网页刷新，`Commits` 里也能看到。

---

## 一句话总结

```
装 Git → clone → 装依赖 → 把改动的文件搬进 clone 目录
→ git switch -c 分支 → add/commit/push → 提 PR
```

**关键是：改动必须发生在 clone 出来的那个目录里**，不是 zip 解压的那个。
