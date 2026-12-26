# -*- coding: utf-8 -*-
"""slots.py：六个插槽的登记表、顺序执行、合并规则、共享异常（生成文件，与实体无关）。"""


from flask import current_app, has_app_context


SLOTS_API = 2


class NotFoundError(Exception):
    code = "NOT_FOUND"
    http_status = 404

    def __init__(self, message="not found"):
        super().__init__(message)
        self.message = message


class InvalidInputError(Exception):
    code = "INVALID_INPUT"
    http_status = 400

    def __init__(self, message="invalid input"):
        super().__init__(message)
        self.message = message


class ConfigError(ValueError):
    """启动/配置错误。"""


class Ctx:
    """六插槽共用上下文；current 由基座在 update 写锁内赋值，其它时候为 None。"""

    def __init__(self, conn, user, now, entity: str):
        self.conn = conn
        self.user = user
        self.now = now
        self.entity = entity
        self.current = None


class Registry:
    def __init__(self):
        self.components = []   # [(component, entities|None)]，登记顺序
        self.immutable = {}    # {实体名: set(列)}；键 "*" 为对所有实体登记
        self.frozen = False

    def register(self, component, entities=None) -> None:
        if self.frozen:
            raise RuntimeError("slots registry is frozen: register components before install(app)")
        ents = None if entities is None else frozenset(entities)
        self.components.append((component, ents))
        imm = getattr(component, "immutable_columns", None)
        if imm:
            if isinstance(imm, dict):
                for ent, cols in imm.items():
                    if ents is None or ent in ents:
                        self.immutable.setdefault(ent, set()).update(cols)
            elif ents is None:
                self.immutable.setdefault("*", set()).update(imm)
            else:
                for ent in ents:
                    self.immutable.setdefault(ent, set()).update(imm)

    def freeze(self) -> None:
        self.frozen = True

    def _for(self, slot, entity):
        out = []
        for comp, ents in self.components:
            fn = getattr(comp, slot, None)
            if fn is None or not callable(fn):
                continue
            if ents is not None and entity not in ents:
                continue
            out.append(fn)
        return out


def registry_of(app) -> Registry:
    registry = app.extensions.get("pybase_slots")
    if registry is None:
        registry = Registry()
        app.extensions["pybase_slots"] = registry
    return registry


def current_registry() -> Registry:
    # 直调实体函数须在 app_context 内。
    if not has_app_context():
        raise ConfigError("直调实体函数须在 app.app_context() 里调用")
    return registry_of(current_app)


def register(app, component, entities=None) -> None:
    registry_of(app).register(component, entities)


def run_guard(op, ctx):
    for fn in current_registry()._for("guard", ctx.entity):
        fn(op, ctx)
    return None


def run_accept(op, ctx, payload):
    registry = current_registry()
    data = payload
    if op not in ("create", "update"):
        return data
    for fn in registry._for("accept", ctx.entity):
        data = fn(op, ctx, data)
    return data


def immutable_cols(entity, pk):
    cols = set(pk)
    immutable = current_registry().immutable
    cols |= immutable.get("*", set())
    cols |= immutable.get(entity, set())
    return cols


def run_scope(op, ctx):
    registry = current_registry()
    if op == "create":
        return {}
    merged = {}
    for fn in registry._for("scope", ctx.entity):
        part = fn(op, ctx) or {}
        for col, val in part.items():
            if col in merged and merged[col] != val:
                raise ConfigError(
                    "scope conflict on column %r: %r vs %r" % (col, merged[col], val))
            merged[col] = val
    return merged


def run_before_write(op, ctx, data):
    for fn in current_registry()._for("before_write", ctx.entity):
        data = fn(op, ctx, data)
    return data


def run_after_write(op, ctx, row):
    for fn in current_registry()._for("after_write", ctx.entity):
        fn(op, ctx, row)
    return None


def run_present(ctx, row):
    for fn in current_registry()._for("present", ctx.entity):
        row = fn(ctx, row)
    return row


def error_types(base: dict, registry=None) -> dict:
    if registry is None:
        registry = current_registry()
    out = dict(base)
    classes = {code: [cls] for code, cls in base.items()}
    for comp, _ in registry.components:
        for cls in getattr(comp, "errors", None) or []:
            code = cls.code
            lst = classes.setdefault(code, [])
            if cls in lst:
                continue
            if lst and lst[0].http_status != cls.http_status:
                raise ConfigError("error code conflict: %s" % code)
            lst.append(cls)
    for code, lst in classes.items():
        out[code] = lst[0] if len(lst) == 1 else tuple(lst)
    return out


_SLOT_NAMES = ("guard", "accept", "scope", "before_write", "after_write", "present")


class _Adapter:
    """plug 的适配对象：install_fn 通过 add / register_immutable 登记钩子。"""

    def __init__(self):
        self.errors = []
        self.immutable_columns = set()

    def add(self, slot, hook):
        if slot not in _SLOT_NAMES:
            raise ConfigError("unknown slot: %r" % (slot,))
        if slot in self.__dict__:
            raise ConfigError("slot already added: %s" % slot)
        for cls in getattr(hook, "errors", None) or ():
            if cls not in self.errors:
                self.errors.append(cls)
        setattr(self, slot, hook)

    def register_immutable(self, column):
        self.immutable_columns.add(column)


def plug(app, install_fn, *args, entities=None, **kwargs) -> None:
    registry = registry_of(app)
    if registry.frozen:
        raise RuntimeError("slots registry is frozen: register components before install(app)")
    adapter = _Adapter()
    install_fn(adapter, *args, **kwargs)
    registry.register(adapter, entities)
    return None
