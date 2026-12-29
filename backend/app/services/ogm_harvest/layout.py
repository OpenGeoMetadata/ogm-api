"""Metadata locations shared by GitHub discovery and checkout harvesting."""


def metadata_root(repo_name: str) -> str:
    # Lunaris groups records by provider and UMass by resource class.
    # Keep this explicit: scanning arbitrary utility repos would ingest fixtures.
    if repo_name in {"ca.lunaris", "edu.umass"}:
        return "."
    if repo_name == "edu.harvard":
        return "ogm-aardvark"
    return "metadata-aardvark"
