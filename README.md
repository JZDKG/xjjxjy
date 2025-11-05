# Course Bot (FastAPI + Jinja2 + HTMX)

## 准备环境

```bash
cd /Users/tankui/PycharmProjects/PythonProject
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -U pip setuptools wheel
python -m pip install -r requirements.txt
```

## 本地运行

```bash
source /Users/tankui/PycharmProjects/PythonProject/.venv/bin/activate
uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

访问 http://127.0.0.1:8000

## 功能简介
- 主页表单：输入目标 URL 与可选 Token（Bearer）。
- HTMX 提交至 `/api/request`，在页面内回显状态码与返回文本前 2000 字符。
- 健康检查：`/healthz` 返回 `{ "status": "ok" }`。

## 备注
- 无持久化、无代理；如需扩展可后续增加。

## 打包为“点开即用”应用（PyInstaller）

以下方案会将 Python 与依赖、模板与静态资源一并打包，产物为一个可执行文件，双击即可启动并自动打开浏览器。

1. 安装打包工具

```bash
source /Users/tankui/PycharmProjects/PythonProject/.venv/bin/activate
python -m pip install pyinstaller
```

2. 生成可执行文件（macOS/Linux）

```bash
cd /Users/tankui/PycharmProjects/PythonProject
pyinstaller --noconfirm --clean \
  --name CourseBot \
  --onefile \
  --add-data "templates:templates" \
  --add-data "static:static" \
  app/entry.py

# 产物在 dist/CourseBot，可直接双击或在终端运行
open dist/CourseBot
```

3. Windows（在 Windows 机器上执行）

```powershell
# 一键脚本（推荐）：
scripts/build_win.ps1

# 或手动执行：
pyinstaller --noconfirm --clean ^
  --name CourseBot ^
  --onefile ^
  --add-data "templates;templates" ^
  --add-data "static;static" ^
  app/entry.py

# 产物在 dist\CourseBot.exe，双击即可
```

## 使用 GitHub Actions 自动构建安装包（Windows x86/x64、macOS arm64）

仓库已包含工作流：`.github/workflows/build-windows.yml`（多平台矩阵）

- 手动触发：GitHub → Actions → Build Binaries → Run workflow。
- 自动触发：推送到 `main/master` 分支会自动构建。
- 下载方式：进入对应 Workflow Run → Artifacts 下载：
  - `CourseBot-windows-x64`（x64 可执行）
  - `CourseBot-windows-x86`（x86 可执行）
  - `CourseBot-macos-arm64`（Apple Silicon 可执行）

注意
- Actions 在 Windows/macOS Runner 上用 PyInstaller 打包，无需本地环境。
- 若需要产出带图标或 Release 产物，我可以再加上 `upload-release-asset`/`softprops/action-gh-release`。

说明
- 程序入口为 `app/entry.py`，会自动在默认浏览器打开 `http://127.0.0.1:8000`。
- 已适配 PyInstaller 资源路径，模板与静态文件会随可执行文件正确加载。
- 如需指定端口/主机，可设置环境变量：`COURSEBOT_HOST=0.0.0.0 COURSEBOT_PORT=8080`。

