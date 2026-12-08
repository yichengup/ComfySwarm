# 安装说明（解压包版）

## 1. 放到 custom_nodes

把整个 `ComfySwarm` 文件夹放进 ComfyUI 的 `custom_nodes` 目录，确认这个文件存在：

```
ComfyUI/custom_nodes/ComfySwarm/__init__.py
```

> 文件夹名必须叫 `ComfySwarm`，不要改成别的名字。

## 2. 装依赖（只需一次，要联网）

用 **ComfyUI 自己的那个 Python** 执行，不是系统的 python。

- 官方整合包（Windows）：
  ```
  ComfyUI\python_embeded\python.exe -m pip install -r ComfyUI\custom_nodes\ComfySwarm\requirements.txt
  ```
- 便携包 / Linux / conda：
  ```
  python -m pip install -r ComfyUI/custom_nodes/ComfySwarm/requirements.txt
  ```

会下载约 190 MB（`claude-agent-sdk`，里面自带 Claude Code CLI）。国内网络慢可以加镜像：

```
-i https://pypi.tuna.tsinghua.edu.cn/simple
```

## 3. 重启 ComfyUI

关掉再启动。启动日志里出现 `[claude-swarm] routes registered` 就说明加载成功。

## 4. 填 API key

打开 ComfyUI → 左侧栏 **ComfySwarm** → **API key** 那行贴自己的 DeepSeek key → **Save**。

- key 在 platform.deepseek.com 申请
- key 存在 `ComfyUI/user/claude_swarm/config.json`，这台机器上所有浏览器共用
- 保存时会先向 DeepSeek 验证，贴错会立刻提示，不会存进去
- 保存后**不用重启**，下一句话就生效

## 常见问题

| 现象 | 原因 / 处理 |
|---|---|
| 侧边栏没有 ComfySwarm | 浏览器 Ctrl+Shift+R 硬刷新；还不行看 ComfyUI 启动日志有没有报错 |
| 面板提示 `Not logged in · Please run /login` | 没有可用的 key，去 API key 那行贴一个再 Save |
| 保存 key 时提示 `Could not reach DeepSeek` | 这台机器连不上 deepseek.com，检查网络/代理 |
| 说节点类型或模型文件名不存在 | 正常，它会去查本机实际装了什么；模型没下载就先下模型 |

## 安全提醒

面板的这些接口**没有登录鉴权**：谁能访问你的 ComfyUI，谁就能改这把 key、也能直接拿它跑 agent（读不到完整 key，只显示后四位）。
所以请保持 ComfyUI 只监听本机，或用带认证的反向代理。key 走的是明文 HTTP，放公网必须套 TLS。
