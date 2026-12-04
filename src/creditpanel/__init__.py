"""CreditPanel 积分面板。

包结构：

    creditpanel.api       HTTP 路由层，只做参数校验与响应组装
    creditpanel.core      与业务无关的基础设施：配置、错误、HTTP、缓存、路径、控制台
    creditpanel.domain    业务逻辑：各上游（providers/）与它们的共用底座
"""

__version__ = "0.1.1-beta.1"
