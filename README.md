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
| `job start` | `{"job_id":"morning","target_kg":32,"guns":["A"]}` |
| `job tick` | `{"weather":{"T":-4,"RH":100,"w":0},"guns":{"A":{"q":4,"a":1,"air_kg":10},"B":{"q":0,"a":1,"air_kg":0}}}` |
| `job resume` | `{"job_id":"morning"}` |
| `job cancel` | `{"job_id":"morning"}` |
| `water-test open` | `{"ticket_id":"t1","candidates":[[1,1],[1,2],[4,2]],"bucket_L":40,"requests":[[2,0],[0,3],[2,3]],"max_shots":2}` |
| `water-test report` | `{"ticket_id":"t1","request":[0,3],"reading":[0,2]}`（`request` 可省略；给出时必须等于当前安排的动作） |

`water-test show --scene ID [--ticket T]` 只读查询试水单的安排树、逐拍读数证据与结案依据。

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
| `dry`, `clear` | 当前故障代维修的干燥、畅通见证，均需 JSON `true`。 |

数量接受 JSON 整数或最多六位小数的十进制字符串，绝对值上限 10000。整数专用字段使用 JSON 整数。输入中的零供水、供气和风必须显式提供。数量输出采用约分分数字符串，未定义测量为 `null`。每拍沉积排液后融化 `min(M,max(T,0))` kg，体积按剩余固态比例缩减，融水再按新 `M/4` 排液。

### 状态及回执

枪从 `READY` 因堵塞或结冰进入 `CLOGGED` 或 `ICED`，故障代次加一。使用当前代次和两项证据维修后回到 `READY`。维修完成后，暂停任务仍须单独续办。

任务 `start` 建立 `RUNNING`。有参与枪故障时进入 `PAUSED`，优先于达标。否则累计达标进入 `COMPLETE`。`resume` 要求所有参与枪已就绪，剩余量为零时转 `COMPLETE`，否则转 `RUNNING`。`cancel` 可将 `RUNNING` 或 `PAUSED` 转为 `CANCELLED`。暂停、结束或无任务时，两枪显式零请求仍可推进拍号并处理融雪。独立步进只适用于对应台架，联合步进统一使用 `job tick`。

成功与已受理设备故障退出 0。输入错误、业务拒绝或审计不一致退出 2。可重试存储故障退出 3。验收不足通过 `passed` 和 `failed` 表达，退出 0。使用同一 ID 和相同规范化 JSON 重试会返回原回执。异文冲突、旧版本、已结算拍或跳拍拒绝。修改已拒绝请求需使用新 ID。`audit` 以只读快照读取原库，在临时库重放成功写入，逐实体比较分录和投影，并核对水和各相质量的全期守恒。

## 试水单：换管后的阻力辨识

换过 A/B 两路管件后，真实阻力只可能是登记的若干候选组合之一。联合场景（或清水台架）可用 `water-test open` 登记一张试水单；也可以在联合 `load` 的 `data` 中附带同名 `water_test` 段，加载成功即完成登记与安排合成（规划无解时整次 `load` 按 `TEST_PLAN_IMPOSSIBLE` 拒绝，场景不落库）。登记要素为：

- `candidates`：候选阻力组合有序对 `[rA, rB]` 的非空列表，整个试水过程保持不变；
- `bucket_L`：试水量桶的初始水量（L），与正式造雪池 `reservoirs.pool` 完全分账；
- `requests`：班组允许提交的成对整数流量请求 `[qA, qB]`，每项不得超过该支路额定；
- `max_shots`：最多可试拍数（1–6）。

试水沿用 `snowmaking/water.py` 的同一套整拍水头、库存限流和 A/B 分水规则（`resolve_flows` 与正式 `water step`/`job tick` 共用），但出口直接接量桶，不经过喷枪，不写 `water_steps`，不动造雪池、雪格和正式拍号。两只流量表的读数由**同一组候选阻力、同一拍、同一拍前桶余量**算出；每拍扣账 `10 × (读数 A + 读数 B)` L。

开单时 `water.build_arrangement` 枚举自适应决策树：下一动作可取决于已读读数，但每个仍可能出现的读数都必须落到唯一候选（签认）或有走得通的子安排，且全路径不超过 `max_shots` 与桶水量。节点按 `(最坏耗水量, 最坏拍数, 登记顺序)` 选最优动作；找不到保证安排时拒绝开单（`TEST_PLAN_IMPOSSIBLE`，退出 2），不产生试水单、不扣水。成功回执顶层与 `arrangement.signoffs` 给出每条候选路径的签认拍次、读数链，以及 `worst_water_L` / `worst_shots`，班组据此知道何时能签认、最坏从量桶支出多少水。

