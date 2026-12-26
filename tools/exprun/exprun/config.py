"""全项目固定常量。

写在代码里，不从环境变量、命令表参数或配置文件覆盖。
"""

import os
import pathlib

_ROOT = pathlib.Path(os.environ.get("AGENT_MCP_ROOT") or pathlib.Path(__file__).resolve().parents[3])
_WORKROOT = os.environ.get("AGENT_MCP_WORKROOT") or str(_ROOT)

# 单次批准金额的硬上限（元）。暂定，待人定。
HARD_CAP_CNY: int = 1000

# 单次花费默认上限（元）。人定 2026-12-10：单次花费默认上限；人在确认时可显式写
# cost_cap_cny 覆盖，仍不得超过 HARD_CAP_CNY。
DEFAULT_COST_CAP_CNY: int = 10

# 默认状态目录（项目根目录下 .exprun_state）。
DEFAULT_STATE_DIR: pathlib.Path = pathlib.Path(__file__).resolve().parent.parent / ".exprun_state"

# 同步命令的 fetch 分段秒数。
FETCH_SEGMENT_SECONDS: int = 90

# 同步命令超时上限（秒）。
SYNC_TIMEOUT_MAX: int = 170

# 文件锁等待上限（秒）。
LOCK_TIMEOUT_SECONDS: float = 10.0

# ---------------------------------------------------------------------------
# 费用兜底（会议 20261210-100858 决议第三节「花钱确认 / 费用兜底」）
# ---------------------------------------------------------------------------

# Colab 计算单元（CU）折合人民币单价（元/CU）。来源：人定 2026-12-10。
CNY_PER_CU: float = 0.7

# Colab 各 GPU 每小时消耗的 CU。只写实测过的型号，其他 GPU 不给默认值
# （须在 job_spec.resources.price_cny_per_hour 显式给价，否则 PRICE_UNKNOWN 拒绝）。
# L4 = 3.2：本项目实测 R1 种子 0 共 18.70 CU / 6.04 h ≈ 3.10，
# 种子 29 约 15.77 CU / 5.64 h ≈ 2.80，取偏高值 3.2（人定 2026-12-10）。
COLAB_CU_PER_HOUR: dict[str, float] = {"L4": 3.2}

# 不付费的平台（元/小时按 0，不受费用限制，只受 job_spec.max_hours 限制）。
# kaggle：免费 GPU 配额（决议：Kaggle 按 0 元）；stub：本地假平台。
FREE_PLATFORMS: frozenset[str] = frozenset({"kaggle", "stub"})

# 提交时按剩余预算算出的可跑时长低于此下限（秒）就拒绝提交（COST_LIMIT_EXCEEDED）。
MIN_RUN_SECONDS: int = 600

# ---------------------------------------------------------------------------
# Colab 真实适配器调用的本项目现有工具（只调用，不修改）
# ---------------------------------------------------------------------------

