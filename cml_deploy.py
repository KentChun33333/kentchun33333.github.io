"""Register or restart a CML Application via the workspace's Hydra wrapper.

Use as a manual CML Job script. Defaults the Application entry point to `proxy.py`
(which launches `proxy.sh` -> `server.py` in a supervised child subprocess to avoid
Jupyter kernel asyncio loop / shell-entry issues). Override with `CML_APP_SCRIPT` if needed.
"""

import os
import re
from pathlib import Path


def find_application(manager, subdomain):
    matches = {}
    token = None
    seen_tokens = set()
    while True:
        params = {"project_id": manager.project_id}
        if token:
            params["page_token"] = token
        response = manager.client.list_applications(**params)
        for app in response.applications:
            if subdomain == getattr(app, "subdomain", None) or subdomain == app.name:
                matches[app.id] = app
        token = getattr(response, "next_page_token", None)
        if not token:
            break
        if token in seen_tokens:
            raise RuntimeError("Application listing returned a repeated page token")
        seen_tokens.add(token)
    if len(matches) > 1:
        raise RuntimeError(f"Multiple Applications match {subdomain!r}")
    return next(iter(matches.values()), None)


def project_script():
    project_root = Path(os.environ.get("CML_PROJECT_ROOT", "/home/cdsw")).resolve()
    configured = os.environ.get("CML_APP_SCRIPT")
    if configured:
        relative = Path(configured)
        if relative.is_absolute():
            raise ValueError("CML_APP_SCRIPT must be project-relative")
        launcher = project_root / relative
    else:
        source = globals().get("__file__")
        if not source or not Path(source).is_file():
            raise RuntimeError("Set CML_APP_SCRIPT when the kernel omits the source path")
        launcher = Path(source).resolve().with_name("proxy.py")
    script = launcher.resolve(strict=True)
    if not script.is_file():
        raise RuntimeError(f"Application launcher is not a file: {script}")
    return script.relative_to(project_root).as_posix()


def deploy():
    subdomain = os.environ["CML_APP_SUBDOMAIN"].strip()
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", subdomain):
        raise ValueError("CML_APP_SUBDOMAIN must be a lowercase DNS label")
    script = project_script()
    cpu = int(os.environ.get("CML_APP_CPU", "1"))
    memory = int(os.environ.get("CML_APP_MEM_GB", "2"))
    if cpu < 1 or memory < 1:
        raise ValueError("CML_APP_CPU and CML_APP_MEM_GB must be positive integers")

    try:
        from hydra.deploy.manager import HydracMLDeploymentManager
    except ImportError as error:
        raise RuntimeError("Select a CML runtime with edsp-hydra and cmlapi") from error

    manager = HydracMLDeploymentManager(engine_type="ml_runtime")
    app = find_application(manager, subdomain)
    if app is None:
        app = manager.deploy_application(
            application_name=subdomain,
            subdomain=subdomain,
            script=script,
            cpu=cpu,
            mem_gb=memory,
            nvidia_gpu=0,
            env={},
        )
        print(f"Created Application {app.id} with script {script}", flush=True)
        return

    stored_subdomain = getattr(app, "subdomain", None)
    stored_script = getattr(app, "script", None)
    if stored_subdomain and stored_subdomain != subdomain:
        raise RuntimeError(f"Application {app.id} has subdomain {stored_subdomain!r}")
    if stored_script != script:
        raise RuntimeError(
            f"Application {app.id} launcher is {stored_script!r}, expected {script!r}. "
            "Inspect the stored Application configuration before restarting."
        )
    manager.client.restart_application(manager.project_id, app.id)
    print(f"Restart requested for Application {app.id} with script {script}", flush=True)


if __name__ == "__main__" or os.environ.get("CML_REGISTER_JOB") == "1":
    deploy()
