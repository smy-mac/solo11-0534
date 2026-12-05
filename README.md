# 雪脊工簿

用于虚构滑雪场培训的离散造雪演练器。设备、观测和判定都采用合成数据。Python 3.11+ 标准库和 SQLite 即可运行。

```sh
work=$(mktemp -d)
python3 -B -m snowmaking --help
python3 -B -m snowmaking --db "$work/snow.db" init
python3 -B -m snowmaking --db "$work/snow.db" demo > "$work/demo.json"
python3 -B -m snowmaking --db "$work/snow.db" audit
python3 -B -m unittest discover -s tests -v
```

`demo` 使用固定的六个场景 ID，覆盖甲、乙、丙的正常和恢复分支。同一数据库重跑会取得原回执。独立台架的完整最小请求位于 `fixtures/`。例如在初始化后的数据库运行：

```sh
python3 -B -m snowmaking --db "$work/snow.db" load --input fixtures/water-normal/load.json
python3 -B -m snowmaking --db "$work/snow.db" water step --input fixtures/water-normal/water-step.json
python3 -B -m snowmaking --db "$work/snow.db" water show --scene water-normal --tick 1
```

## 命令与请求

`init`、`demo`、`audit` 直接运行。`water show`、`gun show`、`slope show`、`job show` 使用 `--scene ID [--tick N]`。`show` 返回当前投影、初始配置和所选历史分录。`slope check --scene ID --cells A B --target 0.01` 在一致快照中查询验收结果。

其他命令使用 `--input FILE` 读取单个 UTF-8 JSON 对象。外层示例为 `{"scene_id":"training","request_id":"begin","expected_version":1,"data":{"job_id":"morning","target_kg":32,"guns":["A"]}}`。步进命令还须在外层提供 `"tick":1`。下表给出各命令的 `data` 最小示例，所有字段均必填。

| 命令 | `data` 示例 |
| --- | --- |
| `load` 联合 | `{"name":"晨间练习","mode":"joint","areas":{"A":10,"B":10},"water":{"initial_L":200,"H0_m":12,"b":1,"branches":{"A":{"rated_L_s":4,"r":1,"hmin_m":4},"B":{"rated_L_s":4,"r":1,"hmin_m":4}}}}` |
| `load` 水台架 | `{"name":"清水台架","mode":"water","water":{"initial_L":10,"H0_m":12,"b":1,"branches":{"A":{"rated_L_s":4,"r":1,"hmin_m":4},"B":{"rated_L_s":4,"r":1,"hmin_m":4}}}}` |
| `load` 枪台架 | `{"name":"雾化台架","mode":"gun","guns":{"A":4}}` |
| `load` 雪台架 | `{"name":"雪层台架","mode":"slope","areas":{"A":10}}` |
| `water step` | `{"requests":{"A":4,"B":4},"outlet":"量桶"}` |
| `gun step` | `{"gun":"A","control":{"q":4,"a":1,"air_kg":10},"supply_L":40,"weather":{"T":-4,"RH":100,"w":0},"outlet":"集液桶"}` |
| `gun repair` | `{"gun":"A","generation":1,"dry":true,"clear":true}` |
| `slope step` | `{"T":0,"deposits":{"A":{"solid_kg":32,"liquid_kg":8}}}` |
| `slope pack` | `{"cells":["A"]}` |
| `slope plan` | `{"targets":{"A":"0.010","B":"0.009"},"tiers":[2,10],"ticks":[{"weather":{"T":-4,"RH":100,"w":0},"guns":{"A":{"q":0,"a":1,"air_kg":10},"B":{"q":1,"a":1,"air_kg":10}}}]}` |
| `slope haul` | `{"solid_kg":10}` |
| `job start` | `{"job_id":"morning","target_kg":32,"guns":["A"]}` |
| `job tick` | `{"weather":{"T":-4,"RH":100,"w":0},"guns":{"A":{"q":4,"a":1,"air_kg":10},"B":{"q":0,"a":1,"air_kg":0}}}` |
| `job resume` | `{"job_id":"morning"}` |
| `job cancel` | `{"job_id":"morning"}` |

### 字段、单位和决策规则

