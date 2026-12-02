# 双语座谈补录 API（FastAPI + SQLite）

座谈散场后，录音编辑据此找出需要请译员补录的发言。

## 业务规则

1. 一场会议录入：**发言编号**集合，以及一路译音中各**片段**的录制序号 `seq_no`
   与候选发言编号范围 `[low_no, high_no]`。
2. 配对约束：每段译音**必须**配一句发言；每句发言**最多**被一段使用；两边顺序一致
   （片段按录制序号排序后，所配发言编号严格递增）；候选必须落在区间内。
3. **补录单** = 本场全部发言中，没有出现在**任何一个可行配对**里的发言（所有可行
   配对的并集之外）。存在多个可行配对即"配对有歧义"，歧义不影响出单——只要某句发言
   在至少一个配对中能用上，就不进单。
4. **补录认领**：单上的发言每句限领一次；只能领**当前生效单**上的发言，按旧单来领
   也以现行单为准。
5. **现场补交**：片段可以按原序号补交；所有片段（含补交）按原序号合并排序后整体重算。
   重算时先把已领发言从可领池中排除（已领的留给补录）：
   - 排除后仍能配齐 → 发布新版本补录单（旧版本保留、可查）；
   - 排除后配不齐 → **退回本次补交**，不写入片段、不产生新版本，沿用原单。
6. **版本化生效单**：任意时刻只有一份 `effective=1` 的单；重算在单个 SQLite 事务内
   切换版本，配合 WAL，重算期间外部读到的始终是上一份完整生效单。

### 算法（`app/matching.py`，纯函数、无 IO）

- 把候选编号区间映射为"可用发言"上的秩区间（`bisect`）。
- 从左向右贪心取最小秩 → 每片段**最早**可行位置；从右向左贪心取最大秩 → **最迟**
  可行位置；任一步越界即不可行，O(n log m)。
- 可行时，片段 i 的可取秩覆盖 `[earliest_i, latest_i]` 的每个值，全部片段的覆盖并集
  即"至少出现在一个可行配对中的发言"，其补集就是补录单。
- 另带回溯枚举（默认上限 100 个配对，超限置 `pairings_truncated=true`），供 `/docs`
  演示直观查看所有可行配对。

## 接口一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/meetings` | 建会，录入发言编号 |
| GET | `/api/meetings`、`/api/meetings/{id}` | 会议查询 |
| POST | `/api/meetings/{id}/segments` | 首次录入译音片段，生成 v1 补录单 |
| GET | `/api/meetings/{id}/segments` | 片段列表（含每段最早/最迟可配发言） |
| POST | `/api/meetings/{id}/supplements` | 现场补交；`accepted=false` 表示退回并沿用原单 |
| GET | `/api/meetings/{id}/analysis` | 实时分析：可行性、可行配对、补录单、已领排除项 |
| GET | `/api/meetings/{id}/list` | 当前生效补录单 |
| GET | `/api/meetings/{id}/lists`、`.../lists/{version}` | 历史版本 |
| POST | `/api/meetings/{id}/claims` | 认领补录（限领一次、限现行单） |
| GET | `/api/meetings/{id}/claims` | 认领记录 |
| GET | `/health` | 健康检查；`/` 重定向到 `/docs` |

## Docker Compose 启动

```bash
docker compose up --build
# 打开 http://localhost:8000/docs 即可在 Swagger UI 上演示
```

SQLite 数据文件位于命名卷 `api_data` 内的 `/data/recordings.db`（WAL 模式）。
停止并清库：`docker compose down -v`。

## 本地直接运行（无 Docker 时）

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
DB_PATH=./data/recordings.db .venv/bin/uvicorn app.main:app --reload --port 8000
```

## 实测

```bash
.venv/bin/python -I tests/test_matching.py   # 算法单元实测，23 项
.venv/bin/python -I tests/demo_flow.py       # 真实 uvicorn + HTTP 端到端，45 项
```

实测覆盖（均通过）：

- **配对有歧义**：区间重叠产生 6 个可行配对，补录单为并集之外的 `{4,8}`；
- **每句限领一次 / 以现行单为准**：重复认领 409、领非单上发言 409；补交发布 v2 后
  按旧 v1 去领已下榜的 8 号同样 409；
- **补交撞上领单**：4 号已领后，只能配 4 号的补交片段被退回（`accepted=false`），
  片段不残留、不产生新版本、原单 `{4,8}` 原样有效；
- **重算期间并发读**：通过测试缝在重算事务提交前发起 HTTP 读，稳定读到旧版 v1
  完整单；提交后现行单切到 v2，v1 仍可经历史接口查询；
- **按原序号并入**：乱序补交的片段按 `seq_no` 排序参与分析，补交片段带
  `is_supplement` 标记；
- 错误处理：未知会议 404、重复编号/区间倒置 422、重复录入 409、序号冲突 422。

## 目录结构

```
app/
  main.py        FastAPI 路由、会议级串行锁、事务与版本切换
  matching.py    顺序一致配对算法（贪心判定 + 并集补录单 + 枚举）
  db.py          SQLite 连接、WAL、建表脚本
  schemas.py     Pydantic 模型
tests/
  test_matching.py
  demo_flow.py
Dockerfile
docker-compose.yml
requirements.txt
```
