if __name__ == "py":
    try:
        from _pytest._py import error, path
    except ImportError:
        pass
    else:
        import sys

        sys.modules["py.error"] = error
        sys.modules["py.path"] = path
