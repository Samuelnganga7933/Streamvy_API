import os

from workers import WorkerEntrypoint

from main import app


def _sync_env(env) -> None:
    """Mirror Worker secrets/vars into os.environ.

    Python Workers hand bindings to the entrypoint as `env`, while main.py and
    tmdb.py read their configuration from os.environ.
    """
    for key in (
        "TMDB_API_KEY",
        "ALLOWED_ORIGINS",
        "DATABASE_URL",
        "MOVIEBOX_API_BASE",
        "MOVIEBOX_API_BASE_FALLBACKS",
    ):
        try:
            value = getattr(env, key)
        except Exception:
            value = None
        if value is None:
            continue
        value = str(value).strip()
        if value and value != "undefined":
            os.environ[key] = value


class Default(WorkerEntrypoint):
    async def fetch(self, request):
        import asgi

        _sync_env(self.env)
        return await asgi.fetch(app, request.js_object, self.env)