| 字段 | 含义及边界 |
| --- | --- |
| `scene_id`, `request_id`, `name`, `job_id`, `outlet` | 非空文本。请求 ID 在场景内唯一，任务 ID 在任务历史内唯一。场景加载后配置固定。 |
| `expected_version`, `tick`, `generation` | JSON 非负整数，上限 10⁹。加载版本 0，步号从 1 开始。每个成功写入推进版本，仅步进推进拍号。 |
| `initial_L`, `supply_L` | 期初池水 [0,10000] L、台架本拍来水 [0,500] L。水质量按 1 kg/L 换算。关闭的枪来水保留在外部。 |
| `rated_L_s`, `requests`, `q` | 额定整数 [1,50] L/s，请求整数 [0,额定]。每拍 10 s。 |
| `H0_m`, `b`, `r`, `hmin_m` | 正的泵起始水头，正的泵头与支路损失系数 m/(L/s)，非负最低喷口水头。泵头 `H0_m−bQ`，有流喷口水头 `H−rq`。枚举满足库存和各支路水头的最大整数流量，按 A/B 轮流分到容量。停泵时出口水头为空。 |
| `a`, `air_kg` | 开口比 [0,1] 和供气 [0,100] kg/拍。正请求且开口低于 1/2 会堵塞。其余按开口乘额定流量向下取整限幅。 |
| `T`, `RH`, `w` | 干球 [−30,15] °C，相对湿度 [0,100] %，风整数 [−2,2]。湿球 `Tw=T−(100−RH)/20`。`T>0` 禁喷，其余由 `Tw` 的 −4、−3、−2 闭上界依次给 4/5、3/5、2/5，其上为零。 |
| `solid_kg`, `liquid_kg` | kg。参与空气 `C=min(air_kg,W/5)`，实喷固态 `min(fW,5C)`，其余为液态。`T≤−3` 且实喷液态 >10 kg 时结冰，实喷照常结账。 |
| `areas`, `deposits`, `cells` | 正面积 m²，各配置格的合成固液输入 kg，非空且无重复的格集合。联合拍按风向转运 `abs(w)/2`，越界记场外。新雪体积增量 `ΔM/100` m³，液体保留到 `M/4`。 |
| `--target` | 正目标厚度 m。压实将体积降至 `M/200` m³，厚度为体积除面积。验收要求有雪、已压实、达到厚度且含水率 `U/(M+U)≤1/5`。 |
| `target_kg`, `guns` | 任务目标 [1,10000] kg 和非空、无重复的参与枪集合。仅计当期场内累计固态落量。 |
| `targets`, `tiers`, `ticks` | 整备单：两格各自的最低开放厚度 m，允许从 A 向 B 搬运的固态 kg 档位（可不搬，至多搬一次），一至两条排定的 `job tick` 输入。 |
| `dry`, `clear` | 当前故障代维修的干燥、畅通见证，均需 JSON `true`。 |

数量接受 JSON 整数或最多六位小数的十进制字符串，绝对值上限 10000。整数专用字段使用 JSON 整数。输入中的零供水、供气和风必须显式提供。数量输出采用约分分数字符串，未定义测量为 `null`。每拍沉积排液后融化 `min(M,max(T,0))` kg，体积按剩余固态比例缩减，融水再按新 `M/4` 排液。

### 保通整备单

联合场景中 `slope plan` 从当前实账签发保通整备单：随后一至两拍补喷已排定，装运至多一次（也可不搬），每拍前的施工间隙和最后一拍后的收尾间隙各最多压实一格，同一间隙既搬又压按实际先后核定。每次搬运、压实、补喷办完时至少一格按验收口径合格，结案时两格都合格。出单前模拟全部候选次序，默认偏好尽早让两格同时合格、其次为 A 多留余雪；查不到走得通的安排按 `PLAN_INFEASIBLE` 退单且不改任何账。回执给出采用的施工次序、每一步做完可通行的格以及结案余雪。签单只保存安排；搬运走 `slope haul` 实报，压实和补喷仍走 `slope pack`、`job tick`，须严格按签发次序且补喷输入与排定一致，否则按 `PLAN_ACTION_DUE`、`PLAN_TICK_MISMATCH` 拒绝。搬运按出发时 A 格固态质量比例同时扣取液态质量和原地体积（留在 A 的雪密度不变），铲起的雪在 B 按松雪体积入格，随车液体并入 B 后按沉积排水上限结清；不推进拍号，不计任务落量。最后一项实报完成且两格合格即结案。没有整备单的场景造雪、压实照旧。

### 状态及回执

枪从 `READY` 因堵塞或结冰进入 `CLOGGED` 或 `ICED`，故障代次加一。使用当前代次和两项证据维修后回到 `READY`。维修完成后，暂停任务仍须单独续办。

任务 `start` 建立 `RUNNING`。有参与枪故障时进入 `PAUSED`，优先于达标。否则累计达标进入 `COMPLETE`。`resume` 要求所有参与枪已就绪，剩余量为零时转 `COMPLETE`，否则转 `RUNNING`。`cancel` 可将 `RUNNING` 或 `PAUSED` 转为 `CANCELLED`。暂停、结束或无任务时，两枪显式零请求仍可推进拍号并处理融雪。独立步进只适用于对应台架，联合步进统一使用 `job tick`。

成功与已受理设备故障退出 0。输入错误、业务拒绝或审计不一致退出 2。可重试存储故障退出 3。验收不足通过 `passed` 和 `failed` 表达，退出 0。使用同一 ID 和相同规范化 JSON 重试会返回原回执。异文冲突、旧版本、已结算拍或跳拍拒绝。修改已拒绝请求需使用新 ID。`audit` 以只读快照读取原库，在临时库重放成功写入，逐实体比较分录和投影，并核对水和各相质量的全期守恒。
