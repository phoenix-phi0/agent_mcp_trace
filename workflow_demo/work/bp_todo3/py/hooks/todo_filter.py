"""GET /api/todo?done=0|1：包装生成层的列表视图，按完成状态筛选响应。

生成层没有挂 done 筛选（wiring 未给 list_filter，且它只认 true/false），所以在这里包装。
"""
from functools import wraps

from flask import current_app, request

from ..slots import InvalidInputError


def install_todo_filter(app) -> None:
    """须在实体路由安装之后调用一次；找不到列表路由时抛 RuntimeError。"""
    endpoint = next((rule.endpoint for rule in app.url_map.iter_rules()
                     if rule.rule == "/api/todo" and "GET" in rule.methods), None)
    if endpoint is None:
        raise RuntimeError("todo_filter: GET /api/todo is not registered")
    view = app.view_functions[endpoint]

    @wraps(view)
    def filtered(*args, **kwargs):
        # 先走原视图：未登录等错误优先于 done 的校验。
        response = current_app.make_response(view(*args, **kwargs))
        if response.status_code != 200 or "done" not in request.args:
            return response
        values = request.args.getlist("done")
        if values not in (["0"], ["1"]):
            raise InvalidInputError("done: must be 0 or 1")
        wanted = values[0] == "1"
        rows = [row for row in response.get_json() if bool(row["done"]) is wanted]
        # 只换响应体，状态码与响应头沿用原响应（Content-Length 由 set_data 更新）。
        response.set_data(current_app.json.response(rows).get_data())
        return response

    app.view_functions[endpoint] = filtered
