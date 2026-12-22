"""Explicit regional configuration; a standby never borrows its peer's clients."""

import os
from dataclasses import dataclass
from urllib.parse import urlsplit

from .activities import options


def required(name):
    value = os.environ.get(name, "").strip()
    if not value:
        raise ValueError(f"Set {name} in the environment or .env")
    return value


def https(value):
    parsed = urlsplit(value)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username is not None or parsed.fragment:
        raise ValueError("Azure service endpoints must be HTTPS URLs without credentials or fragments")
    return parsed


@dataclass(frozen=True)
class Settings:
    region: str
    location: str
    epoch: int
    dts: str
    taskhub: str
    project: str
    toolbox: str
    cosmos: str
    database: str
    container: str
    storage: str
    model: str
    defaults: dict
    admit: bool

    @classmethod
    def load(cls, region, *, hosted=False):
        from dotenv import load_dotenv

        load_dotenv()
        if not hosted and required("DURABLE_AGENTS_DEPLOYMENT_MODE") != "isolated_v2":
            raise ValueError("This workspace requires isolated_v2 and a fresh, dedicated task hub")

        def regional(name):
            return required(f"{name}_{region.upper()}")

        epoch = int(regional("FENCING_EPOCH"))
        project, toolbox = regional("FOUNDRY_PROJECT_ENDPOINT"), regional("TOOLBOX_ENDPOINT")
        project_url, toolbox_url = https(project), https(toolbox)
        project_path = project_url.path.rstrip("/")
        if (project_url.netloc != toolbox_url.netloc or project_url.query
                or not toolbox_url.path.startswith(project_path + "/toolboxes/")
                or not toolbox_url.path.endswith("/mcp")):
            raise ValueError("Toolbox must be an MCP endpoint in the selected region's Foundry project")
        dts = "" if hosted else regional("DTS_ENDPOINT")
        cosmos, storage = required("COSMOS_ENDPOINT"), regional("STORAGE_ENDPOINT")
        for endpoint in ((cosmos, storage) if hosted else (dts, cosmos, storage)):
            parsed = https(endpoint)
            if parsed.path not in ("", "/") or parsed.query:
                raise ValueError("DTS, Cosmos and Storage settings must contain a bare service endpoint")
        admission = regional("ADMIT_RUNS")
        if epoch < 1 or admission not in ("0", "1"):
            raise ValueError("Fencing epoch must be positive and ADMIT_RUNS must be 0 or 1")
        return cls(region, regional("REGION"), epoch, dts, "" if hosted else required("TASKHUB"), project, toolbox,
                   cosmos, required("COSMOS_DATABASE"), required("COSMOS_CONTAINER"), storage,
                   required("CHAT_MODEL"), options(int(os.getenv("STEP_PACING_SECONDS", "60")),
                   int(os.getenv("MAX_PARALLEL_OBLIGORS", "3")),
                   int(os.getenv("APPROVAL_TIMEOUT_MIN", "30")) * 60), admission == "1")
