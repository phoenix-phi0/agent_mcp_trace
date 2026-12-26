# 流程查看器（Windows 桌面程序）

不用开浏览器，像普通软件一样打开服务器上的**编排查看器**（`tools/trace_server.py` 提供的 `/trace/` 页面）和**会议页**（查看器地址 + `meeting/`），**只看，不操作**。

用 Python + pywebview，在 Windows 上走系统自带的 Edge WebView2 显示页面。

## 安装前提

- Windows 10 / 11。
- Edge WebView2 运行时：Windows 11 和更新过的 Windows 10 一般都自带。打开程序是白窗口或报缺 WebView2 时，到微软官网搜「WebView2 Runtime」装 Evergreen 版。
- 打包或从源码运行要 Python 3.9 以上（装时勾上「Add python.exe to PATH」，或用自带的 `py` 启动器）。打好的 exe 不需要 Python。

## 打包成 exe

把整个 `tools\trace_desktop` 文件夹拷到 Windows 上，双击（或在命令行里运行）：

```bat
build_windows.bat
```

它会依次：

1. 在本目录建虚拟环境 `.venv`；
2. `pip install -r requirements.txt`（pywebview 5.x、PyInstaller 6.x，固定大版本）；
3. 运行 `make_icon.py` 用代码画出 `icon.ico`（蓝底三个节点的流程图标，不用任何商标图）；
4. 运行 `build_windows.py`，调 PyInstaller `--onefile --windowed`，把 `readonly_guard.js` 一起打进去。

结果是 `dist\流程查看器.exe`，单个文件，可以拷到别处、建桌面快捷方式。

不想打包时，双击 `run_from_source.bat` 直接用 Python 运行（第一次会自动装 pywebview）。

## 首次使用

1. 打开程序，会先让你填**查看器地址**，例如 `https://example.com/trace/`（换成你自己服务器的地址）。
   - 必须以 `http://` 或 `https://` 开头；程序会规范成以 `/` 结尾，去掉 `?…`、`#…`。
   - 贴的是会议页（`…/trace/meeting/`）或登录页（`…/trace/login`）也行，会自动退回查看器地址。
   - **地址里不要带访问口令**（老式的 `…/trace/<口令>/` 地址会被拒绝，免得口令存进配置文件）。
2. 程序打开查看器，出现查看器自己的**登录页**，输入口令登录一次。登录后服务器发的 cookie 保存在程序的数据目录里，下次打开不用再登（有效期由服务器决定，默认 7 天）。
3. 程序本身**不读、不存、不打印口令**；口令只在登录页里由你输入、直接发给服务器。

## 菜单

| 菜单 | 作用 |
|---|---|
| 查看 → 刷新 | 重新载入当前页 |
| 查看 → 运行列表 | 回到查看器首页（`/trace/`） |
| 查看 → 会议页 | 打开会议页（`/trace/meeting/`） |
| 查看 → 在浏览器中打开当前页 | 用系统默认浏览器打开（浏览器里要另外登录） |
| 设置 → 设置地址… | 改查看器地址 |
| 设置 → 语言 / 言語 → 中文 / 日本語 | 切换语言 |
| 帮助 → 关于 | 版本说明、数据目录 |

连不上服务器时显示一页说明（中文或日文），带「重试」「设置地址」两个按钮，不会是白屏。

## 切换语言

菜单「设置 → 语言 / 言語」选中文或日本語：

- 查看器和会议页按 `?lang=zh|ja` 切换，并记在页面的 `localStorage`（`ui_lang`，两个页面共用）；
- 程序自己的菜单、窗口标题、错误页、设置页、只读提示也一起换。菜单是建窗口时定的，换语言时程序会在原位置新开一个窗口、关掉旧的，登录状态不受影响（所用 pywebview 版本不支持按窗口设菜单时，菜单文字下次启动生效）。

页面里自带的「中文 | 日本語」切换也能用，只读提示会跟着页面的语言走。

## 只读说明（重要）

程序在每个页面加载后注入 `readonly_guard.js`：

- **拦请求**：`fetch`、`XMLHttpRequest`、表单提交（包括 `form.submit()`）、`navigator.sendBeacon` 里方法不是 GET / HEAD 的请求一律不发出去，页面右下角提示「只读模式：不能操作」/「閲覧専用モード：操作できません」。
- **唯一放行**：登录页的 POST——同源、路径**精确等于** `<查看器路径>login`（例如 `/trace/login`），别的路径、别的站、别的方法都不放行。
- **藏按钮**：查看器里的 新建运行、由我来做（提交 / 执行 / 换卡执行 / 继续 / 中止 / 通过 / 改了再通过 / 打回）、分配清单的保存 / 暂停、运行配置的修改；会议页里的 开会、发言 / 回答追问 / 主持判断 / 会议结论 的输入区、会后「交给流程」。选择器集中写在 `readonly_guard.js` 开头的 `ACTION_SELECTORS` 列表里，页面改版后对照这里改。页面是单页应用、会整块重画，守卫用 MutationObserver 对新出现的按钮持续生效。

**这只是客户端限制**，用来防误操作：有意绕过（开发者工具、直接用别的工具发 HTTP 请求）是挡不住的，程序也不承诺挡住。真正的只读要在**服务器端**做：

- `trace_server.py` 带 `--token` 时默认就是只读（不加 `--write` 写接口回 403）；
- 需要有人能操作、有人只能看时，以后应在服务器加只读账号，由服务器按账号拒绝写请求。

## 数据存在哪

都在 `%APPDATA%\AgentMcpViewer\`（一般是 `C:\Users\<你>\AppData\Roaming\AgentMcpViewer\`）：

| 路径 | 内容 |
|---|---|
| `config.json` | 只有查看器地址、语言、窗口大小和位置。**不存口令** |
| `webview\` | WebView2 的用户数据目录：登录 cookie、页面的 localStorage、缓存 |

## 清除登录 / 重置

- **清除登录**：关掉程序，删除 `%APPDATA%\AgentMcpViewer\webview` 文件夹。下次打开会重新出现登录页。
  （也可以在查看器地址后加 `logout` 打开，例如 `https://example.com/trace/logout`。）
- **重新填地址**：菜单「设置 → 设置地址…」，或命令行 `流程查看器.exe --reset-url`。
- **全部重置**：删除整个 `%APPDATA%\AgentMcpViewer` 文件夹。

## 文件

| 文件 | 说明 |
|---|---|
| `viewer_app.py` | 主程序；上半部分是不依赖 pywebview 的纯函数（地址校验、配置读写、错误页） |
| `readonly_guard.js` | 只读守卫 |
| `make_icon.py` | 用代码生成 `icon.ico` |
| `build_windows.bat` / `build_windows.py` | 打包 |
| `run_from_source.bat` | 不打包直接运行 |
| `requirements.txt` | 依赖（固定大版本） |

测试（Linux 上离线跑）：`tests/tools/test_trace_desktop.py`，页面部分用 jsdom 加载真的 `trace_view.html`、登录页和会议页，注入守卫后断言拦截和隐藏；没有 node / jsdom 时打印 SKIP 跳过页面部分。
