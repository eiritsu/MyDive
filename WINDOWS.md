# MyDive 0.1.0 · Windows x64 安装说明

## 1. 首次安装和升级

1. 从系统托盘退出旧版 MyDive，关闭自己单独启动的旧版桌面桥。
2. 双击 `MyDive-0.1.0-win-x64-Setup.exe`，按向导安装，随后启动 MyDive。测试版未签名。
3. 在引导页进入「模型与渠道」。首次启动时本地服务可能需要几秒；若启动失败，点击「重试连接」会重新检查并尝试启动服务。

在接管模式下试用「Firefox里输入谷歌网站然后搜索新能源汽车」，接着说「新建标签页，再搜一下充电桩」。同会话短时记忆开启时可以沿用上一轮浏览器和搜索引擎。独立说「新建标签页」时需将浏览器置于前台。

安装包包含专用 CPython 3.12、后端和第三方依赖。无需另外安装 Python、Node、执行 PowerShell 或配置国内镜像；安装和启动本地服务不需要在线安装依赖。不会改动系统 Python 或全局软件源。内置环境随安装版本更新，忽略旧版 `runtime.json` 中的解释器路径，个人设置无需删除。

云端模型调用仍需配置渠道和网络；本地语音模型权重、额外语音服务及 Windows OCR 语言包未随安装器分发。UIA 和原生输入在提权窗口及 UAC 安全桌面上受系统限制。

## 2. 排查

- 若内置运行文件缺失，请用完整安装程序重新安装，检查系统对该应用的运行限制。不要将主程序单独移出安装目录。
- 若提示端口占用，请先退出其他 MyDive 实例。默认仅连接本机 `127.0.0.1:8766`，可用浏览器访问 `http://127.0.0.1:8766/api/health` 检查 `ok` 和 `platform`。
- 若启动提示缺少系统 DLL，请检查 Microsoft Visual C++ 2015–2022 x64 运行库以及系统版本。中文识别需要相应的系统 OCR 语言功能。

## 3. 源码开发与原生打包（仅开发者）

在独立 Windows x64 副本上使用干净的 CPython 3.12 x64 发行版和 Node.js ≥22.12。在仓库根目录执行：

```powershell
.\scripts\windows-install.ps1
.\scripts\windows-build.ps1 -CheckOnly
.\scripts\windows-build.ps1
.\.venv-win\Scripts\python.exe -I -B .\scripts\smoke-runtime.py .\app\dist-win-0.1.0\win-unpacked\resources
```

构建器只从干净发行版复制解释器、标准库和必要的原生库，不复制现有环境的第三方包。依赖优先通过清华镜像下载，失败后按顺序尝试阿里云及官方 PyPI；每次重试使用新的暂存目录，不混合源，不更改持久设置。`-CheckOnly` 校验构建配置，不代替隔离测试。安装程序输出到 `app\dist-win-0.1.0`。