# rig 目录：colab_tool.py 所在目录，也是调工具时的工作目录。
COLAB_RIG_DIR: pathlib.Path = _ROOT / "workflow_demo/work/rig"
# 长任务包装：环境变量 COLAB_MAX_HOURS 控制本地轮询上限，到点取回结果并 stop 会话。
COLAB_TOOL_PATH: pathlib.Path = COLAB_RIG_DIR / "rt" / "colab_tool_long.py"
# 工具的任务目录（colab_tool.py 的 JOBS）：<任务号>/{spec.json,progress.log,DONE,run.log,out_*}。
COLAB_OUT_DIR: pathlib.Path = COLAB_RIG_DIR / "colab_out"
# 调工具用的解释器（工具起后台子进程时也写死用 python3）。
COLAB_PYTHON: str = "python3"
# 工具按 colab_out 下全部历史任务目录计数（STU_MAX_JOBS，工具默认 3）；沿用以前的提交写法 40。
COLAB_STU_MAX_JOBS: int = 40
# 会话开销预留（秒）：工具在 L4 会话开好、上传、启动之后才开始计 COLAB_MAX_HOURS，
# 到点后还要取回日志与结果再 stop；这些时间同样计费，先从 max_seconds 里扣掉。
COLAB_OVERHEAD_SECONDS: int = 300
# 调工具 submit 子命令的本地超时（秒）；submit 只起后台进程、马上返回。
COLAB_TOOL_TIMEOUT_SECONDS: int = 60
# 工具单个上传文件上限（字节），与 colab_tool.py 的 5MB 检查一致。
COLAB_MAX_UPLOAD_BYTES: int = 5_000_000
# 大包（超过 COLAB_MAX_UPLOAD_BYTES）走 Google Drive 中转：本机 rclone 传到 <前缀>/<job>-a<attempt>/，
# Colab 里用工具上传的 /content/rclone.conf 取回（与 rig 里 gdrive:colab_cache/ 的现有写法一致）。
COLAB_DRIVE_PREFIX: str = "gdrive:colab_cache/exprun"
# 本机 rclone 与其配置（沿用 rig/colab_tool.py 的路径）；配置文件只交给 rclone --config，不读不打印。
COLAB_RCLONE_PATH: str = os.path.join(_WORKROOT, "colab_cli/rclone")
COLAB_RCLONE_CONF: str = os.path.join(_WORKROOT, "colab_cli/rclone.conf")
# 单次 rclone 上传 / 回读的超时（秒），按 200MB 级别留足余量。
COLAB_DRIVE_UPLOAD_TIMEOUT_SECONDS: int = 1800
# 包的绝对上限（字节）：超过报 PLATFORM_UNSUPPORTED reason=bundle_too_large。
COLAB_MAX_BUNDLE_BYTES: int = 2_000_000_000

# ---------------------------------------------------------------------------
# Kaggle 真实适配器调用的本项目现有工具（只调用，不修改）
# ---------------------------------------------------------------------------

# 工具所在目录（rig/probe），也是调工具时的工作目录（README_kaggle.md：在 rig/probe/ 下运行）。
KAGGLE_TOOL_DIR: pathlib.Path = COLAB_RIG_DIR / "probe"
# kaggle_tool.py：submit [--timeout 秒] <脚本.sh> [文件 ...] / wait <任务号> [分钟] / status / budget。
KAGGLE_TOOL_PATH: pathlib.Path = KAGGLE_TOOL_DIR / "kaggle_tool.py"
# 工具的任务目录（kaggle_tool.py 的 JOBS = rig/kaggle_out）：
# <任务号>/{spec.json,progress.log,DONE,run.log,kernel_log.txt,output/out/...}。
KAGGLE_OUT_DIR: pathlib.Path = COLAB_RIG_DIR / "kaggle_out"
# 调工具用的解释器。
KAGGLE_PYTHON: str = "python3"
# resources.gpu → 工具的 KAGGLE_ACC（kernel machine_shape）。不写 gpu 按 T4（工具默认，Kaggle 的 T4 只有 ×2）。
# 也接受这里的取值本身（如 "NvidiaTeslaT4"）；其他型号与 TPU 报 PLATFORM_UNSUPPORTED。
KAGGLE_ACCELERATORS: dict[str, str] = {"T4": "NvidiaTeslaT4", "T4x2": "NvidiaTeslaT4", "P100": "NvidiaTeslaP100"}
KAGGLE_DEFAULT_GPU: str = "T4"
# Kaggle 单次会话最长 12 小时（README_kaggle.md）；max_seconds 超过它就拒绝提交（跑不完）。
KAGGLE_SESSION_MAX_SECONDS: int = 12 * 3600
# 工具嵌入模式上限（kaggle_tool.py EMBED_MAX）：脚本 + 包合计不超过它才走嵌入，只用来选模式；
# 更大走私有 dataset 模式（上传慢、未真跑过）。
KAGGLE_EMBED_MAX_BYTES: int = 1_000_000
# dataset 模式单个文件（包或脚本）上限，与 kaggle_tool.py 的 FILE_MAX 一致（单文件 > 此值才拒）；
# 超了报 PLATFORM_UNSUPPORTED（reason=bundle_too_large）。
KAGGLE_DATASET_MAX_BYTES: int = 500_000_000
# dataset 模式调工具 submit 的本地超时（秒）：datasets create/version 1800 + 等处理最多 40×(60+15) + push 600 + 余量。
KAGGLE_TOOL_SUBMIT_DATASET_TIMEOUT_SECONDS: int = 6000
# 调工具 budget（kaggle quota）的本地超时（秒）。
KAGGLE_QUOTA_TIMEOUT_SECONDS: int = 20
# 调工具 submit 的本地超时（秒）；嵌入模式只推一次 kernel。exprun_submit 命令超时 60 秒，两步合计须小于它。
KAGGLE_TOOL_SUBMIT_TIMEOUT_SECONDS: int = 30
# poll 后备刷新（同步调 `wait <任务号> 0`：查一次状态，结束了就取回）的本地超时（秒）；exprun_status 命令超时 60 秒。
KAGGLE_TOOL_POLL_TIMEOUT_SECONDS: int = 40
# 后台 watcher（submit 后起的 `wait <任务号> <分钟>`）在 max_seconds 之外多等的秒数（排队 + 取回）。
KAGGLE_WATCH_SLACK_SECONDS: int = 3600
# 任务目录 progress.log 超过这么久没更新（watcher 每 ≤30 秒写一行），poll 就自己同步刷新一次。
KAGGLE_WATCH_STALE_SECONDS: int = 300

