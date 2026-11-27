# 期权到期轧差试算 API

离线试算单只股票的期权到期交收。按柜台最新累计回报，求：

1. 最少期初补款；
2. 各档追加行权手数（空头指派 / 已受理手数必须交收，被拒手数不可再选）；
3. 两个交收批次结束后的现金、持股余额。

金额一律整数分，每手 100 股。

## 业务规则

- 一单一只股票；期初可用现金、期初持股均非负。
- 至多 12 档期权，每档是 `short_assignment`（空头已被指派）或 `long`（可行权多头）。
- 每档标注看涨 / 看跌、行权价（分）、手数、交收批次（1 或 2）。
- 多头合计手数 ≤ 20。
- 两个批次按 1 → 2 依次轧差；每批结束时现金和持股都必须 ≥ 0。批内顺序不影响结果。
- 柜台按档上报“累计受理手数 / 累计拒绝手数”：
  - 两个计数都只增不减；
  - 两者之和 ≤ 该档手数；
  - 空头指派档不接受多头回报；
  - 一次提交多档时整批原子生效，任一档非法则全部不落库。
- 已受理手数必须交收；被拒手数不能再选；其余手数可整手部分行权。
- 补款只补现金，无法补券。若任何行权选择都无法让每批期末持股非负，返回无解
  （`minimum_top_up_cents = null`，`reason = "share_shortfall"`，并给出
  `best_case_ending_shares` 说明各批最好能到多少股）。此时柜台回报历史仍可查询。

求解目标按优先级：补款最少 → 追加行权手数最少 → 期末现金最多 → 按输入档位顺序的
字典序最小方案。求解按批次先做 Pareto 剪枝再合并，输入上限（12 档 / 20 手多头）下
实测约 2 ms，且与穷举结果做了 6000 组随机对拍。

## 空头指派档的离线分派

试算单里任一 `short_assignment` 档（如演示单的 `S1`）可以单独建立一份离线分派，
供清算员在断网环境按户签发交收指令：

- **登记客户与种子**（`POST .../allocation`）：录入各户到期空头手数，合计至多
  1000 手；种子固定一份**逐手**抽签顺序（每户第 1..n 手各占一个签位）。
  顺序由 `SHA-256([seed, customer_id, lot_no])` 排序得到，同种子 + 同客户手数
  在任何实现下都可复算，响应里的 `draw_order` / `draw_order_digest` 可核对。
- **累计指派数**（`PUT .../allocation/assigned-lots`）：登记或更正柜台报告的
  累计指派手数。下限是**已签发手数**，上限是 `min(该档手数, 各户空头合计)`；
  超界整笔退回（409），原快照和版本均不变。已签发的手照计，余下名额按原抽签
  顺序从未签发的手数中取；因此更正累计数不会改动已签发指令覆盖的户。
- **签发指令**（`POST .../tickets`）：填客户与正整数手数，上限是该户当前
  **待签发手数**。请求必须带查询名单时拿到的 `version`：此后若累计数被改过
  （更正为同一数值不算改动，不升版）或签发过新指令，版本都会 +1，旧版本签发被
  退回为 409 并提示重新查询。签发成功后版本同样 +1。
- **查询名单**（`GET .../allocation`）：各户到期手数、已签发手数、待签发手数、
  已签发指令及其按该档行权价与方向算出的 `cash_delta_cents` / `shares_delta`。

分派规则本身在 `app/allocation.py`（纯函数、不可变快照），试算主流程不受影响；
分派与试算单共用同一把进程内锁，签发与更正不会交错读到旧状态。

## 运行

### Docker Compose

```bash
docker compose up --build
```

服务监听 `http://localhost:8000`（可用 `PORT` 环境变量改宿主端口）。

### 本地

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
uvicorn app.main:app --reload
pytest -q
```

## 在 /docs 演示

打开 `http://localhost:8000/docs`：

1. `POST /demo/scenarios`（**ops** 分组）→ Try it out → Execute，建一张演示单，
   响应里的 `scenario_id` 可用。
2. `POST /scenarios/{scenario_id}/reports` → Try it out，填入：

   ```json
   {"reports": [
     {"leg_id": "L1", "accepted_lots": 1, "rejected_lots": 1},
     {"leg_id": "L2", "rejected_lots": 1}
   ]}
   ```

   执行后响应里的 `evaluation` 即为重算结果：`minimum_top_up_cents`、
   `leg_plans`（各档追加行权手数）、`batches`（逐批余额）。
3. 再把 `L1` 的累计拒绝改成 3 执行一次，即可看到“补钱也缺券”的无解结果；
   `GET /scenarios/{scenario_id}/reports` 仍返回完整回报历史。
4. 空头指派分派演示：`POST /demo/allocations`（**ops** 分组）一键建演示单并为
   `S1` 档建立分派（C001 3 手 / C002 2 手 / C003 1 手，累计指派 2 手），响应里的
   `scenario_id` 可继续使用：
   - `GET /scenarios/{scenario_id}/legs/S1/allocation` 查名单，记下 `version`
     与各户 `pending_lots`；
   - `POST /scenarios/{scenario_id}/legs/S1/tickets`，填
     `{"customer_id": "C002", "lots": 1, "expected_version": <version>}`，响应
     `ticket` 即该户交收指令及其钱券收付；
   - `PUT .../allocation/assigned-lots` 填 `{"assigned_lots": 1}` 下调累计指派；
     再签发先前版本会得到 409「请重新查询名单」。
   也可以用 `POST /scenarios/{scenario_id}/legs/{leg_id}/allocation` 给任意空头档
   自定义客户与种子。

也可以直接 `POST /scenarios` 录入自定义场景（请求体示例已内置在 Swagger UI）。

## 接口一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/scenarios` | 建单并首次试算 |
| GET | `/scenarios` | 列出试算单 |
| GET | `/scenarios/{id}` | 按最新回报重算 |
| POST | `/scenarios/{id}/reports` | 提交累计受理/拒绝回报并重算 |
| GET | `/scenarios/{id}/reports` | 回报历史（含每次回报后的试算摘要） |
| POST | `/scenarios/{id}/legs/{leg_id}/allocation` | 建立空头档离线分派（客户手数 + 种子） |
| GET | `/scenarios/{id}/legs/{leg_id}/allocation` | 名单、待签发手数、已签发指令与钱券收付 |
| PUT | `/scenarios/{id}/legs/{leg_id}/allocation/assigned-lots` | 登记/更正累计指派数（超界整笔退回） |
| POST | `/scenarios/{id}/legs/{leg_id}/tickets` | 按户签发交收指令（需带分派版本） |
| DELETE | `/scenarios/{id}` | 删除试算单（演示用） |
| POST | `/demo/scenarios` | 建演示单 |
| POST | `/demo/allocations` | 一键建演示单 + S1 档分派 |
| GET | `/health` | 健康检查 |

错误约定：`422` 输入结构/业务上限不合法；`403` 对空头档回报；`404` 单号、档位、
分派或客户不存在；`409` 累计计数减少、合计超手数、同批重复档位，以及分派累计数
超界、签发版本过期或超过待签发手数。

## 存储

内存存储、进程内线程安全，重启即清空；适合离线试算与演示，不用于生产持久化。
分派与试算单同一进程存储，签发指令不会写回试算单的柜台回报。
