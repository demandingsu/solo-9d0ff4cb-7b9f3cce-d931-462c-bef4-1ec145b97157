# 电台口播补录剪接服务

把同一段口播的**原录**和最多 **3 版补录**按句拼回完整成片：在成片采样点上限内，
自动选出**换版次数最少**的剪法，输出成片 WAV 和逐段清单；无解时说明原因、不生成成片。

另带 **ABX 辨听**：制作人从两个已完成任务的成片中截出同一句作 A、B 开场，
听众领题后反复试听 A / B / X（X 与 A 或 B 完全相同），回答 X 与哪段相同，
用于判断两种剪法能不能被听出差别。

## 运行

### Docker Compose（推荐）

```bash
docker compose up --build
# 服务监听 http://localhost:8000 ，交互式文档在 http://localhost:8000/docs
```

任务产物（meta / manifest / 成片 WAV）与辨听数据（`abx.db` + 场次音频）持久化在
命名卷 `splicer-data`（容器内 `/data/jobs`、`/data/abx`），重启后仍在。

### 本地开发

```bash
pip install -r requirements-dev.txt
uvicorn app.main:app --reload          # 服务
pytest                                 # 自测（41 个用例）
```

## 概念模型

- 全片共 **S 句**，按原句序编号 `0..S-1`，S 由原录句界推出。
- **句界 i**（`1 <= i <= S-1`）指第 i-1 句与第 i 句之间的切点。
- 每句从某一版录音中取材；只有在**可换版句界**处，相邻两句才允许取不同版本。
- **换版次数** = 相邻两句版本不同的句界数量。
- 目标：成片总采样点 ≤ 上限的前提下，换版次数最少；并列时取成片更短者
  （更贴合节目空档）。版本枚举顺序固定（original 在前），结果确定。

