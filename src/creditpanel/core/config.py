"""集中配置。

这些常量原先散落在 workbuddy.py 与 providers.py 里，且有两份不同名的超时与
TTL。集中在这里的好处不只是少几个定义：统一 HTTP 层与缓存层要读它们，
而测试需要在不改生产值的前提下把它们调小。

因此 http.py / cache.py 一律以 `config.NAME` 的形式在调用时读取，而不是
`from .config import NAME`——后者会把值在导入时固定下来，测试就无法通过
patch config 来缩短退避。
"""

from __future__ import annotations

# ---------------- 网络 ----------------

# 单次上游请求的超时。启动路径上会同步调用它，所以不能无限等。
HTTP_TIMEOUT = 20.0

# 各账号并发跑一轮的总时限（墙钟，不是每次调用）。
TOTAL_TIMEOUT = 25.0

# 一次完整快照（签到态 + 余额 + 台账）的时限。比 TOTAL_TIMEOUT 长，因为它
# 多了余额与台账的往返。
SNAPSHOT_TIMEOUT = 30.0

# ---------------- WorkBuddy 上游 ----------------

# 上游的事实（窗口上限、页大小、并发数、路由）在
# creditpanel.domain.providers.workbuddy.protocol，
# 那里是它们唯一的住处；这里只放**面板的策略**。

# 同一账号同时允许的在途请求数。实测全速并发 30 个请求会让上游退避到
# ~9s；压到 6 后一轮 ~0.5s。这是防上游 429 的保护值，不是额外限速。
MAX_IN_FLIGHT = 6

# 上游单次响应最多这么多条，而且上报的 `total` 也一起被截断——所以
# 「拿到的行数 < total」永远为假，只能用「total 顶到上限」判断被截断。
USAGE_PAGE_CAP = 3000

# 一次取数请求覆盖多少天。按天请求是 30 次往返（并发下 ~9s），而一个
# 8 天的窗口远低于 3000 条上限，实测同样一个月只要 2.1s；窗口再放大到
# 16 天反而更慢，因为第一次请求就会顶到上限、白拿 3000 行再劈成两半。
USAGE_CHUNK_DAYS = 8

# ---------------- 限流与重试 ----------------

MAX_429_ATTEMPTS = 5           # 首次 + 最多 4 次重试
RETRY_BASE_SECONDS = 1.0       # 1, 2, 4, 8 秒指数退避
RETRY_JITTER_SECONDS = 0.4     # 打散同时到期的重试
RETRY_MAX_SLEEP_SECONDS = 20.0 # Retry-After 与退避的上限

# ---------------- 缓存 ----------------

USAGE_TTL_SECONDS = 60         # 相同区间
CREDITS_TTL_SECONDS = 30       # 积分包
CHECKIN_TTL_SECONDS = 20       # 签到状态
CRED_TTL_SECONDS = 30          # 凭证在内存里的有效期
CACHE_ENTRIES = 24             # 区间缓存条数
DAY_CACHE_ENTRIES = 64         # 已完成日历日的条数

# 账号池重新扫描磁盘的间隔：登录态一天变一两次，但它在每个计费请求的热路径上。
POOL_DISCOVERY_TTL_SECONDS = 15.0

# 各账号快照的缓存时长。与签到 TTL 一致：切标签不会重复打上游，
# 别处领了签到也能在下次刷新时看到。
ACCOUNTS_TTL_SECONDS = 20.0

# 各账号快照的磁盘缓存时长。重启后先拿旧快照垫上，避免首屏等上游往返；
# 签到会改变余额，所以不能无限期，超过这个时间就重新取。
ACCOUNTS_DISK_TTL_SECONDS = 1800.0

# ---------------- WorkBuddy 协议 ----------------

# 凭证到期前多久开始续期。
REFRESH_MARGIN_SECONDS = 300

# 领取接口用 HTTP 400 + code 表示业务失败，而 code 不能单独用来分类：
# 10001 这类码覆盖不止一种业务结论（今天已签到 / 活动未开启），
# 所以业务失败一律回读状态接口判定。真正的不符合资格只有下面这个码。
CHECKIN_NOT_ELIGIBLE = {1002}

# "全部"预设向前探测的最远跳数，每跳 MAX_WINDOW_DAYS 天。24 跳约两年。
MAX_EARLIEST_HOPS = 24

# ---------------- 启动领取 ----------------

# 页面取签到态时，等启动器那轮领取落定的上限。领取通常 ~1 秒；超过这个时间
# 就交回当前值——首屏不能为一个后台任务无限陪跑。
STARTUP_CLAIM_WAIT_SECONDS = 10.0

# 首屏载荷（/api/overview）里的签到态只是顺带信息：等这么久还没等到领取结束
# 就交回 null，让前端保留自己那次 /api/checkin 的结果，而不是先画一个可能
# 已经过期的绿色按钮。
STARTUP_CLAIM_SIDE_WAIT_SECONDS = 2.0

# ---------------- 进程 ----------------

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
PORT_ENV = "CREDITPANEL_PORT"
HOST_ENV = "CREDITPANEL_HOST"
