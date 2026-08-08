# 数学建模资源分享与 LaTeX 协作平台

面向数学建模队伍的轻量 Overleaf 式本地平台。平台用于集中分享建模资料、AI 生成文件和完整论文项目，并支持多人同时编辑 LaTeX、实时查看在线成员与远程选区、编译最新修订和恢复历史版本。

## 快速启动

Windows 下双击 `start.bat`，脚本会检查并安装缺失的 Python 依赖。

也可以手动启动：

```powershell
python -m pip install -r requirements.txt
python server.py
```

浏览器访问：

```text
http://localhost:8501
```

同一局域网内的队友使用主机 IP，例如 `http://192.168.1.10:8501`。

默认队员密码是 `math2024`，默认管理员密码是 `admin2024`。这是三人临时工具，管理员权限仅用于删除文件、修改状态和管理监控目录。

## 多人协作

- CodeMirror 6 LaTeX 编辑器与语法高亮；
- Yjs CRDT 增量协作，三人可以同时插入和删除，不采用整篇覆盖；
- 在线成员、颜色和远程选区；
- SSE 自动重连，服务端持久化 YDoc，重启后继续合并；
- 更新真实落盘后才显示“已保存”；
- 自动编译防抖，同一文档串行编译；
- 旧修订的编译结果不会覆盖新 PDF；
- Ctrl+Enter 等待所有更新落盘后编译；
- 自动快照、编译前快照、版本列表和历史恢复。

协作状态保存在 `_collab_state/`，历史版本保存在 `_revisions/`。二者都是运行时目录。

## LaTeX 项目

共享文件具有独立的物理存储名和逻辑项目路径，例如：

```text
main.tex
sections/q1.tex
tables/q1_core_tables.tex
figures/result.png
```

编译时会按逻辑路径重建项目树，因此 `\input{sections/q1}` 和图片、表格引用可以正常工作。

- 片段文件会自动包装为 `ctexart`；
- 主文件和所有依赖内容共同决定缓存键；
- XeLaTeX 正常执行两遍；
- 成功和失败都有编译日志；
- PDF 与日志缓存自动限制数量；
- 默认优先使用 `D:/texlive/2025/bin/windows`，随后查找系统 PATH。

## 文件共享

- 支持同时上传多个文件；
- 支持上传目录并保留相对路径；
- 同一逻辑路径的重复上传作为新版本保存；
- 默认仅显示每个路径的最新版，可切换查看全部版本；
- 文件列表可按名称/路径、状态和题目筛选；
- 不支持在线预览的格式仍会显示并允许下载；
- 支持粘贴 AI 文本并指定文件名；
- 后台同步监控目录，首页不会因为扫描文件而阻塞；
- `.aux/.log/.out/.toc` 等 LaTeX 构建产物不会被导入。

常见格式支持 Markdown、LaTeX、代码、JSON、CSV、Excel、图片、PDF、Jupyter Notebook 和纯文本。其他非可执行格式作为下载文件共享。

## 监控目录

管理员可以在侧栏添加或移除本地项目目录。服务每 3 秒检查一次：

- 路径、大小和修改时间未变化时不重新哈希；
- 正在写入或刚更新不足 5 秒的文件暂不导入；
- 内容变化后创建新共享版本，不覆盖旧版本；
- 逻辑路径相对于监控根保存。

当前配置位于 `watch_config.json`。

## 配置

| 环境变量 | 默认值 | 说明 |
|---|---:|---|
| `AI_HUB_PASSWORD` | `math2024` | 队员密码 |
| `AI_HUB_ADMIN_PASSWORD` | `admin2024` | 管理员密码 |
| `AI_HUB_MAX_UPLOAD_MB` | `50` | 单文件上传上限 |
| `AI_HUB_SECRET` | 内置开发值 | Cookie 签名密钥 |

示例：

```powershell
$env:AI_HUB_PASSWORD = "team-password"
$env:AI_HUB_ADMIN_PASSWORD = "admin-password"
python server.py
```

## 前端构建

运行平台不需要 Node.js，因为构建产物 `static/editor.bundle.js` 已保存在项目中。修改 `frontend/editor.js` 后才需要：

```powershell
npm install
npm run build:editor
```

## 测试

```powershell
python -m py_compile server.py
python -m unittest discover -s tests -v
```

测试覆盖并发 CRDT 合并、重启持久化、历史恢复、监控快速跳过、LaTeX 依赖缓存、逻辑目录、多文件上传和共享版本列表。

## 主要文件

```text
server.py                  Flask 服务、页面、协作与编译
frontend/editor.js         CodeMirror/Yjs 编辑器源码
static/editor.bundle.js    浏览器可直接加载的构建产物
tests/                     自动化测试
shared_files/              共享文件版本池
file_meta.json             文件元数据
activity_log.json          最近活动
watch_config.json          监控目录
_latex_cache/              PDF/日志缓存
_collab_state/             持久化 CRDT 状态
_revisions/                文档历史快照
```

`shared_files/`、运行状态 JSON、协作状态、历史快照和 LaTeX 缓存均在运行时生成，已通过 `.gitignore` 排除，不会随源码上传。