## API

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/jobs` | 提交剪接任务（multipart），同步求解，201 返回任务结果 |
| GET | `/jobs` | 任务列表 |
| GET | `/jobs/{job_id}` | 任务状态 + 清单（manifest） |
| GET | `/jobs/{job_id}/audio` | 取回成片 WAV（任务失败时 409） |
| POST | `/abx/sessions` | 开场：两个已完成任务 + 句号 → 建辨听场次（201） |
| GET | `/abx/sessions` | 场次列表（含统计） |
| GET | `/abx/sessions/{session_id}` | 场次详情：已发题数、已答数、答对数 |
| POST | `/abx/sessions/{session_id}/trials` | 领题：听众凭编号领题（新题 201，重领 200 原题） |
| GET | `/abx/trials/{trial_id}` | 查询自己的题（作答后回显首答与判定） |
| GET | `/abx/trials/{trial_id}/audio/{slot}` | 试听 A / B / X（slot 为 `a`/`b`/`x`） |
| POST | `/abx/trials/{trial_id}/answer` | 交答：X 与哪段相同（只记首次有效作答） |
| GET | `/healthz` | 健康检查 |

`POST /jobs` 表单字段：

- `spec`：剪接规格 JSON 字符串（见下）
- `original`：原录 WAV（必须，覆盖全部句子）
- `pickup_1` / `pickup_2` / `pickup_3`：补录 WAV（可选，须与 spec 中的版本一一对应）

所有 WAV 必须是**同采样率的 16 位单声道 PCM**；否则 422。

### spec JSON

```json
{
  "max_output_samples": 48000,
  "switchable_boundaries": [2, 4, 5],
  "sentence_constraints": [
    {"sentence": 3, "version": "any_pickup"},
    {"sentence": 0, "version": "original"}
  ],
  "versions": {
    "original": {"first_sentence": 0, "boundaries": [0, 8000, 16000, 24000, 32000, 40000, 48000]},
    "pickup_1": {"first_sentence": 2, "boundaries": [0, 7200, 14400]},
    "pickup_2": {"first_sentence": 4, "boundaries": [0, 7680]}
  }
}
```

- `versions.<id>.boundaries`：该版本内的句界采样点，`句数+1` 个、严格递增；
  第 j 段 `[boundaries[j], boundaries[j+1])` 对应全片第 `first_sentence + j` 句。
  原录必须 `first_sentence = 0`（覆盖全部句子）；补录可只覆盖连续若干句。
- `switchable_boundaries`：允许换版的句界（1..S-1）。
- `sentence_constraints[].version`：`original` / `pickup_k` / `any_pickup`（任意补录）。
- `max_output_samples`：成片采样点总数上限。

### 响应

成功（`status: "done"`）时 `manifest` 逐段对应取材录音、源采样区间、成片采样区间：

```json
{
  "job_id": "eab045934e8e",
  "status": "done",
  "manifest": {
    "sample_rate": 16000,
    "switch_count": 2,
    "total_output_samples": 46400,
    "max_output_samples": 48000,
    "segments": [
      {"sentence_index": 2, "source_version": "pickup_1",
       "source_start_sample": 0, "source_end_sample": 7200,
       "output_start_sample": 16000, "output_end_sample": 23200}
    ]
  },
  "links": {"self": "/jobs/eab045934e8e", "audio": "/jobs/eab045934e8e/audio"}
}
```

无解时 `status: "failed"`，`error` 说明原因，**不生成成片**（取成片返回 409）：

| code | 含义 |
|---|---|
| `uncovered_sentence` | 某句没有任何可用版本（覆盖不足或约束过严） |
| `locked_run_no_common_version` | 不可换版的连续句段没有共同版本 |
| `exceeds_cap` | 结构可行，但最短可行成片仍超上限（附最短可行长度） |

输入本身不合法（WAV 格式、采样率不一致、句界越界、spec 与文件不对应等）直接 422，不建任务。

## ABX 辨听

制作人想知道两种剪法（两个已完成任务的成片）能不能被听出差别时，用同一句开一个辨听场次：

1. **开场** `POST /abx/sessions`：`{"job_a": "...", "job_b": "...", "sentence_index": 3}`。
   服务按各自清单从两个任务的成片截出该句，作 A、B 两段（201 返回场次）。
   以下情况**不发题**（409，附 `code`）：
   - `job_not_done`：任务未完成（无解失败），取不到成片；
   - `sentence_not_in_job`：该句不在某个任务的清单里（`details` 附可用句号）；
   - `identical_segments`：两段的**采样率和采样内容都相同**——听不出差别，没有辨听价值；
   - 任务不存在则是 404 `job_not_found`。
2. **领题** `POST /abx/sessions/{sid}/trials`：`{"listener_id": "listener-01"}`。
   返回 A / B / X 三个试听链接和交答链接。同一听众（同 `listener_id`）重复领题、
   或服务重启后再来，都拿到**同一份题**（200 而非 201）。
3. **试听** `GET /abx/trials/{tid}/audio/{a|b|x}`：可反复听。
   **X 的音频与 A 或 B 完全相同**（逐字节一致）；作答前链接、文件名
   （`a-/b-/x-<trial>.wav`）和响应头（三段统一、无 ETag / Last-Modified）
   都不透露 X 来自哪段。
4. **交答** `POST /abx/trials/{tid}/answer`：`{"choice": "a"}` 或 `{"choice": "b"}`。
   返回对错与 X 的真实来源。**只记录首次有效作答**；重交（哪怕选了另一段）不改库，
   原样返回首答判定（`already_answered: true`）。无效选择 422，不计入。
5. **统计** `GET /abx/sessions/{sid}` 的 `stats`：`trials_issued`（已发题数）、
   `x_from_a` / `x_from_b`、`answered`（已答数）、`correct`（答对数）。

**均衡发题**：同一场已发的题中，X 取 A 与取 B 的次数相差最多 1——新题分配给当前
较少的一侧，持平随机；分配与查重在同一 SQLite `BEGIN IMMEDIATE` 事务内完成，
并发领题（含同一听众并发重领）也成立。

## 演示（/docs 或 curl）

```bash
# 1. 生成分演示音频：6 句原录 + 两版补录 + 两份 spec（第二种剪法把句 3 强制为原录）
python3 examples/make_demo_wavs.py -o demo-output

