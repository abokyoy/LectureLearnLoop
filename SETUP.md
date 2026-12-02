# 新机器上手指南（跨机开发交接）

> 面向：换一台电脑继续开发的 Agent / 开发者。读完此文件即可把项目跑起来。
> 最高优先级工作规范见根目录 `AGENTS.md`，本文件只讲「怎么把环境搭起来并运行」。

---

## 0. 仓库与分支（唯一事实）

- 仓库地址：`https://github.com/abokyoy/LectureLearnLoop.git`
- 开发分支：**`main`**（所有最新代码都在这条线上，没有其他并行分支）
- 后端服务默认端口：**9992**（由 `server/.env` 的 `SERVER_PORT` 决定，见第 3 节）

---

## 1. 环境前置要求

| 依赖 | 版本 | 说明 |
|------|------|------|
| Python | 3.12+ | 当前机器用 3.12.0，全局安装（项目不带 venv） |
| Node.js | 20+（当前 22.16） | 构建 Electron 桌面客户端用 |
| PostgreSQL | 14+ | 主数据库；后端 `DB_BACKEND=postgres` |
| 操作系统 | Windows | 启动脚本为 PowerShell（`.ps1`） |

---

## 2. 克隆代码

```powershell
git clone https://github.com/abokyoy/LectureLearnLoop.git
cd LectureLearnLoop
git checkout main
```

**若 clone/pull 卡在连接**（本机 git 常配了个 127.0.0.1:10808 的代理，代理软件没开就不通），改用直连：

```powershell
git -c http.proxy='' -c https.proxy='' clone https://github.com/abokyoy/LectureLearnLoop.git
```

或把 V2RAYN 代理软件启动起来（路径见 AGENTS.md 第十一节）。

---

## 3. 后端（Flask + PostgreSQL）

```powershell
# 1) 装依赖
pip install -r server/requirements.txt

# 2) 配置密钥：复制模板，填真实值
Copy-Item server/.env.example server/.env
# 编辑 server/.env，至少填：
#   SERVER_PORT=9992          ← 本机实际运行端口（默认模板写 6001，本项目用 9992）
#   JWT_SECRET=<自己生成一个随机串>
#   DEEPSEEK_API_KEY=<你的 DeepSeek 密钥>
#   PG_PASSWORD=<本机 PostgreSQL 密码>
#   VL_API_KEY=<硅基流动视觉模型密钥，错题分析用>
#   DB_BACKEND=postgres

# 3) 确保 PostgreSQL 里有 lecturelearnloop 库（首次需建库）
#    psql -U postgres -c "CREATE DATABASE lecturelearnloop;"
#    表结构由 server/database/schema_postgres.py 在服务启动时按需建立

# 4) 启动后端
python server/app.py
# 浏览器打开 http://127.0.0.1:9992 即为 Web 端
```

> ⚠️ `server/.env`、`.qoder/mcp.json`、任何 `*.key` **都不入库**（含密钥），新机器必须自己配。
> ⚠️ 后端代码改了要重启服务才生效。

---

## 4. 桌面客户端（Electron）

```powershell
cd desktop
npm install          # 依赖 desktop/_opustgz/*.tgz 本地包（已随仓库提交）
npm start            # 正常运行
npm run start:debug  # 带 CDP 调试端口 9222，供自动化测试用
```

> 若 npm 走代理报错：本机 npm 用 `npm.cmd`，且 npmmirror 镜像不要走代理。
> 桌面客户端连的就是第 3 节起的后端（默认 http://127.0.0.1:9992）。

---

## 5. 一键启动（推荐日常用）

根目录 `start_app.ps1` 会自动「查端口→起后端→开客户端」：

```powershell
# 默认：起后端 + 开打包好的便携版 exe（需先打包，见第 6 节）
powershell -ExecutionPolicy Bypass -File .\start_app.ps1

# 开发模式：直接从 desktop/ 源码起 Electron，带 CDP 9222
powershell -ExecutionPolicy Bypass -File .\start_app.ps1 -Dev
```

---

## 6. 打包便携版 exe（发布/自测用）

```powershell
powershell -ExecutionPolicy Bypass -File .\server\tests\p7_package.ps1
# 产物在 dist\win-unpacked\LectureLearnLoop.exe
```

---

## 7. 验证功能是否正常（Agent 自检唯一依据）

统一调试日志：`logs/debug_trace.jsonl`（前端 `/api/debug/log` + 后端 `debug_logger.log()` 共同写入）。
判断功能是否跑通，读这个日志确认执行路径，**不要只靠界面点或用户主观反馈**。

---

## 8. 目录速查

| 路径 | 用途 |
|------|------|
| `server/` | Flask 后端（`app.py` 入口，`routes_*.py` 各模块路由，`services/` 业务逻辑） |
| `server/templates/pages/` | Web 页面模板 |
| `server/static/` | 前端静态资源（css/icons/vendor 等） |
| `desktop/` | Electron 桌面客户端（`main.js` 主进程，`pet_*.js` 桌宠，`xz_*.js` 小智语音） |
| `docs/原则/` | 架构/UI/测试等各类工作原则 |
| `docs/开发日志/` | 每轮开发记录（业务变更详述） |
| `docs/掉坑笔记/` | 已踩过的坑，动手前先扫一眼 |
| `design/` | UI 设计稿与截图 |

---

## 9. 已知坑（新机器最容易撞）

1. **代理导致 git/npm/pip 不通** → 见第 2 节直连参数，或启动 V2RAYN。
2. **端口不是 5000，是 9992** → 以 `server/.env` 的 `SERVER_PORT` 为准。
3. **密钥文件不在仓库里** → `.env` / `mcp.json` 要自己建，否则后端起不来或 LLM 调用失败。
4. **数据库要用 PostgreSQL** → `DB_BACKEND` 若退回 sqlite 会静默建空库，出现「数据丢失」假象。
5. **PowerShell 不支持 `&&`** → 命令用 `;` 分隔。

---

*本文件最后更新：2026-12-02*
