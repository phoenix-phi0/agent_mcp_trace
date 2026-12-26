# -*- coding: utf-8 -*-
"""install.py：建表、按 wiring.MOUNTS 注册路由、合并错误出口、冻结登记表（生成文件，每次重生，请勿手改）。

在 install_accounts(app, ...) 之后调用 install(app)。
"""
import importlib
import re

from flask import current_app, g, jsonify, request
from werkzeug.routing import BaseConverter

from . import wiring
from ._lib.flask_app import _error_response, get_conn
from ._lib.sqlite_store import init_schema
from .slots import (ConfigError, Ctx, InvalidInputError, NotFoundError,
                    error_types, registry_of, run_guard)

# 按外键依赖排好序的表：name、主键列、主键列的路径参数类型
TABLES = [{'name': 'todo', 'pk': ['id'], 'kinds': ['int'], 'exists': 'TodoExistsError'}]

ALL_OPS = ("list", "one", "create", "update", "delete")

_INT_RE = re.compile(r"-?[0-9]{1,18}\Z")
_FLOAT_RE = re.compile(r"-?[0-9]{1,30}(\.[0-9]{1,30})?\Z")


def _conv_str(s):
    return s


def _conv_int(s):
    if not _INT_RE.match(s):
        raise ValueError(s)
    return int(s)


def _conv_float(s):
    if not _FLOAT_RE.match(s):
        raise ValueError(s)
    return float(s)


def _conv_bool(s):
    value = s.lower()
    if value in ("0", "false"):
        return 0
    if value in ("1", "true"):
        return 1
    raise InvalidInputError("invalid boolean primary key")


class _BoolPathConverter(BaseConverter):
    # 普通字符串路由不匹配空段；布尔空段也须交给视图报 INVALID_INPUT。
    regex = r"[^/]*"
    part_isolating = True


_CONV = {"str": _conv_str, "int": _conv_int, "float": _conv_float, "bool": _conv_bool}


def _norm_order(tab, mod, list_order):
    """list_order → [(列, 'asc'|'desc')]；None 保持 None（默认主键升序）。"""
    if list_order is None:
        return None
    if isinstance(list_order, (str, bytes)) or not hasattr(list_order, "__iter__"):
        raise ConfigError("%s: list_order must be a sequence" % tab["name"])
    out = []
    for it in list_order:
        if isinstance(it, str):
            col, d = it, "asc"
        elif isinstance(it, (tuple, list)) and len(it) == 2:
            col, d = it
        else:
            raise ConfigError("%s: bad list_order item %r" % (tab["name"], it))
        if not isinstance(col, str) or col not in mod.COLUMNS:
            raise ConfigError("%s: list_order column %r not in entity" % (tab["name"], col))
        if not isinstance(d, str) or d.lower() not in ("asc", "desc"):
            raise ConfigError("%s: list_order direction must be asc or desc: %r" % (tab["name"], d))
        out.append((col, d.lower()))
    return out or None


def _check_mounts(mods):
    """校验 wiring.MOUNTS，返回 [(tab, mod, ops, order, list_filter)]。"""
    by_name = {t["name"]: t for t in TABLES}
    out, seen = [], set()
    for m in wiring.MOUNTS:
        name = m.get("entity")
        if name not in by_name:
            raise ConfigError("mount: unknown entity %r" % (name,))
        if name in seen:
            raise ConfigError("mount: entity %r mounted twice" % name)
        seen.add(name)
        ops = m.get("ops", ALL_OPS)
        if isinstance(ops, (str, bytes)) or not hasattr(ops, "__iter__"):
            raise ConfigError("mount %s: ops must be a sequence" % name)
        ops = tuple(ops)
        for op in ops:
            if op not in ALL_OPS:
                raise ConfigError("mount %s: unknown op %r" % (name, op))
        tab = by_name[name]
        mod = mods[name]
        list_filter = m.get("list_filter", ())
        for col in list_filter:
            if col not in mod.COLUMNS:
                raise ConfigError("%s: list_filter column %r not in entity" % (name, col))
        out.append((tab, mod, ops, _norm_order(tab, mod, m.get("list_order")), list_filter))
    return out


def _handle_error(e):
    return _error_response(e.code, e.http_status, e.message)