# 2. 提交任务（也可在 http://localhost:8000/docs 的 POST /jobs 里上传同样内容）
cd demo-output
JOB=$(curl -s -F "spec=$(cat spec.json)" \
  -F "original=@original.wav" -F "pickup_1=@pickup_1.wav" -F "pickup_2=@pickup_2.wav" \
  http://localhost:8000/jobs | python3 -c "import sys,json;print(json.load(sys.stdin)['job_id'])")

# 3. 查看清单、取回成片
curl -s http://localhost:8000/jobs/$JOB
curl -s -o cut.wav http://localhost:8000/jobs/$JOB/audio
```

### ABX 辨听演示

```bash
# 1. 用两份 spec 各出一个任务：JOB1 句 3 用补录，JOB2 句 3 用原录
JOB1=$(curl -s -F "spec=$(cat spec.json)" \
  -F "original=@original.wav" -F "pickup_1=@pickup_1.wav" -F "pickup_2=@pickup_2.wav" \
  http://localhost:8000/jobs | python3 -c "import sys,json;print(json.load(sys.stdin)['job_id'])")
JOB2=$(curl -s -F "spec=$(cat spec_alt.json)" \
  -F "original=@original.wav" -F "pickup_1=@pickup_1.wav" -F "pickup_2=@pickup_2.wav" \
  http://localhost:8000/jobs | python3 -c "import sys,json;print(json.load(sys.stdin)['job_id'])")

# 2. 开场：比较两个成片第 3 句（也可全在 /docs 里操作）
SES=$(curl -s -X POST http://localhost:8000/abx/sessions \
  -H 'Content-Type: application/json' \
  -d "{\"job_a\":\"$JOB1\",\"job_b\":\"$JOB2\",\"sentence_index\":3}" \
  | python3 -c "import sys,json;print(json.load(sys.stdin)['session_id'])")

# 3. 听众领题
TRIAL=$(curl -s -X POST http://localhost:8000/abx/sessions/$SES/trials \
  -H 'Content-Type: application/json' -d '{"listener_id":"listener-01"}')
TID=$(echo "$TRIAL" | python3 -c "import sys,json;print(json.load(sys.stdin)['trial_id'])")

# 4. 反复试听 A / B / X（下载后用任意播放器听；链接与文件名不透露 X 来源）
curl -s -OJ http://localhost:8000/abx/trials/$TID/audio/a
curl -s -OJ http://localhost:8000/abx/trials/$TID/audio/b
curl -s -OJ http://localhost:8000/abx/trials/$TID/audio/x

# 5. 交答（重交返回首答判定）
curl -s -X POST http://localhost:8000/abx/trials/$TID/answer \
  -H 'Content-Type: application/json' -d '{"choice":"a"}'

# 6. 制作人查统计：已发题数、已答数、答对数
curl -s http://localhost:8000/abx/sessions/$SES
```

## 实现说明

- `app/audio.py`：标准库 `wave` 解析/校验/切片/封装，仅支持未压缩 16 位单声道 PCM。
- `app/solver.py`：先校验 spec 与音频元数据对齐（句界不越界、约束可解析等）；
  求解用按句动态规划，每个 (句, 版本) 状态维护 `(换版次数, 成片长度)` 的 Pareto 前沿，
  长度只增不减，超上限条目直接剪枝；版本数 ≤ 4，前沿规模很小。
  无解分三类前置判定：逐句覆盖检查 → 不可换版句段共同版本检查 → 上限检查
  （附「最短可行成片长度」，按句段独立取最短共同版本求和）。
- `app/main.py`：FastAPI 路由；任务同步求解，产物落盘（`JOB_DIR`，默认 `./data/jobs`），
  重启后仍可查询/取回。ABX 路由（`/abx/*`）也在此：开场时按清单从成片截句，
  试听用统一响应（无 ETag / Last-Modified，文件名仅槽位名）保证 X 匿名。
- `app/storage.py`：任务目录 `meta.json` / `manifest.json` / `output.wav`。
- `app/abx.py`：辨听存储（`ABX_DIR`，默认 `./data/abx`）：SQLite `abx.db`
  记录场次与答题，每场目录存 `a.wav` / `b.wav`。领题、作答在
  `BEGIN IMMEDIATE` 事务内「读-改-写」，并发下保证：X 取 A/B 之差 ≤ 1、
  同一听众（`(session_id, listener_id)` 唯一索引）只有一份题、首答不被覆盖。

## 实测记录（本环境）

- `pytest`：**41 个用例全部通过**（原 23 个剪接用例 + 18 个辨听用例：
  开场与各不发题分支、领题幂等、X 与 A/B 逐字节一致、试听响应头匿名、
  均衡发题、首答/重交、统计，以及存储层的并发领题与重启持久化）。
- 本地 uvicorn + curl 实测：
  - 演示任务（6 句、句 3 约束 any_pickup、上限 48000）→ 2 次换版、成片 46400 采样点（2.9s），
    清单区间正确，取回 WAV 为 16kHz/16bit/单声道；
  - 上限改为 40000 → `failed / exceeds_cap`，提示最短可行 46080，不生成成片，取成片 409；
  - 服务重启后历史任务仍可查询、取回（落盘持久化）；
  - `GET /docs` 200，Swagger UI 可用。
- ABX 辨听实测（两份 spec 各出一个任务，句 3 分别为补录 7200 采样点 / 原录 8000 采样点）：
  - 开场 201，A、B 段采样率/长度正确；同任务对自己开场 → 409 `identical_segments`；
    句 9 → 409 `sentence_not_in_job`；失败任务 → 409 `job_not_done`；不存在任务 → 404；
  - 领题 201，试听三段均为 audio/wav，X 响应无 ETag / Last-Modified、文件名 `x-<tid>.wav`；
    该题 X 与 B 逐字节相同（md5 一致），与 A 不同；
  - 交答 `b` → `correct: true`；重交 `a` → 仍返回首答 `b` 的判定（`already_answered: true`），
    统计只计一次；无效选择 422；
  - **并发领题**：`xargs -P10` 20 个听众同时领 → 20 份不同的题；同一听众 8 路并发重领 →
    只有 1 份题；全场 42 份题 X 取 A/B 各 21（差 ≤ 1）；
  - **重启**：杀掉进程用同一数据目录重启后，重领 `listener-01` 仍得原题（200），
    首答、统计、试听全部保留。
- 本环境无 Docker 守护进程，镜像未实际构建；Dockerfile/compose 为常规配置
  （compose 增加 `ABX_DIR=/data/abx`，与 `JOB_DIR` 同卷持久化），
  本地已用同一依赖集（requirements.txt）跑通全部流程。

## 余项（未做/后续）

- 接缝处未做交叉淡化/防爆音处理，未做各版电平与响度匹配（拼接可能可闻）。
- 同步求解：超长音频或大并发时建议改异步任务队列。
- 无上传大小限制、无鉴权、无任务/场次过期清理（`JOB_DIR` / `ABX_DIR` 会持续增长）。
- 仅支持 stdlib `wave` 可解析的 PCM WAV（不支持 IEEE float / 扩展格式块）。
- 换版只能发生在句界；不支持句内切点。
- 辨听无鉴权与防作弊：知道场次/题号即可试听作答；X 匿名只保证链接、文件名与
  响应头不透露来源，听众所下载的音频字节本身可与 A/B 比对（设计要求 X 与 A/B
  完全相同，属允许范围）。统计只有计数，无置信区间/显著性检验；无场次关闭、
  无每听众限领份数。