报读数用 `water-test report`，数据为 `{"ticket_id","reading":[qA,qB]}`，也可带 `request` 回传本拍动作。只受理：动作等于当前安排的 `next_request`（否则 `TEST_ACTION_MISMATCH`），且读数至少是一份剩余候选在该动作与当前桶余量下确实会产生的成对读数（否则 `TEST_READING_CONTRADICTION`）。接纳后先写 `water_test_shots` 证据（含每份候选的同口径模拟），再扣实际用水、缩小候选范围，回执给出下一拍动作；候选只剩一份时 `status=CLOSED`，把辨出的整组阻力写回 `branches` 投影的 `r`，后续 `job tick` 即按新阻力计算实供水。已结案再报送返回 `TEST_TICKET_CLOSED`；同一请求 ID 重送由事件层返回原回执，换 ID 的重复/错误报送在保存点内回滚，不多扣水、不跳过判定。

试水单处于 `OPEN` 时，联合场景中任何带正喷量的 `job tick` 都被拒绝（`WATER_TEST_OPEN`），不推进版本与正式拍号；全零请求拍仍可推进天气与融雪。结案后拦截解除。试水单的投影 `water_tickets` 与分录 `water_test_tickets`、`water_test_shots` 已纳入原有 `audit` 重放与逐表比对；未登记试水单的旧场景请求与回执行为不变。

### 三份记录的核对（H0=12 m，b=1，额定 4/4 L/s，hmin=4 m）

候选 `(1,1)、(1,2)、(4,2)`，允许请求 `(2,0)、(0,3)、(2,3)`，最多两拍：

- 桶 50 L 时，并试 `(2,3)` 一拍即可分别读到 `(2,3)、(2,2)、(1,2)` 并结案，三路耗水 50、40、30 L，最坏用满 50 L；拍数限为一拍且桶 50 L 时，规划器默认就选这条并试安排。
- 默认交给班组的是更省水、对低水量稳健的 **B 先试自适应安排**：第一拍 `(0,3)`，读到 `(0,3)` 即签认 `(1,1)`（耗 30 L，第 1 拍签认）；读到 `(0,2)` 则剩 `(1,2)/(4,2)`，第二拍改试 A=`(2,0)`，读 `(2,0)` 签认 `(1,2)`、读 `(1,0)` 签认 `(4,2)`。全安排最坏支出 40 L（`(1,2)` 路径 20+20），后两份记录第 2 拍签认。
- 桶减到 40 L 时该自适应安排仍可办（最坏正好 40 L）；并试 `(2,3)` 会被库存限流，使前两份都读成 `(2,2)` 且用掉 40 L、无水补测；只按眼前最省水先试 A=`(2,0)`，读到 `(2,0)` 后余 20 L 同样无法分开前两份（补试 B 时两者都被限流读成 `(0,2)`）。
- 桶 40 L 且最多一拍时不存在保证安排，`water-test open` 返回 `TEST_PLAN_IMPOSSIBLE`，桶账不变。

规定的端到端过程（`tests/test_water_test.py` 自动重做）：40 L 单依次报 `(0,2)`、`(1,0)`，以 `(4,2)` 结案、量桶剩 10 L；关闭重开数据库后重送最后一张读数单取回字节一致的原回执；随后在正式池 100 L 的同一场景给只用 A 枪的 8 kg 任务报第一拍（两格各 10 m²，T=−4 °C、RH=100%、无风，A 全开请求 4 L/s、供气 3 kg，B 停喷）：实送 10 L、落下 8 kg 固态雪、A 保持 `READY`、任务 `COMPLETE`、正式池剩 90 L。反例：若结案后正式拍仍按加载时 A 路 `r=1` 办理，同拍会实送 40 L、产出 15 kg 固态与 25 kg 液体，A 触发 `ICED`、任务 `PAUSED`。

命令示例（请求体见上表）：

```sh
work=$(mktemp -d); db="$work/snow.db"
python3 -B -m snowmaking --db "$db" init
python3 -B -m snowmaking --db "$db" load --input joint-load.json
python3 -B -m snowmaking --db "$db" water-test open   --input open-ticket.json
python3 -B -m snowmaking --db "$db" water-test report --input read-1.json
python3 -B -m snowmaking --db "$db" water-test report --input read-2.json
python3 -B -m snowmaking --db "$db" water-test show  --scene s --ticket t1
python3 -B -m snowmaking --db "$db" audit
python3 -B -m unittest discover -s tests -v
```
