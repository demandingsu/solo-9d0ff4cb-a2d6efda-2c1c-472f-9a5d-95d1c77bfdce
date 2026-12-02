# 双语座谈补录 API（FastAPI + SQLite）

座谈散场后，录音编辑据此找出需要请译员补录的发言；译员领走几句后，
把重录成品整批交回，编辑再按发言号逐句下载。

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
7. **成品交付**：领走几句后常连着录成一份 WAV 交回。提交的是
   **16 位 PCM WAV + 每句的采样帧区间**（含起点、不含终点）：
   - 只收**本场已领发言**，每句每次提交只能标一次，区间互不重叠且落在
     **实际可读帧**内（`data` chunk 声明长度超出真实字节时按真实字节计）；
   - 整批原子生效：任一句校验失败或保存失败，**沿用本批原成品状态**；
   - 重录可只交其中几句，本次提交的几句一起替换，其他句仍可下载；
   - 每批 WAV 在存储中**只存一份**；每句成品只记录帧区间，下载时按区间取
     样点字节现拼 WAV 头，不按句复制整份录音；
   - 下载保持原采样率、声道数、位宽，区间内样点逐字节一致。

### 音频生命周期（`app/storage.py`）

- 下载在**开始时的读事务**里取成品元数据与样点；接收新成品、切分其他句都不会
  影响在途下载，它读完的始终是开始时那一版。
- 上传提交后，若旧音频已不再被任何成品引用，则立即释放；若仍有下载在途，
  推迟到**相关下载结束**（含异常/中断）再删。
- 音频与成品都放在 SQLite 里，进程重启后现有成品照常可取；启动时清理
  无成品引用的孤儿音频。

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
| GET | `/api/meetings/{id}/claims` | 认领记录，标出 `has_deliverable` 与区间 |
| POST | `/api/meetings/{id}/claims/deliverables` | **提交成品**：multipart，`audio` 为 16 位 PCM WAV，`segments` 为 JSON 区间数组，整批原子生效 |
| GET | `/api/meetings/{id}/claims/{no}/audio` | **按发言号下载单句 WAV**（只取该帧区间） |
| GET | `/api/meetings/{id}/deliverables` | 本场成品清单 |
| GET | `/health` | 健康检查；`/` 重定向到 `/docs` |

### 提交成品请求示例

```bash
curl -X POST http://localhost:8000/api/meetings/1/claims/deliverables \
  -F 'audio=@batch.wav;type=audio/wav' \
  -F 'segments=[{"statement_no":4,"start_frame":0,"end_frame":48000},
                {"statement_no":8,"start_frame":48000,"end_frame":96000}]'
```

`start_frame`/`end_frame` 是该批 WAV 中的**采样帧**（不是字节、不是秒），
区间含起点不含终点；校验失败返回 422 并列出所有问题，整批不生效。

## Docker Compose 启动

```bash
docker compose up --build
# 打开 http://localhost:8000/docs 即可在 Swagger UI 上演示
```

SQLite 数据文件位于命名卷 `api_data` 内的 `/data/recordings.db`（WAL 模式），
成品音频也存在其中。停止并清库：`docker compose down -v`。

## 本地直接运行（无 Docker 时）

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
DB_PATH=./data/recordings.db .venv/bin/uvicorn app.main:app --reload --port 8000
```

## 实测

```bash
.venv/bin/python -I tests/test_matching.py    # 配对算法单元实测，23 项
.venv/bin/python -I tests/test_audio.py       # WAV 解析/截帧单元实测，22 项
.venv/bin/python -I tests/demo_flow.py        # 真实 uvicorn + HTTP 端到端，45 项
.venv/bin/python -I tests/test_deliverables.py  # 成品交付端到端，84 项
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
- **成品整批校验**：未认领发言、同句重复标注、区间倒置、区间重叠、超出可读帧、
  非 16 位 PCM、损坏 multipart 全部 422，且原成品逐点位不变、无新 WAV 落库；
  用触发器模拟保存失败，整批回滚；
- **下载一致性**：按发言号下载的单句与原录音采样率、声道数、位宽一致，区间内
  样点逐点相等且不含相邻发言样点；立体声/22050Hz 同样原样保留；
- **存储不按句复制**：一批 N 句只存 1 份原始 WAV，每句仅记录
  `(sample_start, sample_end)`；
- **接收与切分时**：提交新成品期间旧成品仍可下载；一句在途下载时其他句照常下载；
- **在途下载读开始时版本**：封锁下载到一半时提交同句重录，下载仍拿到旧样点；
  旧音频因下载在途被推迟释放，下载结束后才删除；
- **重录只交几句**：只替换本次提交的发言，未提交的发言继续可下载；
- **重启**：重启后现有成品照常下载，孤儿音频被启动清理；
- 错误处理：未知会议 404、重复编号/区间倒置 422、重复录入 409、序号冲突 422。

## 目录结构

```
app/
  main.py        FastAPI 路由、会议级串行锁、事务与版本切换、成品提交/下载
  matching.py    顺序一致配对算法（贪心判定 + 并集补录单 + 枚举）
  audio.py       16 位 PCM WAV 严格解析、按采样帧截取与拼头
  storage.py     成品音频存储、在途下载读计数与旧音频延迟释放
  db.py          SQLite 连接、WAL、建表脚本
  schemas.py     Pydantic 模型
tests/
  test_matching.py
  test_audio.py
  demo_flow.py
  test_deliverables.py
Dockerfile
docker-compose.yml
requirements.txt
```

