"""锁定外壳：只按 component_manifest.json 挂载组件，不按列名猜测。"""

import inspect
import json
from importlib import import_module
from pathlib import Path

from . import slots


def entity_specs():
    path = Path(__file__).with_name("component_manifest.json")
    return json.loads(path.read_bytes())["entities"]


def component_modules():
    """清单中出现的全部组件模块，每个一次。"""
    names = dict.fromkeys(c["name"] for spec in entity_specs().values() for c in spec["components"])
    return [import_module("._lib." + name, __package__) for name in names]


def mount_components(app):
    specs = entity_specs()
    for entity, spec in specs.items():
        present = import_module("." + entity, __package__).COLUMNS
        for component in spec["components"]:
            missing = [c for c in component["columns"].values() if c not in present]
            if missing:
                raise slots.ConfigError("%s: %s needs missing column(s): %s" % (
                    entity, component["part_id"], ", ".join(missing)))
            install = import_module("._lib." + component["name"], __package__).install
            accepted = inspect.signature(install).parameters
            options = {}
            if "ops" in accepted:
                options["ops"] = component["operations"]
            if "column" in accepted and len(component["columns"]) == 1:
                options["column"] = next(iter(component["columns"].values()))
            slots.plug(app, install, entities=[entity], **options)

    # install.py 读 wiring.MOUNTS。项目没有自定义挂载时按清单挂全部实体。
    from . import wiring
    if not hasattr(wiring, "MOUNTS"):
        wiring.MOUNTS = [{"entity": name, "ops": tuple(spec["operations"])} for name, spec in specs.items()]
