# LWA 小红书收集（Chrome 扩展）

1. Chrome 打开 `chrome://extensions`，右上角开「开发者模式」→「加载已解压的扩展程序」→ 选本目录。
2. 记下扩展卡片上的 ID（32 个小写字母）。
3. PowerShell 跑一次：`powershell -ExecutionPolicy Bypass -File install_host.ps1 -ExtensionId <ID>`（不用管理员）。
4. 回到 Chrome 点扩展卡片上的刷新。卸载：`install_host.ps1 -Uninstall`。

用法：笔记详情分享图标右边的 ↓ 记一篇；卡片悬停右上角 ↓ 记一篇；个人主页「收藏」页签点「记录收藏」，自己往下滑，再点一下推给本机。
扩展不滚动、不发请求；抓取由本机 `python -m link_brain mac-queue run` 慢慢做（夜跑也会抓）。
