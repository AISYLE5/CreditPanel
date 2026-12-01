"""WorkBuddy 计费接口的路由与协议常量。

路由表本身就是一个坑：请求明细**没有** `/v2` 前缀，资源包**需要**。两条路由
域名（workbuddy.cn / codebuddy.cn）都接受同一套路径，走凭证自己的 domain。

这里放的是**上游的事实**——窗口上限、页大小、并发数——不是面板的策略。
面板自己的策略（缓存 TTL、超时、限流）留在 `creditpanel.core.config`，两个方向都不
import 对方，所以同一个数字只存在一份。

其余协议事实（鉴权头、3000 条上限、429 语义、code 分类、静态加密）
分别写在 client.py、credential.py 与 config.py 的注释里。
"""

from __future__ import annotations

# 上游单个请求的窗口上限（含端点，实测）：跨度 ≤32 天正常，33 天起返回空。
# 判据是跨度而不是"距今多少天"。
MAX_WINDOW_DAYS = 32

# 面板允许查询的总跨度。不是上游限制，只是防御性的兜底。
MAX_QUERY_DAYS = 730

# 单日请求的页大小。一天的量远低于此，只有超过时才翻页。
FIRST_PAGE_SIZE = 5000

# 区间取数的 worker 数。实测 6→2.8s、12→1.4s 后进入平台期。
CONCURRENCY = 12

USAGE_ROUTE = "/billing/meter/get-user-request-usage"
RESOURCE_ROUTE = "/v2/billing/meter/get-user-resource"
CHECKIN_STATUS_ROUTE = "/billing/meter/checkin-activity-status"
CHECKIN_CLAIM_ROUTE = "/billing/meter/daily-checkin"
REFRESH_ROUTE = "/v2/plugin/auth/token/refresh"

DEFAULT_PRODUCT_CODE = "p_tcaca"
