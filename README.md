# 邮件助手 / Mail Assistant

**简体中文** | [English](README.en.md)

Windows 邮件工作空间：整理 Gmail 待回复邮件、识别 Calendar / Tasks 待办、筛选文献推送，并使用已登录 Codex 进行工作聊天。

当前源码版本：3.0.21。更新记录见 [CHANGELOG.md](CHANGELOG.md)。

## 运行

安装 Python 3.11+、Google Chrome 和官方 Codex 客户端。安装依赖后运行：

```powershell
python -m pip install -r requirements.txt
python main.py --ui
```

首次运行在设置中填写自己的 Google 邮箱、选择自己的 Google OAuth 桌面客户端配置并授权。Codex 使用自己的登录与账号额度。不要提交 config.json、runtime、accounts 或 OAuth 凭据。

详细说明：[使用教程](使用教程.md)、[账户接入](账户登录与接入教程.md)。安装包请在 GitHub Releases 查看对应版本；目前 3.0.21 仅提供源码，尚未构建该版本安装包。

## 数据与权限

Google 与 Codex 分开登录。Drive 跨设备同步为可选功能；需使用同一 Google 账号和同一 Cloud 项目。用户数据和授权不包含在此仓库中。Google 接口及账号可用性由相关服务政策决定。

## 开发

```powershell
python -m pip install pytest pypdf
python -m pytest tests
```

第三方依赖位于 vendor，保留各自许可文件。项目未另行授予开源许可。