def _query_filters(mod, list_filter):
    filters = {}
    for col in list_filter:
        if col not in request.args:
            continue
        values = request.args.getlist(col)
        if len(values) != 1:
            raise InvalidInputError("%s: expected one filter value" % col)
        value = values[0]
        kind = mod._FIELDS.get(col, {"type": "整数"})["type"]
        try:
            if kind == "布尔":
                if value not in ("true", "false"):
                    raise ValueError(value)
                value = value == "true"
            elif kind == "整数":
                value = int(value)
            elif kind == "小数":
                value = float(value)
        except (ValueError, OverflowError):
            raise InvalidInputError("%s: invalid filter value" % col)
        filters[col] = value
    return filters


def _make_views(tab, mod, order, list_filter):
    convs = [_CONV[k] for k in tab["kinds"]]

    def env():
        return get_conn(), g.get("user"), current_app.config["CLOCK"]()

    def key_of(kw, op):
        key = []
        for i, conv in enumerate(convs):
            try:
                key.append(conv(kw["k%d" % i]))
            except InvalidInputError:
                # 合法路径由实体入口执行 guard；非法布尔路径在此先执行 guard。
                run_guard(op, Ctx(*env(), tab["name"]))
                raise
            except ValueError:
                key.append(None)
        if None in key:
            raise NotFoundError("%s not found" % tab["name"])
        return tuple(key)

    def body():
        return request.get_json(silent=True)

    def v_list():
        try:
            filters = _query_filters(mod, list_filter)
        except InvalidInputError as error:
            return jsonify(mod._list(*env(), order, None, raw_error=error))
        return jsonify(mod.list_rows(*env(), order_by=order, filters=filters))

    def v_create():
        return jsonify(mod.create(*env(), body())), 201

    def v_one(**kw):
        key = key_of(kw, "one")
        return jsonify(mod.one(*env(), key))

    def v_update(**kw):
        key = key_of(kw, "update")
        return jsonify(mod.update(*env(), key, body()))

    def v_delete(**kw):
        key = key_of(kw, "delete")
        mod.delete(*env(), key)
        return jsonify({"ok": True})

    return {"list": v_list, "create": v_create, "one": v_one,
            "update": v_update, "delete": v_delete}


def _check_prefix(prefix):
    if (not isinstance(prefix, str) or not prefix.startswith("/")
            or prefix.endswith("/")):
        raise ConfigError("install: prefix must be a str starting with '/' and not ending with '/': %r"
                          % (prefix,))


def _route(app, tab, op, view, ops, prefix):
    base = prefix + "/" + tab["name"]
    item = base + "".join(
        "/<pybase_bool_key:k%d>" % i if kind == "bool" else "/<k%d>" % i
        for i, kind in enumerate(tab["kinds"])
    )
    rule, method = {
        "list": (base, "GET"), "create": (base, "POST"),
        "one": (item, "GET"), "update": (item, "PUT"), "delete": (item, "DELETE"),
    }[op]
    options = {}
    if op in ("one", "update", "delete") and "bool" in tab["kinds"]:
        options["merge_slashes"] = False
    app.add_url_rule(rule, endpoint="pybase_%s_%s" % (tab["name"], op),
                     view_func=view, methods=[method], **options)


def install(app, prefix="/api"):
    _check_prefix(prefix)
    if app.extensions.get("pybase_installed_" + __package__):
        return  # 同一个 app 重复调用：幂等
    mods = {t["name"]: importlib.import_module("." + t["name"], __package__) for t in TABLES}

    # 1) 先校验配置与错误码，出错时不动库、不挂路由
    mounts = _check_mounts(mods)
    base = {NotFoundError.code: NotFoundError, InvalidInputError.code: InvalidInputError}
    for t in TABLES:
        cls = getattr(mods[t["name"]], t["exists"])
        base[cls.code] = cls
    registry = registry_of(app)
    merged = error_types(base, registry)

    # 2) 建表：CREATE TABLE IF NOT EXISTS，已有数据原样保留
    stmts = []
    for t in TABLES:
        stmts.extend(mods[t["name"]].DDL)
    if stmts:
        with app.app_context():
            init_schema(get_conn(), stmts)

    # 3) 错误出口、路由
    for val in merged.values():
        for cls in (val if isinstance(val, tuple) else (val,)):
            app.register_error_handler(cls, _handle_error)
    app.url_map.converters["pybase_bool_key"] = _BoolPathConverter
    for tab, mod, ops, order, list_filter in mounts:
        views = _make_views(tab, mod, order, list_filter)
        for op in ops:
            _route(app, tab, op, views[op], ops, prefix)

    registry.freeze()
    app.extensions["pybase_installed_" + __package__] = True
