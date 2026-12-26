"""装配粘合（专用件，可修改）。清单内的组件由锁定的 mount.py 挂载，这里只接项目自己的扩展。"""


def plug_components(app):
    """在实体路由安装之前挂载项目自有组件。"""


def after_install(app):
    pass
    from .hooks.todo_filter import install_todo_filter

    install_todo_filter(app)

    from .web import install_todo_web

    install_todo_web(app)
