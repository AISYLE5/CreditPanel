# CreditPanel 积分面板

自动执行签到，查看积分入账与积分消耗

支持**WorkBuddy**、**Trae CN**、**MiniMax Code**

数据来自官方接口，凭证复用本机 DSH 插件

## 快速开始

前往 [Releases](https://github.com/AISYLE5/CreditPanel/releases) 下载 CreditPanel.exe

双击即可运行，无需安装

## 源码运行

```bash
pip install -e .                # 安装依赖
python start.py                 # 自动打开 http://127.0.0.1:8765 执行签到
```

可添加 `--port 9000` / `--no-open` 参数

端口可用 `CREDITPANEL_PORT` 覆盖

## 凭证来源

| 账号 | 对应 DSH 插件 | 凭据位置 |
|---|---|---|
| WorkBuddy | [dsh-connect-workbuddy](https://github.com/dingminhua/dsh-connect-workbuddy) | `~/.dsh/workbuddy-vault/cn/` |
| MiniMax Code | [dsh-connect-minimaxcode](https://github.com/JeffTsuiCUG/dsh-connect-minimaxcode) | `~/.dsh/.minimaxcode-auth.json` |
| Trae CN | [dsh-connect-trae](https://github.com/dingminhua/dsh-connect-trae) | `~/.dsh/.trae-auth.cn.json` |

## 文档

[docs/development.md](docs/development.md) 开发指南

[docs/api.md](docs/api.md) HTTP 接口参考