# ---------------------------------------------------------------------------
# AutoDL 适配器（通过 autodl CLI：npx --no-install autodl ... --format json）
# ---------------------------------------------------------------------------

# CLI 基础命令；适配器在后面接子命令并统一追加 --format json。
AUTODL_CLI_ARGV: tuple[str, ...] = ("npx", "--no-install", "autodl")
# CLI（npm 包 autodl-cli）实际安装目录；npx --no-install 只在 cwd 的 node_modules 里找，必须在此目录下执行。
AUTODL_CLI_CWD: str = str(_ROOT / "data/tmp/attn_exp/autodl")
# 普通 CLI 调用（状态、开关机、执行命令、读文件）的本地超时（秒）。
AUTODL_CMD_TIMEOUT_SECONDS: int = 60
# 上传（SFTP）包与脚本的本地超时（秒）。
AUTODL_UPLOAD_TIMEOUT_SECONDS: int = 900
# 实例上的任务根目录（数据盘）；每次尝试用 <根>/<job>-a<attempt>。
AUTODL_REMOTE_ROOT: str = "/root/autodl-tmp/exprun"
# 开机后等实例变成 running：每隔多少秒查一次、最多查几次。
AUTODL_BOOT_POLL_SECONDS: float = 5.0
AUTODL_BOOT_POLL_MAX: int = 24
# 关机后核对实例已不在 running：每隔多少秒查一次、最多查几次。
AUTODL_STOP_POLL_SECONDS: float = 3.0
AUTODL_STOP_POLL_MAX: int = 10
# 包的绝对上限（字节）：超过报 PLATFORM_UNSUPPORTED reason=bundle_too_large。
AUTODL_MAX_BUNDLE_BYTES: int = 2_000_000_000
# 单次 read_output 经 CLI 取回的字节上限（防一次拉爆内存）。
AUTODL_MAX_READ_BYTES: int = 8_000_000
# 无卡开机走 REST（CLI 没有该选项）：接口域名，以及存放 JWT 的文件路径所在的环境变量名（与 autodl CLI 相同）。
AUTODL_API_BASE: str = "https://www.autodl.com"
AUTODL_TOKEN_FILE_ENV: str = "AUTODL_TOKEN_FILE"
# 环境变量没设时用这个 JWT 文件（autodl CLI 只认这个环境变量；不设会落到另一个没有实例的账号，报 NO_DATA）
AUTODL_TOKEN_FILE_DEFAULT: str = os.path.join(_WORKROOT, "autodl/jwt")
