# 开发指南

## 项目结构

```text
src/creditpanel/
├── main.py       FastAPI 组装：路由、异常处理器、静态资源
├── cli.py        启动器：端口探测、启动时签到、后台预热缓存
├── api/          HTTP 层：只做参数校验与响应组装
│   ├── deps.py         路由共享依赖（账号池、缓存、客户端）
│   └── providers/      每个上游一个路由模块
├── core/         与业务无关的基础设施
│   ├── config.py       面板的策略常量（TTL、超时、限流）
│   ├── errors.py       错误层次
│   ├── http.py         重试、退避、并发协调
│   ├── cache.py        可复用在途读取的内存缓存
│   ├── daycache.py     跨进程的磁盘日缓存
│   └── paths.py        路径解析（源码运行 vs 冻结运行）
└── domain/providers/   各上游一个包，形状一致
    ├── base.py             「每日额度」类账号共用的底座
    ├── workbuddy/          客户端、协议常量、聚合、凭证、账号池
    ├── minimax/            签到与余额
    └── trae/               签到与余额
web/               前端：原生 ES modules，零构建
packaging/         打包：build.py、creditpanel.spec、version_info.py
tests/             pytest 用例
docs/              本文档、API 参考
```

**依赖方向单向：`api → domain → core`。** `core` 不 import 任何上游也不 import
`domain`，`domain` 不 import FastAPI。这两条断开的目的是让领域逻辑能脱离 HTTP 单测；
`core` 里出现 `from creditpanel.domain...` 就是破坏了它。

## 不变量

这几条是硬约束，不是建议。改动触及它们时，先确认没有破坏再说别的。

### 同一个数字只存在一份

上游的事实（窗口上限、页大小、并发数、路由）放 `domain/providers/<provider>/protocol.py`；
面板的策略（缓存 TTL、超时、限流）放 `core/config.py`。两处互不 import，
所以谁也不能偷偷定义第二份。看到同一个常量出现在两个文件里，**删掉一个**，
而不是让它们「保持同步」。

### 错误要能解释自己

上游失败抛 `UpstreamError` 的子类，路由层统一翻译成 **502**——上游不可用是 502
不是 500，因为面板本身没坏。但**大部分上游失败不该变成 5xx**：令牌失效、余额读不出、
某个 provider 挂掉都降级成字段，它们没理由把整个面板拖下水。给用户看的文案要可操作：
「打开一次桌面端重新登录」比「401」有用得多。

### 领取绝不重试

重复 POST 会掩盖真实结果。读接口可以重试，领取不行——只有 429 在网关层退避，
那时请求还没到业务服务，不会重复发放。

### 写凭据文件要原子且加锁

令牌续期会**轮换**令牌对：两个线程拿同一个旧令牌去换，先到的成功、后到的失败，
失败方可能把已作废的那对写回磁盘。所以「读取→判断→续期→写回」必须在
`providers.base.credential_lock` 里，写文件走 `_write_json_private`（临时文件 +
`os.replace`）——桌面端与插件读这些文件时不加锁，撕裂的写入会被它们看成登录失效。

### 面板只读凭据

面板**不写**任何凭据文件（插件的 vault 由插件自己管，面板去写就是和主人抢同一批
字节）。续期只在内存里做。唯一的例外是「每日额度」类账号的令牌轮换——那是**回写插件
自己的文件**，因为不写回去插件就拿着作废的 refresh token。

### 每个数字都有主人

改任何 TTL、超时、并发数、限流阈值之前，先确认它在 `core/config.py` 里；
改任何上游限制之前，先确认它在对应 provider 的 `protocol.py` 里。散落在调用点的
魔法数字是这个项目最常见的腐坏方式。

## 模型

### 取数模型

上游的窗口天数上限与响应条数上限共同塑造了取数方式：后者还会把 `total` 一起
截断，所以「拿到的条数 < total」发现不了丢数据。

因此区间从不整体查询：切成若干天窗口并发取，某个窗口撞到上限就二分重试，
一直劈到单日。窗口化让任意长度的区间成为可能，同时把往返次数从「按天」降到
「按窗口」。参数在 `protocol.py` 与 `config.py`，实测依据在 `client.py` 的注释里。

### 并发模型

各方向独立限流：同账号在途请求数（防上游 429）、区间取数的 worker 数、各上游
账号的墙钟上限。原则是**等最慢的那个，而不是它们的和**——上游彼此独立，没有理由排队。

