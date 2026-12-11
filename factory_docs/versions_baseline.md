# 依赖版本基线

新建仓库与既有仓库升级时，此表为目标版本。先改此表，再逐仓更新清单、重生成 lock、跑测试。

## 运行时

| 项 | 基线 |
|---|---|
| Python | 3.15.2（mise.toml 及 Docker 镜像 python:3.15.2-slim） |
| Node | 26.13.0 |

## Python 库

| 库 | 基线 | 库 | 基线 |
|---|---|---|---|
| FastAPI | 0.162.2 | httpx | 0.28.1 |
| Uvicorn | 0.54.0 | aiohttp | 3.14.5 |
| Pydantic | 2.14.3 | websockets | 17.4 |
| SQLAlchemy | 2.1.8 | docker-py | 7.2.0 |
| Alembic | 1.20.1 | pytest | 9.2.0 |
| PyYAML | 6.0.4 | Pillow | 13.0.0 |
| requests | 2.34.2 | Playwright（Python） | 1.64.1 |

## JS 库

| 库 | 基线 | 库 | 基线 |
|---|---|---|---|
| React / ReactDOM | 19.3.1 | Electron | 44.12.0 |
| Vite | 8.4.1 | electron-builder | 26.15.3 |
| TailwindCSS | 4.3.4 | Playwright（JS） | 1.64.1 |
| TypeScript | 5.9.3 | Vitest | 5.1.2 |
| TanStack Query | 5.106.0 | Motion | 15.0.2 |

## 不适用范围

- obot（Android 工具链）、fancy_mac（Swift，无外部依赖）：独立轨道，本表不适用。
- great_websites 的 TypeScript 双轨及 Next/Prisma/Supabase 栈：仓内管理，仅共享库对齐本表。
- 各仓包管理器（npm/pnpm）保持现状。
