"""统一异常层级与退出码。

CLI 捕获 ComplibError 后以其 exit_code 退出。各模块的具体异常继承 FatalError 或
ValidationProblemError（或直接继承 ComplibError 并声明 exit_code 类属性）。

退出码约定：
  0  成功 / 通过
  1  业务规则错误、门槛拒绝、冲突或校验不通过（ValidationProblemError）
  2  STATE/CATALOG/基座缺失或解析失败、IO 错误、命令行参数错误（FatalError）
"""

from __future__ import annotations


class ComplibError(Exception):
    """所有 complib_mgr 异常的基类。

    exit_code 可在子类上以类属性声明（例如 FatalError.exit_code = 2）；
    实例化时若未显式传入 exit_code，则使用类属性。
    """

    exit_code: int = 1

    def __init__(self, message: str, exit_code: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        if exit_code is not None:
            self.exit_code = exit_code


class FatalError(ComplibError):
    """致命错误：退出码 2。"""

    exit_code = 2


class ValidationProblemError(ComplibError):
    """校验或规则不通过：退出码 1。"""

    exit_code = 1