退避分两类：429 指数退避（读接口可重试），业务失败不重试。

### 缓存模型

分层缓存，作用域与失效条件各不相同：磁盘日缓存（跨进程，永久）、内存日缓存
（进程内）、区间结果（短 TTL）、账号快照（内存和磁盘分别设定 TTL）。

`CachedValue` 为每次加载创建一个 `Future`。同一账号的同类读取可以等待同一个结果。
领取会使旧请求失效，强制刷新会替换正在加载的请求。只有当前请求可以写回缓存。
内存日缓存按写入顺序淘汰，磁盘回填和网络取数共用同一容量限制。

错误只有一个基类 `UpstreamError`，子类只用来标记是哪个上游；路由层注册
`UpstreamError → 502`，除此之外的失败一律降级成字段，不进 5xx。

## 扩展一个上游

### 只有每日额度的一类

1. `domain/providers/<provider>/` 建包，实现客户端，产出 `CheckinResult` 形状的快照
2. `domain/providers/__init__.py` 的 `GRANT_PROVIDERS` 注册
3. `api/providers/<provider>.py` 建路由模块，形状照 `minimax.py`：`GET /api/<provider>` 与
   `POST /api/<provider>/checkin`，内容调 `deps.provider_snapshot(<provider>)` 与
   `deps.claim_provider(<provider>)`
4. `api/providers/__init__.py` 的 `PROVIDERS` 注册（`main.py` 按它逐个挂路由）
5. 前端 `web/js/panels/account.js` 的 `ACCOUNTS` 映射加一项

`ACCOUNT_PROVIDERS` 从那张表推导，别处不再硬编码上游 id——加一个上游时那一行会散落到
好几个文件里，漏一处就少一个标签页。

### 有计费的一类

额外需要自己的协议常量模块、客户端与账号池，照 `providers/workbuddy/` 的结构建，
并单独写路由模块。

## 测试

全部 mock，**不触网**。

```bash
python -m pytest                    # 全部 Python 测试
python -m pytest tests/test_http.py  # 单个文件
python -m pytest -k window           # 按名字筛
node --test tests/account.test.mjs   # 账号面板并发加载测试，已用 Node.js 24 验证，无需安装 npm 包
```

- 用标准库 `unittest` 写（`pytest` 负责跑），断言用 `self.assert*`
- 上游响应一律用 `tests/helpers.py` 里的 `FakeResponse` / `http_error` 造
- 测纯函数优先测纯函数：`providers/base.py` 里的时间换算、批次汇总、鉴权码判定
  都是为了能脱离网络单测才拆出来的
- 改协议行为时**同时**更新生效处的实测记录——上游的每条限制都写在它旁边的那段
  代码里，改了协议却不改注释，注释就开始骗人

## 前端

`web/` 由静态文件服务原样提供，浏览器原生运行，**没有构建步骤**。

- 原生 ES modules，一个模块一件事
- 样式用原生 CSS + 自定义属性（token 定义在 `web/styles/tokens.css`）
- **MIME 陷阱**：Windows 注册表可能把 `.js` 映射成 `text/plain`，而 ES module 的
  MIME 检查是严格的——浏览器会直接拒绝加载，页面白屏且控制台只有一句
  `Failed to load module script`。`src/creditpanel/main.py` 显式
  `mimetypes.add_type("text/javascript", ".js")` 修正了它，改那块要小心
- 各标签页共用一套图表、时间选择器、签到按钮与批次表；**差异用参数表达**，
  不要把同一套逻辑抄第二份——抄出去的那份迟早会漂移

## 打包

```bash
pip install -e ".[build]"
python packaging/build.py     # → dist/CreditPanel.exe
```

- 产物是**单文件** exe，双击即可运行，浏览器会自动打开
- 冻结模式下代码在 `sys._MEIPASS`（解包临时目录），**可写数据必须落到用户目录**：
  写在那里等于每次启动都从零重拉历史用量。`core/paths.py` 里那条判断只应存在一处
- 版本号只从 `src/creditpanel/__init__.py` 的 `__version__` 取；
  `packaging/version_info.py` 生成 exe 属性页的资源
- 发布名由打包脚本生成，不要手工改

## 相关文档

- [API 参考](api.md)——HTTP 契约与语义

上游协议的事实没有单独成文：它们写在各自生效的代码旁边，改代码前读那几段注释
比读文档更快，也不会读到过期的副本。
