# 数学建模资源分享与 LaTeX 协作平台

面向数学建模队伍的轻量自托管协作平台。它把论文资料、代码与 LaTeX 文档集中在一台主机上，让三名队员通过浏览器同步编辑、编译和查看论文内容。

项目的核心目标不是替代完整的云端文档套件，而是在比赛期间提供一个可控、低成本的 Overleaf 式协作工作台。主机可在局域网内共享，也可通过 `ngrok` 将临时 HTTPS 地址发给异地队友。

## 核心功能

### LaTeX 协作编辑与 PDF 预览

CodeMirror 6 编辑器与 Yjs CRDT 协作机制支持多人同时修改同一份 LaTeX 文档。服务端会保存协作状态、串行处理编译任务，并在右侧显示最新 PDF 和编译结果。

![LaTeX 源码编辑、PDF 预览与编译历史](docs/images/latex-editor-and-pdf-preview.png)

### 资料共享、预览与版本管理

队员可上传论文、数据、代码和图片；平台会保留同一逻辑路径的历史版本，支持在线预览常见格式、下载原始文件和标记文件状态。

![共享 PDF 的在线预览和版本状态](docs/images/file-preview-and-versioning.png)

### 比赛资料工作台

上传文件或完整目录、粘贴 AI 生成内容、按题目和状态筛选资源，并可由管理员监控本地目录后自动导入新文件。

![资源工作台](docs/images/resource-workspace.png)

## 三人协作流程

```mermaid
flowchart LR
    H["主机电脑<br/>Flask + XeLaTeX"] -->|局域网或 ngrok HTTPS| A["队员 A 浏览器"]
    H -->|局域网或 ngrok HTTPS| B["队员 B 浏览器"]
    H -->|局域网或 ngrok HTTPS| C["队员 C 浏览器"]
    H --> D["共享文件、协作状态与版本快照"]
```

1. 一名队员在自己的电脑启动平台和 XeLaTeX 环境。
2. 同一局域网内可直接访问主机 IP；异地协作时，另开终端运行：

   ```powershell
   ngrok http 8501
   ```

3. 将 ngrok 输出的 HTTPS 地址发送给两位队友。
4. 三人登录后即可编辑 LaTeX、上传资料、编译并查看历史版本。

> 免费 ngrok 地址通常会在重启后变化，需要把新地址重新发送给队友。不要在公开渠道发布比赛期间使用的链接、密码或论文内容。

## 快速启动

### 环境要求

- Python 与 `pip`
- XeLaTeX，例如 TeX Live；用于 LaTeX 编译
- Node.js，仅在修改前端编辑器后需要
- ngrok，仅在需要跨网络协作时需要

### 本地启动

Windows 下可双击 `start.bat`，它会检查并安装缺失的 Python 依赖。

也可以在 PowerShell 中手动启动：

```powershell
python -m pip install -r requirements.txt

$env:AI_HUB_PASSWORD = "设置一个队员密码"
$env:AI_HUB_ADMIN_PASSWORD = "设置一个不同的管理员密码"
$env:AI_HUB_SECRET = "设置一串随机且足够长的密钥"

python server.py
```

浏览器访问 `http://localhost:8501`。局域网中的队友可以使用 `http://主机IP:8501` 访问。

## 安全与数据提醒

- 通过 ngrok 分享前，务必设置不同的队员密码、管理员密码和 `AI_HUB_SECRET`；不要使用仓库中的开发默认值。
- 本项目适合可信赖的小队短期协作，不是面向公网的生产级文档服务。
- 上传的文件、文件元数据、协作状态、历史快照和 LaTeX 缓存保存在主机电脑运行目录中，并被 Git 忽略。比赛期间应定期备份 `shared_files/`、`file_meta.json`、`_collab_state/` 和 `_revisions/`。
- GitHub 仓库只保存平台源码和演示截图，不保存正在协作的论文或比赛资料。

## 技术实现

- **后端**：Flask、Python
- **协同编辑**：Yjs / y-py、SSE、CodeMirror 6
- **编译**：XeLaTeX，两遍编译与依赖缓存
- **文件处理**：Pandas、OpenPyXL、Pillow
- **前端构建**：esbuild

## 开发与测试

修改 `frontend/editor.js` 后，重新构建浏览器可直接加载的文件：

```powershell
npm install
npm run build:editor
```

运行测试：

```powershell
python -m py_compile server.py
python -m unittest discover -s tests -v
```

## 项目结构

```text
server.py                  Flask 服务、页面、协作与编译
frontend/editor.js         CodeMirror/Yjs 编辑器源码
static/editor.bundle.js    浏览器直接加载的编辑器构建产物
docs/images/               README 演示截图
tests/                     自动化测试
start.bat                  Windows 一键启动脚本
```

## 当前边界

- 单台主机保存协作数据，主机离线时队友无法继续访问。
- 默认面向三人左右的短期比赛协作，不提供复杂账户体系或云端多租户部署。
- 每次启动 ngrok 后应核对共享地址，并只将链接发送给队友。
