---
name: github-push
description: 把本地项目初始化 git 仓库并推送到 GitHub（含 gh 认证、.gitignore、私有仓库创建、workflow 权限补齐、打 tag 触发 CI、发布 GitHub Release）。当用户要求"推到 GitHub / 上传到 GitHub / 初始化 git 仓库并推送 / 触发 CI 构建 / 发布 Release"时使用。
---

# GitHub 推送

把当前目录初始化 git 仓库、提交并推送到 GitHub（私有仓库），并支持打 tag 触发 CI。

## 前置检查

```bash
git --version
gh --version && gh auth status   # 没装 gh：brew install gh
```

## 步骤

### 1. 认证（首次/无 workflow 权限时）

```bash
gh auth login --hostname github.com --git-protocol https --web --skip-ssh-key --scopes repo,workflow
```

- 设备码会打印在输出里，让用户在浏览器打开 `https://github.com/login/device` 输入并授权。
- **必须带 `--scopes repo,workflow`**：推送 `.github/workflows/*` 需要 `workflow` 权限，
  否则会报 `refusing to allow an OAuth App to create or update workflow`。
- 若已登录但缺 workflow：`gh auth login ... --scopes repo,workflow` 重新走一次（比 `gh auth refresh` 稳）。

### 2. 配置 git 凭据

```bash
gh auth setup-git    # 否则 HTTPS 推送报 "could not read Username"
```

### 3. .gitignore（务必先写，防泄露 .env 密钥）

至少排除：`.env`、`__pycache__/`、`dist/`、`build/`、`runs/`、`*.log`、大体积数据工件。

### 4. 初始化并提交

```bash
git init
git add -A
git status --short          # 检查没有 .env / 大文件混入
git commit -m "..."         # 提交信息末尾附 Co-Authored-By 见项目约定
```

### 5. 创建私有仓库并推送

```bash
gh repo create <name> --private --source . --remote origin --push
# 或已有仓库：git remote add origin <url> && git push -u origin master
```

### 6. 打 tag 触发 CI（可选）

```bash
git tag v0.1.0 && git push origin v0.1.0
gh run list --repo <owner>/<name> --limit 3      # 查看触发
gh run watch <run-id> --repo <owner>/<name> --exit-status
```

### 7. 发布 GitHub Release

CI 跑完后，把构建产物（artifact）下载并挂到 Release 上：

```bash
# 1) 下载产物（artifact 名见工作流的 actions/upload-artifact 的 name）
mkdir -p /tmp/rel && cd /tmp/rel
gh run download <run-id> --repo <owner>/<name> -n zstp-mac-dmg
gh run download <run-id> --repo <owner>/<name> -n zstp-win-setup

# 2) 创建 Release 并上传文件（--notes 用 heredoc 写发布说明）
gh release create <tag> --repo <owner>/<name> \
  --title "标题（含版本号）" \
  --notes "$(cat <<'EOF'
## 发布说明
- 下载、首次打开的安全提示（未签名）、API Key 填写流程
EOF
)" \
  ./zstp.dmg ./zstp-setup.exe
```

- `gh release create <tag>` 若 tag 已存在会报错；已有 tag 用 `gh release upload <tag> <files>` 追加资产。
- 查看：`gh release view <tag> --repo <owner>/<name>`。
- 发布后把下载链接（`https://github.com/<owner>/<name>/releases/tag/<tag>`）给用户。

## 常见坑

- **workflow 权限报错** → 见步骤 1，重新登录带 `--scopes repo,workflow`。
- **`could not read Username for 'https://github.com'`** → 跑 `gh auth setup-git`。
- **`gh run watch` 需要 run-id** → 先 `gh run list` 取 id。
- **设备码超时 `context deadline exceeded`** → 用户 1–2 分钟内完成授权，超时重新发起。
- **推送前检查 `.env` 已被排除**：`git status --short` 里绝不能出现 `.env`。

## 本项目约定

- 仓库：`wildfengsheng/zstp`（私有）
- 主分支 `master`；CI 工作流 `.github/workflows/build-desktop.yml` 由 `v*` tag 触发
- 大数据文件（xlsx/pdf/csv/生产力3.html）与运行时目录不进版本库
