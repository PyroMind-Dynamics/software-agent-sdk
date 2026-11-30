import os


def lineage_enabled(project_id: str) -> bool:
    if os.getenv("PYROMIND_PROJECT_LINEAGE_ENABLED", "1") != "1":
        return False
    selected = os.getenv("PYROMIND_PROJECT_LINEAGE_PROJECT_IDS", "").strip()
    return not selected or project_id.replace("-", "").lower() in {
        item.strip().replace("-", "").lower() for item in selected.split(",")
    }
