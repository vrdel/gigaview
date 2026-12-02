__all__ = ["GigaviewApp"]


def __getattr__(name: str):
    if name == "GigaviewApp":
        from .app import GigaviewApp

        return GigaviewApp
    raise AttributeError(name)
